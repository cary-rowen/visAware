from __future__ import annotations

import importlib.util
import builtins
from dataclasses import dataclass
from pathlib import Path
import sys
from threading import Event, Thread
import types
import unittest
from unittest.mock import Mock, patch


def _install_module_stubs() -> None:
	builtins._ = lambda value: value

	addonHandlerModule = types.ModuleType("addonHandler")
	addonHandlerModule.initTranslation = lambda: None
	sys.modules["addonHandler"] = addonHandlerModule

	configModule = types.ModuleType("config")
	configModule.conf = {}
	sys.modules["config"] = configModule

	logHandlerModule = types.ModuleType("logHandler")
	logHandlerModule.log = type(
		"Log",
		(),
		{
			"debug": staticmethod(lambda *args, **kwargs: None),
			"debugWarning": staticmethod(lambda *args, **kwargs: None),
			"error": staticmethod(lambda *args, **kwargs: None),
			"info": staticmethod(lambda *args, **kwargs: None),
			"warning": staticmethod(lambda *args, **kwargs: None),
		},
	)()
	sys.modules["logHandler"] = logHandlerModule

	uiModule = types.ModuleType("ui")
	uiModule.message = lambda *args, **kwargs: None
	sys.modules["ui"] = uiModule
	sys.modules["addon.globalPlugins.visAware.cues"] = types.SimpleNamespace(
		CueType=types.SimpleNamespace(
			ACTION="action",
			QUESTION="question",
			SUCCESS="success",
			INFO="info",
			ERROR="error",
			CANCEL="cancel",
		),
	)

	wxModule = types.ModuleType("wx")
	wxModule.CallAfter = lambda func, *args, **kwargs: func(*args, **kwargs)
	sys.modules["wx"] = wxModule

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

	class CancellationError(Exception):
		def __init__(self, message: str, event: Event | None = None):
			super().__init__(message)
			self.event = event

	class ApiError(Exception):
		pass

	exceptionsModule.ApiError = ApiError
	exceptionsModule.AuthenticationError = type("AuthenticationError", (ApiError,), {})
	exceptionsModule.CancellationError = CancellationError
	exceptionsModule.NetworkError = type("NetworkError", (Exception,), {})
	sys.modules["addon.globalPlugins.visAware.exceptions"] = exceptionsModule

	actionsModule = types.ModuleType("addon.globalPlugins.visAware.agent.actions")
	actionsModule.ActionExecutionError = type("ActionExecutionError", (Exception,), {})
	actionsModule.AgentAction = type("AgentAction", (), {})
	actionsModule.isScreenshotCurrent = lambda screenshot: True
	actionsModule.waitSeconds = lambda args: args.get("seconds", 5)
	actionsModule.captureScreen = lambda *args, **kwargs: None
	actionsModule.executeAction = lambda *args, **kwargs: None
	actionsModule.getActiveAgentWindow = lambda: None
	actionsModule.getForegroundWindowInfo = lambda: None
	actionsModule.releaseHeldInputs = lambda: None
	sys.modules["addon.globalPlugins.visAware.agent.actions"] = actionsModule

	clientModule = types.ModuleType("addon.globalPlugins.visAware.agent.client")
	clientModule.createAgentClient = lambda: None
	sys.modules["addon.globalPlugins.visAware.agent.client"] = clientModule

	decisionModule = types.ModuleType("addon.globalPlugins.visAware.agent.decision")

	@dataclass
	class AgentDecision:
		status: str
		message: str = ""
		action: object | None = None
		actions: list | None = None
		finishAfterAction: bool = False
		confirmation: str = ""

	decisionModule.AgentDecision = AgentDecision
	sys.modules["addon.globalPlugins.visAware.agent.decision"] = decisionModule


def load_session_module():
	_install_module_stubs()
	loggingPath = Path(__file__).resolve().parents[1] / "addon/globalPlugins/visAware/requestLogging.py"
	loggingSpec = importlib.util.spec_from_file_location(
		"addon.globalPlugins.visAware.requestLogging",
		loggingPath,
	)
	loggingModule = importlib.util.module_from_spec(loggingSpec)
	sys.modules[loggingSpec.name] = loggingModule
	loggingSpec.loader.exec_module(loggingModule)
	modulePath = (
		Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "visAware" / "agent" / "session.py"
	)
	spec = importlib.util.spec_from_file_location("addon.globalPlugins.visAware.agent.session", modulePath)
	if spec is None or spec.loader is None:
		raise RuntimeError("Failed to load session.py")
	module = importlib.util.module_from_spec(spec)
	sys.modules[spec.name] = module
	spec.loader.exec_module(module)
	return module


class AgentSessionRequestThreadTestCase(unittest.TestCase):
	def setUp(self) -> None:
		self.cues = Mock()
		self.handles = []

		def start():
			handle = Event()
			self.handles.append(handle)
			return handle

		self.cues.start.side_effect = start
		self.cues.stop.side_effect = lambda handle: handle.set() if handle is not None else None

	def test_cancelled_request_remains_tracked_until_joined(self) -> None:
		module = load_session_module()
		startedEvent = Event()
		finishEvent = Event()
		result = {}
		cancellationChecker = None

		class Client:
			def setCancellationChecker(self, checker):
				nonlocal cancellationChecker
				cancellationChecker = checker

			def nextAction(self, goal, screenshot, history):
				startedEvent.set()
				finishEvent.wait(5)
				return module.AgentDecision(status="finish")

		session = module.AgentSession("goal", self.cues)

		def requestAction() -> None:
			try:
				session._requestNextAction(Client(), object(), [])
			except Exception as e:
				result["error"] = e

		thread = Thread(target=requestAction)
		thread.start()
		self.assertTrue(startedEvent.wait(1))
		self.assertIsNotNone(session._requestThread)
		self.assertTrue(session._requestThread.is_alive())

		session.cancel()
		self.assertIs(cancellationChecker.__self__, session)
		self.assertTrue(self.handles[0].is_set())
		thread.join(1)
		self.assertIsInstance(result.get("error"), module.CancellationError)
		self.assertIsNotNone(session._requestThread)

		finishEvent.set()
		session._joinPendingRequestThread()
		self.assertIsNone(session._requestThread)

	def test_cues_end_on_request_error_or_thread_start_failure(self) -> None:
		module = load_session_module()
		session = module.AgentSession("goal", self.cues)
		client = Mock()
		client.nextAction.side_effect = RuntimeError("request failed")
		with self.assertRaises(RuntimeError):
			session._requestNextAction(client, object(), [])
		self.assertTrue(self.handles[-1].is_set())
		with patch.object(module, "Thread") as thread:
			thread.return_value.start.side_effect = RuntimeError("thread failed")
			with self.assertRaises(RuntimeError):
				session._requestNextAction(client, object(), [])
		self.assertTrue(self.handles[-1].is_set())
		self.assertIsNone(session._requestThread)

	def test_each_analysis_has_cues_but_actions_and_user_waits_do_not(self) -> None:
		module = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=1, appName="app", title="title")
		module.getForegroundWindowInfo = lambda: window
		screenshots = [types.SimpleNamespace(digest=str(index), window=window) for index in range(3)]
		module.captureScreen = lambda *_args, **_kwargs: screenshots.pop(0)
		decisions = [
			module.AgentDecision(status="ask_user", message="question"),
			module.AgentDecision(
				status="action",
				actions=[types.SimpleNamespace(name="click", message="click", arguments={})],
			),
			module.AgentDecision(status="finish"),
		]

		def nextAction(*_args):
			self.assertFalse(self.handles[-1].is_set())
			return decisions.pop(0)

		module.createAgentClient = lambda: types.SimpleNamespace(imageQuality=80, nextAction=nextAction)

		def askUser(_question, _cancelEvent):
			self.assertTrue(self.handles[-1].is_set())
			return "answer"

		session = module.AgentSession("goal", self.cues, askUser=askUser)
		session._message = Mock()
		session._getReboundWindow = lambda bound: bound
		session._executeAction = lambda *_args: self.assertTrue(self.handles[-1].is_set())
		session._sleepAfterAction = lambda: self.assertTrue(self.handles[-1].is_set())
		session._run()
		self.assertEqual(self.cues.start.call_count, 3)
		self.assertTrue(all(handle.is_set() for handle in self.handles))
		self.assertEqual(
			[call.args[0] for call in self.cues.play.call_args_list],
			["question", "action", "success"],
		)

	def test_agent_termination_uses_cancel_or_error_sound(self) -> None:
		module = load_session_module()
		for error, cue in (
			(module.CancellationError("cancelled"), "cancel"),
			(module.NetworkError("offline"), "error"),
			(RuntimeError("unexpected"), "error"),
		):
			with self.subTest(cue=cue, error=type(error)):
				self.cues.reset_mock()
				module.createAgentClient = Mock(side_effect=error)
				session = module.AgentSession("goal", self.cues)
				session._run()
				self.cues.play.assert_called_once_with(cue)

	def test_stale_batch_reobserves_and_continues_in_new_window(self):
		module = load_session_module()
		windows = [types.SimpleNamespace(hwnd=i, processID=i, appName="app", title=str(i)) for i in (1, 2)]
		module.getForegroundWindowInfo = lambda: windows[0]
		module.captureScreen = Mock(
			side_effect=[
				types.SimpleNamespace(digest=str(i), window=w)
				for i, w in enumerate((windows[0], windows[1], windows[1]))
			],
		)
		module.isScreenshotCurrent = Mock(side_effect=[True, False, True])
		module.releaseHeldInputs = Mock()
		action = types.SimpleNamespace(name="click_at", arguments={}, message="click")
		stale = types.SimpleNamespace(name="type_text_at", arguments={}, message="type")
		decisions = [
			module.AgentDecision(status="action", actions=[action, stale]),
			module.AgentDecision(status="action", action=action),
			module.AgentDecision(status="finish"),
		]
		histories = []

		def nextAction(goal, screenshot, history):
			histories.append(list(history))
			return decisions.pop(0)

		module.createAgentClient = lambda: types.SimpleNamespace(imageQuality=80, nextAction=nextAction)
		session = module.AgentSession("goal", self.cues)
		session._sleepAfterAction = Mock()
		session._executeAction = Mock(return_value=None)
		session._run()
		self.assertEqual([c.args[0] for c in session._executeAction.call_args_list], [action, action])
		self.assertIn("Skipped type_text_at", histories[1][-1])
		self.assertEqual(session._sleepAfterAction.call_count, 2)
		self.assertEqual(module.releaseHeldInputs.call_count, 2)
		self.cues.play.assert_called_with("success")

	def test_stale_first_action_reobserves_without_sleeping(self):
		module = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=1, appName="app", title="1")
		module.getForegroundWindowInfo = lambda: window
		module.captureScreen = Mock(
			side_effect=[types.SimpleNamespace(digest=str(i), window=window) for i in range(3)],
		)
		module.isScreenshotCurrent = Mock(side_effect=[False, True])
		action = types.SimpleNamespace(name="click_at", arguments={}, message="click")
		decisions = [
			module.AgentDecision(status="action", action=action),
			module.AgentDecision(status="action", action=action),
			module.AgentDecision(status="finish"),
		]
		module.createAgentClient = lambda: types.SimpleNamespace(
			imageQuality=80,
			nextAction=Mock(side_effect=decisions),
		)
		session = module.AgentSession("goal", self.cues)
		session._sleepAfterAction = Mock()
		session._executeAction = Mock(return_value=None)
		session._run()
		self.assertEqual(session._executeAction.call_count, 1)
		self.assertEqual(session._sleepAfterAction.call_count, 1)
		self.cues.play.assert_called_with("success")

	def test_ask_user_does_not_append_misleading_unchanged_observation(self):
		module = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=2, appName="app", title="same")
		module.getForegroundWindowInfo = lambda: window
		module.captureScreen = lambda *a, **k: types.SimpleNamespace(digest="same", window=window)
		decisions = [
			module.AgentDecision(status="ask_user", message="Which option?"),
			module.AgentDecision(status="finish", message="Done"),
		]
		histories = []

		def nextAction(goal, screenshot, history):
			histories.append(list(history))
			return decisions.pop(0)

		module.createAgentClient = lambda: types.SimpleNamespace(imageQuality=80, nextAction=nextAction)
		session = module.AgentSession("goal", self.cues, askUser=lambda _q, _e: "Option B")
		session._run()
		self.assertEqual(
			histories[1][-2:],
			["Agent asked user: Which option?", "User answered: Option B"],
		)
		observation = module._formatObservationHistoryEntry("ask_user", False, False, 0)
		self.assertNotIn("Try a different target", observation)

	def test_key_down_up_only_batch_updates_previous_action_name(self):
		module = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=2, appName="app", title="same")
		module.getForegroundWindowInfo = lambda: window
		module.captureScreen = lambda *a, **k: types.SimpleNamespace(digest="same", window=window)
		click = types.SimpleNamespace(name="click_at", arguments={}, message="click")
		keyDown = types.SimpleNamespace(name="key_down", arguments={"key": "shift"}, message="down")
		keyUp = types.SimpleNamespace(name="key_up", arguments={"key": "shift"}, message="up")
		decisions = [
			module.AgentDecision(status="action", action=click),
			module.AgentDecision(status="action", actions=[keyDown, keyUp]),
			module.AgentDecision(status="action", actions=[keyDown, keyUp]),
			module.AgentDecision(status="action", actions=[keyDown, keyUp]),
			module.AgentDecision(status="finish"),
		]
		histories = []

		def nextAction(goal, screenshot, history):
			histories.append(list(history))
			return decisions.pop(0)

		module.createAgentClient = lambda: types.SimpleNamespace(imageQuality=80, nextAction=nextAction)
		session = module.AgentSession("goal", self.cues)
		session._sleepAfterAction = Mock()
		session._executeAction = Mock(return_value=None)
		session._run()
		self.assertIn("Observation after key_up:", histories[2][-1])
		self.cues.play.assert_called_with("success")

	def test_held_inputs_do_not_wait_or_stop_on_unchanged_screens(self):
		module = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=2, appName="app", title="same")
		module.getForegroundWindowInfo = lambda: window
		module.captureScreen = lambda *a, **k: types.SimpleNamespace(digest="same", window=window)
		decisions = [
			module.AgentDecision(
				status="action",
				action=types.SimpleNamespace(name=name, arguments={}, message=""),
			)
			for name in ("key_down", "mouse_down", "mouse_up", "key_up")
		]
		decisions.append(module.AgentDecision(status="finish"))
		module.createAgentClient = lambda: types.SimpleNamespace(
			imageQuality=80,
			nextAction=Mock(side_effect=decisions),
		)
		session = module.AgentSession("goal", self.cues)
		session._sleepAfterAction = Mock()
		session._run()
		self.assertEqual(session._sleepAfterAction.call_count, 2)
		self.cues.play.assert_called_with("success")

	def test_waits_do_not_reset_unchanged_count_or_delay_twice(self):
		m = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=2, appName="app", title="same")
		m.getForegroundWindowInfo = lambda: window
		m.captureScreen = lambda *a, **k: types.SimpleNamespace(digest="same", window=window)
		click = types.SimpleNamespace(name="click_at", arguments={}, message="")
		wait = types.SimpleNamespace(name="wait", arguments={"seconds": 1}, message="")
		decisions = [
			m.AgentDecision(status="action", actions=actions)
			for actions in ([click], [wait], [click, wait], [click], [wait])
		]
		m.createAgentClient = lambda: types.SimpleNamespace(
			imageQuality=80,
			nextAction=Mock(side_effect=decisions),
		)
		session = m.AgentSession("task", self.cues)
		session._executeAction = Mock(return_value=None)
		session._sleepAfterAction = Mock()
		session._run()
		self.assertEqual(session._executeAction.call_count, 5)
		self.assertEqual(session._sleepAfterAction.call_count, 2)
		self.cues.play.assert_called_with("error")
		self.assertEqual(m._primaryExecutedActionName([click, wait]), "click_at")
		self.assertNotEqual(
			m._windowKey(window),
			m._windowKey(types.SimpleNamespace(hwnd=2, processID=2, appName="app", title="same")),
		)

	def test_decline_or_cancel_never_acknowledges_or_executes(self):
		m = load_session_module()
		window = types.SimpleNamespace(hwnd=1, processID=2, appName="app", title="title")
		m.getForegroundWindowInfo = lambda: window
		m.captureScreen = lambda *a, **k: types.SimpleNamespace(digest="same", window=window)
		for accepted in (False, True):
			client = Mock(imageQuality=80)
			m.createAgentClient = lambda: client
			client.nextAction.side_effect = [
				m.AgentDecision(
					status="action",
					confirmation="check",
					action=types.SimpleNamespace(name="click", message="", arguments={}),
				),
				m.AgentDecision(status="unverified", message="unclear"),
			]
			session = m.AgentSession("task", self.cues, confirm=lambda *a: accepted)
			session._executeAction = Mock(return_value=None)
			session._sleepAfterAction = Mock()
			session._run()
			self.assertEqual(client.acknowledgeSafetyChecks.called, accepted)
			self.assertEqual(session._executeAction.called, accepted)
			self.cues.play.assert_called_with("info" if accepted else "cancel")

	def test_poll_capture_error_is_fatal_and_cancellation_interrupts_wait(self):
		m = load_session_module()
		session = m.AgentSession("task", self.cues)
		m.captureScreen = Mock(side_effect=m.ActionExecutionError("capture failed"))
		m.WAIT_FOR_CHANGE_POLL_SECONDS = 0
		with self.assertRaisesRegex(m.ApiError, "capture failed"):
			session._waitForScreenChange(None, 1, 90)
		session.cancel()
		with self.assertRaises(m.CancellationError):
			session._sleepForSeconds(0)

	def test_drag_feedback_uses_measured_distance_and_does_not_assume_failure(self):
		module = load_session_module()
		action = types.SimpleNamespace(name="drag_by", arguments={"delta_x": 100})
		result = types.SimpleNamespace(start=(1900, 540), end=(1919, 540))
		entry = module._formatHistoryEntry(1, action, result)
		self.assertIn("screenDelta=(19, 0)", entry)
		self.assertIn("screenEnd=(1919, 540)", entry)
		for name in ("drag_by", "drag_path", "drag_and_drop"):
			observation = module._formatObservationHistoryEntry(name, True, False, 0)
			self.assertNotIn("has not visibly finished", observation)
			self.assertIn("already correct", observation)


if __name__ == "__main__":
	unittest.main()
