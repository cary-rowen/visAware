from __future__ import annotations

import base64
import builtins
import hashlib
import importlib
import json
from pathlib import Path
import secrets
import sys
import time
import types
from types import SimpleNamespace
from urllib.error import HTTPError as UrlHTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest
import requests

PACKAGE = "visAwareChatGPTTest"
ROOT = Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "visAware"
PLAN_SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PUBLIC_EXPONENT = 65537


def _encode(value: bytes) -> str:
	return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _isProbablePrime(value: int) -> bool:
	if any(value % prime == 0 for prime in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)):
		return False
	remainder, power = value - 1, 0
	while remainder % 2 == 0:
		remainder //= 2
		power += 1
	for _index in range(12):
		result = pow(secrets.randbelow(value - 3) + 2, remainder, value)
		if result in (1, value - 1):
			continue
		for _round in range(power - 1):
			result = pow(result, 2, value)
			if result == value - 1:
				break
		else:
			return False
	return True


@pytest.fixture(scope="module")
def rsaKey():
	def makePrime() -> int:
		while True:
			value = secrets.randbits(1024) | (3 << 1022) | 1
			if value % PUBLIC_EXPONENT != 1 and _isProbablePrime(value):
				return value

	p, q = makePrime(), makePrime()
	return SimpleNamespace(n=p * q, d=pow(PUBLIC_EXPONENT, -1, (p - 1) * (q - 1)))


class _File:
	def __init__(self, path: str) -> None:
		self.path = Path(path)

	def __enter__(self):
		return self

	def __exit__(self, *args) -> None:
		pass

	def write(self, value: bytes) -> int:
		return self.path.write_bytes(value)


class _Response:
	def __init__(self, payload=None, status: int = 200, headers: dict | None = None) -> None:
		self.payload = payload
		self.status_code = status
		self.headers = headers or {}
		self.reason = "reason"
		self.text = json.dumps(payload)

	def json(self):
		if self.payload is None:
			raise ValueError("No JSON")
		return self.payload


@pytest.fixture
def chatgpt(monkeypatch, tmp_path):
	monkeypatch.setattr(builtins, "_", lambda value: value, raising=False)
	logs: list[str] = []

	def record(message="", *args, **kwargs) -> None:
		logs.append(str(message))

	stubs = {
		"addonHandler": {"initTranslation": lambda: None},
		"config": {"conf": {"visAwareGeneral": {"verboseDebugLogging": False}}},
		"fileUtils": {"FaultTolerantFile": _File},
		"logHandler": {
			"log": SimpleNamespace(
				debug=record,
				debugWarning=record,
				error=record,
				info=record,
				warning=record,
			),
		},
		"NVDAState": {
			"shouldWriteToDisk": lambda: True,
			"WritePaths": SimpleNamespace(configDir=str(tmp_path)),
		},
		"PIL": {"Image": SimpleNamespace(Image=object)},
	}
	for name, attributes in stubs.items():
		module = types.ModuleType(name)
		module.__dict__.update(attributes)
		monkeypatch.setitem(sys.modules, name, module)
	for suffix in ("", ".agent", ".contentRecognizers", ".imageDescribers"):
		package = types.ModuleType(PACKAGE + suffix)
		package.__path__ = [str(ROOT.joinpath(*suffix.split(".")))]  # type: ignore[attr-defined]
		monkeypatch.setitem(sys.modules, PACKAGE + suffix, package)
	auth = importlib.import_module(f"{PACKAGE}._chatgptAuth")
	client = importlib.import_module(f"{PACKAGE}._chatgptClient")
	network = importlib.import_module(f"{PACKAGE}.network")
	exceptions = importlib.import_module(f"{PACKAGE}.exceptions")
	monkeypatch.setattr(auth, "protectString", lambda value: _encode(value.encode()))
	monkeypatch.setattr(
		auth,
		"unprotectString",
		lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode(),
	)
	monkeypatch.setattr(auth, "PREFERRED_CALLBACK_PORT", 0)
	yield SimpleNamespace(
		auth=auth,
		client=client,
		network=network,
		exceptions=exceptions,
		logs=logs,
		storePath=tmp_path / auth.STORE_FILE_NAME,
	)
	for name in [name for name in sys.modules if name.startswith(f"{PACKAGE}.")]:
		sys.modules.pop(name, None)


class _Server:
	"""Acts as both the browser and OpenAI's authorization server."""

	def __init__(self, modules, rsaKey, monkeypatch) -> None:
		self.auth = modules.auth
		self.network = modules.network
		self.key = rsaKey
		self.clientId = "oaiapp_first"
		self.subject = "subject-1"
		self.scope = PLAN_SCOPES
		self.callback: dict = {}
		self.claims: dict = {}
		self.breakSignature = False
		self.authorizations: list[dict[str, str]] = []
		self.tokenRequests: list[dict[str, str]] = []
		self.tokenErrors: list[tuple[int, dict]] = []
		self.revocations: list[dict[str, str]] = []
		self.revocationStatus = 200
		monkeypatch.setattr(modules.network, "sendRequest", self.sendRequest)

	def openBrowser(self, url: str) -> None:
		params = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
		self.authorizations.append(params)
		with pytest.raises(UrlHTTPError) as error:
			self._get(params["redirect_uri"], {"code": "attacker", "state": "wrong"})
		assert error.value.code == 400
		query = {"code": "code-1", "state": params["state"], "client_id": self.clientId}
		query.update(self.callback)
		self._get(params["redirect_uri"], {key: value for key, value in query.items() if value is not None})

	@staticmethod
	def _get(uri: str, query: dict[str, str]) -> None:
		# Serve the request from another thread because signIn has not started waiting yet.
		import threading

		result: list[BaseException | None] = []

		def request() -> None:
			try:
				with urlopen(f"{uri}?{urlencode(query)}", timeout=5) as response:
					response.read()
				result.append(None)
			except BaseException as e:
				result.append(e)

		thread = threading.Thread(target=request, daemon=True)
		thread.start()
		_Server.pump(thread)
		if result[0] is not None:
			raise result[0]

	@staticmethod
	def pump(thread) -> None:
		while thread.is_alive():
			_Server.current.handle_request()

	def _raise(self, status: int, payload: dict) -> None:
		response = _Response(payload, status)
		try:
			raise requests.exceptions.HTTPError(response=response)
		except requests.exceptions.HTTPError as e:
			self.network._handleHttpError(e)

	def sendRequest(self, method: str, url: str, **kwargs):
		if url == self.auth.JWKS_URL:
			size = (self.key.n.bit_length() + 7) // 8
			return _Response(
				{
					"keys": [
						{
							"kid": "key-1",
							"kty": "RSA",
							"use": "sig",
							"n": _encode(self.key.n.to_bytes(size, "big")),
							"e": _encode(PUBLIC_EXPONENT.to_bytes(3, "big")),
						},
					],
				},
			)
		if url == self.auth.REVOKE_URL:
			self.revocations.append(kwargs["data"])
			if self.revocationStatus != 200:
				self._raise(self.revocationStatus, {})
			return _Response(None)
		assert url == self.auth.TOKEN_URL
		# These credentials are single-use.
		assert kwargs["retry"] is False
		self.tokenRequests.append(kwargs["data"])
		if self.tokenErrors:
			self._raise(*self.tokenErrors.pop(0))
		number = len(self.tokenRequests)
		tokens = {
			"access_token": f"access-{number}",
			"refresh_token": f"refresh-{number}",
			"expires_in": 3600,
			"scope": self.scope,
		}
		if kwargs["data"]["grant_type"] == "authorization_code":
			tokens["id_token"] = self.makeIdToken(kwargs["data"]["client_id"])
		return _Response(tokens)

	def makeIdToken(self, clientId: str) -> str:
		now = int(time.time())
		claims = {
			"iss": self.auth.ISSUER,
			"aud": clientId,
			"sub": self.subject,
			"email": "user@example.com",
			"nonce": self.authorizations[-1]["nonce"],
			"iat": now,
			"exp": now + 3600,
			**self.claims,
		}
		signingInput = ".".join(
			_encode(json.dumps(part).encode()) for part in ({"alg": "RS256", "kid": "key-1"}, claims)
		)
		size = (self.key.n.bit_length() + 7) // 8
		digest = self.auth._SHA256_DIGEST_INFO + hashlib.sha256(signingInput.encode()).digest()
		message = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
		signature = pow(int.from_bytes(message, "big"), self.key.d, self.key.n).to_bytes(size, "big")
		if self.breakSignature:
			signature = signature[:-1] + bytes([signature[-1] ^ 1])
		return f"{signingInput}.{_encode(signature)}"

	def signIn(self, **kwargs):
		return self.auth.signIn(openBrowser=self.openBrowser, **kwargs)


@pytest.fixture
def server(chatgpt, rsaKey, monkeypatch):
	startCallbackServer = chatgpt.auth._startCallbackServer

	def start(state: str):
		_Server.current = startCallbackServer(state)
		_Server.current.timeout = 0.05
		return _Server.current

	monkeypatch.setattr(chatgpt.auth, "_startCallbackServer", start)
	return _Server(chatgpt, rsaKey, monkeypatch)


def _currentRecord(auth) -> dict:
	store = auth._loadStore()
	return store["accounts"][store["current"]]


def _expireAccessToken(auth) -> None:
	store = auth._loadStore()
	store["accounts"][store["current"]]["expiresAt"] = 0
	auth._saveStore(store)


def _expireSignIn(auth) -> None:
	"""Leaves the account as a rejected refresh token does."""
	store = auth._loadStore()
	record = store["accounts"][store["current"]]
	for field in ("accessToken", "refreshToken", "expiresAt"):
		record.pop(field)
	record["expired"] = True
	auth._saveStore(store)


def test_first_sign_in_registers_client_and_saves_verified_account(chatgpt, server):
	account = server.signIn()

	request = server.authorizations[0]
	assert request["client_id"] == "dynamic_agent_client"
	assert request["agent_name_hint"] == "Vis Aware"
	assert request["ext_agent_host_id"].startswith("urn:uuid:")
	assert request["scope"] == PLAN_SCOPES
	assert request["resource"] == "https://api.openai.com/v1"
	assert request["code_challenge_method"] == "S256"
	assert urlsplit(request["redirect_uri"]).hostname == "127.0.0.1"
	assert urlsplit(request["redirect_uri"]).path == "/auth/callback"
	exchange = server.tokenRequests[0]
	assert exchange["client_id"] == "oaiapp_first"
	assert exchange["code"] == "code-1"
	assert exchange["redirect_uri"] == request["redirect_uri"]
	assert exchange["resource"] == request["resource"]
	assert _encode(hashlib.sha256(exchange["code_verifier"].encode()).digest()) == request["code_challenge"]
	assert account.clientId == "oaiapp_first"
	assert account.email == "user@example.com"
	assert account.isSignedIn
	assert chatgpt.auth.getAccount() == account
	assert chatgpt.auth.getAccessToken() == ("oaiapp_first", "access-1")
	assert chatgpt.auth.consumeWelcome() is True
	assert chatgpt.auth.consumeWelcome() is False
	logs = "\n".join(chatgpt.logs)
	assert not any(secret in logs for secret in ("code-1", "access-1", "refresh-1", "user@example.com"))


def test_signing_in_again_after_expiry_reuses_client_and_host(chatgpt, server):
	server.signIn()
	_expireSignIn(chatgpt.auth)
	assert not chatgpt.auth.getAccount().isSignedIn
	# A returning callback can omit the client ID.
	server.callback = {"client_id": None}
	account = server.signIn()

	first, returning = server.authorizations
	assert returning["client_id"] == "oaiapp_first"
	assert "agent_name_hint" not in returning
	assert "prompt" not in returning
	assert returning["login_hint"] == "user@example.com"
	assert returning["ext_agent_host_id"] == first["ext_agent_host_id"]
	assert returning["nonce"] != first["nonce"]
	assert returning["state"] != first["state"]
	assert account.clientId == "oaiapp_first"
	assert account.isSignedIn


def test_returning_sign_in_rejects_another_registration_or_identity(chatgpt, server):
	server.signIn()
	saved = chatgpt.storePath.read_bytes()

	server.callback = {"client_id": "oaiapp_other"}
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="different"):
		server.signIn()
	assert len(server.tokenRequests) == 1

	server.callback = {}
	server.subject = "subject-2"
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="different"):
		server.signIn()
	# The other account's session is not kept anywhere.
	assert server.revocations[-1]["token"] == "refresh-2"
	assert chatgpt.storePath.read_bytes() == saved


def test_expired_sign_in_can_switch_to_another_account(chatgpt, server):
	server.signIn()
	chatgpt.auth.saveModels("oaiapp_first", [("a", "Model A")])
	_expireSignIn(chatgpt.auth)
	server.callback = {"client_id": "oaiapp_other"}
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="different"):
		server.signIn()
	assert chatgpt.auth.getAccount() is None

	server.callback = {}
	server.clientId, server.subject = "oaiapp_second", "subject-2"
	account = server.signIn()
	assert server.authorizations[-1]["client_id"] == "dynamic_agent_client"
	assert account.clientId == "oaiapp_second"
	assert chatgpt.auth.getAccessToken()[0] == "oaiapp_second"
	assert chatgpt.auth.getModels() == []
	# A model list fetched for the previous account must not be saved for this one.
	chatgpt.auth.saveModels("oaiapp_first", [("a", "Model A")])
	assert chatgpt.auth.getModels() == []
	assert set(chatgpt.auth._loadStore()["accounts"]) == {"oaiapp_first", "oaiapp_second"}

	# Switching back to the first account reuses its registration instead of creating a client.
	chatgpt.auth.signOut()
	server.callback = {"client_id": "oaiapp_first"}
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="different"):
		server.signIn()
	server.callback = {}
	server.clientId, server.subject = "oaiapp_first", "subject-1"
	account = server.signIn()
	assert server.authorizations[-1]["client_id"] == "oaiapp_first"
	assert "agent_name_hint" not in server.authorizations[-1]
	assert account.clientId == "oaiapp_first" and account.isSignedIn
	assert chatgpt.auth.getModels() == [("a", "Model A")]


def test_declined_or_unregistered_sign_in_does_not_exchange_code(chatgpt, server):
	for callback in (
		{"error": "access_denied", "code": None},
		{"error": "access_denied"},
		{"client_id": None},
		{"client_id": "dynamic_agent_client"},
	):
		server.callback = callback
		with pytest.raises(chatgpt.exceptions.AuthenticationError):
			server.signIn()
	assert server.tokenRequests == []
	assert chatgpt.auth.getAccount() is None


@pytest.mark.parametrize(
	"claims",
	[
		{"iss": "https://attacker.example"},
		{"aud": "oaiapp_other"},
		{"aud": ["oaiapp_first", "oaiapp_other"]},
		{"nonce": "wrong"},
		{"exp": 1},
		{"iat": int(time.time()) + 86400},
		{"sub": ""},
		None,
	],
)
def test_invalid_id_tokens_are_not_saved(claims, chatgpt, server):
	server.claims = claims or {}
	server.breakSignature = claims is None
	with pytest.raises(chatgpt.exceptions.AuthenticationError):
		server.signIn()
	assert chatgpt.auth.getAccount() is None


def test_invalid_code_is_retried_once_with_issued_client(chatgpt, server):
	server.tokenErrors = [(400, {"error": "invalid_grant"})]
	account = server.signIn()
	assert [item["client_id"] for item in server.authorizations] == ["dynamic_agent_client", "oaiapp_first"]
	assert account.isSignedIn


def test_sign_in_without_plan_permission_keeps_only_the_registration(chatgpt, server):
	server.scope = "openid profile email"
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="not allowed"):
		server.signIn()
	assert server.revocations[-1]["token"] == "refresh-1"
	assert chatgpt.auth.getAccount() is None
	assert not chatgpt.auth._hasTokens(_currentRecord(chatgpt.auth))

	# Allowing plan usage later reuses the registration.
	server.scope = PLAN_SCOPES
	server.signIn()
	assert server.authorizations[-1]["client_id"] == "oaiapp_first"
	assert server.authorizations[-1]["prompt"] == "consent"
	_expireSignIn(chatgpt.auth)
	server.scope = "openid profile email"
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="not allowed"):
		server.signIn()
	assert chatgpt.auth.getAccount() is None

	server.scope = PLAN_SCOPES
	assert server.signIn().isSignedIn
	assert server.authorizations[-1]["prompt"] == "consent"
	assert "needsConsent" not in _currentRecord(chatgpt.auth)


def test_refresh_replaces_rotating_credentials(chatgpt, server):
	server.signIn()
	_expireAccessToken(chatgpt.auth)
	assert chatgpt.auth.getAccessToken() == ("oaiapp_first", "access-2")
	assert server.tokenRequests[-1] == {
		"grant_type": "refresh_token",
		"client_id": "oaiapp_first",
		"refresh_token": "refresh-1",
		"resource": "https://api.openai.com/v1",
	}
	record = _currentRecord(chatgpt.auth)
	assert record["refreshToken"] == "refresh-2"
	# The ID token is kept as a hint for signing in again.
	assert record["idToken"]
	assert chatgpt.auth.getAccessToken() == ("oaiapp_first", "access-2")
	assert len(server.tokenRequests) == 2


def test_only_terminal_refresh_errors_clear_credentials(chatgpt, server):
	server.signIn()
	_expireAccessToken(chatgpt.auth)
	for error in ((503, {}), (400, {"error": "invalid_request"})):
		server.tokenErrors = [error]
		with pytest.raises(chatgpt.exceptions.ApiError, match="Could not renew"):
			chatgpt.auth.getAccessToken()
		assert chatgpt.auth.getAccount().isSignedIn

	server.tokenErrors = [(400, {"error": {"code": "refresh_token_reused"}})]
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="expired"):
		chatgpt.auth.getAccessToken()
	account = chatgpt.auth.getAccount()
	assert account.clientId == "oaiapp_first" and not account.isSignedIn
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="expired"):
		chatgpt.auth.getAccessToken()


def test_renewed_credentials_stay_available_when_saving_fails(chatgpt, server, monkeypatch):
	server.signIn()
	_expireAccessToken(chatgpt.auth)

	def fail(path):
		raise OSError("Disk full")

	with monkeypatch.context() as context:
		context.setattr(chatgpt.auth, "FaultTolerantFile", fail)
		assert chatgpt.auth.getAccessToken()[1] == "access-2"
	assert chatgpt.auth.getAccessToken()[1] == "access-2"
	# Any later save writes the renewed credentials.
	chatgpt.auth.consumeWelcome()
	assert chatgpt.auth._unsavedStore is None
	assert _currentRecord(chatgpt.auth)["refreshToken"] == "refresh-2"


def test_unreadable_credentials_are_never_replaced(chatgpt, server, monkeypatch):
	server.signIn()
	saved = chatgpt.storePath.read_bytes()

	def fail(*args, **kwargs):
		raise PermissionError("Locked")

	with monkeypatch.context() as context:
		context.setattr(chatgpt.auth, "open", fail, raising=False)
		assert chatgpt.auth.getAccount() is None
		with pytest.raises(chatgpt.exceptions.AuthenticationError):
			server.signIn()
	assert chatgpt.storePath.read_bytes() == saved


@pytest.mark.parametrize("status", [200, 503])
def test_sign_out_clears_tokens_and_keeps_the_registration(status, chatgpt, server):
	server.signIn()
	chatgpt.auth.consumeWelcome()
	hostId = chatgpt.auth._loadStore()["hostId"]
	server.revocationStatus = status
	assert chatgpt.auth.signOut() is (status == 200)
	assert server.revocations[0] == {
		"token": "refresh-1",
		"token_type_hint": "refresh_token",
		"client_id": "oaiapp_first",
	}
	store = chatgpt.auth._loadStore()
	assert store["hostId"] == hostId
	assert store["welcomeShown"] is True
	assert store["current"] == "oaiapp_first"
	assert store["accounts"] == {
		"oaiapp_first": {"clientId": "oaiapp_first", "subject": "subject-1", "email": "user@example.com"},
	}
	assert chatgpt.auth.getAccount() is None
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="not signed in"):
		chatgpt.auth.checkSignedIn()
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="not signed in"):
		chatgpt.auth.getAccessToken()

	# Signing in again to the same account reuses its client ID.
	assert chatgpt.auth.getReturningEmail() == "user@example.com"
	account = server.signIn()
	returning = server.authorizations[-1]
	assert returning["client_id"] == "oaiapp_first"
	assert returning["login_hint"] == "user@example.com"
	assert "agent_name_hint" not in returning
	assert account.clientId == "oaiapp_first" and account.isSignedIn

	# The user can also choose another account, which keeps the first registration.
	chatgpt.auth.signOut()
	server.clientId, server.subject = "oaiapp_second", "subject-2"
	account = server.signIn(useAnotherAccount=True)
	request = server.authorizations[-1]
	assert request["client_id"] == "dynamic_agent_client"
	assert "login_hint" not in request
	assert account.clientId == "oaiapp_second"
	assert set(chatgpt.auth._loadStore()["accounts"]) == {"oaiapp_first", "oaiapp_second"}


def test_registration_that_openai_no_longer_accepts_is_replaced(chatgpt, server):
	server.signIn()
	chatgpt.auth.signOut()
	server.callback = {"error": "invalid_client", "code": None}
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="no longer accepts"):
		server.signIn()
	assert chatgpt.auth._loadStore()["accounts"] == {}
	assert chatgpt.auth.getReturningEmail() is None

	server.callback = {}
	server.clientId = "oaiapp_new"
	assert server.signIn().clientId == "oaiapp_new"
	assert server.authorizations[-1]["client_id"] == "dynamic_agent_client"

	# A rejected renewal shows the same problem.
	_expireAccessToken(chatgpt.auth)
	server.tokenErrors = [(401, {"error": "invalid_client"})]
	with pytest.raises(chatgpt.exceptions.AuthenticationError, match="no longer accepts"):
		chatgpt.auth.getAccessToken()
	assert chatgpt.auth.getAccount() is None
	assert chatgpt.auth._loadStore()["accounts"] == {}


def test_sign_in_can_be_cancelled(chatgpt, server):
	def cancel():
		raise chatgpt.exceptions.CancellationError("Cancelled")

	with pytest.raises(chatgpt.exceptions.CancellationError):
		chatgpt.auth.signIn(cancel, lambda url: None)
	assert chatgpt.auth.getAccount() is None


def _event(eventType: str, **values) -> bytes:
	return b"data: " + json.dumps({"type": eventType, **values}).encode()


def _message(text: str) -> dict:
	return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def test_requests_use_only_the_supported_endpoint_and_storage(chatgpt, monkeypatch):
	monkeypatch.setattr(chatgpt.client, "getAccessToken", lambda cancelCheck: ("client", "token"))
	params = chatgpt.client.buildRequestParams({"model": "m", "store": True, "stream": False}, timeout=5)
	assert params["url"] == "https://api.openai.com/v1/responses"
	assert params["headers"]["Authorization"] == "Bearer token"
	assert params["json"] == {"model": "m", "store": False, "stream": True}
	assert params["errorHandler"] is chatgpt.client.raiseForErrorResponse


@pytest.mark.parametrize("includeOutput", [True, False])
def test_stream_requires_completion_and_keeps_all_output(includeOutput, chatgpt):
	state = chatgpt.client.ResponseStreamState()
	assert state.consume(b"event: response.output_text.delta") is None
	assert state.consume(_event("response.output_text.delta", delta="Hel")) == "Hel"
	assert state.consume(_event("response.output_text.delta", delta="lo")) == "lo"
	with pytest.raises(chatgpt.exceptions.StreamIncompleteError):
		state.buildResponse()
	state.consume(_event("response.output_item.done", output_index=1, item=_message("lo")))
	state.consume(_event("response.output_item.done", output_index=0, item=_message("Hel")))
	output = [_message("Hello")] if includeOutput else []
	state.consume(_event("response.completed", response={"status": "completed", "output": output}))
	assert chatgpt.client.getResponseText(state.buildResponse()) == "Hello"


def test_stream_failures_are_not_treated_as_success(chatgpt):
	state = chatgpt.client.ResponseStreamState()
	error = {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}
	with pytest.raises(chatgpt.exceptions.ApiError, match="chatgpt.com/settings/usage"):
		state.consume(_event("response.failed", response={"error": error}))
	with pytest.raises(chatgpt.exceptions.StreamIncompleteError, match="max_output_tokens"):
		state.consume(
			_event(
				"response.incomplete",
				response={"incomplete_details": {"reason": "max_output_tokens"}},
			),
		)
	with pytest.raises(chatgpt.exceptions.ApiError, match="broken"):
		state.consume(_event("error", message="broken"))
	with pytest.raises(chatgpt.exceptions.ApiError, match="malformed"):
		state.consume(b"data: {")


def test_refusal_is_reported(chatgpt):
	response = {"output": [{"type": "message", "content": [{"type": "refusal", "refusal": "No"}]}]}
	with pytest.raises(chatgpt.exceptions.ApiError, match="No"):
		chatgpt.client.getResponseText(response)


@pytest.mark.parametrize(
	("status", "payload", "errorType", "message"),
	[
		(
			429,
			{"error": {"code": "subscription_sharing_usage_limit_exceeded"}},
			"ApiError",
			"Usage limit reached",
		),
		(
			403,
			{"error": {"code": "subscription_sharing_user_not_eligible"}},
			"AuthenticationError",
			"not available for this account",
		),
		(
			400,
			{"error": {"code": "subscription_sharing_unsupported_capability", "param": "tools"}},
			"ApiError",
			"tools",
		),
		(401, {"detail": "identity rejected"}, "AuthenticationError", "identity rejected"),
		(403, {"detail": "region"}, "AuthenticationError", "region"),
	],
)
def test_http_errors_explain_the_problem(status, payload, errorType, message, chatgpt):
	with pytest.raises(getattr(chatgpt.exceptions, errorType), match=message) as error:
		chatgpt.client.raiseForErrorResponse(_Response(payload, status, {"x-request-id": "req-1"}))
	assert error.value.errorCode == status
	assert "API key" not in str(error.value)
	assert "req-1" in chatgpt.logs[-1]


@pytest.mark.parametrize(
	("status", "payload"),
	[
		(503, None),
		(503, {"detail": "routing unavailable"}),
		(503, {"error": {"code": "subscription_sharing_usage_unavailable"}}),
		(503, {"error": {"code": "subscription_sharing_user_unavailable"}}),
		(429, {"error": {"code": "rate_limit_exceeded"}}),
	],
)
def test_transient_http_errors_are_left_to_the_network_layer(status, payload, chatgpt):
	# Returning lets the network layer retry and report the error as it does for other providers.
	assert chatgpt.client.raiseForErrorResponse(_Response(payload, status, {"x-request-id": "req-1"})) is None
	assert "req-1" in chatgpt.logs[-1]


def test_models_keep_server_order_and_visibility(chatgpt, server, monkeypatch):
	server.signIn()
	models = [
		{"slug": "z", "display_name": "Model Z", "visibility": "list"},
		{"slug": "hidden", "display_name": "Hidden", "visibility": "hide"},
		{"slug": "text", "visibility": "list", "input_modalities": ["text"]},
		{"slug": "a", "visibility": "list", "input_modalities": ["text", "image"]},
	]
	monkeypatch.setattr(
		chatgpt.network,
		"sendRequest",
		lambda *args, **kwargs: _Response({"models": models}),
	)
	assert chatgpt.client.fetchModels() == [("z", "Model Z"), ("a", "a")]
	assert chatgpt.auth.getModels() == [("z", "Model Z"), ("a", "a")]
	monkeypatch.setattr(chatgpt.network, "sendRequest", lambda *args, **kwargs: _Response({"data": []}))
	with pytest.raises(chatgpt.exceptions.ApiError):
		chatgpt.client.fetchModels()

	def fail(*args, **kwargs):
		# The network layer reports a transient error like this after its retries.
		response = _Response(_UNAVAILABLE[1], _UNAVAILABLE[0])
		try:
			raise requests.exceptions.HTTPError(response=response)
		except requests.exceptions.HTTPError as e:
			chatgpt.network._handleHttpError(e)

	monkeypatch.setattr(chatgpt.network, "sendRequest", fail)
	with pytest.raises(chatgpt.exceptions.ApiError, match="temporarily unavailable"):
		chatgpt.client.fetchModels()


_USAGE_LIMIT = (429, {"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
_UNAVAILABLE = (503, {"error": {"code": "subscription_sharing_usage_unavailable", "message": "Try later"}})


@pytest.mark.parametrize("cancelCheck", [None, lambda: None])
@pytest.mark.parametrize(
	("responses", "result"),
	[
		# A usage limit is final, so it is reported without repeating the request.
		([_USAGE_LIMIT], "Usage limit reached"),
		# Temporary failures keep the network layer's retry, and a lasting one is still explained.
		([_UNAVAILABLE, (200, None)], "ok"),
		([_UNAVAILABLE, _UNAVAILABLE], "temporarily unavailable"),
	],
)
def test_streaming_error_handler_reads_body_and_keeps_retries(
	cancelCheck,
	responses,
	result,
	chatgpt,
	monkeypatch,
):
	calls = []

	class StreamingResponse(_Response):
		isClosed = False
		isRead = False

		def __enter__(self):
			return self

		def __exit__(self, *args):
			self.isClosed = True

		def close(self):
			self.isClosed = True

		def json(self):
			# Like requests, the body can be read only while open, and is then kept.
			assert self.isRead or not self.isClosed
			self.isRead = True
			return super().json()

		def raise_for_status(self):
			if self.status_code >= 400:
				raise requests.exceptions.HTTPError(response=self)

		def iter_lines(self):
			return iter([_event("response.completed", response={"output": [_message("ok")]})])

	def request(**kwargs):
		calls.append(kwargs)
		status, payload = responses[len(calls) - 1]
		return StreamingResponse(payload, status)

	monkeypatch.setattr(chatgpt.network.requests, "request", request)
	monkeypatch.setattr(chatgpt.network, "sleepWithCancellation", lambda seconds, cancelCheck: None)
	params = {
		"method": "POST",
		"url": "https://api.openai.com/v1/responses",
		"errorHandler": chatgpt.client.raiseForErrorResponse,
	}
	if cancelCheck is not None:
		params["cancelCheck"] = cancelCheck
	if responses[-1][0] == 200:
		assert chatgpt.client.getResponseText(chatgpt.client.sendRequest(params)) == result
	else:
		with pytest.raises(chatgpt.exceptions.ApiError, match=result):
			chatgpt.client.sendRequest(params)
	assert len(calls) == len(responses)
	assert all("errorHandler" not in call for call in calls)


@pytest.fixture
def engines(chatgpt, monkeypatch):
	class BaseRecognizer:
		generateStringSettings = staticmethod(lambda value: value)

		def _checkCancelled(self, event):
			pass

		def _checkQuestionCancelled(self, checker):
			pass

		def _getConversationImage(self, context):
			return context.image

		def _validateQuestionAnswer(self, answer):
			return answer.strip()

		def prepareImageContentFromImage(self, image):
			return image

		def isSupported(self, name):
			return True

	recogHandler = types.ModuleType(f"{PACKAGE}.recogHandler")
	recogHandler.BaseRecognizer = BaseRecognizer
	recogHandler.BaseDescriber = BaseRecognizer
	recogHandler.RecognitionRequest = SimpleNamespace
	monkeypatch.setitem(sys.modules, recogHandler.__name__, recogHandler)
	actions = types.ModuleType(f"{PACKAGE}.agent.actions")
	actions.AgentAction = lambda **kwargs: SimpleNamespace(**kwargs)
	actions.Screenshot = SimpleNamespace
	actions.formatScreenshotPromptContext = lambda screenshot: "context"
	monkeypatch.setitem(sys.modules, actions.__name__, actions)
	monkeypatch.setattr(chatgpt.client, "getAccessToken", lambda cancelCheck: ("client", "token"))
	return chatgpt


def test_ocr_returns_clickable_coordinates(engines, monkeypatch):
	module = importlib.import_module(f"{PACKAGE}.contentRecognizers.chatgptOCR")
	engine = module.CustomContentRecognizer()
	engine.model = "model"
	engine._uploadedImageSize = (2000, 1000)
	params = engine._buildRequestParams(b"abc", SimpleNamespace(textResult=False, prompt=None))
	assert params["json"]["text"]["format"]["strict"] is True
	assert params["json"]["input"][0]["role"] == "user"
	assert "max_output_tokens" not in params["json"]
	textParams = engine._buildRequestParams(b"abc", SimpleNamespace(textResult=True, prompt=None))
	assert "text" not in textParams["json"]

	result = {"lines": [{"words": [{"text": "OK", "box2d": [100, 200, 300, 400]}]}]}
	response = {"output": [_message(json.dumps(result))]}
	monkeypatch.setattr(module, "sendRequest", lambda params: response)
	apiResult = engine._getApiResult(params, None)
	assert engine._convertToLineResultFormat(apiResult) == [
		[{"text": "OK", "x": 400, "y": 100, "width": 400, "height": 200}],
	]


def test_image_questions_include_the_whole_conversation(engines, monkeypatch):
	module = importlib.import_module(f"{PACKAGE}.imageDescribers.chatgptImage")
	engine = module.CustomContentRecognizer()
	engine.model = "model"
	sent = []

	def send(params):
		sent.append(params["json"])
		return {"output": [_message(" Answer ")]}

	monkeypatch.setattr(module, "sendRequest", send)
	context = SimpleNamespace(
		image=b"abc",
		response={"output": [_message("Description")]},
		initialText="fallback",
		turns=[
			SimpleNamespace(role="user", text="First question"),
			SimpleNamespace(role="assistant", text="First answer", response=None),
		],
	)
	assert engine.askQuestion(context, "Second question") == "Answer"
	assert engine._consumeQuestionResponse() == {"output": [_message(" Answer ")]}
	assert "previous_response_id" not in sent[0]
	assert [item["content"] for item in sent[0]["input"][1:]] == [
		"Description",
		"First question",
		"First answer",
		"Second question",
	]


def test_agent_uses_supported_tools_and_current_context(engines, monkeypatch):
	module = importlib.import_module(f"{PACKAGE}.agent.chatgpt")
	sent = []
	arguments = {"status": "action", "message": "Click", "action": "click", "finished": False, "x": 5, "y": 6}
	call = {"type": "function_call", "name": "agent_decision", "arguments": json.dumps(arguments)}
	outputs = [[{"type": "reasoning"}, call], [call, call], [_message("Done")], [{**call, "arguments": "["}]]

	def create(payload, timeout, cancelCheck=None):
		sent.append(payload)
		return {"output": outputs.pop(0)}

	monkeypatch.setattr(module, "createResponse", create)
	screenshot = SimpleNamespace(
		mimeType="image/jpeg",
		imageBase64="abc",
		window=SimpleNamespace(appName="app"),
	)
	client = module.ChatGPTAgentClient("model", 85)
	decision = client.nextAction("goal", screenshot, ["User answered: yes"])
	assert decision.status == "action"
	assert decision.action.arguments == {"x": 5, "y": 6}
	payload = sent[0]
	assert [tool["type"] for tool in payload["tools"]] == ["namespace"]
	assert payload["tools"][0]["tools"][0]["name"] == "agent_decision"
	assert "previous_response_id" not in payload
	assert len(payload["input"]) == 1
	assert "User answered: yes" in payload["input"][0]["content"][1]["text"]
	for _index in range(3):
		with pytest.raises(engines.exceptions.ApiError):
			client.nextAction("goal", screenshot, [])


def test_agent_requests_can_be_stopped_and_choose_the_model_on_the_worker(engines, monkeypatch):
	module = importlib.import_module(f"{PACKAGE}.agent.chatgpt")
	arguments = {"status": "action", "message": "Click", "action": "click", "finished": False, "x": 5, "y": 6}
	call = {"type": "function_call", "name": "agent_decision", "arguments": json.dumps(arguments)}
	sent = []
	resolved = []

	def create(payload, timeout, cancelCheck=None):
		sent.append((payload["model"], cancelCheck))
		return {"output": [call]}

	def resolveModel(cancelCheck):
		resolved.append(cancelCheck)
		return "first-model"

	monkeypatch.setattr(module, "createResponse", create)
	screenshot = SimpleNamespace(
		mimeType="image/jpeg",
		imageBase64="abc",
		window=SimpleNamespace(appName="app"),
	)
	client = module.ChatGPTAgentClient("", 85, resolveModel)
	# Creating the client must not wait for the network: it also runs on NVDA's main thread.
	assert resolved == []

	def checkCancelled():
		pass

	client.setCancellationChecker(checkCancelled)
	client.nextAction("goal", screenshot, [])
	client.nextAction("goal", screenshot, [])
	assert resolved == [checkCancelled]
	assert sent == [("first-model", checkCancelled)] * 2


def test_engine_models_follow_the_signed_in_account(engines, server, monkeypatch):
	module = importlib.import_module(f"{PACKAGE}._chatgptEngine")

	class Engine(module.ChatGPTEngineMixin):
		generateStringSettings = staticmethod(lambda value: value)

	engine = Engine()
	assert engine.model == ""
	assert engine.availableModels == {}
	assert engine._requireModel() == ""
	server.signIn()
	fetched = []

	def fetchModels(cancelCheck=None):
		fetched.append(cancelCheck)
		return [("fetched", "Fetched")]

	def checkCancelled():
		pass

	monkeypatch.setattr(module, "fetchModels", fetchModels)
	# Loading the model list during a request can be cancelled with the request.
	assert engine._requireModel(checkCancelled) == "fetched"
	assert fetched == [checkCancelled]
	engines.auth.saveModels("oaiapp_first", [("z", "Model Z"), ("a", "Model A")])
	assert engine.model == "z"
	assert list(engine.availableModels.items()) == [("z", "Model Z"), ("a", "Model A")]
	engine.model = "custom"
	assert engine.model == "custom"
	assert engine.availableModels["custom"] == "custom"


def test_account_button_follows_the_sign_in_state(engines, server):
	module = importlib.import_module(f"{PACKAGE}._chatgptEngine")

	class Base:
		def isSupported(self, name):
			return True

	class Engine(module.ChatGPTEngineMixin, Base):
		pass

	engine = Engine()

	def state():
		return engine._accountActionLabel, [
			name for name in ("manageUsage", "fetchModels", "model") if engine.isSupported(name)
		]

	assert state() == ("Sign in to ChatGPT...", ["model"])
	server.signIn()
	assert state() == ("Sign out of ChatGPT (user@example.com)", ["manageUsage", "fetchModels", "model"])
	_expireSignIn(engines.auth)
	assert state() == ("Sign in to ChatGPT again (user@example.com)...", ["model"])
	engines.auth.signOut()
	assert state() == ("Sign in to ChatGPT...", ["model"])
