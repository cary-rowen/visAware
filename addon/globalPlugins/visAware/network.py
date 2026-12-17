# Copyright (C) 2025 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Network utility functions for the Vis Aware add-on."""

import functools
import re
import time
from typing import TypeVar, ParamSpec, Any, NoReturn
from collections.abc import Iterator, Callable
from queue import Empty, Queue
from threading import Event, Thread

import addonHandler
import requests
from logHandler import log

from .exceptions import ApiError, AuthenticationError, NetworkError

addonHandler.initTranslation()

P = ParamSpec("P")
R = TypeVar("R")


def _redactNetworkError(error: requests.exceptions.RequestException) -> None:
	# URLs can contain credentials, including in nested connection errors.
	error.args = (re.sub(r"([?&][^=\s&]+)=([^&\s]*)", r"\1=<redacted>", str(error)),)
	error.__cause__ = None
	error.__suppress_context__ = True


def sleepWithCancellation(seconds: float, cancelCheck: Any) -> None:
	"""Sleeps in short slices when a request supplies a cancellation callback."""
	if not callable(cancelCheck):
		time.sleep(seconds)
		return
	deadline = time.monotonic() + seconds
	while True:
		cancelCheck()
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			return
		time.sleep(min(0.1, remaining))


def retryOnNetworkError(
	attempts: int = 3,
	delay: float = 0.5,
	backoff: float = 1.5,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
	"""
	A decorator to provide intelligent retry logic for non-streaming requests calls.

	:param attempts: The maximum number of attempts.
	:param delay: The initial delay between retries in seconds.
	:param backoff: The factor by which the delay is multiplied after each retry.
	:returns: A decorated function with retry logic.
	"""

	def decorator(func: Callable[P, R]) -> Callable[P, R]:
		@functools.wraps(func)
		def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
			cancelCheck = kwargs.get("cancelCheck")
			shouldRetry = kwargs.pop("retry", True)
			maxAttempts = attempts if shouldRetry else 1

			def checkCancelled() -> None:
				if callable(cancelCheck):
					cancelCheck()

			currentDelay = delay
			lastException: Exception | None = None
			for attempt in range(maxAttempts):
				checkCancelled()
				try:
					return func(*args, **kwargs)
				except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
					lastException = e
					logMessagePrefix = (
						f"Network error on attempt {attempt + 1}/{maxAttempts} for {func.__name__}"
					)
				except requests.exceptions.HTTPError as e:
					statusCode = e.response.status_code if e.response is not None else None
					# A set of HTTP status codes that are considered retryable.
					retryableStatusCodes = {429}  # 429: Too Many Requests
					# Server errors (5xx) are generally temporary and worth retrying.
					if statusCode is not None and (statusCode >= 500 or statusCode in retryableStatusCodes):
						lastException = e
						logMessagePrefix = (
							f"Retryable HTTP {statusCode} on attempt {attempt + 1}/{maxAttempts} "
							f"for {func.__name__}"
						)
					else:
						# For other HTTP errors (like 4xx client errors), don't retry.
						raise e

				_redactNetworkError(lastException)
				if attempt + 1 >= maxAttempts:
					log.debugWarning(
						f"{func.__name__} failed after {maxAttempts} attempts.",
						exc_info=lastException,
					)
					break

				checkCancelled()
				log.warning(f"{logMessagePrefix}: {lastException}. Retrying in {currentDelay:.1f}s...")
				sleepWithCancellation(currentDelay, cancelCheck)
				currentDelay *= backoff

			assert lastException is not None
			if isinstance(lastException, requests.exceptions.HTTPError):
				_handleHttpError(lastException)
			# Translators: An error message for persistent network connection failures.
			message = (
				_(
					"Network connection failed after multiple attempts. Please check your connection and try again.",
				)
				if maxAttempts > 1
				else _("Network connection failed. Please check your connection and try again.")
			)
			raise NetworkError(message) from lastException

		return wrapper

	return decorator


def _handleHttpError(e: requests.exceptions.HTTPError) -> NoReturn:
	"""
	Centralized handler for HTTPError exceptions.

	It translates specific HTTP status codes into custom, more meaningful exceptions.
	This function never returns; it always raises an exception.

	:param e: The `requests.exceptions.HTTPError` instance.
	:raises AuthenticationError: For 401 or 403 errors.
	:raises ApiError: For other client or server errors.
	"""
	_redactNetworkError(e)
	statusCode = e.response.status_code
	# Handle authentication/authorization errors.
	if statusCode in (401, 403):
		# Translators: An error message for authentication failures.
		raise AuthenticationError(
			_("Authentication failed. Please check your API key or credentials."),
			errorCode=statusCode,
		) from e

	# Handle other client/server errors by providing a concise summary.
	errorDetails = _getHttpErrorDetails(e.response)
	if not errorDetails and (statusCode == 429 or statusCode >= 500):
		# Translators: An error message when a service is temporarily unavailable or rate limited.
		raise ApiError(
			_(
				"Service is temporarily unavailable or rate limited: {code} {reason}. Please try again later.",
			).format(
				code=statusCode,
				reason=e.response.reason,
			),
			errorCode=statusCode,
		) from e
	if not errorDetails:
		# Translators: Used when an HTTP error response does not include a response body.
		errorDetails = _("No additional details were provided.")
	# Translators: A generic error message from the service. {code}, {reason}, and {details} are placeholders.
	raise ApiError(
		_("Service returned an error: {code} {reason}. Details: {details}").format(
			code=statusCode,
			reason=e.response.reason,
			details=errorDetails,
		),
		errorCode=statusCode,
	) from e


def _getHttpErrorDetails(response: requests.Response) -> str:
	"""
	Extracts a short user-visible error detail from an HTTP response.

	:param response: The error response.
	:returns: A concise error detail, or an empty string if no detail is available.
	"""
	try:
		responseJson = response.json()
	except ValueError:
		responseJson = None
	if isinstance(responseJson, dict):
		error = responseJson.get("error")
		if isinstance(error, dict):
			message = error.get("message")
			if message:
				return str(message)
		elif error:
			return str(error)
		message = responseJson.get("message")
		if message:
			return str(message)
	responseText = response.text.strip()
	if responseText:
		return responseText[:200]
	return ""


def isRetryableHttpStatus(statusCode: int) -> bool:
	"""
	Checks whether an HTTP status code is worth retrying before any stream text arrives.

	:param statusCode: The HTTP status code.
	:returns: True for transient service and rate-limit errors.
	"""
	return statusCode == 429 or statusCode >= 500


def _sendRequestCancellable(
	method: str,
	url: str,
	cancelCheck: Callable[[], None],
	*,
	session: requests.Session | None = None,
	**kwargs: Any,
):
	result = Queue()
	stopEvent = Event()
	responseHolder: dict[str, requests.Response] = {}

	def closeResponse() -> None:
		response = responseHolder.get("response")
		close = getattr(response, "close", None)
		if callable(close):
			close()

	def checkCancelled() -> None:
		try:
			cancelCheck()
		except BaseException:
			stopEvent.set()
			closeResponse()
			raise

	if session is not None:
		checkCancelled()
		response = session.request(method=method, url=url, **kwargs)
		try:
			response.raise_for_status()
			checkCancelled()
			return response
		except requests.exceptions.HTTPError as error:
			statusCode = error.response.status_code if error.response is not None else None
			if statusCode is not None and isRetryableHttpStatus(statusCode):
				raise
			_handleHttpError(error)

	def request() -> None:
		try:
			requestKwargs = {**kwargs, "stream": True}
			requestFunc = session.request if session is not None else requests.request
			response = requestFunc(method=method, url=url, **requestKwargs)
			responseHolder["response"] = response
			if stopEvent.is_set():
				response.close()
				return
			response.raise_for_status()
			if not kwargs.get("stream"):
				response.content
			result.put((response, None))
		except BaseException as error:
			if not stopEvent.is_set():
				result.put((None, error))
		finally:
			responseHolder.pop("response", None)

	Thread(target=request, name="VisAwareCancellableRequest", daemon=True).start()
	while True:
		checkCancelled()
		try:
			response, error = result.get(timeout=0.1)
		except Empty:
			continue
		checkCancelled()
		if error:
			if isinstance(error, requests.exceptions.HTTPError):
				statusCode = error.response.status_code if error.response is not None else None
				if statusCode is not None and isRetryableHttpStatus(statusCode):
					raise error
				_handleHttpError(error)
			raise error
		return response


def _checkStreamingStatus(
	response: requests.Response,
	errorHandler: Callable[[requests.Response], None] | None,
) -> None:
	"""
	Lets a provider read an error body before the streaming connection closes.

	A handler that returns leaves the error to the usual handling, including retries.
	"""
	if errorHandler is not None and response.status_code >= 400:
		errorHandler(response)
	response.raise_for_status()


def _iterResponseLinesCancellable(
	method: str,
	url: str,
	cancelCheck: Callable[[], None],
	errorHandler: Callable[[requests.Response], None] | None = None,
	**kwargs: Any,
) -> Iterator[bytes]:
	result = Queue()
	done = object()
	stopEvent = Event()
	responseHolder: dict[str, requests.Response] = {}

	def closeResponse() -> None:
		response = responseHolder.get("response")
		close = getattr(response, "close", None)
		if callable(close):
			close()

	def checkCancelled() -> None:
		try:
			cancelCheck()
		except BaseException:
			stopEvent.set()
			closeResponse()
			raise

	def request() -> None:
		try:
			with requests.request(method=method, url=url, **kwargs) as response:
				responseHolder["response"] = response
				if stopEvent.is_set():
					return
				_checkStreamingStatus(response, errorHandler)
				for chunk in response.iter_lines():
					if stopEvent.is_set():
						return
					result.put((chunk, None))
			result.put((done, None))
		except BaseException as error:
			result.put((None, error))
		finally:
			responseHolder.pop("response", None)

	Thread(target=request, name="VisAwareCancellableStream", daemon=True).start()
	try:
		while True:
			checkCancelled()
			try:
				chunk, error = result.get(timeout=0.1)
			except Empty:
				continue
			if error:
				raise error
			if chunk is done:
				return
			yield chunk
	finally:
		stopEvent.set()
		closeResponse()


@retryOnNetworkError()
def sendRequest(
	method: str,
	url: str,
	*,
	session: requests.Session | None = None,
	**kwargs: Any,
) -> requests.Response:
	"""
	Sends a standard (non-streaming) HTTP request with unified error handling.

	:param method: The HTTP method (e.g., 'GET', 'POST').
	:param url: The URL for the request.
	:param session: An optional caller-owned session for connection reuse.
	:param kwargs: Other arguments passed to requests.request (e.g., headers, data, files, json).
	:param retry: An optional keyword that disables automatic retries when false.
	:raises NetworkError: For connection or timeout errors after multiple retries.
	:raises AuthenticationError: For 401 or 403 HTTP errors.
	:raises ApiError: For other non-retryable client or server HTTP errors.
	:returns: A `requests.Response` object on success.
	"""
	cancelCheck = kwargs.pop("cancelCheck", None)
	if "timeout" not in kwargs:
		kwargs["timeout"] = 100
	if callable(cancelCheck):
		return _sendRequestCancellable(method, url, cancelCheck, session=session, **kwargs)

	try:
		request = session.request if session is not None else requests.request
		response = request(method=method, url=url, **kwargs)
		# This will raise an HTTPError for 4xx/5xx responses.
		response.raise_for_status()
		return response
	except requests.exceptions.HTTPError as e:
		statusCode = e.response.status_code if e.response is not None else None
		if statusCode is not None and isRetryableHttpStatus(statusCode):
			raise
		# Delegate non-retryable error handling to the centralized function.
		_handleHttpError(e)


def sendStreamingRequest(method: str, url: str, **kwargs: Any) -> Iterator[bytes]:
	"""
	Sends a streaming HTTP request with unified error handling.

	:param method: The HTTP method.
	:param url: The URL for the request.
	:param kwargs: Other arguments passed to `requests.request`.
	:param errorHandler: An optional keyword called with an HTTP error response while its
		body is still readable. An exception it raises is final and prevents a retry. If it
		returns, the error is handled as usual, so transient errors are still retried.
	:raises NetworkError: For connection or timeout errors.
	:raises AuthenticationError: For 401 or 403 HTTP errors.
	:raises ApiError: For other non-retryable client or server HTTP errors.
	:yields: Raw byte chunks of the response content.
	"""
	cancelCheck = kwargs.pop("cancelCheck", None)
	errorHandler = kwargs.pop("errorHandler", None)

	def checkCancelled() -> None:
		if callable(cancelCheck):
			cancelCheck()

	if "timeout" not in kwargs:
		kwargs["timeout"] = 100

	kwargs["stream"] = True

	attempts = 2
	retryDelay = 0.6
	attempt = 0
	hasYieldedChunk = False

	while attempt < attempts:
		try:
			checkCancelled()
			if callable(cancelCheck):
				lines = _iterResponseLinesCancellable(
					method,
					url,
					cancelCheck,
					errorHandler,
					**kwargs,
				)
			else:
				with requests.request(method=method, url=url, **kwargs) as response:
					# This will raise an HTTPError for 4xx/5xx responses.
					_checkStreamingStatus(response, errorHandler)
					lines = response.iter_lines()
					for chunk in lines:
						if chunk:
							hasYieldedChunk = True
							yield chunk
					return
			for chunk in lines:
				checkCancelled()
				if chunk:
					hasYieldedChunk = True
					yield chunk
			return
		except requests.exceptions.HTTPError as e:
			statusCode = e.response.status_code
			if not hasYieldedChunk and attempt + 1 < attempts and isRetryableHttpStatus(statusCode):
				attempt += 1
				log.warning(
					f"Retryable streaming HTTP {statusCode} before first chunk. "
					f"Retrying in {retryDelay:.1f}s...",
				)
				checkCancelled()
				sleepWithCancellation(retryDelay, cancelCheck)
				continue
			# Delegate error handling to the centralized function.
			_handleHttpError(e)
		except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
			_redactNetworkError(e)
			if not hasYieldedChunk and attempt + 1 < attempts:
				attempt += 1
				log.warning(
					f"Streaming network error before first chunk: {e}. Retrying in {retryDelay:.1f}s...",
				)
				checkCancelled()
				sleepWithCancellation(retryDelay, cancelCheck)
				continue
			# Handle non-HTTP network errors directly for streaming requests.
			# Translators: An error message for network connection failures.
			raise NetworkError(
				_("Network connection failed. Please check your connection and try again."),
			) from e
