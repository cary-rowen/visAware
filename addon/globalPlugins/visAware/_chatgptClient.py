# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Responses API requests that use a ChatGPT plan.

Any feature that calls a model can use this module. Requests always go to OpenAI's
public API, so a ChatGPT access token can never be sent to a custom server.
"""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, NoReturn

import addonHandler
from logHandler import log
import requests

from . import network
from ._chatgptAuth import (
	API_RESOURCE,
	USAGE_SETTINGS_URL,
	CancelCheck,
	getAccessToken,
	getErrorResponse,
	saveModels,
)
from .exceptions import ApiError, AuthenticationError, StreamIncompleteError
from .openaiResponses import buildResponsesRequest

addonHandler.initTranslation()

MODELS_URL = f"{API_RESOURCE}/models"
MODELS_TIMEOUT = 30
MAX_ERROR_DETAIL_LENGTH = 300
# A usage limit is reported with HTTP 429, but repeating the request cannot succeed.
_FINAL_ERROR_CODES = frozenset({"subscription_sharing_usage_limit_exceeded"})


def buildRequestParams(
	payload: dict[str, Any],
	*,
	timeout: float,
	cancelCheck: CancelCheck = None,
) -> dict[str, Any]:
	"""
	Builds parameters for ``network.sendStreamingRequest``.

	ChatGPT plan requests must be streamed and cannot be stored by the server, so each
	request must include all of the context that it needs.
	"""
	_clientId, accessToken = getAccessToken(cancelCheck)
	params = buildResponsesRequest(
		accessToken,
		API_RESOURCE,
		{**payload, "store": False, "stream": True},
		timeout=timeout,
	)
	params["headers"]["Accept"] = "text/event-stream"
	params["errorHandler"] = raiseForErrorResponse
	if callable(cancelCheck):
		params["cancelCheck"] = cancelCheck
	return params


def sendRequest(requestParams: dict[str, Any]) -> dict[str, Any]:
	"""Sends a streamed request and returns the response only after it completes."""
	state = ResponseStreamState()
	try:
		for chunk in network.sendStreamingRequest(**requestParams):
			state.consume(chunk)
	except ApiError as e:
		_raiseFailedRequest(e)
	return state.buildResponse()


def createResponse(
	payload: dict[str, Any],
	*,
	timeout: float,
	cancelCheck: CancelCheck = None,
) -> dict[str, Any]:
	return sendRequest(buildRequestParams(payload, timeout=timeout, cancelCheck=cancelCheck))


def fetchModels(cancelCheck: CancelCheck = None) -> list[tuple[str, str]]:
	"""
	Fetches and saves the active account's model IDs and display names.

	Models that cannot accept images are omitted because recognition features need them.
	"""
	clientId, accessToken = getAccessToken(cancelCheck)
	try:
		response = network.sendRequest(
			"GET",
			MODELS_URL,
			headers={"Authorization": f"Bearer {accessToken}"},
			timeout=MODELS_TIMEOUT,
			cancelCheck=cancelCheck,
		)
	except ApiError as e:
		_raiseFailedRequest(e)
	try:
		items = response.json()["models"]
		models = [
			(item["slug"], str(item.get("display_name") or item["slug"]))
			for item in items
			if item.get("visibility") == "list"
			and isinstance(item.get("slug"), str)
			and item["slug"]
			and "image" in item.get("input_modalities", ["image"])
		]
	except (AttributeError, KeyError, TypeError, ValueError) as e:
		# Translators: An error when the ChatGPT model list is invalid.
		raise ApiError(_("ChatGPT returned an invalid model list.")) from e
	saveModels(clientId, models)
	return models


def raiseForErrorResponse(response: requests.Response) -> None:
	"""
	Raises a useful error for a final failure while the response body is still available.

	Returns for a transient failure, so that the network layer retries it as usual.
	"""
	error = _readError(response)
	code = str(error.get("code") or "")
	if network.isRetryableHttpStatus(response.status_code) and code not in _FINAL_ERROR_CODES:
		log.debugWarning(
			f"Transient ChatGPT error: status={response.status_code}, code={code or 'none'}, "
			f"requestId={response.headers.get('x-request-id') or 'none'}",
		)
		return
	raise _createApiError(error, response.status_code, response.headers.get("x-request-id", ""))


def _raiseFailedRequest(error: ApiError) -> NoReturn:
	"""Explains an HTTP error that the network layer reported after its retries."""
	response = getErrorResponse(error)
	if response is None:
		raise error
	# The error handler has already read the body, so it is still available.
	raise _createApiError(
		_readError(response),
		response.status_code,
		response.headers.get("x-request-id", ""),
	) from None


def _readError(response: requests.Response) -> dict[str, Any]:
	try:
		payload = response.json()
	except ValueError:
		payload = None
	error = payload.get("error") if isinstance(payload, dict) else None
	if not isinstance(error, dict):
		# Requests rejected before reaching the Responses API use a different error format.
		detail = payload.get("detail") if isinstance(payload, dict) else error
		error = {"message": detail if isinstance(detail, str) else ""}
	return error


def _createApiError(error: dict[str, Any], statusCode: int | None = None, requestId: str = "") -> ApiError:
	code = str(error.get("code") or "")
	param = str(error.get("param") or "")
	details = str(error.get("message") or code or statusCode or "")[:MAX_ERROR_DETAIL_LENGTH]
	log.warning(
		f"ChatGPT request failed: status={statusCode}, code={code or 'none'}, "
		f"param={param or 'none'}, requestId={requestId or 'none'}, message={details!r}",
	)
	if code == "subscription_sharing_usage_limit_exceeded":
		return ApiError(
			_(
				# Translators: An error when a ChatGPT plan or app limit is reached. {url} is a web address.
				"Usage limit reached. Review your ChatGPT plan limit or the limit for this app at {url}",
			).format(url=USAGE_SETTINGS_URL),
			errorCode=statusCode,
		)
	if code == "subscription_sharing_user_not_eligible":
		return AuthenticationError(
			# Translators: An error when the ChatGPT account cannot use its plan in other apps.
			_("ChatGPT plan usage is not available for this account, plan, or workspace."),
			errorCode=statusCode,
		)
	if code in {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"}:
		return ApiError(
			# Translators: An error when ChatGPT plan usage cannot be checked temporarily.
			_("ChatGPT plan usage is temporarily unavailable. Please try again later."),
			errorCode=statusCode,
		)
	if code == "subscription_sharing_unsupported_capability":
		return ApiError(
			_(
				# Translators: An error when a model or feature cannot be used with a ChatGPT plan.
				# {details} describes the problem.
				"The selected model or feature cannot be used with a ChatGPT plan: {details}",
			).format(details=f"{details} ({param})" if param else details),
			errorCode=statusCode,
		)
	if statusCode == 401:
		return AuthenticationError(
			_(
				# Translators: An error when ChatGPT rejects the saved sign-in. {details} describes the problem.
				"ChatGPT did not accept this sign-in. Please sign in again. Details: {details}",
			).format(details=details),
			errorCode=statusCode,
		)
	if statusCode == 403:
		return AuthenticationError(
			_(
				# Translators: An error when ChatGPT refuses a request. {details} describes the problem.
				"ChatGPT refused this request because of a permission, policy, or region restriction. "
				"Details: {details}",
			).format(details=details),
			errorCode=statusCode,
		)
	# Translators: A generic error from ChatGPT. {details} describes the problem.
	return ApiError(_("ChatGPT error: {details}").format(details=details), errorCode=statusCode)


class ResponseStreamState:
	"""Reconstructs one Responses API result from its server-sent events."""

	def __init__(self) -> None:
		self._response: dict[str, Any] | None = None
		self._outputItems: dict[int, dict[str, Any]] = {}

	def consume(self, chunk: bytes) -> str | None:
		"""Consumes one line and returns only newly visible text."""
		if not chunk.startswith(b"data:"):
			return None
		data = chunk[len(b"data:") :].strip()
		if not data or data == b"[DONE]":
			return None
		try:
			event = json.loads(data)
		except ValueError as e:
			# Translators: An error when ChatGPT returns unreadable streaming data.
			raise ApiError(_("ChatGPT returned malformed streaming data.")) from e
		if not isinstance(event, dict):
			return None
		eventType = event.get("type")
		if eventType == "response.output_text.delta":
			return event["delta"] if isinstance(event.get("delta"), str) else None
		if eventType == "response.output_item.done":
			item = event.get("item")
			if isinstance(item, dict):
				index = event.get("output_index")
				self._outputItems[index if isinstance(index, int) else len(self._outputItems)] = item
			return None
		if eventType == "response.completed":
			response = event.get("response")
			self._response = response if isinstance(response, dict) else {}
			return None
		if eventType == "response.failed":
			response = event.get("response")
			error = response.get("error") if isinstance(response, dict) else None
			raise _createApiError(error if isinstance(error, dict) else {})
		if eventType == "response.incomplete":
			response = event.get("response")
			details = response.get("incomplete_details") if isinstance(response, dict) else None
			reason = details.get("reason") if isinstance(details, dict) else None
			raise StreamIncompleteError(
				# Translators: A ChatGPT response ended early. {reason} is a reason code.
				_("The ChatGPT response is incomplete: {reason}").format(reason=reason or "unknown"),
			)
		if eventType == "error":
			error = event.get("error")
			raise _createApiError(error if isinstance(error, dict) else event)
		return None

	def buildResponse(self) -> dict[str, Any]:
		"""Returns the final response, or raises if the server did not complete it."""
		if self._response is None:
			raise StreamIncompleteError(
				# Translators: An error when the connection ends before ChatGPT completes its response.
				_("The connection ended before ChatGPT completed its response."),
			)
		response = deepcopy(self._response)
		if not response.get("output"):
			response["output"] = [deepcopy(self._outputItems[index]) for index in sorted(self._outputItems)]
		return response


def getResponseText(response: dict[str, Any]) -> str:
	"""Returns all visible text, or raises when the model refused."""
	textParts: list[str] = []
	refusal = ""
	for item in response.get("output") or []:
		if not isinstance(item, dict) or item.get("type") != "message":
			continue
		for content in item.get("content") or []:
			if not isinstance(content, dict):
				continue
			if content.get("type") == "output_text":
				textParts.append(str(content.get("text") or ""))
			elif content.get("type") == "refusal":
				refusal = str(content.get("refusal") or "")
	text = "".join(textParts)
	if not text.strip() and refusal:
		raise ApiError(refusal)
	return text
