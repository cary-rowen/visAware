from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def loadVideoAccessModules(*, withDebug=False, configDir="unused"):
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
		"NVDAState",
		"PIL",
		f"{package}.exceptions",
		f"{package}.cues",
		f"{package}.recogHandler",
		f"{package}._screenCapture",
	):
		stubs[name] = ModuleType(name)
	stubs[package].__path__ = []
	stubs[f"{package}._videoAccessDebug"] = None
	stubs["addonHandler"].initTranslation = lambda: None
	stubs["config"].conf = {"visAwareGeneral": {"videoAccessSubtitleLanguage": "both"}}
	stubs["contentRecog"].RecogImageInfo = Mock(
		side_effect=lambda left, top, width, height, resizeFactor: SimpleNamespace(
			screenLeft=left,
			screenTop=top,
			screenWidth=width,
			screenHeight=height,
			resizeFactor=resizeFactor,
			recogWidth=int(width * resizeFactor),
			recogHeight=int(height * resizeFactor),
		)
	)
	stubs["winAPI.winUser.constants"].SystemMetrics = SimpleNamespace(
		X_VIRTUAL_SCREEN=76, Y_VIRTUAL_SCREEN=77, CX_VIRTUAL_SCREEN=78, CY_VIRTUAL_SCREEN=79
	)
	stubs["winBindings"].user32 = SimpleNamespace(
		GetSystemMetrics=Mock(side_effect={76: 0, 77: 0, 78: 500, 79: 1000}.__getitem__)
	)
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
	stubs["NVDAState"].WritePaths = SimpleNamespace(configDir=configDir)
	stubs["PIL"].Image = SimpleNamespace(Image=object)
	stubs["PIL"].ImageGrab = SimpleNamespace()
	stubs[f"{package}._screenCapture"].ScreenCaptureError = type("ScreenCaptureError", (RuntimeError,), {})
	stubs[f"{package}._screenCapture"].captureNvdaPixels = Mock(return_value=None)
	stubs[f"{package}._screenCapture"].imageFromNvdaPixels = Mock()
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
		]
	)
	modules = {}
	with patch.dict(sys.modules, stubs):
		for name in (
			"_videoAccessSubtitles",
			"_videoAccessGui",
			*(["recogHistory", "_videoAccessDebug"] if withDebug else []),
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
			modules[name] = module
	return SimpleNamespace(
		runtime=modules["videoAccess"],
		subtitles=modules["_videoAccessSubtitles"],
		gui=modules["_videoAccessGui"],
		debug=modules.get("_videoAccessDebug"),
		handler=handler,
	)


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
		):
			self.deduplicator = self.subtitles.SubtitleDeduplicator()
			self.assertEqual(before, self.speak([self.line(before)]))
			self.assertEqual(after, self.speak([self.line(after)]))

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
						controller._box = (0, 1080 - cropHeight, 1920, 1080)
						controller._languageTops = {"zh": 1080 - cropHeight}
						crop = SimpleNamespace(width=1920, height=cropHeight)
						image = SimpleNamespace(crop=lambda box: crop)
						result = SimpleNamespace(
							text="有效字幕",
							imageInfo=SimpleNamespace(resizeFactor=scale),
							data=[
								[
									{
										"text": "有效字幕",
										"x": 10 * scale,
										"y": y * scale,
										"width": 200 * scale,
										"height": lineHeight * scale,
									}
								]
							],
						)
						controller._ocr = SimpleNamespace(
							recognizeImage=lambda image, callback, **kwargs: callback(result)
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
		lines = self.subtitles.selectSubtitleLines(result, "zh", 300, 700, {"zh": 750, "en": 810})
		self.assertEqual([self.subtitles.SubtitleLine("中文", (20, 60, 220, 100))], lines)

	def test_controller_records_decisions_and_errors_do_not_end_subtitles(self):
		directory = TemporaryDirectory()
		self.addCleanup(directory.cleanup)
		modules = loadVideoAccessModules(withDebug=True, configDir=directory.name)
		controller = modules.runtime.VideoAccessController()
		controller._debug = modules.debug.VideoAccessDebug()
		controller._subtitleLanguage = "both"
		controller._stopEvent = Event()
		controller._box = (0, 0, 500, 300)
		image = Mock(width=500, height=300, size=(500, 300))
		image.crop.return_value = image
		image.save.side_effect = lambda path, **kwargs: Path(path).write_bytes(b"screenshot")
		result = SimpleNamespace(
			text="Hello",
			data=[
				[
					{
						"text": "Hello",
						"x": 10,
						"y": 80,
						"width": 100,
						"height": 30,
					}
				]
			],
		)
		responses = iter([result, RuntimeError("OCR failed"), RuntimeError("OCR failed"), result])
		controller._ocr = SimpleNamespace(
			textResult=False,
			streamResult=False,
			recognizeImage=lambda image, callback, **kwargs: callback(next(responses)),
		)
		for cycle in range(4):
			if cycle in (1, 2):
				with self.assertRaisesRegex(RuntimeError, "OCR failed"):
					controller._recognize(image, cycle)
			else:
				controller._recognize(image, cycle)
		modules.runtime.ui.message.assert_called_once_with("Hello")
		records = [
			json.loads(line)
			for line in (controller._debug.directory / "observations.jsonl")
			.read_text(encoding="utf-8")
			.splitlines()
		]
		self.assertEqual("Hello", records[-1]["rawText"])
		self.assertEqual("Hello", records[-1]["text"])
		self.assertEqual("", records[-1]["speechText"])
		self.assertEqual("same-line", records[-1]["deduplication"][0]["reason"])

	def test_queued_speech_is_discarded_after_stop_or_new_session(self):
		controller = self.module.VideoAccessController()
		queued = []
		self.module.wx.CallAfter = lambda callback: queued.append(callback)
		for change in ("stop", "new-session"):
			controller._stopEvent = Event()
			controller._notify("old", cue="success")
			if change == "stop":
				controller.stop(False)
			else:
				controller._stopEvent = Event()
			queued.pop()()
		self.module.ui.message.assert_not_called()
		self.module.Beep.play.assert_not_called()

	def test_language_bands_do_not_treat_other_languages_as_english(self):
		response = '{"found":true,"top":700,"languageTops":{"ja":700,"fr":810}}'
		tops = self.subtitles.parseLocation(response, 500, 1000).languageTops
		self.assertEqual({"ja": 700, "fr": 810}, tops)
		result = SimpleNamespace(
			text="日本語\nBonjour",
			data=[
				[{"text": "日本語", "x": 10, "y": 10, "width": 100, "height": 40}],
				[{"text": "Bonjour", "x": 10, "y": 120, "width": 100, "height": 40}],
			],
		)
		for language, expected in (("ja", ["日本語"]), ("fr", ["Bonjour"]), ("en", [])):
			lines = self.subtitles.selectSubtitleLines(result, language, 300, 700, tops)
			self.assertEqual(expected, [line.text for line in lines])
		result.data = result.data[1:]
		self.assertEqual([], self.subtitles.selectSubtitleLines(result, "ja", 300, 700, tops))

	def test_ocr_requires_coordinates_but_accepts_an_empty_coordinate_result(self):
		controller = self.module.VideoAccessController()
		for result in (SimpleNamespace(text="Hello"), SimpleNamespace(text="Hello", data=None)):
			engine = SimpleNamespace(recognizeImage=lambda image, callback, **kwargs: callback(result))
			with self.assertRaisesRegex(self.module.ApiError, "Recognition returned an unknown result type"):
				controller._request(engine, object(), "ocr")
		result = SimpleNamespace(text="", data=[])
		engine = SimpleNamespace(recognizeImage=lambda image, callback, **kwargs: callback(result))
		self.assertIs(result, controller._request(engine, object(), "ocr"))

	def test_language_rows_validate_model_output(self):
		value = {
			"languageTops": {
				"ZH-cn": 700,
				"zh-TW": "690",
				"ja": True,
				"en": 300.1,
				"ko": -1,
				"fr": 1000,
				"de": "nan",
				"und": 800,
				"English": 900,
				"es": 850,
			}
		}
		self.assertEqual({"zh": 690, "es": 850}, self.subtitles._parseLanguageTops(value, 1000))
		for value in ({}, {"languageTops": []}, {"languageTops": None}):
			self.assertEqual({}, self.subtitles._parseLanguageTops(value, 1000))

	def test_startup_transcription_aligns_offset_coordinates_and_tolerates_box_jitter(self):
		lines = [
			self.line("data structure is the most fundamental", 53),
			self.line("数据结构是最基本的", 108),
		]
		texts = {"en": lines[0].text, "zh": lines[1].text}
		bands = self.subtitles.alignLanguageTops(lines, {"en": 743, "zh": 789}, texts, 743)
		self.assertEqual({"en": 743, "zh": 823}, bands)
		for shift in (-3, 0, 3):
			result = SimpleNamespace(
				text="",
				data=[
					[{"text": line.text, "x": 10, "y": line.box[1] + shift, "width": 300, "height": 74}]
					for line in lines
				],
			)
			for language, expected in texts.items():
				selected = self.subtitles.selectSubtitleLines(result, language, 337, 743, bands)
				self.assertEqual([expected], [line.text for line in selected])

	def test_alignment_requires_unique_complete_separate_language_groups(self):
		lines = [self.line("First", 20), self.line("second", 80), self.line("Bonjour", 140)]
		tops = {"en": 700, "fr": 750}
		self.assertEqual(
			{"en": 700, "fr": 810},
			self.subtitles.alignLanguageTops(lines, tops, {"en": "First\nsecond", "fr": "Bonjour"}, 700),
		)
		for texts in ({}, {"en": "First", "fr": "different"}, {"en": "First", "fr": "First"}):
			self.assertEqual({}, self.subtitles.alignLanguageTops(lines, tops, texts, 700))
		self.assertEqual(
			{},
			self.subtitles.alignLanguageTops(
				[self.line("Yes", 20), self.line("Yes", 80)],
				tops,
				{"en": "Yes", "fr": "Yes"},
				700,
			),
		)

	def test_language_dialog_remembers_only_on_confirmation_and_when_checked(self):
		for saved, chosen, remember, expectedSaved in (
			("", "ja", False, ""),
			("", "fr", True, "fr"),
			("zh", "ja", False, "zh"),
			("zh", "both", True, "both"),
		):
			with self.subTest(saved=saved, chosen=chosen):
				self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = saved
				controller = self.module.VideoAccessController()
				controller._stopEvent = Event()
				controller._languageTops = {"fr": 850, "ja": 700}
				records = []
				controller._observe = lambda kind, **fields: records.append({"kind": kind, **fields})
				dialog = SimpleNamespace(
					selection=(chosen, remember), ShowModal=lambda: self.module.ReturnCode.OK
				)
				with patch.object(self.module, "SubtitleLanguageDialog", return_value=dialog) as create:
					self.assertTrue(controller._chooseSubtitleLanguage())
					create.assert_called_once_with(["ja", "fr"])
				self.assertEqual(chosen, controller._subtitleLanguage)
				self.assertEqual(
					expectedSaved, self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"]
				)
				choice = next(record for record in records if record.get("status") == "selected")
				self.assertEqual(remember, choice["remember"])
				self.assertEqual("dialog", choice["source"])
				self.assertIsNone(controller._languageDialog)

	def test_remembered_language_follows_its_new_position_without_a_dialog(self):
		self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "ja"
		controller = self.module.VideoAccessController()
		controller._stopEvent = Event()
		controller._languageTops = {"fr": 700, "ja": 850}
		with patch.object(self.module, "SubtitleLanguageDialog") as create:
			self.assertTrue(controller._chooseSubtitleLanguage())
			create.assert_not_called()
		self.assertEqual("ja", controller._subtitleLanguage)
		self.assertEqual({"fr": 700, "ja": 850}, controller._languageTops)
		self.module.ui.message.assert_called_once_with("Subtitle area locked.\nReading subtitles: ja.")
		self.module.Beep.play.assert_called_once_with("success")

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

	def test_unknown_or_overlapping_language_areas_read_all_without_a_dialog(self):
		for tops in ({}, {"ja": 700, "fr": 700}):
			self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "ja"
			controller = self.module.VideoAccessController()
			controller._stopEvent = Event()
			controller._languageTops = tops
			with patch.object(self.module, "SubtitleLanguageDialog") as create:
				self.assertTrue(controller._chooseSubtitleLanguage())
				create.assert_not_called()
			self.assertEqual("both", controller._subtitleLanguage)
			self.assertEqual("ja", self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"])

	def test_one_language_is_selected_without_changing_remembered_preference(self):
		for saved in ("", "fr", "both"):
			self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = saved
			controller = self.module.VideoAccessController()
			controller._languageTops = {"ja": 700}
			with patch.object(self.module, "SubtitleLanguageDialog") as create:
				self.assertTrue(controller._chooseSubtitleLanguage())
				create.assert_not_called()
			self.assertEqual("ja", controller._subtitleLanguage)
			self.assertEqual(saved, self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"])

	def test_startup_reuses_ocr_to_align_choose_and_read_the_selected_language(self):
		self.module.config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = "fr"
		controller = self.module.VideoAccessController()
		controller._stopEvent = Event()
		records = []
		controller._observe = lambda kind, **fields: records.append({"kind": kind, **fields})
		response = SimpleNamespace(
			text='{"found":true,"top":700,"languageTops":{"ja":700,"fr":760},'
			'"languageTexts":{"ja":["日本語"],"fr":"Bonjour"}}'
		)
		controller._locator = SimpleNamespace(
			name="test",
			model="user-model",
			textResult=True,
			streamResult=False,
			recognizeImage=lambda image, callback, **kwargs: callback(response),
		)
		result = SimpleNamespace(
			text="日本語\nBonjour",
			data=[
				[{"text": "日本語", "x": 10, "y": 53, "width": 100, "height": 50}],
				[{"text": "Bonjour", "x": 10, "y": 108, "width": 100, "height": 50}],
			],
		)
		controller._ocr = SimpleNamespace(
			textResult=False,
			streamResult=False,
			recognizeImage=Mock(side_effect=lambda image, callback, **kwargs: callback(result)),
		)
		image = SimpleNamespace(
			width=500, height=1000, crop=lambda box: SimpleNamespace(width=500, height=300)
		)
		self.assertTrue(controller._locate(image))
		self.assertEqual({"ja": "日本語", "fr": "Bonjour"}, controller._languageTexts)
		controller._recognize(image, 1)
		controller._ocr.recognizeImage.assert_called_once()
		self.assertEqual({"ja": 700, "fr": 780}, controller._languageTops)
		self.assertEqual("fr", controller._subtitleLanguage)
		self.module.ui.message.assert_called_with("Bonjour")
		ocrRecord = next(record for record in records if record["kind"] == "ocr" and record["status"] == "ok")
		self.assertEqual("日本語\nBonjour", ocrRecord["rawText"])
		self.assertEqual("Bonjour", ocrRecord["speechText"])
		self.assertIn("500 by 1000", controller._locator.prompt)
		self.assertEqual("user-model", controller._locator.model)

	def test_engine_selection_reuses_enabled_engines_and_saved_models(self):
		shared = SimpleNamespace(
			name="kimi", model="user-model", prompt="custom", textResult=False, streamResult=True
		)
		self.handler.ImageDescriberHandler.getCurrentEngine.return_value = shared
		for selected in ("current", "vivoBlueLLM", "gemini", "kimi"):
			with self.subTest(selected=selected):
				name = shared.name if selected == "current" else selected
				self.module.config.conf["visAwareGeneral"]["videoAccessLocatorEngine"] = selected
				locator = SimpleNamespace(**{**vars(shared), "name": name}, terminate=Mock())
				locator.recognizeImage = Mock(
					side_effect=lambda image, callback, **kwargs: callback(
						SimpleNamespace(text='{"found":true,"top":700}')
					)
				)
				ocr = SimpleNamespace(name="rapidOCR", textResult=True, streamResult=True, terminate=Mock())
				self.handler.ImageDescriberHandler.getEngineInstance.return_value = locator
				self.handler.CustomOCRHandler.getEngineInstance.return_value = ocr
				controller = self.module.VideoAccessController()
				with patch.object(self.module, "Thread") as thread:
					self.assertTrue(controller.start())
					self.assertTrue(controller._locate(SimpleNamespace(width=500, height=1000)))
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
				control.GetSelection, "return_value", value
			)
			controls.append((choices, control))
			return control

		self.gui.wx.Choice = object
		self.gui.wx.StaticText = Mock()
		panel = self.gui.VideoAccessPanel()
		panel.scaleSize = lambda value: value
		with patch.object(self.gui, "BoxSizerHelper", return_value=Mock(addLabeledControl=addControl)):
			panel.makeSettings(object())
		panel.onSave()
		self.assertEqual("removed-engine", conf["videoAccessLocatorEngine"])
		self.assertIn("new-provider", panel.locatorValues)
		self.assertNotIn("caption", panel.locatorValues)
		controls[0][1].SetSelection(panel.locatorValues.index("new-provider"))
		panel.onSave()
		self.assertEqual("new-provider", conf["videoAccessLocatorEngine"])

	def test_capture_uses_nvda_for_full_virtual_desktop_without_resizing(self):
		controller = self.module.VideoAccessController()
		self.module.user32.GetSystemMetrics.side_effect = {
			76: -1920,
			77: -200,
			78: 4480,
			79: 1640,
		}.__getitem__
		self.module.captureNvdaPixels.return_value = b"pixels"
		self.module.ImageGrab.grab = Mock()
		image = controller._capture()
		self.module.RecogImageInfo.assert_called_once_with(-1920, -200, 4480, 1640, 1)
		imageInfo = self.module.captureNvdaPixels.call_args.args[0]
		self.assertEqual((4480, 1640), (imageInfo.recogWidth, imageInfo.recogHeight))
		self.module.imageFromNvdaPixels.assert_called_once_with(b"pixels", imageInfo)
		self.assertIs(image, self.module.imageFromNvdaPixels.return_value)
		self.module.ImageGrab.grab.assert_not_called()

	def test_curtain_capture_failure_stops_at_startup_or_during_recognition(self):
		for failAtStartup in (True, False):
			with self.subTest(failAtStartup=failAtStartup):
				controller = self.module.VideoAccessController()
				controller._stopEvent = Mock(
					is_set=Mock(return_value=False), wait=Mock(side_effect=[False, True])
				)
				controller._locator, controller._ocr = locator, ocr = Mock(), Mock()
				controller._locate = Mock(return_value=True)
				controller._recognize = Mock(return_value=True)
				controller._describeStartupImage = Mock()
				controller._observe = Mock()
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
				controller._observe.assert_any_call(
					"capture", cycle=0 if failAtStartup else 2, status="error", error=error
				)
				locator.terminate.assert_called_once()
				ocr.terminate.assert_called_once()
				self.assertFalse(controller.isRunning)

	def test_location_failure_describes_startup_frame_without_starting_ocr(self):
		self.assertIsNone(self.module.VideoAccessDebug)
		controller = self.module.VideoAccessController()
		image = Mock(size=(500, 1000), width=500, height=1000)
		image.convert.return_value = image
		self.module.ImageGrab.grab = Mock(return_value=image)
		responses = iter(['{"found":false}', "The screenshot shows a video without subtitles."])
		locator = SimpleNamespace(
			recognizeImage=Mock(
				side_effect=lambda image, callback, **kwargs: callback(SimpleNamespace(text=next(responses)))
			),
			terminate=controller._requestEvent.set,
		)
		ocr = Mock()
		controller._locator, controller._ocr = locator, ocr
		queued = []
		self.module.wx.CallAfter = lambda callback: queued.append(callback)
		controller._run()
		self.module.captureNvdaPixels.assert_called_once()
		self.module.ImageGrab.grab.assert_called_once_with(all_screens=True)
		for callback in queued:
			callback()
		ocr.recognizeImage.assert_not_called()
		ocr.terminate.assert_called_once()
		self.assertFalse(controller.isRunning)
		self.assertEqual(2, self.module.ui.message.call_count)
		self.assertEqual("Looking for subtitle area.", self.module.ui.message.call_args_list[0].args[0])
		message = self.module.ui.message.call_args.args[0]
		self.assertEqual("No subtitles found.\nThe screenshot shows a video without subtitles.", message)
		self.assertIn("Respond in zh_CN", locator.prompt)
		self.module.Beep.play.assert_not_called()
		self.module.Beep.playRising.assert_called_once_with(controller._stopEvent)
		controller.terminate()
		self.assertEqual(2, self.module.ui.message.call_count)

	def test_stop_releases_callback_wait_without_waiting_for_main_thread(self):
		controller = self.module.VideoAccessController()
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
					waiting = Event()
					self.module.Beep.startPeriodic.reset_mock()
					self.module.Beep.startPeriodic.side_effect = lambda *args: waiting
					records = []
					controller._observe = lambda kind, **fields: records.append({"kind": kind, **fields})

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
						self.assertEqual(
							["waiting", "stopped"],
							[record["status"] for record in records if record["kind"] == "cue"],
						)
					self.assertIsNone(controller._waitingCue)

	def test_worker_locates_once_and_transient_ocr_error_does_not_repeat_speech(self):
		controller = self.module.VideoAccessController()
		controller._stopEvent = Mock(
			is_set=Mock(return_value=False), wait=Mock(side_effect=[False, False, True])
		)
		crop = SimpleNamespace(width=500, height=300)
		image = SimpleNamespace(width=500, height=1000, size=(500, 1000), crop=Mock(return_value=crop))
		self.module.captureNvdaPixels.return_value = b"pixels"
		self.module.imageFromNvdaPixels.return_value = image
		self.module.ImageGrab.grab = Mock()
		location = SimpleNamespace(text='{"found":true,"top":700}')
		locator = SimpleNamespace(
			recognizeImage=Mock(side_effect=lambda image, callback, **kwargs: callback(location)),
			terminate=Mock(),
		)
		result = SimpleNamespace(
			text="Hello", data=[[{"text": "Hello", "x": 10, "y": 80, "width": 100, "height": 30}]]
		)
		responses = iter([result, RuntimeError("temporary OCR error"), result])
		ocr = SimpleNamespace(
			recognizeImage=Mock(side_effect=lambda image, callback, **kwargs: callback(next(responses))),
			terminate=Mock(),
		)
		controller._locator, controller._ocr = locator, ocr
		controller._deduplicator.select = Mock(wraps=controller._deduplicator.select)
		controller._run()
		self.assertEqual(3, self.module.captureNvdaPixels.call_count)
		self.module.ImageGrab.grab.assert_not_called()
		locator.recognizeImage.assert_called_once()
		self.module.Beep.playRising.assert_called_once_with(controller._stopEvent)
		self.module.Beep.play.assert_called_once_with("success")
		self.assertEqual(3, ocr.recognizeImage.call_count)
		self.assertTrue(all(call.args[1] is None for call in controller._deduplicator.select.call_args_list))
		image.crop.assert_called_with((0, 700, 500, 1000))
		self.assertEqual(1, sum(call.args == ("Hello",) for call in self.module.ui.message.call_args_list))
		self.assertTrue(all(0 <= call.args[0] <= 0.5 for call in controller._stopEvent.wait.call_args_list))
		locator.terminate.assert_called_once()
		ocr.terminate.assert_called_once()

	def test_debug_records_images_raw_result_and_speech_with_same_id(self):
		with TemporaryDirectory() as directory:
			modules = loadVideoAccessModules(withDebug=True, configDir=directory)
			debug = modules.debug.VideoAccessDebug()
			image = Mock(size=(500, 1000))
			image.save.side_effect = lambda path, **kwargs: Path(path).write_bytes(b"screenshot")
			debug.record("capture", cycle=3, fullImage=image, cropImage=image)
			debug.record(
				"ocr",
				cycle=3,
				result=SimpleNamespace(text="字幕", data=[], imageInfo=SimpleNamespace(resizeFactor=0.5)),
			)
			debug.record("speech", cycle=3, status="submitted", text="字幕")
			records = [
				json.loads(line)
				for line in (debug.directory / "observations.jsonl").read_text(encoding="utf-8").splitlines()
			]
			self.assertEqual(1, len({record["id"] for record in records}))
			self.assertTrue(Path(records[0]["full"]).is_file())
			self.assertTrue(Path(records[0]["crop"]).is_file())
			self.assertEqual("字幕", records[1]["rawText"])
			self.assertEqual(0.5, records[1]["resizeFactor"])
			self.assertEqual("submitted", records[2]["status"])
		controller = self.module.VideoAccessController()
		controller._debug = Mock(record=Mock(side_effect=OSError("disk full")))
		controller._notify("Reading continues")
		self.assertIsNone(controller._debug)
		self.module.ui.message.assert_called_once_with("Reading continues")

	def test_debug_formats_deduplication_without_changing_reading_or_mirroring_each_record(self):
		with TemporaryDirectory() as directory:
			modules = loadVideoAccessModules(withDebug=True, configDir=directory)
			with patch.object(modules.debug.log, "info") as info:
				debug = modules.debug.VideoAccessDebug()
				withoutDebug = self.subtitles.SubtitleDeduplicator()
				frames = (
					[self.line("Hello", 80)],
					[self.line("Hello", 2), self.line("Hello", 4)],
					[self.line("Hello.", 3)],
					[],
					[self.line("Hello.", 3)],
					[],
					[],
				)
				for cycle, lines in enumerate(frames):
					trace = []
					text = self.deduplicator.select(lines, trace)
					self.assertEqual(withoutDebug.select(lines), text)
					debug.record("ocr", cycle=cycle, status="ok", lines=lines, speechText=text, trace=trace)
				info.assert_called_once_with("Video Access observation directory: %s", debug.directory)
			records = [
				json.loads(line)
				for line in (debug.directory / "observations.jsonl").read_text(encoding="utf-8").splitlines()
			]
			self.assertEqual("new-line", records[0]["deduplication"][0]["reason"])
			self.assertEqual(
				{"duplicate-block", "same-text-moved"},
				{decision["reason"] for decision in records[1]["deduplication"]},
			)
			self.assertEqual("format-only", records[2]["deduplication"][0]["reason"])
			self.assertEqual("Hello", records[2]["deduplication"][0]["previousText"])
			self.assertEqual([0, 2, 300, 52], records[2]["deduplication"][0]["previousBox"])
			self.assertTrue(records[2]["deduplicated"])
			self.assertEqual("same-line", records[4]["deduplication"][0]["reason"])
			self.assertEqual(1, records[4]["deduplication"][0]["previousMissingResults"])
			self.assertEqual("missing-two-results", records[6]["deduplication"][0]["reason"])
			self.assertEqual("expire", records[6]["deduplication"][0]["action"])
			self.assertTrue(all("trace" not in record and "lines" not in record for record in records))

	def test_model_coordinates_are_validated_without_resolution_constants(self):
		fenced = '```json\n{"found":true,"top":300}\n```'
		self.assertEqual((0, 300, 800, 600), self.subtitles.parseLocation(fenced, 800, 600).box)
		for width, height in ((800, 600), (3840, 2160), (7680, 4320)):
			top = height - 50
			location = self.subtitles.parseLocation(json.dumps({"found": True, "top": top}), width, height)
			self.assertEqual((0, top, width, height), location.box)
			for value in (-1, height, True, 0.5, "nan", None):
				self.assertIsNone(
					self.subtitles.parseLocation(json.dumps({"found": True, "top": value}), width, height)
				)


if __name__ == "__main__":
	unittest.main()
