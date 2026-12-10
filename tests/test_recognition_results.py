import sys
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tests.test_kimi_image_describer import _load_module
from tests.test_request_log_redaction import load_recog_handler_module
from tests.test_task_cues import loadMethods


class TextResult:
	def __init__(self, text):
		self.text = text


class CoordinateResult:
	def __init__(self, data, imageInfo):
		self.data, self.imageInfo = data, imageInfo
		self.text = "\n".join(" ".join(word["text"] for word in line) for line in data)


@pytest.fixture
def results():
	with patch.dict(sys.modules), patch("builtins._", lambda text: text, create=True):
		handler = load_recog_handler_module()
		history = _load_module(
			"addon.globalPlugins.visAware.recogHistory",
			"addon/globalPlugins/visAware/recogHistory.py",
		)
		history.log = Mock()
		handler.recogHistory = history
		handler.LinesWordsResult = CoordinateResult
		sys.modules["contentRecog"].SimpleTextResult = TextResult
		yield SimpleNamespace(handler=handler, history=history)


@pytest.mark.parametrize("textOnly", [False, True])
def test_description_preserves_lines_without_screen_coordinates(results, textOnly):
	handler = results.handler
	engineClass = type(
		"Describer",
		(handler.BaseDescriber,),
		{
			"_buildRequestParams": lambda *args: {},
			"extractText": lambda self, response: response["description"],
		},
	)
	engine = object.__new__(engineClass)
	engine.originalImage = object()
	text = "First line\nSecond line\n\nNext paragraph"
	engine._getApiResult = lambda *args: {"description": text}
	request = handler.RecognitionRequest(textOnly, False)
	result = engine._handleStandardResponse({}, object(), Event(), request)
	assert isinstance(result, TextResult)
	assert result.text == text
	assert bool(getattr(result, "forceVirtualDocument", False)) is (not textOnly)
	assert request.textResult is textOnly
	results.history.addEntry(results.history.getAttachedEntry(result), result=result)
	assert results.history.getPreviousResult()["text"] == text
	assert bool(results.history.getPreviousResult().get("forceVirtualDocument")) is (not textOnly)
	engine._getApiResult = lambda *args: {"description": " \n "}
	with pytest.raises(handler.ApiError, match="blank"):
		engine._handleStandardResponse({}, object(), Event(), request)


@pytest.mark.parametrize("hasScreenCoordinates", [False, True])
def test_clipboard_result_cannot_activate_screen_and_history_keeps_that_property(
	results,
	hasScreenCoordinates,
):
	cls = loadMethods(
		"recognitionRuntime.py",
		"RecognitionRuntime",
		{"makeRecognitionCallback"},
		{
			"LinesWordsResult": CoordinateResult,
			"SimpleTextResult": TextResult,
			"recogHistory": results.history,
		},
	)
	runtime = cls()
	runtime._recognitionCue = None
	runtime._activeRecognitionSequence = 1
	runtime._taskCues = Mock()
	runtime._onRecognitionResult = Mock()
	result = CoordinateResult([[{"text": "First"}], [{"text": "Second"}]], object())
	entry = results.history.createEntry(object(), object(), {"raw": "response"})
	results.history.attachEntry(result, entry)
	callback = runtime.makeRecognitionCallback(1, False, hasScreenCoordinates=hasScreenCoordinates)
	callback(result)
	accepted = runtime._onRecognitionResult.call_args.args[0]
	assert accepted.text == result.text
	assert results.history.getAttachedEntry(accepted) is entry
	if hasScreenCoordinates:
		assert accepted is result
	else:
		assert isinstance(accepted, TextResult)
		assert accepted.forceVirtualDocument
		assert not hasattr(accepted, "imageInfo")
		results.history.addEntry(entry, result=accepted)
		assert "imageInfo" not in results.history.getPreviousResult()
		assert results.history.getPreviousResult()["forceVirtualDocument"]
	# Plain text and HTML table results keep their original presentation.
	table = TextResult("table text")
	table.htmlContent = "<table></table>"
	callback(table)
	assert runtime._onRecognitionResult.call_args.args[0] is table


def test_history_without_screen_mapping_does_not_invent_click_coordinates():
	cls = loadMethods(
		"__init__.py",
		"GlobalPlugin",
		{"_makePreviousResultObject"},
		{
			"RecognitionResult": (TextResult, CoordinateResult),
			"LinesWordsResult": CoordinateResult,
			"SimpleTextResult": TextResult,
			"RecogImageInfo": Mock(),
		},
	)
	engine = SimpleNamespace(
		extractText=lambda response: "First\nSecond",
		_convertToLineResultFormat=Mock(return_value=[[{"text": "First\nSecond"}]]),
	)
	result = cls()._makePreviousResultObject({"engine": engine, "response": {}})
	assert isinstance(result, TextResult)
	assert result.text == "First\nSecond"
	engine._convertToLineResultFormat.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("stage", ["network", "callback"])
@pytest.mark.parametrize("change", ["foreground", "geometry"])
def test_window_change_cancels_pending_recognition(results, monkeypatch, enabled, stage, change):
	import requests

	from tests.test_video_access import loadVideoAccessModules

	handler = results.handler
	_load_module("addon.globalPlugins.visAware.exceptions", "addon/globalPlugins/visAware/exceptions.py")
	handler.network = _load_module(
		"addon.globalPlugins.visAware.network",
		"addon/globalPlugins/visAware/network.py",
	)
	m = loadVideoAccessModules().runtime
	c = m.VideoAccessController()
	assert c._selectCaptureWindow()
	c._stopOnWindowChange = enabled
	started, release, finished = Event(), Event(), Event()
	response = requests.Response()
	response.status_code = 200
	response._content = b'{"description":"result"}'
	response._content_consumed = True

	def transport(**kwargs):
		if stage == "network":
			started.set()
			assert release.wait(3)
		return response

	monkeypatch.setattr(requests, "request", transport)
	queued = []

	def callAfter(callback, value):
		if stage == "callback":
			queued.append((callback, value))
			started.set()
		else:
			callback(value)

	handler.wx.CallAfter = callAfter
	handler.config.conf = {"visAwareGeneral": {"verboseDebugLogging": False}}
	handler.RecogImageInfo = lambda *args: object()
	engineClass = type(
		"Describer",
		(handler.BaseDescriber,),
		{
			"_buildRequestParams": lambda *args: {"method": "POST", "url": "https://example.test"},
			"extractText": lambda self, response: response["description"],
		},
	)
	engine = object.__new__(engineClass)
	engine.name = "test"
	engine.supportsAutomaticRecognition = True
	engine.textResult, engine.streamResult = True, False
	engine.originalImage = None
	engine._prepareImageObjectFromImage = lambda image, info: image
	engine._prepareImageContent = lambda *args: b"image"
	values, errors = [], []

	def run():
		try:
			values.append(c._request(engine, SimpleNamespace(width=10, height=10), "location"))
		except Exception as error:
			errors.append(error)
		finally:
			finished.set()

	worker = Thread(target=run, daemon=True)
	worker.start()
	try:
		assert started.wait(1)
		if change == "foreground":
			m.user32.GetForegroundWindow.return_value = 2
		else:
			original = m.user32.GetWindowRect.side_effect

			def moved(window, pointer):
				original(window, pointer)
				pointer._obj.left += 20
				return True

			m.user32.GetWindowRect.side_effect = moved
		if enabled:
			assert finished.wait(1), "Window change waited for the model or UI callback"
			assert len(errors) == 1 and isinstance(errors[0], m.CaptureWindowChangedError)
			assert not values
			assert c._requestEvent.is_set()
			assert not c._regionValid
		else:
			assert not finished.wait(0.15)
			release.set()
			for callback, value in queued:
				callback(value)
			assert finished.wait(1)
			assert not errors
			assert values[0].text == "result"
	finally:
		release.set()
		c.stop(False)
		worker.join(2)
