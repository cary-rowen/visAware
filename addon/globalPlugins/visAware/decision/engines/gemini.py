# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from typing import Any, cast, override

import addonHandler
import config
from logHandler import log

from ...engineSettings import ButtonEngineSetting, ReadOnlyEngineSetting, TextInputEngineSetting
from ...exceptions import AuthenticationError
from ...secure_storage import SecureStorageError, protectString, unprotectString
from ..engine import BaseDecisionEngine
from ..gemini import DECISION_MODEL, GeminiDecisionClient

addonHandler.initTranslation()


class DecisionEngine(BaseDecisionEngine):
	name = "gemini"
	# Translators: The Gemini engine in AI decisions settings.
	description = _("Google Gemini Decision")

	def __init__(self) -> None:
		super().__init__()
		self._apiKey = ""
		self._keyEdited = False
		self._keyLoadFailed = False

	@property
	@override
	def supportedSettings(self) -> list[Any]:
		return [
			TextInputEngineSetting(
				"apiKey",
				# Translators: API key for the shared decision service.
				_("API &key"),
				isPassword=True,
			),
			# Translators: The fixed model used by the decision service.
			ReadOnlyEngineSetting("model", _("Model")),
			# Translators: Sends a fixed text question to check decision service access.
			ButtonEngineSetting("testConnection", _("&Test connection")),
		]

	@property
	def apiKey(self) -> str:
		return self._apiKey

	@apiKey.setter
	def apiKey(self, value: str) -> None:
		self.cancel()
		self._apiKey = value.strip()
		self._keyEdited = True
		self._keyLoadFailed = False

	@property
	def model(self) -> str:
		return DECISION_MODEL

	@classmethod
	@override
	def check(cls) -> bool:
		return True

	@override
	def getConfigSpec(self) -> dict[str, str]:
		return {"encryptedApiKey": 'string(default="")'}

	@override
	def loadSettings(self, onlyChanged: bool = False) -> None:
		self.cancel()
		self._keyEdited = False
		try:
			self._apiKey = unprotectString(
				cast(Any, config.conf)[self.configSectionName][self.name]["encryptedApiKey"],
			)
		except SecureStorageError:
			self._apiKey = ""
			self._keyLoadFailed = True
			log.warning("Stored Decision API key could not be unprotected.")
		else:
			self._keyLoadFailed = False

	@override
	def saveSettings(self) -> None:
		# Preserve unreadable credentials unless the user explicitly replaces or clears them.
		if not self._keyEdited:
			return
		try:
			encryptedKey = protectString(self._apiKey)
		except SecureStorageError:
			# Translators: The decision service key could not be encrypted for storage.
			raise AuthenticationError(_("Could not save the Decision API key securely.")) from None
		cast(Any, config.conf)[self.configSectionName][self.name]["encryptedApiKey"] = encryptedKey
		self._keyEdited = False

	@override
	def createClient(self) -> GeminiDecisionClient:
		if self._keyLoadFailed:
			# Translators: A stored key cannot be decrypted on this Windows account or computer.
			raise AuthenticationError(
				_("The stored Decision API key could not be read. Please enter it again."),
			)
		return GeminiDecisionClient(self._apiKey, cancelCheck=self.getClientCancellationCheck())

	def testConnectionChanger(self, evt: Any) -> None:
		from ..settings import testConnection

		testConnection(self, evt.GetEventObject())
