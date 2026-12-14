from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
import sys
from threading import Event, Thread, current_thread
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import pytest

from tests.test_agent_controller import loadMultiPressAction
from tests.test_request_log_redaction import load_recog_handler_module
from tests.test_task_cues import Clock, loadMethods


@pytest.fixture
def recognitionPlugin():
	with patch.dict(sys.modules), patch("builtins._", lambda text: text, create=True):
		# 隔离旧加载器，避免它就地修改其他测试已导入的模块。
		stubRoots = {
			"addon",
			"addonHandler",
			"api",
			"config",
			"contentRecog",
			"gui",
			"logHandler",
			"PIL",
			"wx",
		}
		for name in tuple(sys.modules):
			if name.split(".", 1)[0] in stubRoots:
				del sys.modules[name]
		handler = load_recog_handler_module()

	class ConfigSection(dict):
		def __getitem__(self, key, checkValidity=True):
			return super().__getitem__(key)

	conf = ConfigSection(engineType="Agent", sourceType="clipboardImage", videoAccessLocatorEngine="current")
	ui = SimpleNamespace(message=Mock())
	cls = loadMethods(
		"__init__.py",
		"GlobalPlugin",
		{
			"startRecognition",
			"_promptAndStartAgent",
			"script_recognizeAccordingToSettings",
			"script_toggleVideoAccess",
			"script_cycleRecognitionEngineType",
			"script_cycleRecognitionTarget",
			"script_cycleActiveEngine",
			"_cycleThroughSettings",
		},
		{
			"config": SimpleNamespace(conf={"visAwareGeneral": conf}),
			"ENGINE_TYPES": handler.ENGINE_TYPES,
			"getConfigChoiceValue": handler.getConfigChoiceValue,
			"getValidSourceType": handler.getValidSourceType,
			"getCycleSourceTypes": handler.getCycleSourceTypes,
			"getLocatorEngineChoices": lambda: [("current", "Current engine"), ("gemini", "Gemini")],
			"ui": ui,
			"_": lambda text: text,
		},
	)
	# The shared test loader strips decorators, including staticmethod.
	cls._cycleThroughSettings = staticmethod(cls._cycleThroughSettings)
	multiPressAction, timers = loadMultiPressAction()
	cls.script_recognizeAccordingToSettings = multiPressAction()(cls.script_recognizeAccordingToSettings)
	plugin = cls()
	plugin._cancelCurrentRecognition = Mock()
	plugin._videoAccessController = Mock(isRunning=False)
	plugin.executeRecognition = Mock()
	plugin._promptAndStartAgent = Mock()
	return SimpleNamespace(plugin=plugin, conf=conf, ui=ui, timers=timers)


@pytest.mark.parametrize("presses", [1, 2])
def test_shared_shortcut_selects_starts_and_stops_video_access_once(recognitionPlugin, presses):
	f = recognitionPlugin
	p = f.plugin
	p.script_cycleRecognitionEngineType(None)
	assert f.conf["engineType"] == "VideoAccess"
	f.ui.message.assert_called_once_with("VideoAccess")
	calls = Mock()
	calls.attach_mock(p._cancelCurrentRecognition, "cancel")
	calls.attach_mock(p._videoAccessController, "video")

	for running in (False, True):
		p._videoAccessController.isRunning = running
		for _ in range(presses):
			p.script_recognizeAccordingToSettings(None)
		pending = [timer for timer in f.timers if timer.IsRunning()]
		assert len(pending) == 1
		pending[0].Stop()
		pending[0].callback()

	assert calls.mock_calls == [call.cancel(isUserInitiated=False), call.video.start(), call.video.stop()]
	p.executeRecognition.assert_not_called()
	p._promptAndStartAgent.assert_not_called()
	assert f.conf["sourceType"] == "clipboardImage"
	p.script_cycleRecognitionEngineType(None)
	assert f.conf["engineType"] == "OCR"
	p.script_toggleVideoAccess(None)
	assert p._videoAccessController.stop.call_count == 2
	assert f.conf["engineType"] == "OCR"


@pytest.mark.parametrize("mode", ["OCR", "ImageDescriber", "Agent"])
def test_shared_shortcut_preserves_existing_mode_dispatch(recognitionPlugin, mode):
	f = recognitionPlugin
	f.conf["engineType"] = mode
	for simpleText in (False, True):
		f.plugin.startRecognition(None, simpleText)
		if mode == "Agent":
			f.plugin._promptAndStartAgent.assert_called()
			f.plugin.executeRecognition.assert_not_called()
		else:
			f.plugin.executeRecognition.assert_called_with(
				gesture=None,
				currentSource="clipboardImage",
				currentEngineType=mode,
				simpleText=simpleText,
			)
			f.plugin._promptAndStartAgent.assert_not_called()
	f.plugin._videoAccessController.start.assert_not_called()
	f.plugin._videoAccessController.stop.assert_not_called()


def test_video_access_engine_and_source_shortcuts_preserve_other_modes(recognitionPlugin):
	f = recognitionPlugin
	f.conf["engineType"] = "VideoAccess"
	f.plugin._cycleEngine = Mock()
	f.plugin.script_cycleActiveEngine(None)
	assert f.conf["videoAccessLocatorEngine"] == "gemini"
	f.ui.message.assert_called_with("Gemini")
	f.plugin._cycleEngine.assert_not_called()
	f.plugin.script_cycleRecognitionTarget(None)
	assert f.conf["sourceType"] == "clipboardImage"
	f.ui.message.assert_called_with("VideoAccess uses the foreground window.")
	f.plugin.script_cycleActiveEngine(None)
	assert f.conf["videoAccessLocatorEngine"] == "current"
	f.conf["engineType"] = "OCR"
	f.plugin.script_cycleRecognitionTarget(None)
	assert f.conf["sourceType"] == "navigatorObject"
	f.plugin._videoAccessController.start.assert_not_called()
	f.plugin._videoAccessController.stop.assert_not_called()


def test_agent_shortcut_stops_video_and_still_toggles_the_agent(recognitionPlugin):
	f = recognitionPlugin
	p = f.plugin
	del p._promptAndStartAgent
	m = loadVideoAccessModules().runtime
	video = p._videoAccessController = m.VideoAccessController()
	video._stopOnWindowChange = False
	video._thread = Mock(is_alive=Mock(return_value=True))
	dialog = Mock(ShowModal=Mock(return_value=1), GetValue=Mock(return_value="goal"))
	session = Mock(isRunning=True)
	startTimers = []
	controllerClass = loadMethods(
		"agent/controller.py",
		"AgentController",
		None,
		{
			"gui": SimpleNamespace(mainFrame=Mock()),
			"wx": SimpleNamespace(
				ID_OK=1,
				TextEntryDialog=Mock(return_value=dialog),
				CallAfter=lambda fn: fn(),
				CallLater=lambda delay, fn, *args: startTimers.append(lambda: fn(*args)) or Mock(),
			),
			"createAgentClient": Mock(),
			"AgentSession": Mock(return_value=session),
			"log": Mock(),
			"ui": f.ui,
			"_": lambda text: text,
		},
	)
	p._agentController = controllerClass(Mock(), lambda: False)
	p.script_recognizeAccordingToSettings(None)
	f.timers[-1].callback()
	assert not video.isRunning
	assert video._requestEvent.is_set()
	startTimers.pop()()
	session.start.assert_called_once()
	p.script_recognizeAccordingToSettings(None)
	f.timers[-1].callback()
	session.cancel.assert_called_once()
	dialog.ShowModal.assert_called_once()
	f.ui.message.assert_called_with("Agent is stopping.")


def loadVideoAccessModules():
	package = "addon.globalPlugins.visAware"
	stubs = {}
	for name in (
		"addon",
		"addon.globalPlugins",
		package,
		"addonHandler",
		"config",
		"contentRecog",
		"ui",
		"wx",
		"winAPI.winUser.constants",
		"winBindings",
		"gui",
		"gui.guiHelper",
		"gui.message",
		"gui.settingsDialogs",
		"languageHandler",
		"logHandler",
		"PIL",
		f"{package}.exceptions",
		f"{package}.cues",
		f"{package}.recogHandler",
	):
		stubs[name] = ModuleType(name)
	stubs[package].__path__ = [str(Path(__file__).resolve().parents[1] / "addon/globalPlugins/visAware")]
	stubs["addonHandler"].initTranslation = lambda: None
	stubs["config"].conf = {"visAwareGeneral": {"videoAccessSubtitleLanguage": "both"}}
	from tests.test_screen_capture import RecogImageInfo

	stubs["contentRecog"].RecogImageInfo = RecogImageInfo
	stubs["winAPI.winUser.constants"].SystemMetrics = SimpleNamespace(
		X_VIRTUAL_SCREEN=76,
		Y_VIRTUAL_SCREEN=77,
		CX_VIRTUAL_SCREEN=78,
		CY_VIRTUAL_SCREEN=79,
	)

	def getWindowRect(window, pointer):
		pointer._obj.left, pointer._obj.top, pointer._obj.right, pointer._obj.bottom = 0, 0, 500, 1000
		return True

	stubs["winBindings"].user32 = SimpleNamespace(
		GetForegroundWindow=Mock(return_value=1),
		GetWindowRect=Mock(side_effect=getWindowRect),
	)
	stubs["wx"].Display = Mock(
		return_value=SimpleNamespace(GetGeometry=lambda: SimpleNamespace(x=0, y=0, width=500, height=1000)),
	)
	stubs["wx"].Display.GetCount.return_value = 1
	stubs["ui"].message = Mock()
	stubs["wx"].CallAfter = lambda callback, *args: callback(*args)
	stubs["gui.guiHelper"].BoxSizerHelper = object
	stubs["gui.settingsDialogs"].SettingsPanel = object

	class MessageDialog:
		def __init__(self, parent, message, caption, buttons):
			self.message = message
			self.caption = caption
			self.languageChoice = Mock()
			self.addButton = Mock()

	stubs["gui.message"].MessageDialog = MessageDialog
	stubs["gui.message"].DefaultButton = SimpleNamespace(OK=1, CANCEL=2)
	stubs["gui.message"].ReturnCode = SimpleNamespace(OK=1, CANCEL=2)
	stubs["languageHandler"].getLanguageDescription = lambda language: language
	stubs["languageHandler"].getLanguage = lambda: "zh_CN"
	stubs["logHandler"].log = logging.getLogger("videoAccessTest")
	stubs["PIL"].Image = SimpleNamespace(Image=object)
	stubs["PIL"].ImageGrab = SimpleNamespace()
	stubs[f"{package}.exceptions"].CancellationError = type("CancellationError", (Exception,), {})
	stubs[f"{package}.exceptions"].ApiError = type("ApiError", (Exception,), {})
	stubs[f"{package}.cues"].Beep = Mock()
	stubs[f"{package}.cues"].Beep.startPeriodic.side_effect = lambda *args: Event()
	stubs[f"{package}.cues"].CueType = SimpleNamespace(SUCCESS="success", WAITING="waiting")
	handler = stubs[f"{package}.recogHandler"]
	handler.CustomOCRHandler = SimpleNamespace(getEngineInstance=Mock())
	handler.ImageDescriberHandler = SimpleNamespace(
		getEngineInstance=Mock(),
		getCurrentEngine=Mock(),
		getEngine=lambda name: SimpleNamespace(prompt="") if name != "caption" else object(),
	)
	handler.AUTO_RECOGNITION_CURRENT_ENGINE_NAME = "current"
	handler.AUTO_RECOGNITION_IMAGE_DESCRIBER_MODE = "imageDescriber"
	handler.getAutoRecognitionEngineChoices = Mock(
		return_value=[
			("current", "Current engine"),
			("gemini", "Gemini"),
			("vivoBlueLLM", "Vivo"),
			("kimi", "Kimi"),
			("caption", "Caption only"),
		],
	)
	modules = {}
	with patch.dict(sys.modules, stubs):
		for name in (
			"_screenCapture",
			"_videoAccessSubtitles",
			"_videoAccessGui",
			"videoAccess",
		):
			path = Path(__file__).resolve().parents[1] / f"addon/globalPlugins/visAware/{name}.py"
			spec = importlib.util.spec_from_file_location(f"{package}.{name}", path)
			assert spec and spec.loader
			module = importlib.util.module_from_spec(spec)
			module._ = lambda text: text
			module.ngettext = lambda singular, plural, count: singular if count == 1 else plural
			sys.modules[spec.name] = module
			spec.loader.exec_module(module)
			if name == "_screenCapture":
				module.captureNvdaPixels = Mock(return_value=None)
				module.imageFromNvdaPixels = Mock()
			modules[name] = module
	return SimpleNamespace(
		runtime=modules["videoAccess"],
		subtitles=modules["_videoAccessSubtitles"],
		gui=modules["_videoAccessGui"],
		handler=handler,
	)


@pytest.fixture
def cachedRecognition():
	modules = loadVideoAccessModules()
	c = modules.runtime.VideoAccessController()
	c._selectCaptureWindow()
	c._box = (0, 100, 500, 150)
	c._regions = [
		modules.subtitles.SubtitleRegion((0, 100, 500, 125), "en"),
		modules.subtitles.SubtitleRegion((0, 125, 500, 150), "zh"),
	]
	c._subtitleLanguage = "en"
	crop = SimpleNamespace(width=500, height=150, mode="RGB", tobytes=Mock(return_value=b"\0" * 225000))
	image = SimpleNamespace(width=500, height=1000, crop=Mock(return_value=crop))
	value = SimpleNamespace(
		text="Price 100\n价格100",
		data=[
			[{"text": "Price 100", "x": 10, "y": 50, "width": 200, "height": 20}],
			[{"text": "价格100", "x": 10, "y": 75, "width": 200, "height": 20}],
		],
	)
	c._request = Mock(return_value=value)
	return SimpleNamespace(modules=modules, controller=c, crop=crop, image=image, value=value)


def test_unchanged_crop_reuses_ocr_but_keeps_first_speech_language(cachedRecognition):
	f = cachedRecognition
	c = f.controller
	assert c._recognize(f.image, 1, allowSpeech=False)
	f.modules.runtime.ui.message.assert_not_called()
	for cycle in (2, 3):
		assert c._recognize(f.image, cycle)
	c._request.assert_called_once()
	f.modules.runtime.ui.message.assert_called_once_with("Price 100")
	f.image.crop.assert_called_with((0, 50, 500, 200))

	c._subtitleLanguage = "zh"
	assert c._recognize(f.image, 4)
	c._request.assert_called_once()
	f.modules.runtime.ui.message.assert_called_with("价格100")

	# 一字或一个像素的改变也须重新识别；不使用图像相似度。
	f.crop.tobytes.return_value = f.crop.tobytes.return_value[:-1] + b"\1"
	c._request.return_value = SimpleNamespace(
		text="价格900",
		data=[[{"text": "价格900", "x": 10, "y": 75, "width": 200, "height": 20}]],
	)
	assert c._recognize(f.image, 5)
	assert c._recognize(f.image, 6)
	assert c._request.call_count == 2
	assert [call.args[0] for call in f.modules.runtime.ui.message.call_args_list] == [
		"Price 100",
		"价格100",
		"价格900",
	]
	c.stop(False)
	with pytest.raises(f.modules.runtime.CancellationError):
		c._recognize(f.image, 7)
	assert c._request.call_count == 2


@pytest.mark.parametrize("outcome", ["error", "empty", "other-language"])
def test_empty_or_failed_ocr_clears_cache_and_retries_unchanged_pixels(cachedRecognition, outcome):
	f = cachedRecognition
	c = f.controller
	assert c._recognize(f.image, 1)
	f.crop.tobytes.return_value = b"\1" * 225000
	if outcome == "error":
		c._request.side_effect = RuntimeError("temporary OCR error")
		with pytest.raises(RuntimeError, match="temporary OCR error"):
			c._recognize(f.image, 2)
		c._request.side_effect = None
	else:
		c._request.return_value = SimpleNamespace(
			text="价格100" if outcome == "other-language" else "",
			data=f.value.data[1:] if outcome == "other-language" else [],
		)
		assert c._recognize(f.image, 2)
		assert c._recognize(f.image, 3)
	assert c._ocrCache is None
	c._request.reset_mock()
	c._request.return_value = f.value
	assert c._recognize(f.image, 4)
	assert c._recognize(f.image, 5)
	c._request.assert_called_once()


@pytest.mark.parametrize("reset", ["location", "session"])
def test_location_and_session_changes_discard_cached_ocr(cachedRecognition, reset):
	f = cachedRecognition
	c = f.controller
	assert c._recognize(f.image, 1)
	if reset == "location":
		c._locator = SimpleNamespace()
		c._request.side_effect = [
			SimpleNamespace(
				text="Price 100",
				data=[[{"text": "Price 100", "x": 10, "y": 100, "width": 200, "height": 20}]],
			),
			SimpleNamespace(text='{"regions":[{"language":"en","line_ids":[0]}]}'),
		]
		assert c._locate(f.image)
		c._request.side_effect = None
	else:
		c._releaseEngines()
		assert c._ocrCache is None
		c._ocrCache = ("old-session", f.value)
		f.modules.runtime.config.conf["visAwareGeneral"]["videoAccessLocatorEngine"] = "gemini"
		with patch.object(f.modules.runtime, "Thread"):
			assert c.start()
		c._subtitleLanguage = "en"
	assert c._ocrCache is None
	c._request.reset_mock()
	assert c._recognize(f.image, 2)
	c._request.assert_called_once()


class VideoAccessTestCase(unittest.TestCase):
	def setUp(self):
		modules = loadVideoAccessModules()
		self.module = modules.runtime
		self.subtitles = modules.subtitles
		self.gui = modules.gui
		self.handler = modules.handler
		self.deduplicator = self.subtitles.SubtitleDeduplicator()

	def line(self, text, top=0, left=0):
		return self.subtitles.SubtitleLine(text, (left, top, left + 300, top + 50))

	def speak(self, lines):
		return self.deduplicator.select(lines)

	def test_only_new_lines_are_read_during_overlapping_dialogue(self):
		a = self.line("乔尔：已经过了你睡觉的时间。", 52)
		b = self.line("莎拉: 但还没过 12 点。", 128)
		self.assertEqual(a.text, self.speak([a]))
		self.assertEqual(b.text, self.speak([self.line(a.text, 56), b]))
		self.assertEqual("", self.speak([self.line(b.text, 124)]))
		self.assertEqual("", self.speak([self.line(b.text, 128)]))

	def test_format_changes_are_suppressed_without_changing_spoken_text(self):
		for variants in (
			("莎拉:给你。", "莎拉: 给你。", "莎拉：给你。"),
			("所以，你知道的，我就", "所以，你知道的，我就…", "所以，你知道的，我就·"),
			("Wait...", "Wait…", "Wait"),
			("乔尔：天啊。", "乔尔:天啊", "乔尔：天啊。", "乔尔:天啊"),
			("Hello.", "Hello", "Hello。"),
			("Café", "Cafe\u0301"),
			("事实上 计算机科学和几何学", "事实上计算机科学和几何学", "事实上\u3000计算机科学和几何学"),
		):
			self.deduplicator = self.subtitles.SubtitleDeduplicator()
			self.assertEqual(variants[0], self.speak([self.line(variants[0])]))
			for text in variants[1:]:
				self.assertEqual("", self.speak([self.line(text)]))

	def test_meaningful_changes_are_never_suppressed_by_similarity(self):
		for before, after in (
			("12 点", "13 点"),
			("我知道", "我不知道"),
			("-1.5", "1.5"),
			("1.5", "15"),
			("every day", "everyday"),
			("1 2", "12"),
			("中文 every day", "中文 everyday"),
			("한 국", "한국"),
			("resume", "résumé"),
			("Really?", "Really!"),
			("US", "us"),
			("Really?", "Really"),
			("Really!", "Really"),
			("1.", "1"),
			('He said "no"', "He said no"),
			('"every day"', '"everyday"'),
			('"12"', '"13"'),
			("we're", "were"),
		):
			self.deduplicator = self.subtitles.SubtitleDeduplicator()
			self.assertEqual(before, self.speak([self.line(before)]))
			self.assertEqual(after, self.speak([self.line(after)]))

	def test_quote_ocr_variants_do_not_repeat_or_rewrite_the_original(self):
		for variants in (
			("人没戏可唱。“他插嘴道。", "人没戏可唱。”他插嘴道。", '人没戏可唱。"他插嘴道。'),
			('from the dead. " His voice echoed', 'from the dead. "His voice echoed'),
			('nine. And night is falling. "', 'nine. And night is falling."'),
			("“I’m here.”", '"I\'m here."', "＂I＇m here.＂"),
		):
			with self.subTest(variants=variants):
				self.deduplicator = self.subtitles.SubtitleDeduplicator()
				self.assertEqual(variants[0], self.speak([self.line(variants[0])]))
				for text in variants[1:]:
					self.assertEqual("", self.speak([self.line(text)]))

	def test_quote_equivalence_preserves_separate_positions_and_later_occurrences(self):
		upper = self.line("“Hello”")
		lower = self.line('"Hello"', 80)
		self.assertEqual('“Hello”\n"Hello"', self.speak([upper, lower]))
		self.assertEqual("", self.speak([self.line('"Hello"'), self.line("“Hello”", 80)]))
		self.speak([])
		self.speak([])
		self.assertEqual('"Hello"', self.speak([lower]))

	def test_one_missing_result_is_tolerated_and_two_end_the_occurrence(self):
		line = self.line("你好")
		self.assertEqual(line.text, self.speak([line]))
		self.assertEqual("", self.speak([]))
		self.assertEqual("", self.speak([line]))
		self.speak([])
		self.assertEqual("", self.speak([]))
		self.assertEqual(line.text, self.speak([line]))

	def test_single_frame_ocr_change_does_not_make_the_original_repeat(self):
		original = self.line("我们也要引入长度单位")
		misread = self.line("我们也要引人长度单位", 2)
		self.assertEqual(original.text, self.speak([original]))
		self.assertEqual("", self.speak([original]))
		self.assertEqual(misread.text, self.speak([misread]))
		self.assertEqual("", self.speak([original]))

	def test_two_replacement_results_and_new_sessions_allow_a_genuine_repeat(self):
		self.assertEqual("你好", self.speak([self.line("你好")]))
		self.assertEqual("再见", self.speak([self.line("再见")]))
		self.assertEqual("", self.speak([self.line("再见")]))
		self.assertEqual("你好", self.speak([self.line("你好")]))
		self.deduplicator = self.subtitles.SubtitleDeduplicator()
		self.assertEqual("你好", self.speak([self.line("你好")]))
		self.assertEqual("", self.speak([self.line("你好")]))

	def test_separate_positions_and_duplicate_boxes(self):
		upper = self.line("Yes", 0)
		lower = self.line("Yes", 80)
		self.assertEqual("Yes\nYes", self.speak([upper, lower]))
		self.assertEqual("", self.speak([upper, lower]))
		self.deduplicator = self.subtitles.SubtitleDeduplicator()
		self.assertEqual("Yes", self.speak([upper, self.line("Yes", 2)]))

	def test_ocr_reblocking_does_not_repeat_a_subtitle_or_hide_new_dialogue(self):
		line = self.subtitles.SubtitleLine
		left = line("今天的天气真不错", (481, 37, 670, 73))
		right = line("我们出发吧", (672, 37, 798, 73))
		whole = line("今天的天气真不错 我们出发吧", (479, 35, 800, 74))
		self.assertEqual("今天的天气真不错\n我们出发吧", self.speak([left, right]))
		self.assertEqual("", self.speak([whole]))
		self.assertEqual("", self.speak([whole]))
		self.assertEqual("好", self.speak([right, left, self.line("好", 100)]))
		self.assertEqual("我们出发了", self.speak([left, line("我们出发了", right.box)]))

	def test_reblocking_preserves_word_boundaries_and_separate_rows(self):
		whole = self.subtitles.SubtitleLine("every day", (0, 0, 600, 50))
		left = self.line("every")
		right = self.line("day", left=300)
		self.assertEqual("every day", self.speak([whole]))
		self.assertEqual("", self.speak([left, right]))
		self.assertEqual("everyday", self.speak([self.subtitles.SubtitleLine("everyday", whole.box)]))

		# 偏高的文字框可能同时覆盖两行独立字幕。
		self.assertEqual("See you", self.speak([self.subtitles.SubtitleLine("See you", (0, 0, 600, 130))]))
		self.assertEqual("See\nyou", self.speak([self.line("See"), self.line("you", 80)]))

	def test_scrolling_dialogue_reads_only_the_new_line(self):
		a = "乔尔：大概知道。"
		b = "汤米：天啊，你全身都是血。"
		c = "乔尔：来吧，宝贝，进去吧。"
		self.assertEqual(a, self.speak([self.line(a, 54)]))
		self.assertEqual(b, self.speak([self.line(a, 54), self.line(b, 128)]))
		self.assertEqual(c, self.speak([self.line(b, 56), self.line(c, 132)]))
		self.assertEqual("", self.speak([self.line(c, 50)]))
		self.speak([])
		self.speak([])
		self.assertEqual(c, self.speak([self.line(c, 50)]))

	def test_position_independent_matching_preserves_distinct_occurrences(self):
		upper = self.line("Yes", 0)
		lower = self.line("Yes", 80)
		self.assertEqual("Yes", self.speak([upper]))
		self.assertEqual("Yes", self.speak([lower, upper]))
		self.assertEqual("", self.speak([upper, lower]))
		self.deduplicator = self.subtitles.SubtitleDeduplicator()
		self.speak([upper])
		self.speak([])
		self.assertEqual("Yes", self.speak([lower]))
		self.assertEqual("No", self.speak([self.line("No", 80)]))
		self.assertEqual("", self.speak([self.line("No", 80)]))
		self.assertEqual("Yes", self.speak([lower]))

	def test_moving_subtitle_with_duplicate_boxes_is_not_read_again(self):
		for duplicateFirst in (False, True):
			with self.subTest(duplicateFirst=duplicateFirst):
				self.deduplicator = self.subtitles.SubtitleDeduplicator()
				self.assertEqual("Hello", self.speak([self.line("Hello", 80)]))
				moved = self.line("Hello", 0)
				duplicate = self.line("Hello", 2)
				lines = [duplicate, moved] if duplicateFirst else [moved, duplicate]
				self.assertEqual("", self.speak(lines))
				self.assertEqual("", self.speak([moved]))
				self.assertEqual("Hello", self.speak([moved, self.line("Hello", 80)]))

	def test_controller_reads_subtitles_touching_the_top_of_a_short_crop(self):
		for cropHeight, lineHeight in ((60, 42), (80, 60)):
			for y in (0, 1):
				for scale in (0.5, 1, 2):
					with self.subTest(cropHeight=cropHeight, y=y, scale=scale):
						controller = self.module.VideoAccessController()
						controller._selectCaptureWindow()
						controller._box = (0, 1080 - cropHeight, 1920, 1080)
						controller._languageTops = {"zh": 1080 - cropHeight}
						controller._regions = [self.subtitles.SubtitleRegion(controller._box, "zh")]
						crop = SimpleNamespace(
							width=1920,
							height=cropHeight * 2,
							mode="RGB",
							tobytes=lambda: b"crop",
						)
						image = SimpleNamespace(width=1920, height=1080, crop=lambda box: crop)
						result = SimpleNamespace(
							text="有效字幕",
							imageInfo=SimpleNamespace(resizeFactor=scale),
							data=[
								[
									{
										"text": "有效字幕",
										"x": 10 * scale,
										"y": (y + cropHeight) * scale,
										"width": 200 * scale,
										"height": lineHeight * scale,
									},
								],
							],
						)
						controller._ocr = SimpleNamespace(
							recognizeImage=lambda image, callback, **kwargs: callback(result),
						)
						self.module.ui.message.reset_mock()
						self.assertTrue(controller._recognize(image, 1))
						self.assertTrue(controller._recognize(image, 2))
						self.assertEqual(
							1,
							sum(call.args == ("有效字幕",) for call in self.module.ui.message.call_args_list),
						)

	def test_selected_lines_keep_original_coordinates_after_resize(self):
		result = SimpleNamespace(
			text="中文\nEnglish",
			imageInfo=SimpleNamespace(resizeFactor=0.5),
			data=[
				[{"text": "中文", "x": 10, "y": 30, "width": 100, "height": 20}],
				[{"text": "English", "x": 10, "y": 60, "width": 100, "height": 20}],
			],
		)
		lines = self.subtitles.selectSubtitleLines(
			result,
			"zh",
			cropTop=700,
			regions=[
				self.subtitles.SubtitleRegion((10, 750, 230, 800), "zh"),
				self.subtitles.SubtitleRegion((10, 810, 230, 870), "en"),
			],
		)
		self.assertEqual([self.subtitles.SubtitleLine("中文", (20, 60, 220, 100))], lines)

	def test_queued_speech_is_discarded_after_stop_new_session_or_region_change(self):
		controller = self.module.VideoAccessController()
		controller._stopOnWindowChange = False
		controller._selectCaptureWindow()
		queued = []
		self.module.wx.CallAfter = lambda callback: queued.append(callback)
		for change in ("stop", "new-session", "new-region", "rejected-region"):
			controller._stopEvent = Event()
			controller._regionValid = True
			controller._notify("old", cycle=1, cue="success")
			if change == "stop":
				controller.stop(False)
			elif change == "new-session":
				controller._stopEvent = Event()
			elif change == "new-region":
				controller._regionVersion += 1
			else:
				controller._regionValid = False
			queued.pop()()
		self.module.ui.message.assert_not_called()
		self.module.Beep.play.assert_not_called()

	def test_language_regions_do_not_treat_other_languages_as_english(self):
		regions = [
			self.subtitles.SubtitleRegion((0, 700, 120, 760), "ja"),
			self.subtitles.SubtitleRegion((0, 810, 120, 870), "fr"),
		]
		result = SimpleNamespace(
			text="日本語\nBonjour",
			data=[
				[{"text": "日本語", "x": 10, "y": 10, "width": 100, "height": 40}],
				[{"text": "Bonjour", "x": 10, "y": 120, "width": 100, "height": 40}],
			],
		)
		for language, expected in (("ja", ["日本語"]), ("fr", ["Bonjour"]), ("en", [])):
			lines = self.subtitles.selectSubtitleLines(result, language, cropTop=700, regions=regions)
			self.assertEqual(expected, [line.text for line in lines])
		result.data = result.data[1:]
		self.assertEqual([], self.subtitles.selectSubtitleLines(result, "ja", cropTop=700, regions=regions))

	def test_ocr_requires_coordinates_but_accepts_an_empty_coordinate_result(self):
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		for result in (SimpleNamespace(text="Hello"), SimpleNamespace(text="Hello", data=None)):
			engine = SimpleNamespace(recognizeImage=lambda image, callback, **kwargs: callback(result))
			with self.assertRaisesRegex(self.module.ApiError, "Recognition returned an unknown result type"):
				controller._request(engine, object(), "ocr")
		result = SimpleNamespace(text="", data=[])
		engine = SimpleNamespace(recognizeImage=lambda image, callback, **kwargs: callback(result))
		self.assertIs(result, controller._request(engine, object(), "ocr"))

	def test_language_dialog_remembers_only_on_confirmation_and_when_checked(self):
		for saved, chosen, remember, expectedSaved in (
			("", "ja", False, ""),
			("", "fr", True, "fr"),
			("", "both", True, "both"),
		):
			with self.subTest(saved=saved, chosen=chosen):
				self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = saved
				controller = self.module.VideoAccessController()
				controller._selectCaptureWindow()
				controller._stopEvent = Event()
				controller._languageTops = {"fr": 850, "ja": 700}
				dialog = SimpleNamespace(
					selection=(chosen, remember),
					ShowModal=lambda: self.module.ReturnCode.OK,
				)
				with patch.object(self.module, "SubtitleLanguageDialog", return_value=dialog) as create:
					self.assertTrue(controller._chooseSubtitleLanguage())
					create.assert_called_once_with(["ja", "fr"])
				self.assertEqual(chosen, controller._subtitleLanguage)
				self.assertEqual(
					expectedSaved,
					self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"],
				)
				self.assertIsNone(controller._languageDialog)

	def test_remembered_language_follows_its_new_position_without_a_dialog(self):
		self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "ja"
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		controller._stopEvent = Event()
		controller._languageTops = {"fr": 700, "ja": 850}
		with patch.object(self.module, "SubtitleLanguageDialog") as create:
			self.assertTrue(controller._chooseSubtitleLanguage())
			create.assert_not_called()
		self.assertEqual("ja", controller._subtitleLanguage)
		self.assertEqual({"fr": 700, "ja": 850}, controller._languageTops)
		self.module.ui.message.assert_called_once_with("Subtitle area locked.\nReading subtitles: ja.")
		self.module.Beep.play.assert_called_once_with("success")

	def test_crop_transcription_mismatch_keeps_verified_languages_and_saved_choice(self):
		self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "zh"
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		controller._box = (0, 200, 500, 800)
		controller._languageTops = {"en": 200, "zh": 500}
		controller._regions = [
			self.subtitles.SubtitleRegion((0, 200, 500, 280), "en"),
			self.subtitles.SubtitleRegion((0, 500, 500, 580), "zh"),
		]
		image = Mock(width=500, height=1000, mode="RGB", tobytes=Mock(return_value=b"crop"))
		image.crop.return_value = image
		controller._request = Mock(
			return_value=SimpleNamespace(
				text="中文在上\nEnglish below",
				data=[
					[{"text": "中文在上", "x": 10, "y": 220, "width": 400, "height": 40}],
					[{"text": "English below", "x": 10, "y": 520, "width": 400, "height": 40}],
				],
			),
		)
		assert controller._recognize(image, 1)
		assert controller._subtitleLanguage == "zh"
		assert controller._languageTops == {"en": 200, "zh": 500}
		self.module.ui.message.assert_called_with("中文在上")

	def test_language_dialog_announces_lock_and_actual_language_count(self):
		dialog = self.gui.SubtitleLanguageDialog(["ja", "fr"])
		self.assertEqual(
			"Subtitle area locked. Detected 2 subtitle languages. Please choose which to read.",
			dialog.message,
		)
		self.assertEqual(["ja", "fr", "both"], dialog.languages)
		dialog.languageChoice.SetFocus.assert_called_once()

	def test_cancelling_or_stopping_the_language_dialog_never_saves_a_choice(self):
		for stopped in (False, True):
			self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = ""
			controller = self.module.VideoAccessController()
			controller._selectCaptureWindow()
			controller._stopEvent = Event()
			controller._languageTops = {"ja": 700, "fr": 850}
			dialog = SimpleNamespace(selection=("ja", True))

			def show():
				if stopped:
					controller._stopEvent.set()
				return self.module.ReturnCode.OK if stopped else self.module.ReturnCode.CANCEL

			dialog.ShowModal = show
			with patch.object(self.module, "SubtitleLanguageDialog", return_value=dialog):
				if stopped:
					with self.assertRaises(self.module.CancellationError):
						controller._chooseSubtitleLanguage()
				else:
					self.assertFalse(controller._chooseSubtitleLanguage())
			self.assertEqual("", self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"])

	def test_unknown_or_overlapping_language_areas_preserve_saved_choice(self):
		for tops in ({}, {"ja": 700, "fr": 700}):
			self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "ja"
			controller = self.module.VideoAccessController()
			controller._selectCaptureWindow()
			controller._stopEvent = Event()
			controller._languageTops = tops
			with patch.object(self.module, "SubtitleLanguageDialog") as create:
				self.assertTrue(controller._chooseSubtitleLanguage())
				create.assert_not_called()
			self.assertEqual("ja", controller._subtitleLanguage)
			self.assertEqual("ja", self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"])

	def test_one_language_is_selected_without_changing_remembered_preference(self):
		for saved in ("", "fr", "both"):
			self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = saved
			controller = self.module.VideoAccessController()
			controller._selectCaptureWindow()
			controller._languageTops = {"ja": 700}
			with patch.object(self.module, "SubtitleLanguageDialog") as create:
				self.assertTrue(controller._chooseSubtitleLanguage())
				create.assert_not_called()
			self.assertEqual(saved or "ja", controller._subtitleLanguage)
			self.assertEqual(saved, self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"])

	def test_engine_selection_reuses_enabled_engines_and_saved_models(self):
		shared = SimpleNamespace(
			name="kimi",
			model="user-model",
			prompt="custom",
			textResult=False,
			streamResult=True,
		)
		self.handler.ImageDescriberHandler.getCurrentEngine.return_value = shared
		for selected in ("current", "vivoBlueLLM", "gemini", "kimi"):
			with self.subTest(selected=selected):
				name = shared.name if selected == "current" else selected
				self.module.config.conf["visAwareGeneral"]["videoAccessLocatorEngine"] = selected
				locator = SimpleNamespace(**{**vars(shared), "name": name}, terminate=Mock())
				locator.recognizeImage = Mock(
					side_effect=lambda image, callback, **kwargs: callback(
						SimpleNamespace(
							text='{"found":true,"surroundingInterface":false,"left":0,"top":700,"right":1000,"bottom":1000}',
						),
					),
				)
				ocr = SimpleNamespace(name="rapidOCR", textResult=True, streamResult=True, terminate=Mock())
				self.handler.ImageDescriberHandler.getEngineInstance.return_value = locator
				self.handler.CustomOCRHandler.getEngineInstance.return_value = ocr
				controller = self.module.VideoAccessController()
				controller._selectCaptureWindow()
				with patch.object(self.module, "Thread") as thread:
					self.assertTrue(controller.start())
					controller._request(locator, SimpleNamespace(width=500, height=1000), "location")
					self.assertTrue(controller.stop(False))
					thread.return_value.join.assert_not_called()
				self.handler.ImageDescriberHandler.getEngineInstance.assert_called_with(name)
				self.assertEqual("user-model", locator.model)
				self.assertTrue(locator.textResult)
				self.assertFalse(locator.streamResult)
				self.assertFalse(ocr.textResult)
				self.assertFalse(ocr.streamResult)
				self.assertEqual("custom", shared.prompt)
				self.assertTrue(shared.streamResult)
				self.assertFalse(shared.textResult)
				options = locator.recognizeImage.call_args.kwargs
				self.assertFalse(options["runInBackground"])
				self.assertTrue(options["isAutomaticRecognition"])
				self.assertTrue(options["cancellationEvent"].is_set())
				controller._releaseEngines()
				locator.terminate.assert_called_once()
				ocr.terminate.assert_called_once()

	def test_unavailable_or_caption_only_engine_never_falls_back(self):
		for name in ("missing", "caption"):
			self.module.config.conf["visAwareGeneral"]["videoAccessLocatorEngine"] = name
			self.assertFalse(self.module.VideoAccessController().start())
		self.handler.ImageDescriberHandler.getEngineInstance.assert_not_called()
		self.handler.CustomOCRHandler.getEngineInstance.assert_not_called()
		self.module.config.conf["visAwareGeneral"]["videoAccessLocatorEngine"] = "gemini"
		locator = Mock()
		self.handler.ImageDescriberHandler.getEngineInstance.return_value = locator
		self.handler.CustomOCRHandler.getEngineInstance.side_effect = RuntimeError("OCR unavailable")
		self.assertFalse(self.module.VideoAccessController().start())
		locator.terminate.assert_called_once()

	def test_settings_preserve_unavailable_choice_and_follow_dynamic_engine_list(self):
		conf = self.module.config.conf["visAwareGeneral"]
		conf["videoAccessLocatorEngine"] = "removed-engine"
		self.handler.getAutoRecognitionEngineChoices.return_value.append(("new-provider", "New provider"))
		controls = []

		def addControl(label, kind, choices):
			control = Mock()
			control.SetSelection.side_effect = lambda value: setattr(
				control.GetSelection,
				"return_value",
				value,
			)
			controls.append((choices, control))
			return control

		self.gui.wx.Choice = object
		self.gui.wx.StaticText = Mock()
		self.gui.wx.CheckBox = Mock()
		panel = self.gui.VideoAccessPanel()
		panel.scaleSize = lambda value: value
		with patch.object(
			self.gui,
			"BoxSizerHelper",
			return_value=Mock(addLabeledControl=addControl, addItem=lambda item: item),
		):
			panel.makeSettings(object())
		panel.stopOnWindowChange.SetValue.assert_called_once_with(True)
		panel.stopOnWindowChange.IsChecked.return_value = False
		panel.onSave()
		self.assertFalse(conf["videoAccessStopOnWindowChange"])
		self.assertEqual("removed-engine", conf["videoAccessLocatorEngine"])
		self.assertIn("new-provider", panel.locatorValues)
		self.assertNotIn("caption", panel.locatorValues)
		self.assertTrue({"", "zh", "en", "both"}.issubset(panel.languageValues))
		panel.languageChoice.SetSelection(panel.languageValues.index("en"))
		controls[0][1].SetSelection(panel.locatorValues.index("new-provider"))
		panel.onSave()
		self.assertEqual("new-provider", conf["videoAccessLocatorEngine"])
		self.assertEqual("en", conf["videoAccessSubtitleLanguage"])
		with patch.object(
			self.gui,
			"BoxSizerHelper",
			return_value=Mock(addLabeledControl=addControl, addItem=lambda item: item),
		):
			panel.makeSettings(object())
		panel.stopOnWindowChange.SetValue.assert_called_with(False)

	def test_capture_uses_only_the_fullscreen_monitor_without_resizing(self):
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		controller._captureBox = controller._windowBox = (-1920, -200, 0, 880)

		def getWindowRect(window, pointer):
			pointer._obj.left, pointer._obj.top, pointer._obj.right, pointer._obj.bottom = (
				controller._captureBox
			)
			return True

		self.module.user32.GetWindowRect.side_effect = getWindowRect
		self.module.captureNvdaPixels.return_value = b"pixels"
		self.module.ImageGrab.grab = Mock()
		image = controller._capture()
		imageInfo = self.module.captureNvdaPixels.call_args.args[0]
		self.assertEqual((-1920, -200), (imageInfo.screenLeft, imageInfo.screenTop))
		self.assertEqual((1920, 1080), (imageInfo.recogWidth, imageInfo.recogHeight))
		self.module.imageFromNvdaPixels.assert_called_once_with(b"pixels", imageInfo)
		self.assertIs(image, self.module.imageFromNvdaPixels.return_value)
		self.module.ImageGrab.grab.assert_not_called()

	def test_curtain_capture_failure_stops_at_startup_or_during_recognition(self):
		for failAtStartup in (True, False):
			with self.subTest(failAtStartup=failAtStartup):
				controller = self.module.VideoAccessController()
				controller._selectCaptureWindow()
				controller._stopEvent = Mock(
					is_set=Mock(return_value=False),
					wait=Mock(side_effect=[False, True]),
				)
				controller._locator, controller._ocr = locator, ocr = Mock(), Mock()
				controller._locate = Mock(return_value=True)
				controller._recognize = Mock(return_value=True)
				controller._describeStartupImage = Mock()
				self.module.ui.message.reset_mock()
				self.module.ImageGrab.grab = Mock()
				self.module.imageFromNvdaPixels.return_value = SimpleNamespace(size=(500, 1000))
				error = self.module.ScreenCaptureError("Curtain capture unavailable")
				self.module.captureNvdaPixels.side_effect = [error] if failAtStartup else [b"pixels", error]
				controller._run()
				self.module.ImageGrab.grab.assert_not_called()
				controller._describeStartupImage.assert_not_called()
				self.assertEqual(0 if failAtStartup else 1, controller._recognize.call_count)
				self.assertEqual(
					[
						("Looking for subtitle area.",),
						("Video Access stopped: Please disable screen curtain before recognition.",),
					],
					[call.args for call in self.module.ui.message.call_args_list],
				)
				locator.terminate.assert_called_once()
				ocr.terminate.assert_called_once()
				self.assertFalse(controller.isRunning)

	def test_location_failure_describes_startup_frame_without_reading_page_text(self):
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		image = Mock(size=(500, 1000), width=500, height=1000)
		image.convert.return_value = image
		self.module.ImageGrab.grab = Mock(return_value=image)
		responses = iter(['{"regions":[]}', "The screenshot shows a video without subtitles."])
		locator = SimpleNamespace(
			recognizeImage=Mock(
				side_effect=lambda image, callback, **kwargs: callback(SimpleNamespace(text=next(responses))),
			),
			terminate=controller._requestEvent.set,
		)
		ocr = Mock()
		ocr.recognizeImage.side_effect = lambda image, callback, **kwargs: callback(
			SimpleNamespace(
				text="Page ad",
				data=[[{"text": "Page ad", "x": 10, "y": 10, "width": 100, "height": 30}]],
			),
		)
		controller._locator, controller._ocr = locator, ocr
		queued = []
		self.module.wx.CallAfter = lambda callback: queued.append(callback)
		controller._run()
		self.module.captureNvdaPixels.assert_called_once()
		self.module.ImageGrab.grab.assert_called_once_with(bbox=(0, 0, 500, 1000), all_screens=True)
		for callback in queued:
			callback()
		ocr.recognizeImage.assert_called_once()
		ocr.terminate.assert_called_once()
		self.assertFalse(controller.isRunning)
		self.assertEqual(2, self.module.ui.message.call_count)
		self.assertEqual("Looking for subtitle area.", self.module.ui.message.call_args_list[0].args[0])
		message = self.module.ui.message.call_args.args[0]
		self.assertEqual("No subtitles found.\nThe screenshot shows a video without subtitles.", message)
		self.assertIn("Respond in zh_CN", locator.prompt)
		self.module.Beep.play.assert_not_called()
		self.module.Beep.playRising.assert_called_once_with(controller._startupCue)
		controller.terminate()
		self.assertEqual(2, self.module.ui.message.call_count)

	def test_stop_releases_callback_wait_without_waiting_for_main_thread(self):
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		requested = Event()
		finished = Event()
		errors = []
		engine = SimpleNamespace(recognizeImage=lambda image, callback, **kwargs: requested.set())

		def run():
			try:
				controller._request(engine, object(), "location")
			except Exception as error:
				errors.append(error)
			finally:
				finished.set()

		worker = controller._thread = Thread(target=run, daemon=True)
		worker.start()
		try:
			self.assertTrue(requested.wait(1))
			waiting = controller._waitingCue
			self.assertIsNotNone(waiting)
			self.assertFalse(waiting.is_set())
			self.assertTrue(controller.stop(False))
			self.assertTrue(waiting.is_set())
			self.assertTrue(finished.wait(1))
			self.assertIsInstance(errors[0], self.module.CancellationError)
		finally:
			controller.stop(False)
			worker.join(1)

	def test_waiting_cue_only_covers_model_requests_and_stops_on_results_or_errors(self):
		for kind in ("location", "description", "ocr"):
			for fail in (False, True):
				with self.subTest(kind=kind, fail=fail):
					controller = self.module.VideoAccessController()
					controller._selectCaptureWindow()
					waiting = Event()
					self.module.Beep.startPeriodic.reset_mock()
					self.module.Beep.startPeriodic.side_effect = lambda *args: waiting

					def recognize(image, callback, **kwargs):
						self.assertFalse(waiting.is_set())
						if fail:
							raise RuntimeError("request failed")
						callback(SimpleNamespace(text="result", data=[]))

					engine = SimpleNamespace(recognizeImage=recognize)
					if fail:
						with self.assertRaisesRegex(RuntimeError, "request failed"):
							controller._request(engine, object(), kind)
					else:
						self.assertEqual("result", controller._request(engine, object(), kind).text)
					if kind == "ocr":
						self.module.Beep.startPeriodic.assert_not_called()
					else:
						self.module.Beep.startPeriodic.assert_called_once_with("waiting", 1000, 1000)
						self.assertTrue(waiting.is_set())
					self.assertIsNone(controller._waitingCue)

	def test_worker_recovers_from_consecutive_ocr_errors_without_repeating_speech_or_warnings(self):
		controller = self.module.VideoAccessController()
		controller._selectCaptureWindow()
		controller._stopEvent = Mock(
			is_set=Mock(return_value=False),
			wait=Mock(side_effect=[False] * 6 + [True]),
		)
		crop = SimpleNamespace(
			width=500,
			height=114,
			mode="RGB",
			tobytes=Mock(side_effect=[bytes([i]) for i in range(7)]),
		)
		image = SimpleNamespace(width=500, height=1000, size=(500, 1000), crop=Mock(return_value=crop))
		self.module.captureNvdaPixels.return_value = b"pixels"
		self.module.imageFromNvdaPixels.return_value = image
		self.module.ImageGrab.grab = Mock()
		location = SimpleNamespace(text='{"regions":[{"language":"en","line_ids":[0]}]}')
		locator = SimpleNamespace(
			recognizeImage=Mock(side_effect=lambda image, callback, **kwargs: callback(location)),
			terminate=Mock(),
		)
		result = SimpleNamespace(
			text="Hello",
			data=[[{"text": "Hello", "x": 10, "y": 42, "width": 100, "height": 30}]],
		)
		responses = iter(
			[
				SimpleNamespace(
					text="Hello",
					data=[[{"text": "Hello", "x": 10, "y": 780, "width": 100, "height": 30}]],
				),
				result,
				result,
				RuntimeError("temporary OCR error"),
				RuntimeError("temporary OCR error"),
				result,
				SimpleNamespace(
					text="Next",
					data=[[{"text": "Next", "x": 10, "y": 42, "width": 100, "height": 30}]],
				),
				RuntimeError("another OCR error after recovery"),
			],
		)
		ocrClass = loadMethods(
			"recogHandler.py",
			"BaseRecognizer",
			{
				"recognizeImage",
				"_buildRecognitionRequest",
				"_recognitionImageWorker",
				"_checkCancelled",
				"_cleanup",
			},
			{
				"Event": Event,
				"current_thread": current_thread,
				"RecognitionRequest": SimpleNamespace,
				"RecogImageInfo": lambda *args: object(),
				"CancellationError": self.module.CancellationError,
				"log": self.module.log,
				"wx": self.module.wx,
			},
		)
		ocr = ocrClass()
		ocr.name, ocr.configSectionName = "rapidOCR", "OCR"
		ocr.textResult = ocr.streamResult = False
		ocr.terminate = Mock()
		ocr._prepareImageObjectFromImage = lambda image, info: image

		def runRecognition(image, info, callback, event, request):
			result = next(responses)
			if isinstance(result, Exception):
				raise result
			self.module.wx.CallAfter(callback, result)

		ocr._runRecognition = runRecognition
		ocr.recognizeImage = Mock(wraps=ocr.recognizeImage)
		controller._locator, controller._ocr = locator, ocr
		with (
			patch.object(self.module.log, "warning") as warning,
			patch.object(self.module.log, "info") as info,
		):
			controller._run()
			self.assertEqual(
				warning.call_args_list,
				[call("Video Access subtitle recognition failed.", exc_info=True)] * 2,
			)
			info.assert_called_once_with("Video Access subtitle recognition recovered.")
		self.assertEqual(7, self.module.captureNvdaPixels.call_count)
		self.module.ImageGrab.grab.assert_not_called()
		locator.recognizeImage.assert_called_once()
		self.module.Beep.playRising.assert_called_once_with(controller._startupCue)
		self.module.Beep.play.assert_called_once_with("success")
		self.assertEqual(8, ocr.recognizeImage.call_count)
		image.crop.assert_called_with((0, 738, 500, 852))
		self.assertEqual(1, sum(call.args == ("Hello",) for call in self.module.ui.message.call_args_list))
		self.assertEqual(1, sum(call.args == ("Next",) for call in self.module.ui.message.call_args_list))
		self.assertEqual(
			2,
			sum(
				call.args == ("Subtitle recognition failed. Retrying.",)
				for call in self.module.ui.message.call_args_list
			),
		)
		self.assertTrue(all(0 <= call.args[0] <= 0.5 for call in controller._stopEvent.wait.call_args_list))
		locator.terminate.assert_called_once()
		ocr.terminate.assert_called_once()


if __name__ == "__main__":
	unittest.main()


def test_windowed_capture_allowed_but_focus_loss_discards_speech_and_stops_capture():
	m = loadVideoAccessModules().runtime
	controller = m.VideoAccessController()
	m.wx.Display.return_value.GetGeometry = lambda: SimpleNamespace(x=0, y=0, width=500, height=1100)
	assert controller._selectCaptureWindow()
	assert controller._captureBox == (0, 0, 500, 1000)
	m.ImageDescriberHandler.getEngineInstance.assert_not_called()
	m.captureNvdaPixels.assert_not_called()
	m.wx.Display.return_value.GetGeometry = lambda: SimpleNamespace(x=0, y=0, width=500, height=1000)
	assert controller._selectCaptureWindow()
	queued = []
	m.wx.CallAfter = lambda callback: queued.append(callback)
	controller._notify("subtitle", cycle=2)
	m.user32.GetForegroundWindow.return_value = 2
	queued.pop()()
	assert ("subtitle",) not in [call.args for call in m.ui.message.call_args_list]
	try:
		controller._capture()
	except m.CaptureWindowChangedError:
		pass
	else:
		raise AssertionError("Focus loss must stop capture")
	assert not controller._regionValid
	m.captureNvdaPixels.assert_not_called()


@pytest.mark.parametrize("outcome", ["located", "no-subtitles", "failed", "cancelled"])
def test_startup_cue_stops_before_results_and_first_live_frame_has_no_fixed_delay(outcome):
	m = loadVideoAccessModules().runtime
	c = m.VideoAccessController()
	clock = Clock()
	tones = Mock()
	m.Beep = loadMethods(
		"cues.py",
		"Beep",
		{"playRising"},
		{
			"wx": SimpleNamespace(CallAfter=clock.callAfter, CallLater=clock.callLater),
			"tones": tones,
			"log": m.log,
		},
	)
	startup, live, nextFrame = (SimpleNamespace(size=(500, 1000)) for _ in range(3))
	c._capture = Mock(side_effect=[startup, live, nextFrame])
	c._stopEvent = Mock(wraps=Event())
	m.time = SimpleNamespace(perf_counter=lambda: clock.now / 1000)

	def wait(delay):
		clock.advance(delay * 1000)
		return c._stopEvent.is_set()

	c._stopEvent.wait.side_effect = wait
	started = []

	def locate(image):
		assert image is startup
		started.append(clock.now)
		clock.flush()
		if outcome == "failed":
			raise RuntimeError("location failed")
		if outcome == "cancelled":
			c.stop(False)
			c._checkStopped()
		return outcome == "located"

	c._locate = locate
	frames = []

	def recognize(image, cycle, *, allowSpeech=True):
		assert c._startupCue.is_set()
		frames.append((image, allowSpeech, clock.now))
		return image is not nextFrame

	c._recognize = recognize

	def describe(image):
		assert image is startup
		assert c._startupCue.is_set()

	c._describeStartupImage = Mock(side_effect=describe)
	c._run()
	assert started == [0], "Startup audio delayed subtitle location"
	assert c._startupCue.is_set()
	clock.advance(1000)
	tones.beep.assert_called_once_with(440, 60)
	if outcome == "located":
		assert frames == [(startup, False, 0), (live, True, 0), (nextFrame, True, 500)]
	else:
		assert frames == []
	assert c._describeStartupImage.call_count == int(outcome == "no-subtitles")


@pytest.mark.parametrize("setting", [None, True, False])
@pytest.mark.parametrize("change", ["foreground", "geometry"])
def test_window_change_option_controls_capture_requests_and_speech_for_the_session(setting, change):
	m = loadVideoAccessModules().runtime
	general = m.config.conf["visAwareGeneral"]
	general["videoAccessLocatorEngine"] = "gemini"
	if setting is not None:
		general["videoAccessStopOnWindowChange"] = setting
	c = m.VideoAccessController()
	with patch.object(m, "Thread"):
		assert c.start()
	# 保存设置不改变已启动的会话。
	general["videoAccessStopOnWindowChange"] = setting is False
	queued = []
	m.wx.CallAfter = queued.append
	c._notify("subtitle", cycle=1)
	if change == "foreground":
		m.user32.GetForegroundWindow.return_value = 2
	else:

		def getWindowRect(window, pointer):
			pointer._obj.left, pointer._obj.top, pointer._obj.right, pointer._obj.bottom = 10, 20, 600, 900
			return True

		m.user32.GetWindowRect.side_effect = getWindowRect
	assert not c._isCaptureCurrent()
	queued.pop()()
	m.wx.CallAfter = lambda callback: callback()
	m.ImageGrab.grab = Mock()
	value = SimpleNamespace(text="subtitle", data=[])
	engine = SimpleNamespace(
		recognizeImage=Mock(side_effect=lambda image, callback, **kwargs: callback(value)),
	)
	if setting is False:
		c._capture()
		m.ImageGrab.grab.assert_called_once_with(bbox=(0, 0, 500, 1000), all_screens=True)
		assert c._request(engine, object(), "ocr") is value
		m.ui.message.assert_called_once_with("subtitle")
		assert c._chooseSubtitleLanguage()
		assert c._regionValid
	else:
		with pytest.raises(m.CaptureWindowChangedError):
			c._capture()
		with pytest.raises(m.CaptureWindowChangedError):
			c._request(engine, object(), "ocr")
		engine.recognizeImage.assert_not_called()
		m.captureNvdaPixels.assert_not_called()
		m.ImageGrab.grab.assert_not_called()
		m.ui.message.assert_not_called()
		assert not c._regionValid


@pytest.mark.parametrize("stage", ["before-request", "during-request", "language-dialog"])
def test_window_change_rejects_pending_work_without_opening_language_dialog(stage):
	m = loadVideoAccessModules().runtime
	c = m.VideoAccessController()
	c._selectCaptureWindow()
	c._languageTops = {"en": 100, "zh": 150}
	m.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = ""

	def recognize(image, callback, **kwargs):
		m.user32.GetForegroundWindow.return_value = 2
		callback(SimpleNamespace(text='{"regions":[]}'))

	engine = SimpleNamespace(recognizeImage=Mock(side_effect=recognize))
	if stage == "before-request":
		m.user32.GetForegroundWindow.return_value = 2
	elif stage == "language-dialog":

		def callAfter(callback):
			m.user32.GetForegroundWindow.return_value = 2
			callback()

		m.wx.CallAfter = callAfter
	with patch.object(m, "SubtitleLanguageDialog") as dialog:
		with pytest.raises(m.CaptureWindowChangedError):
			if stage == "language-dialog":
				c._chooseSubtitleLanguage()
			else:
				c._request(engine, object(), "location")
		dialog.assert_not_called()
	assert engine.recognizeImage.call_count == int(stage == "during-request")
	assert not c._regionValid
	assert c._waitingCue is None
	assert m.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] == ""


def test_capture_failure_discards_queued_subtitles_but_keeps_stop_message():
	m = loadVideoAccessModules().runtime
	c = m.VideoAccessController()
	c._selectCaptureWindow()
	queued = []
	m.wx.CallAfter = queued.append
	frame = SimpleNamespace(size=(500, 1000))
	c._capture = Mock(side_effect=[frame, frame, m.ScreenCaptureError("capture unavailable")])
	c._locate = Mock(return_value=True)
	c._stopEvent = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))

	def recognize(image, cycle, *, allowSpeech=True):
		if allowSpeech:
			c._notify("obsolete subtitle", cycle=cycle)
		return True

	c._recognize = recognize
	c._run()
	for callback in queued:
		callback()
	assert [call.args[0] for call in m.ui.message.call_args_list] == [
		"Looking for subtitle area.",
		"Video Access stopped: Please disable screen curtain before recognition.",
	]
	assert not c.isRunning


def test_fullscreen_selection_supports_negative_monitor_coordinates_and_rejects_resize():
	m = loadVideoAccessModules().runtime
	controller = m.VideoAccessController()
	m.wx.Display.GetCount.return_value = 2
	m.wx.Display.side_effect = lambda index: SimpleNamespace(
		GetGeometry=lambda: SimpleNamespace(x=-1920 if index else 0, y=-200, width=1920, height=1080),
	)
	bounds = [-1920, -200, 0, 880]

	def getRect(window, pointer):
		pointer._obj.left, pointer._obj.top, pointer._obj.right, pointer._obj.bottom = bounds
		return True

	m.user32.GetWindowRect.side_effect = getRect
	assert controller._selectCaptureWindow()
	assert controller._captureBox == tuple(bounds)
	m.ImageGrab.grab = Mock()
	controller._capture()
	m.ImageGrab.grab.assert_called_once_with(bbox=tuple(bounds), all_screens=True)
	bounds[3] -= 40
	assert not controller._isCaptureCurrent()
	m.user32.GetWindowRect.return_value = 0
	m.user32.GetWindowRect.side_effect = None
	assert not controller._isCaptureCurrent()


def test_chinese_english_selection_follows_scrolling_text_not_old_bands():
	m = loadVideoAccessModules().subtitles
	regions = [m.SubtitleRegion((20, 110, 220, 170), "en"), m.SubtitleRegion((20, 270, 220, 330), "zh")]
	for rows in (
		[("English first", 120), ("中文使用 NVDA 2026", 280)],
		[("中文使用 NVDA 2026", 120), ("English first", 280)],
		[("English first", 280)],
		[("中文使用 NVDA 2026", 280)],
	):
		value = SimpleNamespace(
			data=[[{"text": text, "x": 20, "y": top, "width": 200, "height": 40}] for text, top in rows],
		)
		for preference, prefix in (("zh", "中文"), ("en", "English"), ("both", "")):
			lines = m.selectSubtitleLines(value, preference, regions=regions)
			assert [line.text for line in lines] == [text for text, _top in rows if text.startswith(prefix)]
	value.data = [
		[{"text": text, "x": 20, "y": top, "width": 200, "height": 40}]
		for text, top in [("字幕区外中文", 0), ("English first", 280), ("2026", 300), ("日本語です", 310)]
	]
	assert not m.selectSubtitleLines(
		value,
		"zh",
		regions=[m.SubtitleRegion(region.box, "en") for region in regions],
	)
	assert [line.text for line in m.selectSubtitleLines(value, "en", regions=regions)] == ["English first"]


def test_context_crop_rejects_background_boxes_but_preserves_real_subtitles():
	m = loadVideoAccessModules().subtitles
	value = SimpleNamespace(
		data=[
			[{"text": "KAR-", "x": 0, "y": 0, "width": 1716, "height": 303}],
			[{"text": "L", "x": 0, "y": 0, "width": 442, "height": 277}],
			[{"text": "行了行了行了", "x": 595, "y": 113, "width": 313, "height": 78}],
			[{"text": "咱们", "x": 699, "y": 115, "width": 113, "height": 74}],
			[{"text": "Subtitle above the old area", "x": 100, "y": 12, "width": 600, "height": 60}],
		],
	)
	lines = m.selectSubtitleLines(
		value,
		"both",
		cropTop=705,
		regions=[m.SubtitleRegion((580, 806, 930, 907), "zh")],
	)
	assert [line.text for line in lines] == ["行了行了行了", "咱们"]


def test_first_language_keeps_a_wrapped_line_that_moves_above_its_original_top():
	m = loadVideoAccessModules().subtitles
	value = SimpleNamespace(
		data=[
			[{"text": "viewer comment", "x": 0, "y": 0, "width": 400, "height": 60}],
			[{"text": "for you sir I would", "x": 343, "y": 7, "width": 1197, "height": 208}],
			[{"text": "recommend spaghetti", "x": 211, "y": 171, "width": 1463, "height": 201}],
			[{"text": "and meatballs", "x": 480, "y": 333, "width": 958, "height": 179}],
			[{"text": "先生，我向您推荐意大利面条", "x": 211, "y": 632, "width": 1488, "height": 190}],
		],
	)
	lines = m.selectSubtitleLines(
		value,
		"en",
		regions=[
			m.SubtitleRegion((211, 93, 1674, 275), "en"),
			m.SubtitleRegion((211, 333, 1674, 512), "en"),
			m.SubtitleRegion((211, 620, 1699, 830), "zh"),
		],
	)
	assert [line.text for line in lines] == ["for you sir I would", "recommend spaghetti", "and meatballs"]


def test_ai_selection_uses_measured_boxes_and_keeps_separate_regions():
	m = loadVideoAccessModules().subtitles
	lines = [
		m.SubtitleLine("unpositioned"),
		m.SubtitleLine("OCR spelllng differs", (100.2, 80.2, 600.4, 120.4)),
		m.SubtitleLine("Channel watermark", (200, 180, 500, 220)),
		m.SubtitleLine("中文翻译", (100, 280, 600, 320)),
		m.SubtitleLine("界面标题 merged with English", (10, 10, 900, 50)),
	]
	candidates = json.loads(m.subtitleCandidates(lines, 1200, 400))
	assert [item["id"] for item in candidates] == [1, 2, 3, 4]
	assert candidates[0]["box_2d"] == [200, 84, 301, 500]
	# 模型的语言分组失误不能把中文当英文；不要求模型再次转写 OCR 文字。
	location = m.parseLocation(
		'```json\n{"regions":[{"language":"eng","line_ids":[1,3,4]}]}\n```',
		1200,
		400,
		lines,
	)
	assert location.box == (94, 74, 607, 325)
	assert [(region.box, region.language) for region in location.regions] == [
		((94, 74, 607, 127), "en"),
		((95, 275, 605, 325), "zh"),
	]
	assert location.languageTops == {"en": 74, "zh": 275}


@pytest.mark.parametrize(
	"response",
	[
		'{"regions":[]}',
		'{"regions":[{"language":"en","line_ids":[]}]}',
		'{"regions":[{"language":"und","line_ids":[0]}]}',
		'{"regions":[{"language":"en","line_ids":[true]}]}',
		'{"regions":[{"language":"en","line_ids":[-1]}]}',
		'{"regions":[{"language":"en","line_ids":[1]}]}',
		'{"regions":[{"language":"en","line_ids":[0,0]}]}',
		'{"regions":[{"language":"en","line_ids":[0]},{"language":"zh","line_ids":[0]}]}',
	],
)
def test_locator_rejects_empty_and_untraceable_model_selections(response):
	m = loadVideoAccessModules().subtitles
	assert m.parseLocation(response, 1200, 400, [m.SubtitleLine("Caption", (100, 100, 600, 140))]) is None


def test_disjoint_reading_regions_preserve_resize_and_crop_offsets_without_reading_gaps():
	m = loadVideoAccessModules().subtitles
	regions = [m.SubtitleRegion((200, 300, 400, 340), "zh"), m.SubtitleRegion((600, 300, 800, 340), "en")]
	value = SimpleNamespace(
		imageInfo=SimpleNamespace(resizeFactor=2),
		data=[
			[
				{
					"text": text,
					"x": (left - 100) * 2,
					"y": (top - 250) * 2,
					"width": width * 2,
					"height": height * 2,
				},
			]
			for text, left, top, width, height in [
				("中文变长了", 150, 300, 300, 40),
				("关注", 200, 300, 60, 15),
				("name badge", 460, 300, 100, 40),
				("English", 600, 300, 240, 40),
				("Background noise", 100, 250, 900, 180),
			]
		],
	)
	kwargs = dict(cropTop=250, cropLeft=100, regions=regions)
	assert [line.text for line in m.selectSubtitleLines(value, "zh", **kwargs)] == ["中文变长了"]
	assert [line.text for line in m.selectSubtitleLines(value, "en", **kwargs)] == ["English"]
	assert [line.text for line in m.selectSubtitleLines(value, "both", **kwargs)] == [
		"中文变长了",
		"English",
	]


def test_empty_reading_regions_do_not_fall_back_to_unfiltered_candidates():
	m = loadVideoAccessModules().subtitles
	value = SimpleNamespace(
		data=[
			[{"text": "Caption", "x": 100, "y": 100, "width": 200, "height": 40}],
			[{"text": "Unpositioned"}],
		],
	)
	assert len(m.selectSubtitleLines(value, "both")) == 2
	assert not m.selectSubtitleLines(value, "both", regions=[])
	assert [
		line.text
		for line in m.selectSubtitleLines(value, "both", regions=[m.SubtitleRegion((95, 95, 305, 145), "en")])
	] == ["Caption"]


@pytest.mark.parametrize("outcome", ["accepted", "invalid", "cancelled"])
def test_location_grounds_ai_in_same_frame_and_preserves_saved_state(outcome):
	modules = loadVideoAccessModules()
	m = modules.runtime
	c = m.VideoAccessController()
	c._selectCaptureWindow()
	c._locator, c._ocr = SimpleNamespace(), object()
	c._subtitleLanguage = "zh"
	c._box = oldBox = (0, 100, 500, 150)
	c._regions = oldRegions = [modules.subtitles.SubtitleRegion(oldBox, "zh")]
	c._languageTops = oldTops = {"zh": 100}
	frame = SimpleNamespace(width=1200, height=400)
	value = SimpleNamespace(
		text="Hello",
		data=[[{"text": "Hello", "x": 100, "y": 200, "width": 200, "height": 40}]],
	)

	def request(engine, image, kind):
		if kind == "ocr":
			return value
		if outcome == "cancelled":
			c.stop(False)
		index = 99 if outcome == "invalid" else 0
		return SimpleNamespace(text=json.dumps({"regions": [{"language": "en", "line_ids": [index]}]}))

	c._request = Mock(side_effect=request)
	if outcome == "cancelled":
		with pytest.raises(m.CancellationError):
			c._locate(frame)
	else:
		assert c._locate(frame) == (outcome == "accepted")
	assert [call.args for call in c._request.call_args_list] == [
		(c._ocr, frame, "ocr"),
		(c._locator, frame, "location"),
	]
	assert '"box_2d":[500,83,600,250]' in c._locator.prompt
	assert c._subtitleLanguage == "zh"
	if outcome == "accepted":
		assert c._box == (95, 195, 305, 245)
		assert c._regionVersion == 1
	else:
		assert c._box == oldBox
		assert c._regions is oldRegions and c._languageTops is oldTops
		assert c._regionVersion == 0


@pytest.mark.parametrize("outcome", ["empty", "other-language"])
def test_missing_subtitles_keep_original_area_and_resume_reading(cachedRecognition, outcome):
	f = cachedRecognition
	m = f.modules.runtime
	c = f.controller
	area, regions = c._box, list(c._regions)
	c._request.return_value = SimpleNamespace(
		text="价格100" if outcome == "other-language" else "",
		data=f.value.data[1:] if outcome == "other-language" else [],
	)
	c._locate = Mock(return_value=False)
	with patch.object(m.time, "monotonic", return_value=1000):
		for cycle in range(1, 9):
			assert c._recognize(f.image, cycle)
	c._locate.assert_not_called()
	m.ui.message.assert_not_called()
	c._request.return_value = f.value
	for cycle in (9, 10):
		assert c._recognize(f.image, cycle)
	assert [call.args[2] for call in c._request.call_args_list] == ["ocr"] * 9
	assert c._box == area and c._regions == regions
	assert c._subtitleLanguage == "en"
	m.ui.message.assert_called_once_with("Price 100")
