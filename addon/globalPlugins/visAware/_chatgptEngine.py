# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Shared settings for every engine that uses a ChatGPT plan."""

from __future__ import annotations

from typing import Any

import addonHandler

from ._chatgptAuth import getActiveAccount, getModels
from ._chatgptClient import fetchModels
from .exceptions import ApiError

addonHandler.initTranslation()


class ChatGPTEngineMixin:
	"""Adds account management and model selection; sign-in is shared by all engines."""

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
			ButtonEngineSetting(
				name="manageAccount",
				# Translators: The button that opens ChatGPT sign-in and account management.
				displayNameWithAccelerator=_("ChatGPT &account..."),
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

	def _requireModel(self) -> str:
		model = self.model
		if not model and getActiveAccount() is not None:
			# The first request can happen before the model list has been loaded.
			models = fetchModels()
			model = models[0][0] if models else ""
		if not model and getActiveAccount() is not None:
			# Translators: An error when no model is available to the ChatGPT account.
			raise ApiError(_("No models are available for this ChatGPT account."))
		# When signed out, building the request reports the sign-in error.
		return model

	def manageAccountChanger(self, evt: Any) -> None:
		from ._chatgptGui import ChatGPTAccountDialog

		parent = evt.GetEventObject().GetParent()
		previousAccount = getActiveAccount()
		with ChatGPTAccountDialog(parent) as dialog:
			dialog.ShowModal()
		account = getActiveAccount()
		if account is not None and (previousAccount is None or previousAccount.clientId != account.clientId):
			# Available models depend on the account, so do not keep an unavailable choice.
			models = getModels()
			if models and self._model not in dict(models):
				self.model = models[0][0]
		parent.updateDriverSettings()

	def fetchModelsChanger(self, evt: Any) -> None:
		from .engineSettingsUI import runSettingsAction
		import ui

		evt.Skip()
		account = getActiveAccount()
		ui.message(_("Fetching {engine} model list").format(engine=self.description))

		def onSuccess(models: list[tuple[str, str]]) -> None:
			if not models:
				ui.message(_("No models were found for {engine}.").format(engine=self.description))
				return
			ui.message(
				_("{engine} models loaded: {count}").format(engine=self.description, count=len(models)),
			)

		def isCurrent() -> bool:
			current = getActiveAccount()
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
