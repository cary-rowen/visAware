from __future__ import annotations

import importlib.util
import builtins
from dataclasses import dataclass, field
from pathlib import Path
import sys
import types
import unittest


class _FakeResponse:
	def __init__(self, payload: dict):
		self._payload = payload

	def json(self) -> dict:
		return self._payload


@dataclass
class _BoundWindow:
	appName: str = "test"
	title: str = "Test"


@dataclass
class _Screenshot:
	imageBase64: str = "image"
	mimeType: str = "image/jpeg"
	width: int = 800
	height: int = 600
	screenWidth: int = 800
	screenHeight: int = 600
	window: _BoundWindow = field(default_factory=_BoundWindow)


@dataclass
class _AgentAction:
	name: str
	arguments: dict
	message: str = ""


@dataclass
class _AgentDecision:
	status: str
	message: str
	action: _AgentAction | None = None
	actions: list[_AgentAction] | None = None
	finishAfterAction: bool = False
	confirmation: str = ""


def _install_module_stubs() -> None:
	builtins._ = lambda value: value

	addonHandlerModule = types.ModuleType("addonHandler")
	addonHandlerModule.initTranslation = lambda: None
	sys.modules["addonHandler"] = addonHandlerModule

	logHandlerModule = types.ModuleType("logHandler")
	logHandlerModule.log = type(
		"Log",
		(),
		{
			"info": staticmethod(lambda *args, **kwargs: None),
		},
	)()
	sys.modules["logHandler"] = logHandlerModule

	for moduleName in (
		"addon",
		"addon.globalPlugins",
		"addon.globalPlugins.visAware",
		"addon.globalPlugins.visAware.agent",
	):
		module = sys.modules.get(moduleName)
		if module is None:
			module = types.ModuleType(moduleName)
			module.__path__ = []  # type: ignore[attr-defined]
			sys.modules[moduleName] = module

	exceptionsModule = types.ModuleType("addon.globalPlugins.visAware.exceptions")
	exceptionsModule.ApiError = type("ApiError", (Exception,), {})
	exceptionsModule.AuthenticationError = type("AuthenticationError", (Exception,), {})
	sys.modules["addon.globalPlugins.visAware.exceptions"] = exceptionsModule

	networkModule = types.ModuleType("addon.globalPlugins.visAware.network")
	networkModule.sendRequest = lambda *args, **kwargs: None
	sys.modules["addon.globalPlugins.visAware.network"] = networkModule

	from tests.test_agent_actions import load_actions_module

	actionsModule = load_actions_module()
	actionsModule.AgentAction = _AgentAction
	actionsModule.JPEG_QUALITY = 90
	actionsModule.Screenshot = _Screenshot
	actionsModule.formatScreenshotPromptContext = lambda screenshot, *, imagePixels: "Screenshot context."
	sys.modules["addon.globalPlugins.visAware.agent.actions"] = actionsModule

	decisionModule = types.ModuleType("addon.globalPlugins.visAware.agent.decision")
	decisionModule.AgentDecision = _AgentDecision
	sys.modules["addon.globalPlugins.visAware.agent.decision"] = decisionModule


def load_openai_module():
	_install_module_stubs()
	sys.modules["addon.globalPlugins.visAware"].__path__ = [
		str(Path(__file__).resolve().parents[1] / "addon/globalPlugins/visAware"),
	]
	modulePath = (
		Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "visAware" / "agent" / "openai.py"
	)
	spec = importlib.util.spec_from_file_location("addon.globalPlugins.visAware.agent.openai", modulePath)
	if spec is None or spec.loader is None:
		raise RuntimeError("Failed to load openai.py")
	module = importlib.util.module_from_spec(spec)
	sys.modules[spec.name] = module
	spec.loader.exec_module(module)
	return module


class OpenAIAgentComputerToolTestCase(unittest.TestCase):
	def test_screenshot_first_turn_continues_with_computer_call_output(self) -> None:
		module = load_openai_module()
		payloads = []
		responses = [
			_FakeResponse(
				{
					"id": "response-1",
					"output": [
						{
							"type": "computer_call",
							"call_id": "call-1",
							"actions": [{"type": "screenshot"}],
						},
					],
				},
			),
			_FakeResponse(
				{
					"id": "response-2",
					"output": [
						{
							"type": "computer_call",
							"call_id": "call-2",
							"actions": [{"type": "click", "x": 400, "y": 300, "button": "left"}],
						},
					],
				},
			),
			_FakeResponse(
				{
					"id": "response-3",
					"output_text": "done",
					"output": [],
				},
			),
		]

		def sendRequest(method, url, **kwargs):
			self.assertEqual(method, "POST")
			self.assertEqual(url, "https://api.openai.com/v1/responses")
			payloads.append(kwargs["json"])
			return responses.pop(0)

		module.network.sendRequest = sendRequest
		client = module.OpenAIAgentClient(module.OpenAIAgentSettings(apiKey="key", model="gpt-test"))
		refresh = client.nextAction("click the button", module.Screenshot(), [])
		self.assertEqual(refresh.status, "refresh")
		decision = client.nextAction("click the button", module.Screenshot(imageBase64="fresh"), [])

		firstPayload, secondPayload = payloads
		self.assertEqual(firstPayload["tools"][0], {"type": "computer"})
		self.assertNotIn("previous_response_id", firstPayload)
		self.assertEqual(secondPayload["previous_response_id"], "response-1")
		self.assertEqual(secondPayload["input"][0]["type"], "computer_call_output")
		self.assertEqual(secondPayload["input"][0]["call_id"], "call-1")
		self.assertEqual(secondPayload["input"][0]["output"]["type"], "computer_screenshot")
		self.assertEqual(secondPayload["input"][0]["output"]["detail"], "original")
		self.assertEqual(decision.status, "action")
		self.assertEqual(decision.action.name, "click_at")
		self.assertEqual(decision.action.arguments, {"x": 400, "y": 300, "coordinate_space": "image"})
		initial = firstPayload["input"][0]["content"]
		self.assertIn("pixel coordinates", initial[0]["text"])
		self.assertNotIn("normalized", initial[0]["text"])
		self.assertTrue(initial[1]["image_url"].endswith(",image"))
		self.assertTrue(secondPayload["input"][0]["output"]["image_url"].endswith(",fresh"))

		finishDecision = client.nextAction("click the button", module.Screenshot(), ["Clicked."])
		thirdPayload = payloads[2]
		self.assertEqual(thirdPayload["previous_response_id"], "response-2")
		self.assertEqual(thirdPayload["input"][0]["type"], "computer_call_output")
		self.assertEqual(thirdPayload["input"][0]["call_id"], "call-2")
		self.assertEqual(finishDecision.status, "unverified")
		self.assertEqual(finishDecision.message, "done")
		self.assertIn("Clicked.", thirdPayload["input"][1]["content"])

	def test_empty_and_incomplete_responses_cannot_signal_success(self):
		module = load_openai_module()
		client = module.OpenAIAgentClient(module.OpenAIAgentSettings(apiKey="key", model="test"))
		for response in (
			{"status": "incomplete", "output_text": "done"},
			{"status": "failed"},
			{"output_text": "   "},
			{"status": "completed", "output": []},
		):
			with self.subTest(response=response), self.assertRaises(module.ApiError):
				client._createResponse = lambda *_: response
				client.nextAction("goal", module.Screenshot(), [])

	def test_questions_receive_current_screenshot_and_all_calls_are_answered(self):
		m = load_openai_module()
		client = m.OpenAIAgentClient(m.OpenAIAgentSettings(apiKey="test"))
		question = {
			"type": "function_call",
			"name": "ask_user",
			"arguments": '{"question":"Which?"}',
			"call_id": "q",
		}
		client._createResponse = lambda *_: {"id": "1", "output": [question]}
		self.assertEqual(client.nextAction("task", m.Screenshot(), []).status, "ask_user")
		items = client._buildInput("task", m.Screenshot(imageBase64="fresh"), ["User answered: B"])
		self.assertEqual(items[0]["output"], "B")
		self.assertTrue(items[1]["content"][1]["image_url"].endswith(",fresh"))
		click = {"type": "computer_call", "actions": [{"type": "click", "x": 10, "y": 20}], "call_id": "a"}
		client._createResponse = lambda *_: {"id": "2", "output": [click, question, dict(click, call_id="b")]}
		decision = client.nextAction("task", m.Screenshot(), [])
		self.assertEqual(decision.status, "ask_user")
		self.assertFalse(decision.actions)
		items = client._buildInput("task", m.Screenshot(), ["User answered: B"])
		self.assertEqual({i["call_id"] for i in items[:-1]}, {"a", "q", "b"})
		self.assertIn("skipped", items[-1]["content"])

	def test_safety_checks_require_explicit_consent_and_match_call(self):
		m = load_openai_module()
		client = m.OpenAIAgentClient(m.OpenAIAgentSettings(apiKey="test"))
		checks = [{"id": "check", "code": "code", "message": "Please verify"}]
		click = {"type": "computer_call", "actions": [{"type": "click", "x": 10, "y": 20}], "call_id": "a"}
		client._createResponse = lambda *_: {
			"id": "1",
			"output": [click, dict(click, call_id="b", pending_safety_checks=checks)],
		}
		decision = client.nextAction("task", m.Screenshot(), [])
		self.assertIn("Please verify", decision.confirmation)
		self.assertEqual(len(decision.actions), 2)
		with self.assertRaises(m.ApiError):
			client._buildInput("task", m.Screenshot(), ["User answered: yes"])
		client.acknowledgeSafetyChecks()
		items = client._buildInput("task", m.Screenshot(), [])
		self.assertNotIn("acknowledged_safety_checks", items[0])
		self.assertEqual(items[1]["acknowledged_safety_checks"], checks)
		self.assertFalse(client._confirmed)

	def test_structured_results_and_incomplete_calls(self):
		m = load_openai_module()
		for status, expected in (("success", "finish"), ("failed", "failed"), ("unverified", "unverified")):
			client = m.OpenAIAgentClient(m.OpenAIAgentSettings(apiKey="test"))
			report = {
				"type": "function_call",
				"name": "report_result",
				"call_id": "result",
				"arguments": {"status": status, "message": "test"},
			}
			client._createResponse = lambda *_: {"output": [report]}
			self.assertEqual(client.nextAction("task", m.Screenshot(), []).status, expected)
		for item in (
			dict(report, status="incomplete"),
			{"type": "computer_call", "status": "failed", "call_id": "x", "actions": [{"type": "click"}]},
		):
			client._createResponse = lambda *_: {"output": [item]}
			with self.assertRaises(m.ApiError):
				client.nextAction("task", m.Screenshot(), [])

	def test_native_drag_preserves_path_modifiers_and_batch_order(self):
		module = load_openai_module()
		path = [{"x": 3, "y": 5}, [200, 350], [300, 50]]
		actions = module._computerActionsToAgentActions(
			[
				{"type": "drag", "path": path, "keys": ["ctrl"]},
				{"type": "keypress", "keys": ["enter"]},
			],
		)
		self.assertEqual([a.name for a in actions], ["key_down", "drag_path", "key_up", "key_combination"])
		self.assertEqual(actions[1].arguments["path"], path)

	def test_missing_native_coordinates_cannot_turn_into_origin(self):
		module = load_openai_module()
		for kind in ("move", "click", "scroll"):
			(action,) = module._computerActionToAgentActions({"type": kind, "y": 100, "scroll_y": 100})
			self.assertIsNone(action.arguments["x"])
			self.assertEqual(action.arguments["coordinate_space"], "image")

	def test_scroll_allows_null_unused_axis_and_rejects_invalid_deltas(self):
		module = load_openai_module()
		(downAction,) = module._computerActionToAgentActions(
			{"type": "scroll", "x": 100, "y": 200, "scroll_x": None, "scroll_y": 240},
		)
		self.assertEqual(downAction.arguments["direction"], "down")
		self.assertEqual(downAction.arguments["magnitude"], 240)
		(leftAction,) = module._computerActionToAgentActions(
			{"type": "scroll", "x": 100, "y": 200, "scroll_x": -150, "scroll_y": None},
		)
		self.assertEqual(leftAction.arguments["direction"], "left")
		self.assertEqual(leftAction.arguments["magnitude"], 150)
		diagonal = module._computerActionToAgentActions(
			{"type": "scroll", "x": 10, "y": 20, "scroll_x": 20, "scroll_y": -30, "keys": ["shift"]},
		)
		self.assertEqual([a.name for a in diagonal], ["key_down", "scroll_at", "scroll_at", "key_up"])
		self.assertEqual([a.arguments["direction"] for a in diagonal[1:3]], ["up", "right"])
		for bad in (
			{"type": "click", "x": 10, "y": 20, "button": "unknown"},
			{"type": "scroll", "x": 100, "y": 200, "scroll_x": None, "scroll_y": None},
			{"type": "scroll", "x": 100, "y": 200, "scroll_x": 0, "scroll_y": 0},
			{"type": "scroll", "x": 100, "y": 200, "scroll_x": True, "scroll_y": 100},
		):
			with self.subTest(bad=bad), self.assertRaises(module.ApiError):
				module._computerActionToAgentActions(bad)

	def test_click_buttons_and_keypress_sequences_map_accurately(self):
		module = load_openai_module()
		(wheelAction,) = module._computerActionToAgentActions(
			{"type": "click", "x": 100, "y": 200, "button": "wheel"},
		)
		self.assertEqual(wheelAction.name, "middle_click_at")
		(backAction,) = module._computerActionToAgentActions(
			{"type": "click", "x": 100, "y": 200, "button": "back"},
		)
		self.assertEqual(backAction.name, "back_click_at")
		self.assertEqual(backAction.arguments["x"], 100)
		(forwardAction,) = module._computerActionToAgentActions(
			{"type": "click", "x": 100, "y": 200, "button": "forward"},
		)
		self.assertEqual(forwardAction.name, "forward_click_at")

		multiKeys = module._computerActionToAgentActions(
			{"type": "keypress", "keys": ["CTRL", "a", "BACKSPACE"]},
		)
		self.assertEqual(
			[a.arguments["keys"] for a in multiKeys],
			["control+a+backspace"],
		)
		for keys, expected in (
			(["CTRL", "+"], ["control+plus"]),
			(["A", "CTRL"], ["control+a"]),
			(["W"], ["w"]),
			(["LeftControl", "c"], ["leftControl+c"]),
			("Arrow-Left", ["leftArrow"]),
			("CTRL-+", ["control+plus"]),
			(["CTRL", "-"], ["control+-"]),
			("ctrl+-", ["control+-"]),
			("-", ["-"]),
			(["CTRL", " "], ["control+space"]),
			(["SUPER", "ARROW_LEFT"], ["windows+leftArrow"]),
		):
			with self.subTest(keys=keys):
				actions = module._computerActionToAgentActions({"type": "keypress", "keys": keys})
				self.assertEqual([a.arguments["keys"] for a in actions], expected)

	def test_cancellation_checker_is_forwarded_and_stops_internal_turns(self):
		module = load_openai_module()
		client = module.OpenAIAgentClient(module.OpenAIAgentSettings(apiKey="key", model="gpt-test"))
		seenCancelChecks = []
		callCount = 0

		class Cancelled(Exception):
			pass

		def cancelCheck():
			if callCount >= 1:
				raise Cancelled()

		def sendRequest(method, url, **kwargs):
			nonlocal callCount
			callCount += 1
			seenCancelChecks.append(kwargs.get("cancelCheck"))
			return _FakeResponse(
				{
					"id": "resp-1",
					"output": [
						{
							"type": "computer_call",
							"call_id": "call-1",
							"actions": [{"type": "screenshot"}],
						},
					],
				},
			)

		module.network.sendRequest = sendRequest
		client.setCancellationChecker(cancelCheck)
		with self.assertRaises(Cancelled):
			client.nextAction("goal", module.Screenshot(), [])
		self.assertEqual(callCount, 1)
		self.assertEqual(seenCancelChecks, [cancelCheck])


if __name__ == "__main__":
	unittest.main()
