# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Image description with a ChatGPT plan."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from threading import Event
from typing import Any

import addonHandler

from .._chatgptClient import (
	ResponseStreamState,
	buildRequestParams,
	getResponseText,
	sendRequest,
)
from .._chatgptEngine import ChatGPTEngineMixin
from ..engineSettings import BooleanEngineSetting, TextInputEngineSetting
from ..exceptions import ApiError
from ..recogHandler import RecognitionRequest
from . import openaiCompatibleImage

addonHandler.initTranslation()


class CustomContentRecognizer(ChatGPTEngineMixin, openaiCompatibleImage.CustomContentRecognizer):
	"""Describes images with the signed-in user's ChatGPT plan."""

	name = "chatgptImage"
	# Translators: The description of engines that use the user's ChatGPT plan.
	description = _("ChatGPT plan")

	@property
	def supportedSettings(self) -> list[Any]:
		return [
			*self._chatgptSettings(),
			self.autoRecognitionModelSetting(),
			BooleanEngineSetting(
				"useStreaming",
				# Translators: The label for an engine setting to enable streaming output.
				_("&Enable streaming output (if available)"),
			),
			self.imageQualitySetting(),
			TextInputEngineSetting(
				"prompt",
				# Translators: The label for a setting to customize the image description prompt.
				displayNameWithAccelerator=_("Custom &prompt"),
				multiline=True,
				configKey="promptV2",
			),
			self.autoRecognitionPromptSetting(),
		]

	def _buildRequestParams(self, imageContent: bytes, request: RecognitionRequest) -> dict[str, Any]:
		cancelCheck = getattr(request, "cancellationChecker", None)
		return buildRequestParams(
			{
				"model": self._requireModel(cancelCheck),
				"input": [
					self._buildInitialUserMessage(imageContent, getattr(request, "prompt", None)),
				],
			},
			timeout=openaiCompatibleImage.REQUEST_TIMEOUT,
			cancelCheck=cancelCheck,
		)

	def _buildInitialUserMessage(self, imageContent: bytes, prompt: str | None = None) -> dict[str, Any]:
		return {
			"role": "user",
			"content": [
				{
					"type": "input_image",
					"image_url": f"data:image/jpeg;base64,{imageContent.decode('ascii')}",
					"detail": "high",
				},
				{"type": "input_text", "text": prompt if prompt is not None else self.prompt},
			],
		}

	def _getApiResult(self, requestParams: dict[str, Any], cancellationEvent: Event) -> dict[str, Any]:
		response = sendRequest(requestParams)
		self._checkCancelled(cancellationEvent)
		return response

	def extractText(self, apiResult: dict[str, Any]) -> str:
		return getResponseText(apiResult).strip()

	def _resetStreamingState(self) -> None:
		self._responseState = ResponseStreamState()
		self._lastQuestionResponse = None

	def processStreamChunk(self, chunk: bytes, request: RecognitionRequest) -> str | None:
		return self._responseState.consume(chunk)

	def _getStreamingResponse(self, fullResponseText: str) -> dict[str, Any]:
		response = self._responseState.buildResponse()
		self._lastQuestionResponse = deepcopy(response)
		return response

	def askQuestion(
		self,
		context: Any,
		question: str,
		cancellationChecker: Callable[[], None] | None = None,
	) -> str:
		self._checkQuestionCancelled(cancellationChecker)
		response = sendRequest(
			self._buildQuestionRequestParams(context, question, False, cancellationChecker),
		)
		self._checkQuestionCancelled(cancellationChecker)
		answer = self._validateQuestionAnswer(getResponseText(response))
		self._lastQuestionResponse = deepcopy(response)
		return answer

	def _buildQuestionRequestParams(
		self,
		context: Any,
		question: str,
		stream: bool,
		cancellationChecker: Callable[[], None] | None = None,
	) -> dict[str, Any]:
		# Responses are not stored by the server, so each question includes the conversation.
		imageContent = self.prepareImageContentFromImage(self._getConversationImage(context))
		messages = [
			self._buildInitialUserMessage(imageContent),
			self._assistantMessage(
				getattr(context, "response", None),
				getattr(context, "initialText", ""),
			),
		]
		for turn in getattr(context, "turns", []) or []:
			role = getattr(turn, "role", "")
			text = str(getattr(turn, "text", "")).strip()
			if role == "assistant":
				messages.append(self._assistantMessage(getattr(turn, "response", None), text))
			elif role == "user" and text:
				messages.append({"role": "user", "content": text})
		messages.append({"role": "user", "content": question})
		return buildRequestParams(
			{"model": self._requireModel(cancellationChecker), "input": messages},
			timeout=openaiCompatibleImage.REQUEST_TIMEOUT,
			cancelCheck=cancellationChecker,
		)

	@staticmethod
	def _assistantMessage(response: Any, text: str) -> dict[str, Any]:
		if isinstance(response, dict):
			try:
				text = getResponseText(response) or text
			except ApiError:
				pass
		return {"role": "assistant", "content": str(text)}
