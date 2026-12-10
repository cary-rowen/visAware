from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


def loadVivoModule():
	package = "addon.globalPlugins.visAware"
	stubs = {}
	for name in (
		"addon",
		"addon.globalPlugins",
		package,
		"addonHandler",
		"logHandler",
		f"{package}.imageDescribers",
		f"{package}.contentRecognizers",
		f"{package}.network",
		f"{package}.conversation",
		f"{package}.recogHandler",
		f"{package}.vivoAuth",
		f"{package}.engineSettings",
		f"{package}.contentRecognizers._vivo_auth",
		f"{package}.imageDescribers._prompts",
	):
		stubs[name] = ModuleType(name)
		stubs[name].__path__ = []
	stubs["addonHandler"].initTranslation = lambda: None
	stubs["logHandler"].log = logging.getLogger("vivoTest")
	stubs[f"{package}.conversation"].QuestionStreamEvent = object
	stubs[f"{package}.recogHandler"].BaseDescriber = object
	stubs[f"{package}.recogHandler"].RecognitionRequest = SimpleNamespace
	stubs[f"{package}.vivoAuth"].getNvdacnCredentials = lambda: ("user", "password")
	stubs[f"{package}.vivoAuth"].genSignHeaders = lambda *_args: {}
	for name in (
		"BooleanEngineSetting",
		"ChoiceEngineSetting",
		"TextInputEngineSetting",
		"NumericEngineSetting",
	):
		setattr(stubs[f"{package}.engineSettings"], name, object)
	stubs[f"{package}.imageDescribers._prompts"].DEFAULT_IMAGE_DESCRIPTION_PROMPT = "Describe this image"
	with patch.dict(sys.modules, stubs):
		for name in ("exceptions", "vivoCompletions", "imageDescribers.vivoBlueLLM"):
			path = (
				Path(__file__).resolve().parents[1]
				/ "addon/globalPlugins/visAware"
				/ (name.replace(".", "/") + ".py")
			)
			spec = importlib.util.spec_from_file_location(f"{package}.{name}", path)
			module = importlib.util.module_from_spec(spec)
			module._ = lambda text: text
			sys.modules[spec.name] = module
			spec.loader.exec_module(module)
	return module


class VivoBlueLLMTestCase(unittest.TestCase):
	def setUp(self):
		self.module = loadVivoModule()
		self.engine = self.module.CustomContentRecognizer()

	def test_non_streaming_text_wrappers_and_direct_model_json(self):
		text = '{"found":true,"top":700,"languageTops":{"zh":700}}'
		for content in (
			text,
			json.dumps(text),
			[{"text": text}],
			json.dumps([{"text": text}]),
			[{"text": text[:10]}, {"text": text[10:]}],
		):
			for response in (
				{"code": 0, "data": {"content": content}},
				{"code": 0, "data": {"reply": content}},
				{"code": 0, "message": content},
			):
				self.assertFalse(self.engine.processApiResult(json.dumps(response).encode()))
				self.assertEqual(text, self.engine.extractText(response))
		self.assertEqual(
			"An ordinary description.",
			self.engine.extractText({"data": {"content": "An ordinary description."}}),
		)
		self.assertEqual(
			{"found": False},
			json.loads(self.engine.extractText({"data": {"content": {"found": False}}})),
		)

	def test_model_json_fields_survive_direct_and_wrapped_responses(self):
		for body in (
			{"text": "Exit", "translation": "Sortie"},
			{"text": "", "translation": "Sortie"},
			{"content": "Hello", "language": "en"},
			{"text": "Exit"},
			{"text": None},
			{"content": "Hello"},
			[{"text": "Exit", "translation": "Sortie"}],
			[{"text": "Exit"}, {"language": "en"}],
			["Exit", "Sortie"],
		):
			text = json.dumps(body, ensure_ascii=False, indent=2)
			for content in (body, text, [{"text": text}], json.dumps([{"text": text}])):
				with self.subTest(body=body, content=content):
					response = {"code": 0, "data": {"content": content}}
					self.assertFalse(self.engine.processApiResult(json.dumps(response).encode()))
					result = self.engine.extractText(response)
					self.assertEqual(body, json.loads(result))
					if content is not body:
						self.assertEqual(text, result)

	def test_invalid_or_empty_provider_response_is_reported(self):
		for payload in (b"[]", b"null", b"invalid"):
			with self.assertRaises(self.module.ApiError):
				self.engine.processApiResult(payload)
		for content in (" ", [], [{"text": ""}], json.dumps([{"text": ""}])):
			self.assertEqual(
				"Server returned a successful but empty response.",
				self.engine.processApiResult(json.dumps({"code": 0, "data": {"content": content}}).encode()),
			)
		self.assertIn("denied", self.engine.processApiResult(b'{"code":1,"msg":"denied"}'))

	def test_request_local_non_streaming_does_not_change_other_requests(self):
		self.engine.useStreaming = True
		standard = SimpleNamespace(streamResult=False)
		stream = SimpleNamespace(streamResult=True)
		standardParams = self.engine._buildRequestParamsFromMessages([], standard)
		streamParams = self.engine._buildRequestParamsFromMessages([], stream)
		self.assertIn("/vivogpt/completions?", standardParams["url"])
		self.assertIn("/vivogpt/completions/stream?", streamParams["url"])
		self.assertTrue(self.engine.useStreaming)
		self.assertEqual(
			"Hello",
			self.engine.processStreamChunk(b'data: {"code":0,"type":"text","message":"Hello"}', stream),
		)
		self.assertIsNone(
			self.engine.processStreamChunk(b'data: {"code":0,"type":"thinking","message":"hidden"}', stream),
		)
		self.assertEqual("Hello", self.engine.extractText({"streamed_text": "Hello"}))


if __name__ == "__main__":
	unittest.main()
