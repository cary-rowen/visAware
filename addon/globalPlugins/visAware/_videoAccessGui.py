# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.

"""Video Access settings and language choice."""

from __future__ import annotations

from typing import Any, cast

import addonHandler
import config
import languageHandler
import wx
from gui.guiHelper import BoxSizerHelper
from gui.message import DefaultButton, MessageDialog
from gui.settingsDialogs import SettingsPanel

from .recogHandler import (
	AUTO_RECOGNITION_CURRENT_ENGINE_NAME,
	AUTO_RECOGNITION_IMAGE_DESCRIBER_MODE,
	ImageDescriberHandler,
	getAutoRecognitionEngineChoices,
)

addonHandler.initTranslation()


def getLocatorEngineChoices() -> list[tuple[str, str]]:
	return [
		(name, label)
		for name, label in getAutoRecognitionEngineChoices(AUTO_RECOGNITION_IMAGE_DESCRIBER_MODE)
		if name == AUTO_RECOGNITION_CURRENT_ENGINE_NAME
		or hasattr(ImageDescriberHandler.getEngine(name), "prompt")
	]


def languageLabel(language: str) -> str:
	if language == "both":
		# Translators: Read all subtitle languages, without filtering.
		return _("All subtitles")
	return languageHandler.getLanguageDescription(language) or language


class SubtitleLanguageDialog(MessageDialog):
	def __init__(self, languages: list[str]) -> None:
		self.languages = languages + ["both"]
		self.selection: tuple[str, bool] | None = None
		super().__init__(
			None,
			# Translators: Subtitle location succeeded. Count is the number of available languages.
			ngettext(
				"Subtitle area locked. Detected {count} subtitle language. Please choose which to read.",
				"Subtitle area locked. Detected {count} subtitle languages. Please choose which to read.",
				len(languages),
			).format(count=len(languages)),
			# Translators: Title of the subtitle language selection dialog.
			_("Video Access subtitle language"),
			buttons=(),
		)
		self.addButton(DefaultButton.OK, callback=self._confirm, defaultFocus=False)
		self.addButton(DefaultButton.CANCEL, fallbackAction=True)
		self.languageChoice.SetFocus()

	def _addContents(self, contentsSizer: BoxSizerHelper) -> None:
		self.languageChoice = contentsSizer.addLabeledControl(
			# Translators: The language choices returned by subtitle location.
			_("Subtitle &language:"),
			wx.Choice,
			choices=[languageLabel(language) for language in self.languages],
		)
		self.languageChoice.SetSelection(0)
		self.rememberChoice = contentsSizer.addItem(
			# Translators: Save a preferred subtitle language for future Video Access sessions.
			wx.CheckBox(self, label=_("&Remember this language choice")),
		)

	def _confirm(self, payload) -> None:
		# MessageDialog 销毁窗口前保存值，返回后不再访问控件。
		self.selection = (
			self.languages[self.languageChoice.GetSelection()],
			self.rememberChoice.IsChecked(),
		)


class VideoAccessPanel(SettingsPanel):
	# Translators: Settings for video subtitle recognition.
	title = _("VideoAccess")

	def makeSettings(self, sizer: wx.BoxSizer) -> None:
		helper = BoxSizerHelper(self, sizer=sizer)
		general = cast(Any, config.conf)["visAwareGeneral"]
		choices = getLocatorEngineChoices()
		configuredLocator = str(general.get("videoAccessLocatorEngine", AUTO_RECOGNITION_CURRENT_ENGINE_NAME))
		if configuredLocator not in dict(choices):
			# Translators: A saved engine that is disabled, missing, or cannot accept a location prompt.
			choices.append(
				(configuredLocator, _("Unavailable engine: {engine}").format(engine=configuredLocator)),
			)
		self.locatorValues = [name for name, _label in choices]
		control = helper.addLabeledControl(
			_("Subtitle location &engine:"),
			wx.Choice,
			choices=[label for _name, label in choices],
		)
		self.locatorChoice = control
		control.SetSelection(self.locatorValues.index(configuredLocator))
		preference = str(general.get("videoAccessSubtitleLanguage", ""))
		# Translators: Ask which detected subtitle language to read whenever Video Access starts.
		languageLabels = {
			"": _("Ask at startup"),
			"zh": languageLabel("zh"),
			"en": languageLabel("en"),
			"both": languageLabel("both"),
		}
		if preference and preference not in languageLabels:
			languageLabels[preference] = languageLabel(preference)
		self.languageValues = list(languageLabels)
		language = helper.addLabeledControl(
			# Translators: The saved subtitle preference; changes apply next time Video Access starts.
			_("Subtitle language (next start):"),
			wx.Choice,
			choices=list(languageLabels.values()),
		)
		self.languageChoice = language
		language.SetSelection(self.languageValues.index(preference))
		self.stopOnWindowChange = helper.addItem(
			wx.CheckBox(
				self,
				# Translators: Stop on switching apps or moving/resizing the video window; applies next session.
				label=_("Stop recognition when the &window changes (next start)"),
			),
		)
		self.stopOnWindowChange.SetValue(bool(general.get("videoAccessStopOnWindowChange", True)))
		windowNotice = wx.StaticText(
			self,
			label=_(
				"When unchecked, recognition continues in the original screen area."
				" Covering windows may be read or sent to the locator."
				" Restart recognition after moving or resizing the video window.",
			),
		)
		windowNotice.Wrap(self.scaleSize(420))
		helper.addItem(windowNotice)
		notice = wx.StaticText(
			self,
			label=_(
				"Focus the video window with subtitles visible before starting Video Access."
				" Windowed and fullscreen players are supported."
				" The selected engine locates subtitles and bundled RapidOCR reads them."
				" The locator uses the model and credentials from that engine's settings.",
			),
		)
		notice.Wrap(self.scaleSize(420))
		helper.addItem(notice)

	def onSave(self) -> None:
		general = cast(Any, config.conf)["visAwareGeneral"]
		locatorSelection = self.locatorChoice.GetSelection()
		general["videoAccessLocatorEngine"] = self.locatorValues[max(0, locatorSelection)]
		selection = self.languageChoice.GetSelection()
		general["videoAccessSubtitleLanguage"] = self.languageValues[max(0, selection)]
		general["videoAccessStopOnWindowChange"] = self.stopOnWindowChange.IsChecked()
