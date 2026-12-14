# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""OpenAI Responses API client for the Vis Aware computer-use agent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import math
import time
from typing import Any, cast

import addonHandler
from logHandler import log

from .. import network
from ..exceptions import ApiError, AuthenticationError
from ..openaiResponses import ResponsesClient
from .actions import JPEG_QUALITY, AgentAction, Screenshot, formatScreenshotPromptContext
from .decision import AgentDecision

addonHandler.initTranslation()

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-5.5"
MAX_HISTORY_ITEMS = 8
COMPUTER_SCREENSHOT_DETAIL = "original"
RESULT_TOOL_NAME = "report_result"
ASK_USER_TOOL_NAME = "ask_user"


@dataclass(frozen=True)
class OpenAIAgentSettings:
	apiKey: str = ""
	baseUrl: str = ""
	model: str = ""
	imageQuality: int = JPEG_QUALITY
	source: str = ""


class OpenAIAgentClient:
	def __init__(self, settings: OpenAIAgentSettings) -> None:
		self.apiKey = settings.apiKey
		self.baseUrl = (settings.baseUrl or DEFAULT_OPENAI_BASE_URL).rstrip("/")
		self.model = settings.model or DEFAULT_OPENAI_MODEL
		self.imageQuality = settings.imageQuality
		if not self.apiKey:
			raise AuthenticationError(
				_("API key is missing. Please configure it in the AI Agent settings."),
			)
		log.info(
			f"Vis Aware agent using OpenAI settings from {settings.source or 'Agent settings'}, "
			f"model={self.model}, baseUrl={self.baseUrl!r}, imageQuality={self.imageQuality}",
		)
		self._previousResponseId: str | None = None
		self._pendingComputers: dict[str, list[dict[str, str]]] = {}
		self._pendingQuestions: list[str] = []
		self._pendingReports: list[str] = []
		self._confirmed = False
		self._cancellationChecker: Callable[[], None] | None = None

	def setCancellationChecker(self, cancellationChecker: Callable[[], None]) -> None:
		self._cancellationChecker = cancellationChecker

	def nextAction(self, goal: str, screenshot: Screenshot, history: list[str]) -> AgentDecision:
		if self._cancellationChecker:
			self._cancellationChecker()
		apiResult = self._createResponse(goal, screenshot, history)
		if self._cancellationChecker:
			self._cancellationChecker()
		if apiResult.get("status") not in (None, "completed") or apiResult.get("incomplete_details"):
			raise ApiError(_("OpenAI returned an incomplete agent response."))
		message = _extractResponseText(apiResult).strip()
		self._setPreviousResponseId(apiResult)
		questions: list[str] = []
		computerActions: list[dict[str, Any]] = []
		reports: list[dict[str, Any]] = []
		for item in _toolCalls(apiResult):
			callId = item["call_id"]
			if item["type"] == "computer_call":
				batch = item.get("actions")
				if not isinstance(batch, list) or not batch:
					raise ApiError(_("OpenAI returned malformed computer action data."))
				batch = cast(list[Any], batch)
				if not all(isinstance(a, dict) for a in batch):
					raise ApiError(_("OpenAI returned malformed computer action data."))
				self._pendingComputers[callId] = _safetyChecks(item)
				computerActions.extend(batch)
			elif item.get("name") == ASK_USER_TOOL_NAME:
				question = _functionArguments(item).get("question")
				if not isinstance(question, str) or not question.strip():
					raise ApiError(_("OpenAI returned an empty user question."))
				self._pendingQuestions.append(callId)
				questions.append(question.strip())
			elif item.get("name") == RESULT_TOOL_NAME:
				self._pendingReports.append(callId)
				reports.append(_functionArguments(item))
			else:
				raise ApiError(_("OpenAI returned malformed computer action data."))

		checks = [check for group in self._pendingComputers.values() for check in group]
		confirmation = ""
		if checks:
			# Translators: OpenAI flagged a computer action. {} lists the reasons supplied by OpenAI.
			confirmation = _("OpenAI requires confirmation before continuing.\n{}\nContinue?").format(
				"\n".join(check.get("message") or check.get("code") or check["id"] for check in checks),
			)
		if questions:
			return AgentDecision(status="ask_user", message="\n".join(questions), confirmation=confirmation)
		if computerActions:
			try:
				actions = _computerActionsToAgentActions(computerActions)
			except ApiError as e:
				actions = [AgentAction(name="invalid", arguments={}, message=str(e))]
			if not actions:
				return AgentDecision(status="refresh", message="", confirmation=confirmation)
			return AgentDecision(
				status="action",
				message=_formatComputerActionMessage(actions),
				action=actions[0],
				actions=actions,
				confirmation=confirmation,
			)
		if reports:
			status = reports[0].get("status")
			message = reports[0].get("message")
			if (
				len(reports) != 1
				or status not in ("success", "failed", "unverified")
				or not isinstance(message, str)
				or not message.strip()
			):
				raise ApiError(_("OpenAI returned an incomplete agent response."))
			return AgentDecision(status="finish" if status == "success" else status, message=message.strip())
		if not message:
			raise ApiError(_("OpenAI did not return a desktop action."))
		return AgentDecision(status="unverified", message=message)

	def acknowledgeSafetyChecks(self) -> None:
		self._confirmed = True

	def _createResponse(self, goal: str, screenshot: Screenshot, history: list[str]) -> dict[str, Any]:
		payload = {
			"model": self.model,
			"tools": [_buildComputerTool(), _buildAskUserTool(), _buildResultTool()],
			"input": self._buildInput(goal, screenshot, history),
		}
		if self._previousResponseId:
			payload["previous_response_id"] = self._previousResponseId
		startTime = time.perf_counter()
		apiResult = ResponsesClient(self.apiKey, self.baseUrl, network).create(
			payload,
			timeout=60,
			cancelCheck=self._cancellationChecker,
		)
		duration = time.perf_counter() - startTime
		log.info(
			"OpenAI agent response completed: "
			f"duration={duration:.2f}s, previous={_shortId(payload.get('previous_response_id')) or 'none'}, "
			f"response={_shortId(apiResult.get('id')) or 'none'}, output={_formatOutputTypes(apiResult)}",
		)
		return apiResult

	def _buildInput(self, goal: str, screenshot: Screenshot, history: list[str]) -> Any:
		items: list[dict[str, Any]] = []
		for callId, checks in self._pendingComputers.items():
			item: dict[str, Any] = {
				"type": "computer_call_output",
				"call_id": callId,
				"output": _buildComputerScreenshot(screenshot),
			}
			if checks:
				if not self._confirmed:
					raise ApiError(_("OpenAI requires confirmation before continuing."))
				item["acknowledged_safety_checks"] = checks
			items.append(item)
		for callId in self._pendingQuestions:
			items.append(
				{"type": "function_call_output", "call_id": callId, "output": _latestUserAnswer(history)},
			)
		for callId in self._pendingReports:
			items.append(
				{
					"type": "function_call_output",
					"call_id": callId,
					"output": "Result deferred. Verify the current screenshot first.",
				},
			)
		if self._pendingComputers:
			feedback = [
				formatScreenshotPromptContext(screenshot, imagePixels=True),
				*history[-MAX_HISTORY_ITEMS:],
			]
			if self._pendingQuestions:
				feedback.append(
					"Computer actions were skipped to ask the user. Re-evaluate the current screen.",
				)
			items.append({"role": "user", "content": "Local execution feedback:\n" + "\n".join(feedback)})
		else:
			items.append(
				{
					"role": "user",
					"content": [
						{"type": "input_text", "text": self._buildPrompt(goal, screenshot, history)},
						{
							"type": "input_image",
							"image_url": _buildComputerScreenshot(screenshot)["image_url"],
							"detail": COMPUTER_SCREENSHOT_DETAIL,
						},
					],
				},
			)
		self._pendingComputers.clear()
		self._pendingQuestions.clear()
		self._pendingReports.clear()
		self._confirmed = False
		return items

	def _setPreviousResponseId(self, apiResult: dict[str, Any]) -> None:
		responseId = apiResult.get("id")
		if isinstance(responseId, str) and responseId:
			self._previousResponseId = responseId

	def listModels(self) -> list[str]:
		return ResponsesClient(self.apiKey, self.baseUrl, network).listModels(
			cancelCheck=self._cancellationChecker,
		)

	def _buildPrompt(self, goal: str, screenshot: Screenshot, history: list[str]) -> str:
		historyText = "\n".join(history[-MAX_HISTORY_ITEMS:]) if history else "None."
		return (
			f"Task: {goal}.\n"
			f"Foreground App: {screenshot.window.appName}. {formatScreenshotPromptContext(screenshot, imagePixels=True)}\n"
			"Use the computer tool for UI interaction. The current screenshot is attached. "
			"Use pixel coordinates relative to the top-left of the current screenshot. "
			"Target the visible center of the control. Other windows and the desktop are available when needed. "
			"For drag, start the path on the handle and end at the desired release point. "
			"Use one combination per keypress. Use separate actions for sequences and Enter after typing. "
			"Scroll over the intended panel. "
			"Group actions only when later steps do not depend on seeing the result. "
			"Check the next screenshot before claiming success or retrying. "
			"If a control did not respond, reassess the target or change strategy. "
			"Use ask_user for missing information or confirmation. Do not ask the user to inspect the screen. "
			"Call report_result alone when done. Use success only for a verified outcome. "
			"Respond in the user's language.\n"
			"- For destructive or security-sensitive tasks such as uninstall, delete, login, payment, "
			"or verification, do not infer success from completed actions. Finish only when a "
			"visible success state, page transition, vanished challenge, or explicit confirmation is shown. "
			"Ask the user before irreversible confirmation if unsure, but not for visual challenge judgment.\n"
			"Ignore 'Vis Aware Agent' or 'NVDA' windows.\n"
			f"- Recent actions:\n{historyText}"
		)


def _buildComputerTool() -> dict[str, str]:
	return {"type": "computer"}


def _buildAskUserTool() -> dict[str, Any]:
	return {
		"type": "function",
		"name": ASK_USER_TOOL_NAME,
		"description": "Ask the local user for missing information or confirmation.",
		"parameters": {
			"type": "object",
			"properties": {
				"question": {
					"type": "string",
					"description": "The exact question to show the user.",
				},
			},
			"required": ["question"],
			"additionalProperties": False,
		},
	}


def _buildComputerScreenshot(screenshot: Screenshot) -> dict[str, str]:
	return {
		"type": "computer_screenshot",
		"image_url": f"data:{screenshot.mimeType};base64,{screenshot.imageBase64}",
		"detail": COMPUTER_SCREENSHOT_DETAIL,
	}


def _buildResultTool() -> dict[str, Any]:
	return {
		"type": "function",
		"name": RESULT_TOOL_NAME,
		"description": "Report the final task outcome and evidence in the user's language.",
		"parameters": {
			"type": "object",
			"properties": {
				"status": {"type": "string", "enum": ["success", "failed", "unverified"]},
				"message": {"type": "string"},
			},
			"required": ["status", "message"],
			"additionalProperties": False,
		},
	}


def _toolCalls(apiResult: dict[str, Any]) -> list[dict[str, Any]]:
	calls: dict[str, dict[str, Any]] = {}
	for item in _iterOutputItems(apiResult):
		if item.get("status") not in (None, "completed"):
			raise ApiError(_("OpenAI returned an incomplete agent response."))
		if item.get("type") not in ("computer_call", "function_call"):
			continue
		callId = item.get("call_id")
		if not isinstance(callId, str) or not callId or callId in calls:
			raise ApiError(_("OpenAI returned malformed computer action data."))
		calls[callId] = item
	return list(calls.values())


def _functionArguments(item: dict[str, Any]) -> dict[str, Any]:
	arguments = item.get("arguments")
	if isinstance(arguments, str):
		try:
			arguments = json.loads(arguments)
		except ValueError as e:
			raise ApiError(_("OpenAI returned malformed computer action data.")) from e
	if not isinstance(arguments, dict):
		raise ApiError(_("OpenAI returned malformed computer action data."))
	return cast(dict[str, Any], arguments)


def _safetyChecks(item: dict[str, Any]) -> list[dict[str, str]]:
	checks = item.get("pending_safety_checks", [])
	if not isinstance(checks, list):
		raise ApiError(_("OpenAI returned malformed computer action data."))
	result: list[dict[str, str]] = []
	for raw in cast(list[Any], checks):
		if not isinstance(raw, dict):
			raise ApiError(_("OpenAI returned malformed computer action data."))
		check = cast(dict[str, Any], raw)
		checkId = check.get("id")
		if not isinstance(checkId, str) or not checkId.strip():
			raise ApiError(_("OpenAI returned malformed computer action data."))
		result.append(
			{key: check[key] for key in ("id", "code", "message") if isinstance(check.get(key), str)},
		)
	return result


def _computerActionsToAgentActions(computerActions: list[dict[str, Any]]) -> list[AgentAction]:
	actions: list[AgentAction] = []
	for computerAction in computerActions:
		actions.extend(_computerActionToAgentActions(computerAction))
	return actions


def _computerActionToAgentActions(computerAction: dict[str, Any]) -> list[AgentAction]:
	actionType = str(computerAction.get("type") or "").lower()
	if actionType == "screenshot":
		return []
	if actionType == "wait":
		return [AgentAction(name="wait", arguments={"seconds": 2}, message=_("Waiting."))]
	if actionType == "keypress":
		return _computerKeysToActions(computerAction.get("keys"))
	if actionType == "type":
		return [
			AgentAction(
				name="type_text_at",
				arguments={"text": computerAction.get("text"), "clear_before_typing": False},
				message=_("Typing text."),
			),
		]
	if actionType == "drag":
		action = AgentAction(
			name="drag_path",
			arguments={"path": computerAction.get("path")},
			message=_("Dragging."),
		)
	elif actionType in {"click", "double_click", "move", "scroll"}:
		args = {"x": computerAction.get("x"), "y": computerAction.get("y"), "coordinate_space": "image"}
		if actionType == "scroll":
			scrolls = [
				AgentAction(name="scroll_at", arguments={**args, **axis}, message=_("Scrolling."))
				for axis in _scrollArgsFromComputerAction(computerAction)
			]
			return _withModifiers(computerAction.get("keys"), scrolls)
		elif actionType == "move":
			action = AgentAction(name="hover_at", arguments=args, message=_("Moving mouse."))
		else:
			button = str(computerAction.get("button", "left")).lower()
			name = _clickActionName(actionType, button)
			if actionType == "double_click" and button != "left":
				args["double_click"] = True
			action = AgentAction(name=name, arguments=args, message=_("Clicking."))
	else:
		raise ApiError(_("OpenAI returned an unsupported computer action: {}").format(actionType))
	return _withModifiers(computerAction.get("keys"), [action])


def _clickActionName(actionType: str, button: str) -> str:
	if button == "right":
		return "right_click_at"
	if button in {"middle", "wheel"}:
		return "middle_click_at"
	if button in {"back", "forward"}:
		return f"{button}_click_at"
	if button != "left":
		raise ApiError(_("OpenAI returned malformed computer action data."))
	if actionType == "double_click":
		return "double_click_at"
	return "click_at"


def _scrollArgsFromComputerAction(computerAction: dict[str, Any]) -> list[dict[str, int | str]]:
	scrollX = _numberFromAction(computerAction, "scroll_x", "scrollX")
	scrollY = _numberFromAction(computerAction, "scroll_y", "scrollY")
	if not scrollX and not scrollY:
		raise ApiError(_("OpenAI returned malformed computer action data."))
	return [
		{"direction": direction, "magnitude": min(1000, max(1, round(abs(delta))))}
		for delta, direction in (
			(scrollY, "down" if scrollY > 0 else "up"),
			(scrollX, "right" if scrollX > 0 else "left"),
		)
		if delta
	]


def _computerKeys(keys: Any) -> list[str]:
	from .actions import normalizeKeys

	if isinstance(keys, str):
		return normalizeKeys(keys, physical=True)
	if isinstance(keys, (list, tuple)):
		values = list(cast(list[Any] | tuple[Any, ...], keys))
		if all(isinstance(key, str) for key in values):
			return normalizeKeys(values, physical=True)
	raise ApiError(_("OpenAI returned malformed keypress action data."))


def _withModifiers(keys: Any, actions: list[AgentAction]) -> list[AgentAction]:
	if not keys:
		return actions
	from .actions import MODIFIER_KEYS

	modifiers = _computerKeys(keys)
	if any(key not in MODIFIER_KEYS for key in modifiers):
		raise ApiError(_("OpenAI returned malformed keypress action data."))
	return [
		*(
			AgentAction(name="key_down", arguments={"key": key}, message=_("Holding key."))
			for key in modifiers
		),
		*actions,
		*(
			AgentAction(name="key_up", arguments={"key": key}, message=_("Releasing key."))
			for key in reversed(modifiers)
		),
	]


def _computerKeysToActions(keys: Any) -> list[AgentAction]:
	normalized = _computerKeys(keys)
	if not normalized:
		raise ApiError(_("OpenAI returned malformed keypress action data."))
	return [
		AgentAction(
			name="key_combination",
			arguments={"keys": "+".join(normalized)},
			message=_("Pressing keys."),
		),
	]


def _numberFromAction(computerAction: dict[str, Any], snakeName: str, camelName: str) -> float:
	value = computerAction.get(snakeName)
	if value is None:
		value = computerAction.get(camelName)
	if value is None:
		return 0.0
	try:
		number = float(value)
	except (TypeError, ValueError, OverflowError) as e:
		raise ApiError(_("OpenAI returned malformed computer action data.")) from e
	if isinstance(value, bool) or not math.isfinite(number):
		raise ApiError(_("OpenAI returned malformed computer action data."))
	return number


def _latestUserAnswer(history: list[str]) -> str:
	for item in reversed(history):
		prefix = "User answered: "
		if item.startswith(prefix):
			return item[len(prefix) :]
	return ""


def _formatComputerActionMessage(actions: list[AgentAction]) -> str:
	if len(actions) == 1:
		return actions[0].message
	return _("Executing {count} computer actions.").format(count=len(actions))


def _extractResponseText(apiResult: dict[str, Any]) -> str:
	error = apiResult.get("error")
	if error:
		raise ApiError(_("OpenAI API error: {}").format(error))
	outputText = apiResult.get("output_text")
	if isinstance(outputText, str) and outputText:
		return outputText
	for item in _iterOutputItems(apiResult):
		for raw in item.get("content") or []:
			if not isinstance(raw, dict):
				continue
			content = cast(dict[str, Any], raw)
			if content.get("type") == "output_text" and content.get("text"):
				return str(content["text"])
			if content.get("type") == "refusal" and content.get("refusal"):
				raise ApiError(str(content["refusal"]))
	return ""


def _iterOutputItems(apiResult: dict[str, Any]) -> list[dict[str, Any]]:
	output = apiResult.get("output", [])
	if not isinstance(output, list):
		return []
	return [item for item in cast(list[Any], output) if isinstance(item, dict)]


def _formatOutputTypes(apiResult: dict[str, Any]) -> str:
	types = [str(item.get("type") or "unknown") for item in _iterOutputItems(apiResult)]
	return ",".join(types) or "none"


def _shortId(value: Any) -> str:
	if isinstance(value, str) and value:
		return value[:12]
	return ""
