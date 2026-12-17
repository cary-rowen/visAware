# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Computer-use agent engine that uses a ChatGPT plan."""

from __future__ import annotations

from typing import Any

import addonHandler

from ..._chatgptAuth import checkSignedIn
from ..._chatgptEngine import ChatGPTEngineMixin
from ..chatgpt import ChatGPTAgentClient
from ..engine import BaseAgentEngine

addonHandler.initTranslation()


class AgentEngine(ChatGPTEngineMixin, BaseAgentEngine):
	"""Computer-use agent engine backed by the signed-in user's ChatGPT plan."""

	name = "chatgpt"
	# Translators: The description of engines that use the user's ChatGPT plan.
	description = _("ChatGPT plan")

	@property
	def supportedSettings(self) -> list[Any]:
		return [*self._chatgptSettings(), self._imageQualitySetting()]

	@classmethod
	def check(cls) -> bool:
		return True

	def createClient(self) -> ChatGPTAgentClient:
		# This also runs on the main thread before the Agent starts, so it must not use the network.
		checkSignedIn()
		return ChatGPTAgentClient(self.model, self.imageQuality, self._requireModel)
