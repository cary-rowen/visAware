# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Shared settings for every engine that uses a ChatGPT plan."""

from __future__ import annotations

from typing import Any

import addonHandler
from logHandler import log

from ._chatgptAuth import USAGE_SETTINGS_URL, CancelCheck, getAccount, getModels, signOut
from ._chatgptClient import fetchModels
from .exceptions import ApiError

addonHandler.initTranslation()

# Shown only while signed in.
_SIGNED_IN_SETTINGS = ("manageUsage", "fetchModels")


def _isSignedIn() -> bool:
	account = getAccount()
	return account is not None and account.isSignedIn


class ChatGPTEngineMixin:
	"""Adds account management and model selection; the account is shared by all engines."""

	_model: str = ""

	@property
	def model(self) -> str:
		if self._model:
			return self._model
		models = getModels()
		return models[0][0] if models else ""

	@model.setter
	def model(self, value: str) -> None:
		self._model = value.strip() if value else ""

	@property
	def availableModels(self) -> dict:
		models = dict(getModels())
		if self.model:
			models.setdefault(self.model, self.model)
		return self.generateStringSettings(models)

	def _chatgptSettings(self) -> list[Any]:
		from .engineSettings import ButtonEngineSetting, ChoiceEngineSetting

		return [
			ButtonEngineSetting(name="manageAccount", displayNameWithAccelerator=self._accountActionLabel),
			ButtonEngineSetting(
				name="manageUsage",
				# Translators: The button that opens ChatGPT usage settings in the web browser.
				displayNameWithAccelerator=_("Manage &usage"),
			),
			ButtonEngineSetting(
				name="fetchModels",
				# Translators: The label for a model discovery button.
				displayNameWithAccelerator=_("&Fetch models"),
			),
			ChoiceEngineSetting(
				name="model",
				# Translators: The model list for an engine that uses the user's ChatGPT plan.
				displayNameWithAccelerator=_("&Model (using ChatGPT plan)"),
				optionsPropertyName="availableModels",
			),
		]

	@property
	def _accountActionLabel(self) -> str:
		account = getAccount()
		if account is None:
			# Translators: The button that opens the ChatGPT sign-in dialog.
			return _("Sign in to ChatGPT...")
		email = account.email.replace("&", "&&")
		if account.isSignedIn:
			if email:
				# Translators: The button that signs out of ChatGPT. {account} is the account's email address.
				return _("Sign out of ChatGPT ({account})").format(account=email)
			# Translators: The button that signs out of ChatGPT.
			return _("Sign out of ChatGPT")
		if email:
			# Translators: The button for signing in again after the ChatGPT sign-in expired.
			# {account} is the account's email address.
			return _("Sign in to ChatGPT again ({account})...").format(account=email)
		# Translators: The button for signing in again after the ChatGPT sign-in expired.
		return _("Sign in to ChatGPT again...")

	def isSupported(self, settingName: str) -> bool:
		if settingName in _SIGNED_IN_SETTINGS and not _isSignedIn():
			return False
		return super().isSupported(settingName)

	def _requireModel(self, cancelCheck: CancelCheck = None) -> str:
		"""Returns the model for a request; call it from the request's worker thread."""
		model = self.model
		if not model and _isSignedIn():
			# The first request can happen before the model list has been loaded.
			models = fetchModels(cancelCheck)
			model = models[0][0] if models else ""
		if not model and _isSignedIn():
			# Translators: An error when no model is available to the ChatGPT account.
			raise ApiError(_("No models are available for this ChatGPT account."))
		# When signed out, building the request reports the sign-in error.
		return model

	def manageAccountChanger(self, evt: Any) -> None:
		button = evt.GetEventObject()
		parent = button.GetParent()
		if _isSignedIn():
			self._signOut(button, parent)
			return
		from ._chatgptGui import ChatGPTSignInDialog

		with ChatGPTSignInDialog(parent) as dialog:
			dialog.ShowModal()
		# Available models depend on the account, so do not keep an unavailable choice.
		models = getModels()
		if models and self._model not in dict(models):
			self.model = models[0][0]
		parent.updateDriverSettings()

	def _signOut(self, button: Any, parent: Any) -> None:
		from .engineSettingsUI import runSettingsAction
		import gui
		import ui
		import wx

		if (
			gui.messageBox(
				# Translators: Confirmation before signing out of a ChatGPT account.
				_("Are you sure you want to sign out of this ChatGPT account?"),
				# Translators: Title of the ChatGPT sign-out confirmation.
				_("Sign out of ChatGPT"),
				wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
				parent,
			)
			!= wx.YES
		):
			return

		def onSuccess(isRevoked: bool) -> None:
			if isRevoked:
				# Translators: Reported after signing out of ChatGPT.
				ui.message(_("Signed out of ChatGPT"))
				return
			gui.messageBox(
				_(
					# Translators: Shown when local sign-out succeeded but OpenAI did not confirm it.
					"You are signed out on this computer, but OpenAI did not confirm it. "
					"You can disconnect Vis Aware in ChatGPT settings.",
				),
				self.description,
				wx.OK | wx.ICON_WARNING,
				parent,
			)

		# Not cancellable: leaving the settings must not leave the account half signed out.
		runSettingsAction(
			button,
			self,
			signOut,
			onSuccess,
			lambda message: gui.messageBox(message, self.description, wx.OK | wx.ICON_ERROR, parent),
			lambda: True,
		)

	def manageUsageChanger(self, evt: Any) -> None:
		import os

		import gui
		import wx

		try:
			os.startfile(USAGE_SETTINGS_URL)
		except OSError:
			log.warning("Could not open ChatGPT usage settings.", exc_info=True)
			gui.messageBox(
				# Translators: An error when the browser cannot be opened. {url} is a web address.
				_("Could not open {url}").format(url=USAGE_SETTINGS_URL),
				self.description,
				wx.OK | wx.ICON_ERROR,
				evt.GetEventObject().GetParent(),
			)

	def fetchModelsChanger(self, evt: Any) -> None:
		from .engineSettingsUI import runSettingsAction
		import ui

		evt.Skip()
		account = getAccount()
		ui.message(_("Fetching {engine} model list").format(engine=self.description))

		def onSuccess(models: list[tuple[str, str]]) -> None:
			if not models:
				ui.message(_("No models were found for {engine}.").format(engine=self.description))
				return
			ui.message(
				_("{engine} models loaded: {count}").format(engine=self.description, count=len(models)),
			)

		def isCurrent() -> bool:
			current = getAccount()
			return (account and account.clientId) == (current and current.clientId)

		runSettingsAction(
			evt.GetEventObject(),
			self,
			fetchModels,
			onSuccess,
			lambda message: ui.message(
				_("Could not fetch {engine} models: {message}").format(
					engine=self.description,
					message=message,
				),
			),
			isCurrent,
		)
