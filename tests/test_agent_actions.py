from __future__ import annotations

import importlib.util
import builtins
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock


def _install_module_stubs() -> None:
	builtins._ = lambda value: value

	addonHandlerModule = types.ModuleType("addonHandler")
	addonHandlerModule.initTranslation = lambda: None
	sys.modules["addonHandler"] = addonHandlerModule

	for moduleName in ("api", "gui", "mouseHandler", "wx"):
		sys.modules[moduleName] = types.ModuleType(moduleName)

	keyboardHandlerModule = types.ModuleType("keyboardHandler")
	keyboardHandlerModule.KeyboardInputGesture = object
	sys.modules["keyboardHandler"] = keyboardHandlerModule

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

	winUserModule = types.ModuleType("winUser")
	winUserModule.WHEEL_DELTA = 120
	sys.modules["winUser"] = winUserModule


def load_actions_module():
	_install_module_stubs()
	modulePath = (
		Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "visAware" / "agent" / "actions.py"
	)
	spec = importlib.util.spec_from_file_location("addon.globalPlugins.visAware.agent.actions", modulePath)
	if spec is None or spec.loader is None:
		raise RuntimeError("Failed to load actions.py")
	module = importlib.util.module_from_spec(spec)
	sys.modules[spec.name] = module
	spec.loader.exec_module(module)
	return module


class AgentActionsTestCase(unittest.TestCase):
	def test_screenshot_prompt_context_includes_window_title(self) -> None:
		module = load_actions_module()
		screenshot = module.Screenshot(
			imageBase64="",
			mimeType="image/jpeg",
			width=1536,
			height=864,
			screenLeft=0,
			screenTop=0,
			screenWidth=1920,
			screenHeight=1080,
			digest="digest",
			window=module.BoundWindow(
				hwnd=1,
				processID=1,
				appName="test",
				title="  Settings   - Example App  ",
				left=100,
				top=50,
				width=800,
				height=600,
			),
		)

		context = module.formatScreenshotPromptContext(screenshot)

		self.assertIn("Foreground window title: 'Settings - Example App'.", context)
		self.assertIn("Screenshot is full screen (1920x1080).", context)
		context = module.formatScreenshotPromptContext(screenshot, imagePixels=True)
		self.assertIn("1536x864", context)
		self.assertIn("Settings - Example App", context)
		self.assertIn(
			"Foreground screenshot bounds (image pixels): left=80, top=40, right=720, bottom=520.",
			context,
		)
		self.assertNotIn("normalized", context)

	def test_image_pixel_prompt_context_maps_multi_monitor_window_bounds(self) -> None:
		module = load_actions_module()
		screenshot = module.Screenshot(
			imageBase64="",
			mimeType="image/jpeg",
			width=3840,
			height=1080,
			screenLeft=-1920,
			screenTop=0,
			screenWidth=3840,
			screenHeight=1080,
			digest="digest",
			window=module.BoundWindow(
				hwnd=1,
				processID=1,
				appName="test",
				title="Primary",
				left=100,
				top=50,
				width=800,
				height=600,
			),
		)

		context = module.formatScreenshotPromptContext(screenshot, imagePixels=True)

		self.assertIn(
			"Foreground screenshot bounds (image pixels): left=2020, top=50, right=2820, bottom=650.",
			context,
		)
		self.assertIn("Foreground desktop bounds: left=100, top=50, right=900, bottom=650.", context)


class AgentPointerTestCase(unittest.TestCase):
	def setUp(self):
		module = self.module = load_actions_module()
		self.window = module.BoundWindow(1, 2, "app", "title", 100, 50, 900, 500)
		self.shot = module.Screenshot("", "image/jpeg", 1920, 1080, 0, 0, 1920, 1080, "", self.window)
		self.moves = []
		module.winUser.setCursorPos = lambda x, y: self.moves.append((x, y))
		module.winUser.getCursorPos = lambda: self.moves[-1]
		module.winUser.MOUSEEVENTF_LEFTDOWN = 2
		module.winUser.MOUSEEVENTF_LEFTUP = 4
		module.winUser.getForegroundWindow = lambda: 1
		module.mouseHandler.getLogicalButtonFlags = lambda: types.SimpleNamespace(primaryDown=2, primaryUp=4)
		module.mouseHandler.executeMouseEvent = Mock()
		module.mouseHandler.scrollMouseWheel = Mock()
		module._sleep = lambda *_: None

	def execute(self, name, **args):
		return self.module.executeAction(self.module.AgentAction(name, args), self.shot)

	def test_screen_and_image_coordinates_can_target_other_monitors(self):
		self.shot.screenWidth = self.shot.width = 7680
		self.shot.screenLeft = -3840
		for x in (0, 1, 1235, 3839, 7679):
			self.assertEqual(
				self.execute("hover_at", x=x, y=400, coordinate_space="image").end,
				(x - 3840, 400),
			)
		self.shot.width = 3840
		self.assertEqual(self.execute("hover_at", x=10, y=10, coordinate_space="image").end, (-3820, 10))
		self.assertEqual(self.execute("hover_at", x=0, y=0).end, (-3840, 0))
		self.assertEqual(self.execute("hover_at", x=1000, y=1000).end, (3839, 1079))

	def test_stale_checks_ignore_title_but_detect_move_and_monitor_changes(self):
		self.module.getForegroundWindowInfo = lambda: self.module.BoundWindow(
			1,
			2,
			"app",
			"new",
			100,
			50,
			900,
			500,
		)
		self.module._getDesktopBounds = lambda: (0, 0, 1920, 1080)
		self.assertTrue(self.module.isScreenshotCurrent(self.shot))
		self.shot.screenLeft = -1920
		self.assertFalse(self.module.isScreenshotCurrent(self.shot))
		self.shot.screenLeft = 0
		self.window.left += 1
		self.assertFalse(self.module.isScreenshotCurrent(self.shot))

	def test_invalid_parameters_never_move_or_clear(self):
		self.module._clearTextField = Mock()
		for name, args in (
			("click_at", {"x": True, "y": 100}),
			("click_at", {"x": None, "y": 100, "coordinate_space": "image"}),
			("hover_at", {"x": 1920, "y": 100, "coordinate_space": "image"}),
			("hover_at", {"x": 1001, "y": 100}),
			("drag_by", {"x": 10, "y": 20, "delta_x": "inf"}),
			("drag_path", {"path": [[20, 30], [None, 50], [50, 30]]}),
			("drag_and_drop", {"x": 4, "y": 5, "destination_x": 0}),
			("scroll_at", {"x": 10, "y": 20, "direction": "sideways"}),
			("scroll_at", {"x": 10, "y": 20, "magnitude": "NaN"}),
			("type_text_at", {"x": 10, "text": "abc"}),
			("type_text_at", {}),
			("wait", {"seconds": "inf"}),
		):
			with self.subTest(name=name, args=args), self.assertRaises(self.module.ActionExecutionError):
				self.execute(name, **args)
		self.assertEqual(self.moves, [])
		self.module._clearTextField.assert_not_called()
		self.module.mouseHandler.executeMouseEvent.assert_not_called()

	def test_scroll_signs_match_nvda(self):
		for direction, delta, vertical in (
			("up", 120, True),
			("down", -120, True),
			("left", -120, False),
			("right", 120, False),
		):
			self.execute("scroll_at", x=500, y=500, magnitude=100, direction=direction)
			self.module.mouseHandler.scrollMouseWheel.assert_called_with(delta, isVertical=vertical)

	def test_drag_visits_every_waypoint_with_one_press_and_release(self):
		result = self.execute("drag_path", path=[[20, 50], {"x": 105, "y": 150}, [250, 50]])
		self.assertEqual(result.start, (20, 50))
		self.assertIn((105, 150), self.moves)
		self.assertEqual(result.end, (250, 50))
		self.assertEqual(
			[c.args[0] for c in self.module.mouseHandler.executeMouseEvent.call_args_list],
			[2, 4],
		)

	def test_dense_drag_keeps_points_without_a_full_delay_per_point(self):
		delays = []
		self.module._sleep = lambda seconds, check: delays.append(seconds)
		path = [(x, 50) for x in range(301)]
		self.execute("drag_path", path=path)
		self.assertEqual(self.moves, path)
		self.assertLess(sum(delays), 2)

	def test_drag_feedback_uses_real_cursor_and_clamped_endpoint(self):
		self.module.winUser.getCursorPos = lambda: (self.moves[-1][0] - 1, self.moves[-1][1])
		result = self.execute("drag_by", x=990, y=500, delta_x=100)
		self.assertEqual(result.start, (1900, 540))
		self.assertEqual(self.moves[-1], (1919, 540))
		self.assertEqual(result.end, (1918, 540))

	def test_slider_drag_stays_on_axis_and_releases_on_cancellation(self):
		self.execute("drag_by", x=100, y=500, delta_x=1200)
		self.assertEqual({y for _, y in self.moves}, {540})
		self.moves.clear()

		def cancel():
			if len(self.moves) > 2:
				raise InterruptedError

		action = self.module.AgentAction("drag_by", {"x": 500, "y": 100, "delta_y": 700})
		with self.assertRaises(InterruptedError):
			self.module.executeAction(action, self.shot, cancel)
		self.assertEqual({x for x, _ in self.moves}, {960})
		self.assertFalse(self.module._heldMouseUp)
		self.module.mouseHandler.executeMouseEvent.assert_called_with(4, 0, 0)

	def test_key_normalization_lowercases_letters_and_preserves_special_keys(self):
		cases = {
			"Ctrl+C": "control+c",
			"W": "W",
			"É": "É",
			"Ctrl++ ": "control+plus",
			"Ctrl+  ": "control+space",
			"Ctrl-+": "control+plus",
			"Ctrl--": "control+-",
			"Page-Up": "pageUp",
			"Arrow-Left": "leftArrow",
			"LeftControl+C": "leftControl+c",
			"Right-Alt+W": "rightAlt+w",
			"Ctrl+Shift+W": "control+shift+w",
			"Ctrl++": "control+plus",
			"Ctrl + +": "control+plus",
			"+": "plus",
			" ": "space",
			"Ctrl+ ": "control+space",
			"Ctrl+-": "control+-",
			"ArrowLeft": "leftArrow",
			"Super+R": "windows+r",
			"Ctrl+Page_Up": "control+pageUp",
			"Page Down": "pageDown",
			"Alt+F4": "alt+f4",
			"": "",
			"   ": "",
		}
		for raw, expected in cases.items():
			with self.subTest(raw=raw):
				self.assertEqual(self.module._normalizeKeyCombination(raw), expected)

	def test_raw_key_events_use_ignore_injection_and_handle_none_extended_flag(self):
		import contextlib

		inIgnore = False
		observedEvents = []
		sleepStates = []

		@contextlib.contextmanager
		def ignoreInjection():
			nonlocal inIgnore
			inIgnore = True
			try:
				yield
			finally:
				inIgnore = False

		self.module.keyboardHandler.ignoreInjection = ignoreInjection
		self.module.winUser.keybd_event = lambda vk, scan, flags, extra: observedEvents.append(
			(inIgnore, vk, scan, flags),
		)
		self.module._sleep = lambda seconds, check: sleepStates.append(inIgnore)

		self.module.keyboardHandler.KeyboardInputGesture = Mock()
		self.module._pasteClipboard(lambda: None)
		self.module.keyboardHandler.KeyboardInputGesture.fromName.assert_called_once_with("control+v")
		self.module.keyboardHandler.KeyboardInputGesture.fromName.return_value.send.assert_called_once()
		self.assertEqual(observedEvents, [])
		self.assertNotIn(True, sleepStates)

		noneExtendedGesture = types.SimpleNamespace(vkCode=0x14, scanCode=0, isExtended=None)
		self.module._sendGestureKeyEvent(noneExtendedGesture, isDown=True)
		self.module._sendGestureKeyEvent(noneExtendedGesture, isDown=False)
		extendedGesture = types.SimpleNamespace(vkCode=0x25, scanCode=0, isExtended=True)
		self.module._sendGestureKeyEvent(extendedGesture, isDown=True)
		self.module._sendGestureKeyEvent(extendedGesture, isDown=False)
		self.assertEqual(
			observedEvents,
			[
				(True, 0x14, 0, 0),
				(True, 0x14, 0, 2),
				(True, 0x25, 0, 1),
				(True, 0x25, 0, 3),
			],
		)
		with self.assertRaises(self.module.ActionExecutionError):
			self.module._sendKeyDown("")

	def test_cancel_at_sleep_deadline_prevents_enter(self):
		module = load_actions_module()
		module._sendKeyCombination = Mock()
		module.winUser.getForegroundWindow = lambda: 1
		now = [0]

		def sleep(dt):
			now[0] += dt

		module.time = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)

		def check():
			if now[0] >= 0.5:
				raise InterruptedError

		with self.assertRaises(InterruptedError):
			module._typeTextAt(
				self.shot,
				{"text": "", "clear_before_typing": False, "press_enter": True},
				check,
			)
		module._sendKeyCombination.assert_not_called()

	def test_delayed_click_rechecks_window_and_key_resolution_rechecks_cancellation(self):
		m = self.module
		m.winUser.getForegroundWindow = lambda: 2
		with self.assertRaises(m.ActionExecutionError):
			self.execute("click_at", x=10, y=12)
		m.mouseHandler.executeMouseEvent.assert_not_called()
		m.keyboardHandler.KeyboardInputGesture = Mock()

		def check():
			if m.keyboardHandler.KeyboardInputGesture.fromName.called:
				raise InterruptedError

		with self.assertRaises(InterruptedError):
			m.executeAction(m.AgentAction("key_combination", {"keys": "enter"}), self.shot, check)
		m.keyboardHandler.KeyboardInputGesture.fromName.return_value.send.assert_not_called()

	def test_unexpected_foreground_aborts_clear_paste_and_navigation(self):
		m = self.module
		m._sendKeyCombination = Mock()
		m._pasteText = Mock()
		m.winUser.getForegroundWindow = lambda: 2
		with self.assertRaises(m.ActionExecutionError):
			self.execute("type_text_at", text="test")
		m._sendKeyCombination.assert_not_called()
		m._pasteText.assert_not_called()
		m.winUser.getForegroundWindow = Mock(side_effect=[1, 2])
		with self.assertRaises(m.ActionExecutionError):
			self.execute("navigate", url="https://example.org")
		m._pasteText.assert_not_called()

	def test_cross_window_input_checks_clicked_window_and_each_backspace(self):
		from unittest.mock import patch

		m = self.module
		m.winUser.POINT = lambda x, y: (x, y)
		m.winUser.GA_ROOT = 2
		m.winUser.getAncestor = lambda hwnd, flag: 2
		m._sendKeyCombination = Mock()
		m._pasteText = Mock()
		with patch.dict(sys.modules, {"winBindings": types.SimpleNamespace(user32=Mock())}):
			m.winUser.getForegroundWindow = Mock(side_effect=[1, 2])
			self.execute("type_text_at", x=800, y=500, text="ok", clear_before_typing=False)
			m._pasteText.assert_called_once()
			m._pasteText.reset_mock()
			m.winUser.getForegroundWindow = Mock(side_effect=[1, 2, 2, 2, 3])
			with self.assertRaises(m.ActionExecutionError):
				self.execute("type_text_at", x=800, y=500, text="test")
			self.assertEqual([c.args[0] for c in m._sendKeyCombination.call_args_list], ["end", "backspace"])
			m._pasteText.assert_not_called()

	def test_pointer_interruption_and_swapped_primary_cleanup(self):
		m = self.module
		m.winUser.getCursorPos = lambda: (10, 10)
		with self.assertRaises(m.ActionExecutionError):
			self.execute("click", x=500, y=500)
		m.mouseHandler.executeMouseEvent.assert_not_called()
		m.winUser.getCursorPos = lambda: self.moves[-1]
		m.mouseHandler.getLogicalButtonFlags = lambda: types.SimpleNamespace(primaryDown=8, primaryUp=16)

		def cancel(seconds, check):
			if seconds == m.DRAG_HOLD_DELAY_SECONDS and m._heldMouseUp:
				m.releaseHeldInputs()
				raise InterruptedError

		m._sleep = cancel
		with self.assertRaises(InterruptedError):
			self.execute("drag_by", x=500, y=500, delta_x=50)
		self.assertEqual([c.args[0] for c in m.mouseHandler.executeMouseEvent.call_args_list], [8, 16])

	def test_side_buttons_and_scroll_default_target(self):
		m = self.module
		m.winUser.MOUSEEVENTF_XDOWN, m.winUser.MOUSEEVENTF_XUP = 128, 256
		for button, data in (("back", 1), ("forward", 2)):
			self.execute(button + "_click_at", x=30, y=40, coordinate_space="image")
			self.assertEqual(self.moves[-1], (30, 40))
			self.assertEqual(
				[(c.args[0], c.kwargs["data"]) for c in m.mouseHandler.executeMouseEvent.call_args_list[-2:]],
				[(128, data), (256, data)],
			)
		self.assertEqual(self.execute("scroll_document").end, (550, 300))

	def test_long_drag_budget_counts_interpolation_steps(self):
		delays = []
		self.module._sleep = lambda seconds, check: delays.append(seconds)
		self.execute("drag_path", path=[(i % 2 * 1500, 50) for i in range(26)])
		self.assertGreater(len(self.moves), 900)
		self.assertLess(sum(delays), 2)

	def test_ambiguous_chord_never_sends_a_sequence(self):
		self.module.keyboardHandler.KeyboardInputGesture = Mock()
		with self.assertRaises(self.module.ActionExecutionError):
			self.execute("key_combination", keys="control+a+backspace")
		self.module.keyboardHandler.KeyboardInputGesture.fromName.assert_not_called()


if __name__ == "__main__":
	unittest.main()
