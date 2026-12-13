# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Sign in with a ChatGPT account and keep its credentials.

This implements OpenAI's documented flow for open-source apps that run locally:
https://developers.openai.com/siwc/token-sharing-open-source
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from queue import Empty, Queue
import secrets
import socket
import socketserver
from threading import RLock
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

import addonHandler
from fileUtils import FaultTolerantFile
from logHandler import log
from NVDAState import shouldWriteToDisk, WritePaths
import requests

from . import network
from .exceptions import ApiError, AuthenticationError, NetworkError
from .secure_storage import SecureStorageError, protectString, unprotectString

addonHandler.initTranslation()

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
REVOKE_URL = f"{ISSUER}/api/accounts/oauth/revoke"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
API_RESOURCE = "https://api.openai.com/v1"
USAGE_SETTINGS_URL = "https://chatgpt.com/settings/usage"

# The documented entry point for first-time registration. It is never saved or used for tokens.
REGISTRATION_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME = "Vis Aware"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
REQUESTED_SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"

CALLBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/auth/callback"
PREFERRED_CALLBACK_PORT = 1455
SIGN_IN_TIMEOUT = 600
REQUEST_TIMEOUT = 30
REFRESH_MARGIN = 300
CLOCK_TOLERANCE = 300
# Windows cannot reliably open longer URLs through the shell.
MAX_BROWSER_URL_LENGTH = 2000

STORE_FILE_NAME = "visAwareChatGPT.dat"
STORE_VERSION = 1
# Signing out or an expired sign-in removes these, but never the registration they belong to.
_TOKEN_FIELDS = ("accessToken", "refreshToken", "idToken", "scopes", "expiresAt")
# DER prefix of DigestInfo for SHA-256, from RFC 8017 section 9.2.
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
# OpenAI no longer accepts the registration, for example after the user disconnected the app.
_INVALID_CLIENT_ERRORS = {"invalid_client", "unauthorized_client"}
_TERMINAL_REFRESH_ERRORS = {
	"invalid_grant",
	"invalid_refresh_token",
	"token_expired",
	"refresh_token_expired",
	"refresh_token_invalidated",
	"refresh_token_reused",
}

CancelCheck = Callable[[], None] | None

_storeLock = RLock()
# Refresh tokens rotate, so refreshes must never overlap.
_refreshLock = RLock()
# Holds rotated credentials only while they could not be written to disk.
_unsavedStore: dict[str, Any] | None = None


@dataclass(frozen=True)
class ChatGPTAccount:
	"""Account details that are safe to show in settings."""

	clientId: str
	email: str
	isSignedIn: bool
	"""False when the sign-in expired; signing in again reuses the saved registration."""


class _InvalidGrantError(AuthenticationError):
	def __init__(self, message: str, clientId: str) -> None:
		super().__init__(message)
		self.clientId = clientId


class _InvalidClientError(AuthenticationError):
	def __init__(self, clientId: str) -> None:
		super().__init__(
			# Translators: An error when ChatGPT no longer accepts the saved registration of Vis Aware.
			_("ChatGPT no longer accepts the saved sign-in for Vis Aware. Please sign in again."),
		)
		self.clientId = clientId


class _OtherAccountError(AuthenticationError):
	"""The browser signed in to another account than the saved registration belongs to."""

	def __init__(self, returnedClientId: str = "") -> None:
		# Translators: An error when the browser signed in to a different ChatGPT account than before.
		super().__init__(_("The browser signed in to a different ChatGPT account. Please try again."))
		self.returnedClientId = returnedClientId


def getErrorResponse(error: BaseException | None) -> requests.Response | None:
	"""Returns the HTTP response that caused a network-layer error."""
	while error is not None:
		if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
			return error.response
		error = error.__cause__
	return None


def _getOAuthErrorCode(error: BaseException) -> str:
	response = getErrorResponse(error)
	if response is None:
		return ""
	try:
		payload = response.json()
	except ValueError:
		return ""
	value = payload.get("error") if isinstance(payload, dict) else None
	if isinstance(value, dict):
		value = value.get("code") or value.get("type")
	return value if isinstance(value, str) else ""


# Credential storage


def _newStore() -> dict[str, Any]:
	return {
		"version": STORE_VERSION,
		"hostId": f"urn:uuid:{uuid.uuid4()}",
		"welcomeShown": False,
		# One record per issued client ID and its verified identity, kept after signing out.
		"accounts": {},
		# The client ID of the account that is signed in, or that signs in next.
		"current": "",
	}


def _storePath() -> str:
	"""
	Returns the path of the credential file.

	Credentials are not kept in nvda.ini: refresh tokens rotate on every renewal, NVDA writes its
	configuration only when it is saved, and configuration profiles would keep stale copies.
	"""
	return os.path.join(WritePaths.configDir, STORE_FILE_NAME)


def _loadStore() -> dict[str, Any]:
	if _unsavedStore is not None:
		return deepcopy(_unsavedStore)
	try:
		with open(_storePath(), encoding="ascii") as storeFile:
			encrypted = storeFile.read().strip()
	except FileNotFoundError:
		return _newStore()
	except OSError as e:
		# Do not treat a temporary read failure as signed out: saving would erase the account.
		# Translators: An error when saved ChatGPT sign-in details cannot be read.
		raise AuthenticationError(_("Could not read the saved ChatGPT sign-in.")) from e
	except UnicodeError:
		log.warning("The saved ChatGPT sign-in is damaged.")
		return _newStore()
	try:
		store = json.loads(unprotectString(encrypted))
	except (SecureStorageError, ValueError):
		# DPAPI data cannot be read after copying the configuration to another user or computer.
		# That is also a different host, so a new host ID is correct.
		log.warning("The saved ChatGPT sign-in belongs to another Windows account or is damaged.")
		return _newStore()
	if (
		not isinstance(store, dict)
		or store.get("version") != STORE_VERSION
		or not isinstance(store.get("hostId"), str)
		or not isinstance(store.get("accounts"), dict)
		or not isinstance(store.get("current"), str)
	):
		log.warning("The saved ChatGPT sign-in has an unsupported format.")
		return _newStore()
	return store


def _saveStore(store: dict[str, Any]) -> None:
	global _unsavedStore
	# Translators: An error when ChatGPT sign-in details cannot be stored securely.
	message = _("Could not save the ChatGPT sign-in securely.")
	if not shouldWriteToDisk():
		raise AuthenticationError(message)
	try:
		encrypted = protectString(json.dumps(store, separators=(",", ":"))).encode("ascii")
		with FaultTolerantFile(_storePath()) as storeFile:
			if storeFile.write(encrypted) != len(encrypted):
				raise OSError("Incomplete ChatGPT sign-in write.")
	except (OSError, SecureStorageError, UnicodeError) as e:
		raise AuthenticationError(message) from e
	_unsavedStore = None


def _hasTokens(record: dict[str, Any]) -> bool:
	return bool(record.get("accessToken") or record.get("refreshToken"))


def _toAccount(record: dict[str, Any]) -> ChatGPTAccount:
	return ChatGPTAccount(
		clientId=record["clientId"],
		email=str(record.get("email") or ""),
		# A session without plan usage cannot make requests, so it must sign in again.
		isSignedIn=_hasTokens(record) and PLAN_SCOPE in record.get("scopes", []),
	)


def _getRecord(store: dict[str, Any], clientId: str) -> dict[str, Any] | None:
	"""Returns the saved registration with this client ID."""
	record = store["accounts"].get(clientId) if clientId else None
	return record if isinstance(record, dict) else None


def _getCurrentRecord(store: dict[str, Any]) -> dict[str, Any] | None:
	return _getRecord(store, store["current"])


def getAccount() -> ChatGPTAccount | None:
	"""Returns the current account, which might need to sign in again, or None when signed out."""
	with _storeLock:
		try:
			store = _loadStore()
		except AuthenticationError:
			log.warning("Could not read the ChatGPT account.", exc_info=True)
			return None
		record = _getCurrentRecord(store)
		if record is None or not (_hasTokens(record) or record.get("expired")):
			return None
		return _toAccount(record)


def getReturningEmail() -> str | None:
	"""
	Returns the email address of the account whose registration the next sign-in reuses.

	:returns: The address, an empty string if it is unknown, or None if the next sign-in registers.
	"""
	with _storeLock:
		try:
			store = _loadStore()
		except AuthenticationError:
			return None
		record = _getCurrentRecord(store)
		return str(record.get("email") or "") if record is not None else None


def getModels() -> list[tuple[str, str]]:
	"""Returns the current account's saved model IDs and display names, in server order."""
	with _storeLock:
		try:
			store = _loadStore()
		except AuthenticationError:
			return []
		record = _getCurrentRecord(store) or {}
		return [(item[0], item[1]) for item in record.get("models", []) if len(item) == 2]


def saveModels(clientId: str, models: list[tuple[str, str]]) -> None:
	with _storeLock:
		store = _loadStore()
		record = _getRecord(store, clientId)
		if record is None:
			return
		record["models"] = [list(model) for model in models]
		_saveStore(store)


def consumeWelcome() -> bool:
	"""Returns True once, after the first sign-in that can use a ChatGPT plan."""
	with _storeLock:
		store = _loadStore()
		if store.get("welcomeShown"):
			return False
		store["welcomeShown"] = True
		_saveStore(store)
		return True


# Sign-in


def _base64UrlEncode(value: bytes) -> str:
	return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _base64UrlDecode(value: str) -> bytes:
	return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


class _CallbackServer(ThreadingHTTPServer):
	"""Receives one OAuth redirect on the loopback interface."""

	daemon_threads = True
	# On Windows, address reuse would let another process share this port and receive the code.
	allow_reuse_address = False

	def __init__(self, port: int, state: str) -> None:
		self.expectedState = state
		self.results: Queue[dict[str, str]] = Queue()
		super().__init__((CALLBACK_HOST, port), _CallbackHandler)

	def server_bind(self) -> None:
		exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
		if exclusive is not None:
			self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
		# HTTPServer.server_bind performs a reverse DNS lookup, which can be slow on Windows.
		socketserver.TCPServer.server_bind(self)
		self.server_name = CALLBACK_HOST
		self.server_port = self.server_address[1]

	def handle_error(self, request: Any, client_address: Any) -> None:
		log.debugWarning("ChatGPT sign-in callback connection failed.", exc_info=True)


class _CallbackHandler(BaseHTTPRequestHandler):
	server: _CallbackServer
	# Browsers can open speculative connections without sending a request.
	timeout = 10

	def do_GET(self) -> None:
		parts = urlsplit(self.path)
		if parts.path != CALLBACK_PATH:
			self.send_error(404)
			return
		query = parse_qs(parts.query, keep_blank_values=True)
		# A repeated parameter is ambiguous, so it is treated as missing.
		params = {key: values[0] for key, values in query.items() if len(values) == 1}
		if not hmac.compare_digest(
			params.get("state", "").encode("utf-8"),
			self.server.expectedState.encode("utf-8"),
		):
			# Keep waiting: an unrelated local request must not end the sign-in.
			self.send_error(400)
			return
		if params.get("code") and "error" not in params:
			# Translators: Shown in the browser after ChatGPT returns to Vis Aware.
			message = _("You can close this page and return to NVDA to finish signing in.")
		else:
			# Translators: Shown in the browser when ChatGPT sign-in did not complete.
			message = _("Sign-in was not completed. You can close this page and return to NVDA.")
		try:
			self._sendPage(message)
		finally:
			self.server.results.put(params)

	def _sendPage(self, message: str) -> None:
		body = (
			"<!doctype html><html><head><meta charset='utf-8'><title>Vis Aware</title></head>"
			f"<body><main><h1>Vis Aware</h1><p>{escape(message)}</p></main></body></html>"
		).encode("utf-8")
		self.send_response(200)
		self.send_header("Content-Type", "text/html; charset=utf-8")
		self.send_header("Content-Length", str(len(body)))
		self.send_header("Cache-Control", "no-store")
		self.send_header("Referrer-Policy", "no-referrer")
		self.send_header("Connection", "close")
		self.end_headers()
		self.wfile.write(body)

	def log_message(self, format: str, *args: Any) -> None:
		"""Suppresses the default log, which would contain the authorization code."""


def _startCallbackServer(state: str) -> _CallbackServer:
	try:
		return _CallbackServer(PREFERRED_CALLBACK_PORT, state)
	except OSError:
		log.debug("The preferred ChatGPT sign-in port is busy; using another port.")
	try:
		return _CallbackServer(0, state)
	except OSError as e:
		# Translators: An error when the local ChatGPT sign-in listener cannot start.
		raise AuthenticationError(_("Could not start the local ChatGPT sign-in listener.")) from e


def _waitForCallback(server: _CallbackServer, cancelCheck: CancelCheck) -> dict[str, str]:
	server.timeout = 0.2
	deadline = time.monotonic() + SIGN_IN_TIMEOUT
	while time.monotonic() < deadline:
		if cancelCheck:
			cancelCheck()
		server.handle_request()
		try:
			return server.results.get_nowait()
		except Empty:
			continue
	# Translators: An error when the user does not finish signing in to ChatGPT in the browser.
	raise AuthenticationError(_("ChatGPT sign-in timed out. Please try again."))


def _buildAuthorizeUrl(
	*,
	clientId: str,
	record: dict[str, Any],
	hostId: str,
	redirectUri: str,
	state: str,
	nonce: str,
	verifier: str,
) -> str:
	params = {
		"client_id": clientId,
		"ext_agent_host_id": hostId,
		"response_type": "code",
		"redirect_uri": redirectUri,
		"scope": REQUESTED_SCOPES,
		"resource": API_RESOURCE,
		"state": state,
		"nonce": nonce,
		"code_challenge_method": "S256",
		"code_challenge": _base64UrlEncode(hashlib.sha256(verifier.encode("ascii")).digest()),
	}
	if clientId == REGISTRATION_CLIENT_ID:
		params["agent_name_hint"] = AGENT_NAME
		return f"{AUTHORIZE_URL}?{urlencode(params)}"
	if record.get("email"):
		params["login_hint"] = record["email"]
	if record.get("needsConsent") or (
		record.get("accessToken") and PLAN_SCOPE not in record.get("scopes", [])
	):
		# The user is enabling plan usage after declining it earlier.
		params["prompt"] = "consent"
	url = f"{AUTHORIZE_URL}?{urlencode(params)}"
	if record.get("idToken"):
		hintedUrl = f"{url}&{urlencode({'id_token_hint': record['idToken']})}"
		if len(hintedUrl) <= MAX_BROWSER_URL_LENGTH:
			return hintedUrl
	return url


def signIn(
	cancelCheck: CancelCheck = None,
	openBrowser: Callable[[str], Any] | None = None,
	useAnotherAccount: bool = False,
) -> ChatGPTAccount:
	"""
	Signs in through the system browser.

	Signing in again to the current account reuses its registration. Another account is
	registered, and every earlier registration is kept.

	:param cancelCheck: Raises when the user cancels.
	:param openBrowser: Opens the authorization page. Defaults to the system browser.
	:param useAnotherAccount: True to register instead of reusing the current account's registration.
	:returns: The verified account, which can use the ChatGPT plan.
	:raises AuthenticationError: If sign-in fails or plan usage was not allowed.
	"""
	with _storeLock:
		store = _loadStore()
		# The host ID must be saved before its first sign-in.
		_saveStore(store)
		record = {} if useAnotherAccount else deepcopy(_getCurrentRecord(store) or {})
		hostId = store["hostId"]
	requestClientId = record.get("clientId") or REGISTRATION_CLIENT_ID
	opener = openBrowser or os.startfile
	try:
		try:
			clientId, tokens, claims = _attemptSignIn(requestClientId, record, hostId, cancelCheck, opener)
		except _InvalidGrantError as e:
			log.debugWarning("The ChatGPT authorization code was rejected; authorizing once more.")
			clientId, tokens, claims = _attemptSignIn(e.clientId, record, hostId, cancelCheck, opener)
	except _OtherAccountError as e:
		# Without this, a signed-out user could never switch to another account.
		_selectNextRegistration(requestClientId, e.returnedClientId)
		raise
	except _InvalidClientError as e:
		_forgetInvalidRegistration(e.clientId)
		raise
	if PLAN_SCOPE not in _getScopes(tokens):
		log.info("ChatGPT sign-in completed without plan usage; only the registration is saved.")
		_revokeRefreshToken(clientId, tokens.get("refresh_token"), cancelCheck)
		# Allowing plan usage later reuses this registration and asks for consent again.
		_saveRegistration(clientId, claims, needsConsent=True)
		raise AuthenticationError(
			_(
				# Translators: An error when the user signed in without allowing ChatGPT plan usage.
				"ChatGPT plan usage was not allowed. To use ChatGPT engines, "
				"sign in again and allow plan usage.",
			),
		)
	if cancelCheck:
		cancelCheck()
	return _saveSignIn(clientId, tokens, claims)


def _getScopes(tokens: dict[str, Any]) -> list[str]:
	scope = tokens.get("scope")
	return scope.split() if isinstance(scope, str) else []


def _selectNextRegistration(rejectedClientId: str, returnedClientId: str) -> None:
	"""
	Chooses the registration for the next attempt after the browser used another account.

	Every registration is kept. The next attempt uses the other account's saved registration when
	the browser returned one, or registers that account.
	"""
	with _storeLock:
		store = _loadStore()
		record = _getRecord(store, rejectedClientId)
		if store["current"] != rejectedClientId or record is None or _hasTokens(record):
			return
		store["current"] = returnedClientId if _getRecord(store, returnedClientId) else ""
		_saveStore(store)


def _forgetInvalidRegistration(clientId: str) -> None:
	"""Removes a registration that OpenAI no longer accepts, so the next sign-in registers again."""
	with _storeLock:
		store = _loadStore()
		if store["accounts"].pop(clientId, None) is None:
			return
		if store["current"] == clientId:
			store["current"] = ""
		_saveStore(store)
	log.warning("OpenAI no longer accepts the saved ChatGPT registration, so it was removed.")


def _saveRegistration(
	clientId: str,
	claims: dict[str, Any],
	tokens: dict[str, Any] | None = None,
	needsConsent: bool = False,
) -> dict[str, Any]:
	"""Saves a registration with its verified identity and makes it the current account."""
	with _storeLock:
		store = _loadStore()
		record = _getRecord(store, clientId) or {"clientId": clientId}
		# A new grant replaces every old credential, even if its response omits one.
		for field in (*_TOKEN_FIELDS, "needsConsent", "expired"):
			record.pop(field, None)
		record["subject"] = claims["sub"]
		email = claims.get("email")
		record["email"] = email if isinstance(email, str) else ""
		if tokens is not None:
			_applyTokens(record, tokens)
		if needsConsent:
			record["needsConsent"] = True
		store["accounts"][clientId] = record
		store["current"] = clientId
		_saveStore(store)
		return record


def _attemptSignIn(
	requestClientId: str,
	record: dict[str, Any],
	hostId: str,
	cancelCheck: CancelCheck,
	openBrowser: Callable[[str], Any],
) -> tuple[str, dict[str, Any], dict[str, Any]]:
	"""
	Authorizes in the browser and exchanges the code.

	:returns: The client ID, the tokens and the verified ID token claims, none of them saved yet.
	"""
	state = secrets.token_urlsafe(32)
	nonce = secrets.token_urlsafe(32)
	verifier = secrets.token_urlsafe(64)
	server = _startCallbackServer(state)
	try:
		redirectUri = f"http://{CALLBACK_HOST}:{server.server_port}{CALLBACK_PATH}"
		url = _buildAuthorizeUrl(
			clientId=requestClientId,
			record=record,
			hostId=hostId,
			redirectUri=redirectUri,
			state=state,
			nonce=nonce,
			verifier=verifier,
		)
		try:
			openBrowser(url)
		except OSError:
			# The exception can contain the authorization URL, so it must not be logged or chained.
			# Translators: An error when the browser cannot be opened for ChatGPT sign-in.
			raise AuthenticationError(_("Could not open the web browser.")) from None
		params = _waitForCallback(server, cancelCheck)
	finally:
		server.server_close()
	clientId = _getIssuedClientId(params, requestClientId)
	tokens = _exchangeCode(clientId, params["code"], verifier, redirectUri, cancelCheck)
	claims = _verifyIdToken(tokens.get("id_token"), clientId, nonce, cancelCheck)
	if record.get("subject") and record["subject"] != claims["sub"]:
		_revokeRefreshToken(clientId, tokens.get("refresh_token"), cancelCheck)
		raise _OtherAccountError()
	return clientId, tokens, claims


def _getIssuedClientId(params: dict[str, str], requestClientId: str) -> str:
	error = params.get("error")
	if error == "access_denied":
		raise AuthenticationError(
			_(
				# Translators: Reported when access is not approved while signing in to ChatGPT. ChatGPT also
				# reports this when the user cancels because the account's workspace or plan is not available.
				"ChatGPT access was not approved. If ChatGPT said that your workspace or plan is not available, "
				"this account cannot use a ChatGPT plan in Vis Aware.",
			),
		)
	if error in _INVALID_CLIENT_ERRORS and requestClientId != REGISTRATION_CLIENT_ID:
		raise _InvalidClientError(requestClientId)
	if error or not params.get("code"):
		log.warning(f"ChatGPT authorization failed: {error or 'missing code'}")
		# Translators: A ChatGPT sign-in error. {error} is an error code.
		raise AuthenticationError(_("ChatGPT sign-in failed: {error}").format(error=error or "missing_code"))
	returnedClientId = params.get("client_id", "")
	if requestClientId == REGISTRATION_CLIENT_ID:
		if not returnedClientId or returnedClientId == REGISTRATION_CLIENT_ID:
			raise AuthenticationError(
				# Translators: An error when ChatGPT does not finish registering Vis Aware.
				_("ChatGPT did not complete the app registration. Please try again."),
			)
		return returnedClientId
	if returnedClientId and returnedClientId != requestClientId:
		raise _OtherAccountError(returnedClientId)
	return requestClientId


def _exchangeCode(
	clientId: str,
	code: str,
	verifier: str,
	redirectUri: str,
	cancelCheck: CancelCheck,
) -> dict[str, Any]:
	try:
		return _requestTokens(
			{
				"grant_type": "authorization_code",
				"client_id": clientId,
				"code": code,
				"code_verifier": verifier,
				"redirect_uri": redirectUri,
				"resource": API_RESOURCE,
			},
			cancelCheck,
		)
	except ApiError as e:
		errorCode = _getOAuthErrorCode(e)
		log.warning(f"ChatGPT code exchange failed: status={e.errorCode}, code={errorCode or 'unknown'}")
		# Translators: A ChatGPT sign-in error. {error} is an error code.
		message = _("ChatGPT sign-in failed: {error}").format(error=errorCode or e.errorCode or str(e))
		if errorCode == "invalid_grant":
			raise _InvalidGrantError(message, clientId) from None
		if errorCode in _INVALID_CLIENT_ERRORS and clientId != REGISTRATION_CLIENT_ID:
			raise _InvalidClientError(clientId) from None
		raise AuthenticationError(message) from None


def _requestTokens(data: dict[str, str], cancelCheck: CancelCheck) -> dict[str, Any]:
	# Codes and refresh tokens are single-use, so an ambiguous failure must not be repeated.
	response = network.sendRequest(
		"POST",
		TOKEN_URL,
		data=data,
		timeout=REQUEST_TIMEOUT,
		allow_redirects=False,
		retry=False,
		cancelCheck=cancelCheck,
	)
	try:
		tokens = response.json()
	except ValueError:
		tokens = None
	if (
		response.status_code != 200
		or not isinstance(tokens, dict)
		or not isinstance(tokens.get("access_token"), str)
		or not tokens["access_token"]
	):
		# Translators: An error when ChatGPT returns an invalid sign-in response.
		raise AuthenticationError(_("ChatGPT returned an invalid sign-in response."))
	return tokens


def _verifyRs256(signingInput: bytes, signature: bytes, modulus: int, exponent: int) -> bool:
	"""Verifies RSASSA-PKCS1-v1_5 by comparing the whole encoded message (RFC 8017, 8.2.2)."""
	size = (modulus.bit_length() + 7) // 8
	digestInfo = _SHA256_DIGEST_INFO + hashlib.sha256(signingInput).digest()
	if size < 256 or exponent < 3 or len(signature) != size:
		return False
	signatureValue = int.from_bytes(signature, "big")
	if signatureValue >= modulus:
		return False
	actual = pow(signatureValue, exponent, modulus).to_bytes(size, "big")
	expected = b"\x00\x01" + b"\xff" * (size - len(digestInfo) - 3) + b"\x00" + digestInfo
	return hmac.compare_digest(actual, expected)


def _verifyIdToken(
	idToken: Any,
	clientId: str,
	nonce: str,
	cancelCheck: CancelCheck,
) -> dict[str, Any]:
	# Translators: An error when the ChatGPT account identity cannot be verified.
	error = AuthenticationError(_("The ChatGPT account could not be verified."))
	try:
		headerPart, payloadPart, signaturePart = idToken.split(".")
		header = json.loads(_base64UrlDecode(headerPart))
		claims = json.loads(_base64UrlDecode(payloadPart))
		signature = _base64UrlDecode(signaturePart)
		keyId = header["kid"]
		if header["alg"] != "RS256" or not isinstance(keyId, str) or not isinstance(claims, dict):
			raise ValueError("Unsupported ID token")
	except (AttributeError, KeyError, TypeError, ValueError):
		raise error from None
	keySet = network.sendRequest("GET", JWKS_URL, timeout=REQUEST_TIMEOUT, cancelCheck=cancelCheck)
	try:
		key = next(
			item
			for item in keySet.json()["keys"]
			if item.get("kid") == keyId and item.get("kty") == "RSA" and item.get("use", "sig") == "sig"
		)
		isValid = _verifyRs256(
			f"{headerPart}.{payloadPart}".encode("ascii"),
			signature,
			int.from_bytes(_base64UrlDecode(key["n"]), "big"),
			int.from_bytes(_base64UrlDecode(key["e"]), "big"),
		)
	except (AttributeError, KeyError, StopIteration, TypeError, ValueError):
		raise error from None
	now = time.time()
	audience = claims.get("aud")
	audiences = [audience] if isinstance(audience, str) else audience
	expires = claims.get("exp")
	issued = claims.get("iat")
	subject = claims.get("sub")
	tokenNonce = claims.get("nonce")
	reason = ""
	if not isValid:
		reason = "signature"
	elif claims.get("iss") != ISSUER:
		reason = "issuer"
	elif audiences != [clientId]:
		reason = "audience"
	elif not isinstance(expires, (int, float)) or expires <= now - CLOCK_TOLERANCE:
		reason = "expiration"
	elif not isinstance(issued, (int, float)) or issued > now + CLOCK_TOLERANCE:
		reason = "issue time"
	elif not isinstance(tokenNonce, str) or not hmac.compare_digest(
		tokenNonce.encode("utf-8"),
		nonce.encode("utf-8"),
	):
		reason = "nonce"
	elif not isinstance(subject, str) or not subject.strip():
		reason = "subject"
	if reason:
		log.warning(f"ChatGPT ID token validation failed: {reason}")
		raise error
	return claims


def _applyTokens(record: dict[str, Any], tokens: dict[str, Any]) -> None:
	record["accessToken"] = tokens["access_token"]
	# Keep the previous values only when the server intentionally omits them.
	for key, field in (("refresh_token", "refreshToken"), ("id_token", "idToken")):
		if isinstance(tokens.get(key), str) and tokens[key]:
			record[field] = tokens[key]
	if isinstance(tokens.get("scope"), str):
		record["scopes"] = tokens["scope"].split()
	try:
		lifetime = int(tokens.get("expires_in", 3600))
	except (TypeError, ValueError):
		lifetime = 3600
	record["expiresAt"] = int(time.time()) + lifetime


def _saveSignIn(clientId: str, tokens: dict[str, Any], claims: dict[str, Any]) -> ChatGPTAccount:
	record = _saveRegistration(clientId, claims, tokens)
	log.info("ChatGPT sign-in completed.")
	return _toAccount(record)


def signOut(cancelCheck: CancelCheck = None) -> bool:
	"""
	Revokes the renewable session and removes the account's tokens.

	The registration is kept, so signing in to this account again reuses its client ID.

	:returns: True when OpenAI confirmed that the session was revoked.
	"""
	with _refreshLock:
		with _storeLock:
			record = deepcopy(_getCurrentRecord(_loadStore()) or {})
		clientId = record.get("clientId", "")
		isRevoked = _revokeRefreshToken(clientId, record.get("refreshToken"), cancelCheck)
		with _storeLock:
			store = _loadStore()
			current = _getRecord(store, clientId)
			if current is not None:
				for field in (*_TOKEN_FIELDS, "expired"):
					current.pop(field, None)
				_saveStore(store)
	return isRevoked


def _revokeRefreshToken(clientId: str, refreshToken: Any, cancelCheck: CancelCheck) -> bool:
	"""Returns True when OpenAI confirmed the revocation or there was nothing to revoke."""
	if not refreshToken:
		return True
	try:
		network.sendRequest(
			"POST",
			REVOKE_URL,
			data={
				"token": refreshToken,
				"token_type_hint": "refresh_token",
				"client_id": clientId,
			},
			timeout=REQUEST_TIMEOUT,
			allow_redirects=False,
			cancelCheck=cancelCheck,
		)
	except ApiError as e:
		log.warning(f"ChatGPT session revocation failed: status={e.errorCode}")
		return False
	except NetworkError:
		log.warning("ChatGPT session revocation could not reach the server.")
		return False
	return True


# Access tokens


def _signInRequiredError(isExpired: bool = False) -> AuthenticationError:
	if isExpired:
		return AuthenticationError(
			# Translators: An error when the saved ChatGPT sign-in can no longer be renewed.
			_("Your ChatGPT sign-in has expired. Please sign in again from the ChatGPT engine settings."),
		)
	return AuthenticationError(
		# Translators: An error when a ChatGPT engine is used without signing in.
		_("You are not signed in to ChatGPT. Please sign in from the ChatGPT engine settings."),
	)


def getAccessToken(cancelCheck: CancelCheck = None) -> tuple[str, str]:
	"""
	Returns a current access token for the account, renewing it when needed.

	:returns: The client ID of the account and its access token.
	:raises AuthenticationError: If the user must sign in or allow plan usage.
	"""
	with _refreshLock:
		if cancelCheck:
			cancelCheck()
		record = _getUsableRecord()
		clientId = record["clientId"]
		if record.get("accessToken") and record.get("expiresAt", 0) - REFRESH_MARGIN > time.time():
			return clientId, record["accessToken"]
		return clientId, _refreshAccessToken(clientId, record, cancelCheck)


def checkSignedIn() -> None:
	"""
	Reports why requests cannot use the account, without network access.

	:raises AuthenticationError: If the user must sign in or allow plan usage.
	"""
	_getUsableRecord()


def _getUsableRecord() -> dict[str, Any]:
	with _storeLock:
		record = _getCurrentRecord(_loadStore()) or {}
	if not record.get("clientId") or not _hasTokens(record):
		raise _signInRequiredError(isExpired=bool(record.get("expired")))
	if PLAN_SCOPE not in record.get("scopes", []):
		raise AuthenticationError(
			_(
				# Translators: An error when the saved ChatGPT sign-in does not allow plan usage.
				"ChatGPT plan usage is not enabled for this account. "
				"Please sign in again from the ChatGPT engine settings and allow plan usage.",
			),
		)
	return record


def _refreshAccessToken(clientId: str, record: dict[str, Any], cancelCheck: CancelCheck) -> str:
	global _unsavedStore
	refreshToken = record.get("refreshToken")
	# Without writing the replacement, a refresh would invalidate the saved session.
	if not refreshToken or not shouldWriteToDisk():
		raise _signInRequiredError(isExpired=not refreshToken)
	try:
		# Not cancellable: abandoning this request could lose the replacement refresh token.
		tokens = _requestTokens(
			{
				"grant_type": "refresh_token",
				"client_id": clientId,
				"refresh_token": refreshToken,
				"resource": API_RESOURCE,
			},
			None,
		)
	except ApiError as e:
		errorCode = _getOAuthErrorCode(e)
		log.warning(f"ChatGPT token refresh failed: status={e.errorCode}, code={errorCode or 'unknown'}")
		if errorCode in _INVALID_CLIENT_ERRORS:
			_forgetInvalidRegistration(clientId)
			raise _InvalidClientError(clientId) from None
		if errorCode not in _TERMINAL_REFRESH_ERRORS:
			raise ApiError(
				# Translators: An error when the ChatGPT sign-in cannot be renewed. {error} is an error code.
				_("Could not renew the ChatGPT sign-in: {error}").format(
					error=errorCode or e.errorCode or str(e),
				),
			) from None
		with _storeLock:
			store = _loadStore()
			current = _getRecord(store, clientId)
			if current is not None and current.get("refreshToken") == refreshToken:
				# Keep the registration, identity and ID token, so signing in again can reuse them.
				for field in ("accessToken", "refreshToken", "expiresAt"):
					current.pop(field, None)
				current["expired"] = True
				_saveStore(store)
		raise _signInRequiredError(isExpired=True) from None
	with _storeLock:
		store = _loadStore()
		current = _getRecord(store, clientId)
		if current is None or current.get("refreshToken") != refreshToken:
			# The user signed in again while this refresh was running.
			raise _signInRequiredError()
		_applyTokens(current, tokens)
		try:
			_saveStore(store)
		except AuthenticationError:
			log.error("Renewed ChatGPT credentials could not be saved.", exc_info=True)
			_unsavedStore = store
	if cancelCheck:
		cancelCheck()
	return current["accessToken"]
