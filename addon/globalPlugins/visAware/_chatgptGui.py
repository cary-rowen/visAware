# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""ChatGPT sign-in dialog."""

from __future__ import annotations

from threading import Event, Thread

import addonHandler
import gui
from gui import guiHelper
from gui.nvdaControls import DPIScaledDialog
from logHandler import log
import ui
import wx

from ._chatgptAuth import consumeWelcome, getReturningEmail, signIn
from ._chatgptClient import fetchModels
from .exceptions import CancellationError, OCRError

addonHandler.initTranslation()


class ChatGPTSignInDialog(DPIScaledDialog):
	"""Signs in through the web browser, which takes the place of asking for a password."""

	def __init__(self, parent: wx.Window) -> None:
		# Translators: Title of the ChatGPT sign-in dialog.
		super().__init__(parent, title=_("Sign in to ChatGPT"))
		self._cancelEvent = Event()
		self._isClosing = False
		self._makeSettings()
		self.CentreOnParent()
		self.Bind(wx.EVT_CLOSE, self._onClose)

	def _makeSettings(self) -> None:
		mainSizer = wx.BoxSizer(wx.VERTICAL)
		helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
		description = wx.StaticText(
			self,
			label=_(
				# Translators: Explains ChatGPT plan usage in the ChatGPT sign-in dialog.
				"Complete eligible AI requests in Vis Aware with usage included in your ChatGPT plan "
				"or credits balance. This is separate from OpenAI API billing.",
			),
		)
		description.Wrap(self.scaleSize(500))
		helper.addItem(description)
		instructions = wx.StaticText(
			self,
			# Translators: Explains how to finish signing in to ChatGPT.
			label=_("Sign in and allow plan usage in your web browser, then return to Vis Aware."),
		)
		instructions.Wrap(self.scaleSize(500))
		helper.addItem(instructions)
		self._anotherAccountCheckBox: wx.CheckBox | None = None
		email = getReturningEmail()
		if email is not None:
			# Signing in reuses this account's registration unless the user chooses another account.
			self._anotherAccountCheckBox = helper.addItem(
				wx.CheckBox(
					self,
					label=_(
						# Translators: A check box in the ChatGPT sign-in dialog.
						# {account} is the email address of the account used before.
						"Sign in with a &different account than {account}",
					).format(account=email.replace("&", "&&"))
					if email
					# Translators: A check box in the ChatGPT sign-in dialog.
					else _("Sign in with a &different account"),
				),
			)
		buttons = guiHelper.ButtonHelper(wx.HORIZONTAL)
		# Translators: The button that opens the web browser to sign in to ChatGPT.
		self._signInButton = buttons.addButton(self, id=wx.ID_OK, label=_("&Continue in browser"))
		# Translators: Button for cancelling login.
		self._cancelButton = buttons.addButton(self, id=wx.ID_CANCEL, label=_("&Cancel"))
		helper.addDialogDismissButtons(buttons, separated=True)
		self.Bind(wx.EVT_BUTTON, self._onSignIn, id=wx.ID_OK)
		self.Bind(wx.EVT_BUTTON, self._onCancel, id=wx.ID_CANCEL)
		mainSizer.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL)
		mainSizer.Fit(self)
		self.SetSizer(mainSizer)
		self.AffirmativeId = wx.ID_OK
		self.EscapeId = wx.ID_CANCEL
		self._signInButton.SetFocus()

	def _onSignIn(self, evt: wx.CommandEvent) -> None:
		if not self._signInButton.IsEnabled():
			return
		# Move focus before disabling the focused button so keyboard users are not stranded.
		self._cancelButton.SetFocus()
		self._signInButton.Disable()
		# Translators: Reported when the web browser opens for ChatGPT sign-in.
		ui.message(_("Continue signing in to ChatGPT in your web browser"))
		useAnotherAccount = bool(self._anotherAccountCheckBox and self._anotherAccountCheckBox.IsChecked())
		Thread(
			target=self._signInWorker,
			args=(useAnotherAccount,),
			name="ChatGPTSignIn",
			daemon=True,
		).start()

	def _signInWorker(self, useAnotherAccount: bool) -> None:
		try:
			signIn(self._checkCancelled, useAnotherAccount=useAnotherAccount)
			modelError = self._fetchModels()
		except CancellationError:
			return
		except OCRError as e:
			log.warning(f"ChatGPT sign-in failed: {e}")
			wx.CallAfter(self._onSignInFailed, str(e))
		except Exception as e:
			# Exception details could contain credentials, so only the type is logged.
			log.error(f"Unexpected ChatGPT sign-in failure: {type(e).__name__}")
			# Translators: An unexpected error while signing in to ChatGPT.
			wx.CallAfter(self._onSignInFailed, _("ChatGPT sign-in failed unexpectedly."))
		else:
			wx.CallAfter(self._onSignedIn, modelError)

	def _fetchModels(self) -> str:
		try:
			fetchModels(self._checkCancelled)
		except CancellationError:
			raise
		except OCRError as e:
			# The sign-in is already saved, so this can be retried with Fetch models.
			return str(e)
		return ""

	def _checkCancelled(self) -> None:
		if self._cancelEvent.is_set():
			raise CancellationError("ChatGPT sign-in cancelled.", self._cancelEvent)

	def _onSignedIn(self, modelError: str) -> None:
		if not self or self._isClosing:
			return
		self._isClosing = True
		self.Raise()
		if modelError:
			gui.messageBox(
				# Translators: Shown when sign-in succeeded but models could not be loaded.
				_("You are signed in, but the models could not be loaded: {message}").format(
					message=modelError,
				),
				self.GetTitle(),
				wx.OK | wx.ICON_WARNING,
				self,
			)
		else:
			# The web browser usually still has focus, so report success before showing a dialog.
			# Translators: Reported after signing in to ChatGPT.
			ui.message(_("Signed in to ChatGPT"))
			self._showWelcome()
		self.EndModal(wx.ID_OK)

	def _showWelcome(self) -> None:
		try:
			showWelcome = consumeWelcome()
		except OCRError:
			log.warning("Could not save the ChatGPT welcome state.", exc_info=True)
			return
		if not showWelcome:
			return
		with wx.MessageDialog(
			self,
			_(
				# Translators: Shown once after the first ChatGPT sign-in.
				"Eligible AI requests in Vis Aware will use your ChatGPT plan. "
				"You can manage usage in ChatGPT settings.",
			),
			# Translators: Title of the message shown after the first ChatGPT sign-in.
			_("You're using your ChatGPT plan"),
			wx.OK | wx.ICON_INFORMATION,
		) as dialog:
			# Translators: The button that dismisses the first ChatGPT sign-in message.
			dialog.SetOKLabel(_("Got it"))
			dialog.ShowModal()

	def _onSignInFailed(self, message: str) -> None:
		if not self or self._isClosing:
			return
		self.Raise()
		self._signInButton.Enable()
		gui.messageBox(
			message,
			# Translators: Title of the ChatGPT sign-in error dialog.
			_("ChatGPT Sign-in Failed"),
			wx.OK | wx.ICON_ERROR,
			self,
		)
		self._signInButton.SetFocus()

	def _onCancel(self, evt: wx.CommandEvent) -> None:
		self._isClosing = True
		self._cancelEvent.set()
		self.EndModal(wx.ID_CANCEL)

	def _onClose(self, evt: wx.CloseEvent) -> None:
		self._isClosing = True
		self._cancelEvent.set()
		evt.Skip()

	def Destroy(self) -> bool:
		self._isClosing = True
		self._cancelEvent.set()
		return super().Destroy()
