# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from __future__ import annotations

from typing import override

import addonHandler
import ui
import wx

from ..engineSettingsUI import AbstractEngineSettingsPanel, runSettingsAction
from ..exceptions import AuthenticationError, CancellationError
from .engine import BaseDecisionEngine, DecisionHandler
from .types import DecisionRequest, YesNoQuestion

addonHandler.initTranslation()


class DecisionPanel(AbstractEngineSettingsPanel):
	# Translators: Settings for the decision service shared by recognition features.
	title = _("AI decisions")
	handler = DecisionHandler

	@override
	def onSave(self) -> None:
		try:
			super().onSave()
		except AuthenticationError as error:
			ui.message(str(error))
			# NVDA keeps the settings dialog open when a panel raises ValueError.
			raise ValueError(str(error)) from error


def testConnection(engine: BaseDecisionEngine, button: wx.Button) -> None:
	try:
		client = engine.createClient()
	except AuthenticationError as error:
		ui.message(str(error))
		return
	checkCancelled = engine.getClientCancellationCheck()
	request = DecisionRequest(
		"Vis Aware connection test.",
		{"connection": YesNoQuestion("Does the input mention Vis Aware?")},
	)

	def isCurrent() -> bool:
		try:
			checkCancelled()
		except CancellationError:
			return False
		return True

	runSettingsAction(
		button,
		engine,
		lambda: client.evaluate(request, timeout=10),
		# Translators: A fixed text request to the decision service succeeded.
		lambda result: ui.message(_("Decision service connection succeeded.")),
		# Translators: A fixed text request to the decision service failed.
		lambda error: ui.message(_("Decision service connection failed: {error}").format(error=error)),
		isCurrent,
	)
