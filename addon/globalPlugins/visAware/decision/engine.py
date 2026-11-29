# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from collections.abc import Callable
from threading import Event
from typing import override

import addonHandler

from ..abstractEngine import AbstractEngine, AbstractEngineHandler
from ..exceptions import ApiError, CancellationError
from . import engines
from .types import DecisionClient

addonHandler.initTranslation()

DECISION_CONFIG_SECTION = "visAwareDecision"


class BaseDecisionEngine(AbstractEngine):
	configSectionName = DECISION_CONFIG_SECTION

	def __init__(self) -> None:
		super().__init__()
		self._clientGeneration = Event()

	@override
	def cancel(self) -> None:
		self._clientGeneration.set()
		self._clientGeneration = Event()

	@override
	def terminate(self) -> None:
		self.cancel()

	def getClientCancellationCheck(self) -> Callable[[], None]:
		engineGeneration = self._clientGeneration
		handlerGeneration = DecisionHandler.generation

		def check() -> None:
			if engineGeneration.is_set() or handlerGeneration.is_set():
				# Translators: A decision became obsolete after settings changed or the add-on stopped.
				raise CancellationError(_("Decision request cancelled."))

		return check

	def createClient(self) -> DecisionClient:
		raise NotImplementedError


class DecisionHandler(AbstractEngineHandler):
	engineClass = BaseDecisionEngine
	enginePackageName = ".decision.engines"
	enginePackage = engines
	configSectionName = DECISION_CONFIG_SECTION
	defaultEnginePriorityList = ["gemini"]
	mandatoryClassName = "DecisionEngine"
	generation = Event()

	@classmethod
	@override
	def initialize(cls) -> None:
		if cls.isInitialized:
			return
		cls.generation = Event()
		super().initialize()

	@classmethod
	@override
	def handlePostConfigProfileSwitch(cls) -> None:
		cls.generation.set()
		cls.generation = Event()
		super().handlePostConfigProfileSwitch()

	@classmethod
	@override
	def terminate(cls) -> None:
		cls.generation.set()
		super().terminate()

	@classmethod
	def createClient(cls) -> DecisionClient:
		engine = cls.getCurrentEngine()
		if not cls.isInitialized or not isinstance(engine, BaseDecisionEngine):
			# Translators: No decision engine is available in the running add-on.
			raise ApiError(_("No decision engine is available."))
		return engine.createClient()
