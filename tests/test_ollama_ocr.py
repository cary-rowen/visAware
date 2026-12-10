import json
import sys
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

from tests import test_engine_settings
from tests.test_kimi_image_describer import _load_module
from tests.test_request_log_redaction import load_recog_handler_module

framework = test_engine_settings.framework


@pytest.fixture
def ollama(framework):
	with patch.dict(sys.modules), patch("builtins._", lambda text: text, create=True):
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
			"ui",
		}
		for name in tuple(sys.modules):
			if name.split(".", 1)[0] in stubRoots:
				del sys.modules[name]
		load_recog_handler_module()
		sys.modules["logHandler"].log.debug = lambda *args, **kwargs: None
		sys.modules["ui"] = ModuleType("ui")
		sys.modules["config"] = framework.config
		sys.modules["addon.globalPlugins.visAware.engineSettings"] = framework.settings
		sys.modules["addon.globalPlugins.visAware.abstractEngine"] = framework.core
		contentRecog = sys.modules["contentRecog"]
		contentRecog.SimpleTextResult = lambda text: SimpleNamespace(text=text)
		contentRecog.LinesWordsResult = lambda data, imageInfo: SimpleNamespace(
			data=data,
			imageInfo=imageInfo,
		)
		prefix = "addon.globalPlugins.visAware"
		for name in (
			"exceptions",
			"network",
			"recogHistory",
			"recogHandler",
			"_modelSettings",
			"_ollamaClient",
			"_ollamaEngine",
			"contentRecognizers.ollamaOCR",
		):
			module = _load_module(
				f"{prefix}.{name}",
				f"addon/globalPlugins/visAware/{name.replace('.', '/')}.py",
			)
			parent, _, child = f"{prefix}.{name}".rpartition(".")
			setattr(sys.modules[parent], child, module)
		handler = sys.modules[f"{prefix}.recogHandler"]
		handler.config.conf = {"visAwareGeneral": {"verboseDebugLogging": False}}
		handler.wx.CallAfter = lambda callback, *args: callback(*args)
		module = sys.modules[f"{prefix}.contentRecognizers.ollamaOCR"]
		engine = object.__new__(module.CustomContentRecognizer)
		engine.model = "custom-ocr"
		engine.originalImage = object()
		engine._prepareImageContent = lambda *_args: b"aW1hZ2U="
		yield SimpleNamespace(module=module, handler=handler, engine=engine)


def responseFor(text):
	response = requests.Response()
	response.status_code = 200
	response._content = json.dumps({"response": text, "done": True}).encode()
	response._content_consumed = True
	return response


@pytest.mark.parametrize("model", ["glm-ocr:latest", "gemma4:latest", "my-renamed-model"])
def test_default_single_press_returns_text_document_for_any_model(ollama, monkeypatch, model):
	f = ollama
	f.engine.model = model
	text = "First line\nSecond line\nThird line\nFourth line\nFifth line"

	def respond(**kwargs):
		# Settings changed during inference must not change the response format.
		f.engine.outputContent = "coordinates"
		return responseFor(text)

	transport = Mock(side_effect=respond)
	monkeypatch.setattr(requests, "request", transport)
	request = f.handler.RecognitionRequest(textResult=False, streamResult=False)
	results = []
	f.engine._runRecognition(object(), object(), results.append, Event(), request)
	payload = transport.call_args.kwargs["json"]
	assert "format" not in payload
	assert payload["prompt"] == f.module.DEFAULT_OLLAMA_OCR_PROMPT
	assert payload["model"] == model
	assert payload["stream"] is False
	assert results[0].text == text
	assert results[0].forceVirtualDocument
	assert not hasattr(results[0], "data")
	assert request.textResult is False
	history = f.handler.recogHistory.getAttachedEntry(results[0])
	assert history.response["response"] == text
	f.handler.recogHistory.addEntry(history, result=results[0])
	assert f.handler.recogHistory.getPreviousResult()["forceVirtualDocument"]
	transport.assert_called_once()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("outputContent", ["text", "coordinates"])
def test_double_press_preserves_custom_prompt_and_streaming(ollama, monkeypatch, streaming, outputContent):
	f = ollama
	f.engine.outputContent = outputContent
	f.engine.prompt = "Read the heading."
	response = responseFor("Heading")
	response.iter_lines = lambda: iter([b'{"response":"Heading","done":false}', b'{"done":true}'])
	monkeypatch.setattr(requests, "request", lambda **kwargs: response)
	request = f.handler.RecognitionRequest(textResult=True, streamResult=streaming)
	params = f.engine._buildRequestParams(b"aW1hZ2U=", request)
	assert params["json"]["prompt"] == "Read the heading."
	assert params["json"]["stream"] is streaming
	assert "format" not in params["json"]
	results = []
	f.engine._runRecognition(object(), object(), results.append, Event(), request)
	assert results[-1].text == "Heading"
	assert not getattr(results[-1], "forceVirtualDocument", False)
	if streaming:
		assert isinstance(results[0], f.handler.StreamText)
		assert isinstance(results[-1], f.handler.StreamFinished)


@pytest.mark.parametrize("model", ["glm-ocr:latest", "my-renamed-model"])
def test_coordinate_mode_uses_requested_format_for_any_model(ollama, monkeypatch, model):
	f = ollama
	f.engine.model = model
	f.engine.outputContent = "coordinates"
	f.engine._uploadedImageSize = (800, 600)
	text = json.dumps({"lines": [{"words": [{"text": "Hello", "box2d": [100, 200, 300, 500]}]}]})

	def respond(**kwargs):
		f.engine.outputContent = "text"
		return responseFor(text)

	transport = Mock(side_effect=respond)
	monkeypatch.setattr(requests, "request", transport)
	results = []
	f.engine._runRecognition(
		object(),
		object(),
		results.append,
		Event(),
		f.handler.RecognitionRequest(False, False),
	)
	assert transport.call_args.kwargs["json"]["format"] == f.module.OLLAMA_OCR_RESULT_SCHEMA
	assert results[0].data == [[{"text": "Hello", "x": 160, "y": 60, "width": 240, "height": 120}]]
	assert not getattr(results[0], "forceVirtualDocument", False)


def test_output_content_setting_defaults_and_persists(ollama):
	f = ollama
	engine = f.engine
	conf = {}
	f.handler.config.conf[engine.configSectionName] = {engine.name: conf}
	engine.loadSettings()
	assert engine.outputContent == "text"
	setting = next(s for s in engine.supportedSettings if s.name == "outputContent")
	choices = getattr(engine, setting.optionsPropertyName)
	assert [(choice.id, choice.displayName) for choice in choices.values()] == [
		("text", "Text"),
		("coordinates", "Text and coordinates"),
	]
	engine.outputContent = "coordinates"
	engine.saveSettings()
	assert conf["outputContent"] == "coordinates"
	engine.outputContent = "text"
	engine.loadSettings(onlyChanged=True)
	assert engine.outputContent == "coordinates"
	conf["outputContent"] = "invalid"
	engine.loadSettings()
	assert engine.outputContent == "text"


@pytest.mark.parametrize("streaming", [False, True])
def test_manual_cancellation_prevents_timeout_retries(ollama, monkeypatch, streaming):
	f = ollama
	event = Event()

	def cancelledRequest(**kwargs):
		event.set()
		raise requests.exceptions.ReadTimeout("inference timed out")

	transport = Mock(side_effect=cancelledRequest)
	monkeypatch.setattr(requests, "request", transport)
	results = []
	with pytest.raises(f.handler.CancellationError):
		f.engine._runRecognition(
			object(),
			object(),
			results.append,
			event,
			f.handler.RecognitionRequest(streaming, streaming),
		)
	transport.assert_called_once()
	assert not results
