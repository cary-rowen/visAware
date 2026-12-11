from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import importlib
import sys
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tests import test_engine_settings
from tests.test_engine_settings import Button

framework = test_engine_settings.framework


@pytest.fixture
def decisions(framework, monkeypatch):
	with patch.dict(sys.modules):
		prefix = test_engine_settings.PACKAGE
		# The public contract and protocol must work without NVDA windows or recognition controllers.
		with monkeypatch.context() as blocked:
			blocked.setitem(sys.modules, "wx", None)
			blocked.setitem(sys.modules, "gui", None)
			api = importlib.import_module(f"{prefix}.decision")
			gemini = importlib.import_module(f"{prefix}.decision.gemini")
		gemini.log = Mock()
		engineModule = importlib.import_module(f"{prefix}.decision.engines.gemini")
		engineModule.log = Mock()
		storedKeys = {"": ""}

		def protectKey(value):
			if not value:
				return ""
			token = f"protected-{len(storedKeys)}"
			storedKeys[token] = value
			return token

		def unprotectKey(value):
			try:
				return storedKeys[value]
			except KeyError:
				raise engineModule.SecureStorageError("Unreadable test key") from None

		monkeypatch.setattr(engineModule, "protectString", protectKey)
		monkeypatch.setattr(engineModule, "unprotectString", unprotectKey)
		handler = importlib.import_module(f"{prefix}.decision.engine").DecisionHandler
		exceptions = importlib.import_module(f"{prefix}.exceptions")
		factory = importlib.import_module(f"{prefix}.decision.client").createDecisionClient
		messages = []
		monkeypatch.setitem(sys.modules, "ui", SimpleNamespace(message=messages.append))
		settings = importlib.import_module(f"{prefix}.decision.settings")
		framework.config.conf = {"visAwareDecision": {"engine": "gemini", "gemini": {"encryptedApiKey": ""}}}
		framework.config.post_configProfileSwitch = SimpleNamespace(unregister=Mock())
		yield SimpleNamespace(
			api=api,
			gemini=gemini,
			engineModule=engineModule,
			handler=handler,
			errors=exceptions,
			factory=factory,
			settings=settings,
			framework=framework,
			messages=messages,
		)


def responseData():
	return {
		"answers": {
			"visible": {"type": "noul", "noul": 0.03, "confidence": 0.97},
			"route": {
				"type": "choice",
				"choice": "other",
				"probabilities": {"ocr": 0.1, "other": 0.9},
				"confidence": 0.9,
			},
			"quality": {
				"type": "score",
				"score": 1.12,
				"confidence": 0.83,
				"legend": {"0": "Unreadable", "1": "Partial", "2": "Clear"},
				"probabilities": {"0": 0.03, "1": 0.83, "2": 0.15},
			},
		},
		"usage": {
			"total_input_tokens": 120,
			"input_tokens_by_modality": [
				{"modality": "text", "tokens": 20},
				{"modality": "image", "tokens": 100},
			],
			"total_output_tokens": 0,
			"total_tokens": 120,
		},
	}


def makeRequest(api):
	return api.DecisionRequest(
		["OCR context", api.DecisionImage(b"image bytes", "image/png")],
		{
			"visible": api.YesNoQuestion("Is the entire text visible?"),
			"route": api.ChoiceQuestion("Which route fits?", {"ocr": "Read text", "other": "No route fits"}),
			"quality": api.ScoreQuestion("How legible is the image?", ["Unreadable", "Partial", "Clear"]),
		},
	)


def fakeTransport(data=None):
	response = Mock()
	response.json.return_value = responseData() if data is None else data
	return SimpleNamespace(sendRequest=Mock(return_value=response)), response


def test_official_wire_contract_preserves_probabilities_and_snapshots(decisions):
	d = decisions
	criteria = {"ocr": "Read text", "other": "No route fits"}
	inputs = ["OCR context", d.api.DecisionImage(b"image bytes", "image/png", "ultra_high")]
	questions = dict(makeRequest(d.api).questions)
	questions["route"] = d.api.ChoiceQuestion("Which route fits?", criteria)
	request = d.api.DecisionRequest(inputs, questions)
	criteria.clear()
	inputs.clear()
	questions.clear()
	transport, response = fakeTransport()
	result = d.gemini.GeminiDecisionClient(" secret ", transport=transport).evaluate(request, timeout=3)
	args, params = transport.sendRequest.call_args
	assert args == ("POST", "https://generativelanguage.googleapis.com/v1beta/decisions")
	assert params["headers"]["x-goog-api-key"] == "secret"
	assert params["retry"] is False
	assert 0 < params["timeout"] <= 3
	assert params["json"] == {
		"model": "gemini-decision-1",
		"input": [
			{"type": "text", "text": "OCR context"},
			{
				"type": "image",
				"data": "aW1hZ2UgYnl0ZXM=",
				"mime_type": "image/png",
				"resolution": "ultra_high",
			},
		],
		"questions": {
			"visible": {"type": "noul", "instructions": "Is the entire text visible?"},
			"route": {
				"type": "choice",
				"instructions": "Which route fits?",
				"criteria": {"ocr": "Read text", "other": "No route fits"},
			},
			"quality": {
				"type": "score",
				"instructions": "How legible is the image?",
				"criteria": ["Unreadable", "Partial", "Clear"],
			},
		},
	}
	assert result.answers["visible"].probabilityYes == 0.03
	assert result.answers["visible"].confidence == 0.97
	assert result.answers["route"].choice == "other"
	assert result.answers["quality"].score == 1.12
	assert result.answers["quality"].legend["2"] == "Clear"
	assert result.usage.inputTokens == 120
	assert result.usage.inputTokensByModality == {"text": 20, "image": 100}
	with pytest.raises(TypeError):
		result.answers["route"].probabilities["ocr"] = 1
	response.close.assert_called_once()
	assert "secret" not in str(d.gemini.log.mock_calls)
	assert "OCR context" not in str(d.gemini.log.mock_calls)


@pytest.mark.parametrize("case", ["question_id", "single_choice", "empty_image", "score_string"])
def test_invalid_requests_never_reach_transport(decisions, case):
	d = decisions
	transport, _response = fakeTransport()
	client = d.gemini.GeminiDecisionClient("key", transport=transport)
	with pytest.raises(ValueError):
		if case == "question_id":
			request = d.api.DecisionRequest("text", {"bad id": d.api.YesNoQuestion("Visible?")})
		elif case == "single_choice":
			request = d.api.DecisionRequest(
				"text",
				{"q": d.api.ChoiceQuestion("Route?", {"only": "Only option"})},
			)
		elif case == "empty_image":
			request = d.api.DecisionRequest(
				[d.api.DecisionImage(b"", "image/png")],
				{"q": d.api.YesNoQuestion("Visible?")},
			)
		else:
			request = d.api.DecisionRequest("text", {"q": d.api.ScoreQuestion("Quality?", "low")})
		client.evaluate(request, timeout=3)
	transport.sendRequest.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "type", "nan", "choice", "legend", "usage", "json"])
def test_invalid_responses_are_errors_not_negative_decisions(decisions, case):
	d = decisions
	data = responseData()
	if case == "missing":
		del data["answers"]["visible"]
	elif case == "type":
		data["answers"]["visible"]["type"] = "choice"
	elif case == "nan":
		data["answers"]["visible"]["noul"] = float("nan")
	elif case == "choice":
		data["answers"]["route"]["choice"] = "invented"
	elif case == "legend":
		data["answers"]["quality"]["legend"]["2"] = "Reversed meaning"
	elif case == "usage":
		data["usage"]["total_input_tokens"] = -1
	transport, response = fakeTransport(data)
	if case == "json":
		response.json.side_effect = ValueError("private response body")
	with pytest.raises(d.errors.ApiError, match="invalid response") as caught:
		d.gemini.GeminiDecisionClient("key", transport=transport).evaluate(makeRequest(d.api), timeout=3)
	assert "private" not in str(caught.value)
	response.close.assert_called_once()


def test_concurrent_call_cancellation_does_not_cancel_other_consumer(decisions):
	d = decisions
	barrier, cancelled = Barrier(2), Event()
	responses = []

	def send(*args, **params):
		barrier.wait(timeout=5)
		if params["json"]["input"][0]["text"] == "obsolete frame":
			cancelled.set()
		response = Mock()
		response.json.return_value = responseData()
		responses.append(response)
		return response

	def checkCancelled():
		if cancelled.is_set():
			raise d.errors.CancellationError("cancelled")

	client = d.gemini.GeminiDecisionClient("key", transport=SimpleNamespace(sendRequest=send))
	oldRequest = d.api.DecisionRequest("obsolete frame", makeRequest(d.api).questions)
	with ThreadPoolExecutor(max_workers=2) as pool:
		old = pool.submit(client.evaluate, oldRequest, timeout=10, cancelCheck=checkCancelled)
		current = pool.submit(client.evaluate, makeRequest(d.api), timeout=10)
		with pytest.raises(d.errors.CancellationError):
			old.result(timeout=5)
		assert current.result(timeout=5).answers["route"].choice == "other"
	assert all(response.close.call_count == 1 for response in responses)


def test_total_deadline_rejects_late_result_and_http_errors_propagate(decisions, monkeypatch):
	d = decisions
	clock = [0]
	monkeypatch.setattr(d.gemini.time, "monotonic", lambda: clock[0])
	transport, response = fakeTransport()

	def lateResponse(*args, **kwargs):
		clock[0] = 5
		return response

	transport.sendRequest.side_effect = lateResponse
	client = d.gemini.GeminiDecisionClient("key", transport=transport)
	with pytest.raises(d.errors.NetworkError, match="timed out"):
		client.evaluate(makeRequest(d.api), timeout=2)
	response.json.assert_not_called()
	response.close.assert_called_once()
	for code in (400, 429):
		error = d.errors.ApiError("blocked or rate limited", errorCode=code)
		transport.sendRequest.side_effect = error
		with pytest.raises(d.errors.ApiError) as caught:
			client.evaluate(makeRequest(d.api), timeout=2)
		assert caught.value is error
		assert transport.sendRequest.call_args.kwargs["retry"] is False


def test_key_storage_preserves_existing_value_on_failure_and_explicitly_clears(decisions, monkeypatch):
	d = decisions
	engine = d.engineModule.DecisionEngine()
	conf = d.framework.config.conf["visAwareDecision"]["gemini"]
	engine.apiKey = "test key"
	engine.saveSettings()
	assert set(conf) == {"encryptedApiKey"}
	assert conf["encryptedApiKey"] and conf["encryptedApiKey"] != "test key"
	engine.loadSettings()
	assert engine.apiKey == "test key"
	assert set(engine.getConfigSpec()) == {"encryptedApiKey"}
	original = dict(conf)
	engine.apiKey = "replacement"
	with monkeypatch.context() as broken:
		broken.setattr(
			d.engineModule,
			"protectString",
			Mock(side_effect=d.engineModule.SecureStorageError("failed")),
		)
		with pytest.raises(d.errors.AuthenticationError):
			engine.saveSettings()
		broken.setattr(
			d.framework.ui.AbstractEngineSettingsPanel,
			"onSave",
			lambda panel: engine.saveSettings(),
		)
		panel = object.__new__(d.settings.DecisionPanel)
		with pytest.raises(ValueError, match="securely"):
			panel.onSave()
		assert d.messages == ["Could not save the Decision API key securely."]
	assert conf == original
	conf["encryptedApiKey"] = "unreadable encrypted data"
	engine.loadSettings()
	engine.saveSettings()
	assert conf["encryptedApiKey"] == "unreadable encrypted data"
	with pytest.raises(d.errors.AuthenticationError, match="enter it again"):
		engine.createClient()
	engine.apiKey = ""
	engine.saveSettings()
	assert conf == {"encryptedApiKey": ""}


def test_factory_profile_switch_and_shutdown_invalidate_clients(decisions, monkeypatch):
	d = decisions
	with pytest.raises(d.errors.ApiError):
		d.factory()
	engine = d.engineModule.DecisionEngine()
	engine.apiKey = "key"
	engine.saveSettings()
	d.handler.currentEngine = engine
	d.handler.isInitialized = True
	monkeypatch.setattr(d.handler, "getEngineList", lambda: [("gemini", "Gemini")])
	transport, _response = fakeTransport()
	monkeypatch.setattr(d.gemini.network, "sendRequest", transport.sendRequest)
	oldClient = d.factory()
	d.handler.handlePostConfigProfileSwitch()
	with pytest.raises(d.errors.CancellationError):
		oldClient.evaluate(makeRequest(d.api), timeout=2)
	client = d.factory()
	assert client.evaluate(makeRequest(d.api), timeout=2).usage.inputTokens == 120
	# A settings editor can own an engine separate from the handler's current engine.
	editorEngine = d.engineModule.DecisionEngine()
	editorEngine.apiKey = "editor key"
	editorClient = editorEngine.createClient()
	d.handler.terminate()
	for candidate in (client, editorClient):
		with pytest.raises(d.errors.CancellationError):
			candidate.evaluate(makeRequest(d.api), timeout=2)
	assert transport.sendRequest.call_count == 1
	with pytest.raises(d.errors.ApiError):
		d.factory()


@pytest.mark.parametrize("editKey", [False, True])
def test_connection_test_uses_worker_and_discards_obsolete_result(decisions, monkeypatch, editKey):
	d = decisions
	engine = d.engineModule.DecisionEngine()
	engine.apiKey = "key"
	data = responseData()
	data["answers"] = {"connection": deepcopy(data["answers"]["visible"])}
	transport, _response = fakeTransport(data)
	monkeypatch.setattr(d.gemini.network, "sendRequest", transport.sendRequest)
	parent = SimpleNamespace(
		isEditingEngine=lambda candidate: candidate is engine,
		updateDriverSettings=lambda: None,
	)
	button = Button(parent)
	d.settings.testConnection(engine, button)
	transport.sendRequest.assert_not_called()
	assert not button.enabled
	d.framework.threads.pop()()
	assert not d.messages
	if editKey:
		engine.apiKey = "changed"
	d.framework.callbacks.pop()()
	assert button.enabled
	assert d.messages == ([] if editKey else ["Decision service connection succeeded."])
	assert transport.sendRequest.call_args.kwargs["json"]["input"] == [
		{"type": "text", "text": "Vis Aware connection test."},
	]
