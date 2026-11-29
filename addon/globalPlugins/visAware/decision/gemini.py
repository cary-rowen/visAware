# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

import base64
from collections.abc import Callable, Mapping
import math
import re
import time
from types import MappingProxyType
from typing import Any, cast
import unicodedata

import addonHandler
from logHandler import log

from .. import network
from ..exceptions import ApiError, AuthenticationError, NetworkError
from .types import (
	ChoiceAnswer,
	ChoiceQuestion,
	DecisionAnswer,
	DecisionImage,
	DecisionRequest,
	DecisionResult,
	DecisionUsage,
	ScoreAnswer,
	ScoreQuestion,
	YesNoAnswer,
	YesNoQuestion,
)

addonHandler.initTranslation()

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "gemini-decision-1"


def _nonemptyText(value: object) -> bool:
	return isinstance(value, str) and bool(value.strip())


def _buildPayload(request: DecisionRequest) -> dict[str, Any]:
	if not request.input or not 1 <= len(request.questions) <= 1000:
		raise ValueError("Decision requests require input and 1 to 1000 questions.")
	content: list[dict[str, str]] = []
	for item in request.input:
		if isinstance(item, str) and item.strip():
			content.append({"type": "text", "text": item})
		elif isinstance(item, DecisionImage):
			if (
				not isinstance(item.data, bytes)  # pyright: ignore[reportUnnecessaryIsInstance]
				or not item.data
				or item.mimeType not in ("image/png", "image/jpeg", "image/webp")
				or item.resolution not in ("low", "medium", "high", "ultra_high")
			):
				raise ValueError("Invalid Decision image data, MIME type or resolution.")
			content.append(
				{
					"type": "image",
					"data": base64.b64encode(item.data).decode("ascii"),
					"mime_type": item.mimeType,
					"resolution": item.resolution,
				},
			)
		else:
			raise ValueError("Decision input must contain nonempty text or encoded images.")
	questions: dict[str, Any] = {}
	for key, question in request.questions.items():
		if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key):  # pyright: ignore[reportUnnecessaryIsInstance]
			raise ValueError("Invalid Decision question ID.")
		if not isinstance(question, (YesNoQuestion, ChoiceQuestion, ScoreQuestion)):  # pyright: ignore[reportUnnecessaryIsInstance]
			raise ValueError("Unsupported Decision question type.")
		if not _nonemptyText(question.instructions):
			raise ValueError("Decision questions require nonempty instructions.")
		value: dict[str, Any] = {"instructions": question.instructions}
		if isinstance(question, YesNoQuestion):
			value["type"] = "noul"
		else:
			if not 2 <= len(question.criteria) <= 255:
				raise ValueError("Decision choices and scores require 2 to 255 criteria.")
			if isinstance(question, ChoiceQuestion):
				for option, description in question.criteria.items():
					if (
						not isinstance(option, str)  # pyright: ignore[reportUnnecessaryIsInstance]
						or not 1 <= len(option) <= 128
						or option != option.strip()
						or any(
							unicodedata.category(char).startswith("C") or (char.isspace() and char != " ")
							for char in option
						)
						or not _nonemptyText(description)
					):
						raise ValueError("Invalid Decision choice key or description.")
				value.update(type="choice", criteria=dict(question.criteria))
			else:
				if not all(_nonemptyText(level) for level in question.criteria):
					raise ValueError("Decision score levels require nonempty descriptions.")
				value.update(type="score", criteria=list(question.criteria))
		questions[key] = value
	return {"model": DECISION_MODEL, "input": content, "questions": questions}


def _object(value: object) -> dict[str, Any]:
	if not isinstance(value, dict):
		raise ValueError("Expected an object.")
	return cast(dict[str, Any], value)


def _number(value: object, minimum: float, maximum: float) -> float:
	if isinstance(value, bool) or not isinstance(value, (int, float)):
		raise ValueError("Expected a number.")
	if not math.isfinite(value) or not minimum <= value <= maximum:
		raise ValueError("Number outside the expected range.")
	return float(value)


def _probabilities(value: object, keys: set[str]) -> Mapping[str, float]:
	probabilities = _object(value)
	if set(probabilities) != keys:
		raise ValueError("Probability keys do not match the requested criteria.")
	# The documented examples round probabilities; do not demand an exact sum of one.
	return MappingProxyType({key: _number(probability, 0, 1) for key, probability in probabilities.items()})


def _tokenCount(value: object) -> int:
	if isinstance(value, bool) or not isinstance(value, int) or value < 0:
		raise ValueError("Invalid token count.")
	return value


def _parseResponse(payload: object, request: DecisionRequest, elapsed: float) -> DecisionResult:
	data = _object(payload)
	if "error" in data:
		raise ValueError("Error response.")
	answers = _object(data.get("answers"))
	if set(answers) != set(request.questions):
		raise ValueError("Answers do not match the requested questions.")
	parsed: dict[str, DecisionAnswer] = {}
	for key, question in request.questions.items():
		answer = _object(answers[key])
		confidence = _number(answer.get("confidence"), 0, 1)
		if isinstance(question, YesNoQuestion) and answer.get("type") == "noul":
			parsed[key] = YesNoAnswer(_number(answer.get("noul"), 0.01, 0.99), confidence)
		elif isinstance(question, ChoiceQuestion) and answer.get("type") == "choice":
			choice = answer.get("choice")
			if not isinstance(choice, str) or choice not in question.criteria:
				raise ValueError("Unknown choice.")
			parsed[key] = ChoiceAnswer(
				choice,
				_probabilities(answer.get("probabilities"), set(question.criteria)),
				confidence,
			)
		elif isinstance(question, ScoreQuestion) and answer.get("type") == "score":
			legend = {str(index): level for index, level in enumerate(question.criteria)}
			if answer.get("legend") != legend:
				raise ValueError("Score legend does not match the requested levels.")
			parsed[key] = ScoreAnswer(
				_number(answer.get("score"), 0, len(legend) - 1),
				_probabilities(answer.get("probabilities"), set(legend)),
				MappingProxyType(legend),
				confidence,
			)
		else:
			raise ValueError("Answer type does not match the question.")
	usage = _object(data.get("usage"))
	inputTokens = _tokenCount(usage.get("total_input_tokens"))
	byModality = usage.get("input_tokens_by_modality")
	if not isinstance(byModality, list):
		raise ValueError("Missing token usage by modality.")
	modalities: dict[str, int] = {}
	for item in cast(list[object], byModality):
		entry = _object(item)
		modality = entry.get("modality")
		if not isinstance(modality, str) or not modality or modality in modalities:
			raise ValueError("Invalid usage modality.")
		modalities[modality] = _tokenCount(entry.get("tokens"))
	if _tokenCount(usage.get("total_output_tokens")) != 0:
		raise ValueError("Decision responses must have zero output tokens.")
	return DecisionResult(
		MappingProxyType(parsed),
		DECISION_MODEL,
		DecisionUsage(inputTokens, MappingProxyType(modalities)),
		elapsed,
	)


class GeminiDecisionClient:
	def __init__(
		self,
		apiKey: str,
		*,
		cancelCheck: Callable[[], None] | None = None,
		transport: Any = None,
	) -> None:
		super().__init__()
		self._apiKey = apiKey.strip()
		self._cancelCheck = cancelCheck
		self._transport = transport or network

	def evaluate(
		self,
		request: DecisionRequest,
		*,
		timeout: float,
		cancelCheck: Callable[[], None] | None = None,
		retry: bool = False,
	) -> DecisionResult:
		if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
			raise ValueError("Decision timeout must be positive and finite.")
		started = time.monotonic()
		deadline = started + timeout

		def checkCancelled() -> None:
			if self._cancelCheck:
				self._cancelCheck()
			if cancelCheck:
				cancelCheck()
			if time.monotonic() >= deadline:
				# Translators: A Decision API request exceeded its caller's time budget.
				raise NetworkError(_("Decision request timed out."))

		checkCancelled()
		if not self._apiKey:
			# Translators: A decision was requested without configuring the service key.
			raise AuthenticationError(_("Configure an API key in AI decisions settings first."))
		payload = _buildPayload(request)
		checkCancelled()
		response = self._transport.sendRequest(
			"POST",
			DECISIONS_URL,
			headers={"x-goog-api-key": self._apiKey, "Content-Type": "application/json"},
			json=payload,
			timeout=max(0.001, deadline - time.monotonic()),
			cancelCheck=checkCancelled,
			retry=retry,
		)
		try:
			checkCancelled()
			try:
				result = _parseResponse(response.json(), request, time.monotonic() - started)
			except (ValueError, TypeError, OverflowError):
				# Translators: The Decision API returned an incomplete or malformed result.
				raise ApiError(_("The decision service returned an invalid response.")) from None
			checkCancelled()
		finally:
			response.close()  # pyright: ignore[reportUnusedCallResult]
		log.debug(
			"Decision completed: model=%s questions=%d inputTokens=%d elapsed=%.3fs",
			result.model,
			len(result.answers),
			result.usage.inputTokens,
			result.elapsedSeconds,
		)
		return result
