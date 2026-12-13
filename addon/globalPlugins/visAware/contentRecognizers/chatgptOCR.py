# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""OCR with a ChatGPT plan."""

from __future__ import annotations

from threading import Event
from typing import Any

import addonHandler

from .._chatgptClient import buildRequestParams, getResponseText, sendRequest
from .._chatgptEngine import ChatGPTEngineMixin
from ..engineSettings import TextInputEngineSetting
from ..recogHandler import RecognitionRequest
from . import openaiCompatibleOCR

addonHandler.initTranslation()

OCR_SCHEMA: dict[str, Any] = {
	"type": "object",
	"properties": {
		"lines": {
			"type": "array",
			"items": {
				"type": "object",
				"properties": {
					"words": {
						"type": "array",
						"items": {
							"type": "object",
							"properties": {
								"text": {"type": "string"},
								"box2d": {
									"type": "array",
									"items": {"type": "number"},
									"minItems": 4,
									"maxItems": 4,
								},
							},
							"required": ["text", "box2d"],
							"additionalProperties": False,
						},
					},
				},
				"required": ["words"],
				"additionalProperties": False,
			},
		},
	},
	"required": ["lines"],
	"additionalProperties": False,
}


class CustomContentRecognizer(ChatGPTEngineMixin, openaiCompatibleOCR.CustomContentRecognizer):
	"""Recognizes text with the signed-in user's ChatGPT plan."""

	name = "chatgptOCR"
	# Translators: The description of engines that use the user's ChatGPT plan.
	description = _("ChatGPT plan")

	@property
	def supportedSettings(self) -> list[Any]:
		return [
			*self._chatgptSettings(),
			self.autoRecognitionModelSetting(),
			self.imageQualitySetting(),
			TextInputEngineSetting(
				"prompt",
				# Translators: The label for a setting to customize the OCR prompt.
				displayNameWithAccelerator=_("Custom &prompt"),
				multiline=True,
				configKey="promptV2",
			),
			self.autoRecognitionPromptSetting(),
		]

	def _buildRequestParams(self, imageContent: bytes, request: RecognitionRequest) -> dict[str, Any]:
		prompt = getattr(request, "prompt", None) or self.prompt
		cancelCheck = getattr(request, "cancellationChecker", None)
		payload: dict[str, Any] = {
			"model": self._requireModel(cancelCheck),
			"instructions": "You are an OCR engine. Return only the requested OCR result.",
		}
		if not request.textResult:
			if prompt == openaiCompatibleOCR.PLAIN_OCR_PROMPT:
				prompt = openaiCompatibleOCR.OCR_PROMPT
			else:
				prompt = f"{openaiCompatibleOCR.OCR_PROMPT}\nAdditional instruction: {prompt}"
			payload["text"] = {
				"format": {
					"type": "json_schema",
					"name": "ocr_result",
					"strict": True,
					"schema": OCR_SCHEMA,
				},
			}
		payload["input"] = [
			{
				"role": "user",
				"content": [
					{
						"type": "input_image",
						"image_url": f"data:image/jpeg;base64,{imageContent.decode('ascii')}",
						"detail": "high",
					},
					{"type": "input_text", "text": prompt},
				],
			},
		]
		return buildRequestParams(
			payload,
			timeout=openaiCompatibleOCR.REQUEST_TIMEOUT,
			cancelCheck=cancelCheck,
		)

	def _getApiResult(self, requestParams: dict[str, Any], cancellationEvent: Event) -> dict[str, Any]:
		response = sendRequest(requestParams)
		self._checkCancelled(cancellationEvent)
		return response

	def extractText(self, apiResult: dict[str, Any]) -> str:
		return getResponseText(apiResult).strip()

	def _convertToLineResultFormat(self, apiResult: dict[str, Any]) -> list:
		# The inherited parser validates the boxes and converts their coordinates.
		return super()._convertToLineResultFormat(
			{
				"choices": [
					{
						"index": 0,
						"finish_reason": "stop",
						"message": {"role": "assistant", "content": getResponseText(apiResult)},
					},
				],
			},
		)
