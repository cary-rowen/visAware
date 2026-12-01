# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""ChatGPT sign-in and account management dialog."""

from __future__ import annotations

from collections.abc import Callable
import os
from threading import Event, Thread
from typing import Any

import addonHandler
import gui
from gui import guiHelper
from gui.nvdaControls import DPIScaledDialog
from logHandler import log
import ui
import wx

from ._chatgptAuth import (
	USAGE_SETTINGS_URL,
	ChatGPTAccount,
	consumeWelcome,
	getAccounts,
	setActiveAccount,
	signIn,
	signOut,
)
from ._chatgptClient import fetchModels
from .exceptions import CancellationError, OCRError

addonHandler.initTranslation()


class ChatGPTAccountDialog(DPIScaledDialog):
	def __init__(self, parent: wx.Window) -> None:
		# Translators: Title of the ChatGPT account dialog.
		super().__init__(parent, title=_("ChatGPT account"))
		self._accounts: list[ChatGPTAccount] = []
		self._cancelEvent = Event()
		self._isBusy = False
		self._isClosing = False
		self._makeControls()
		self.CentreOnParent()
		self.Bind(wx.EVT_CLOSE, self._onClose)
		(self._accountList if self._accounts else self._signInButton).SetFocus()

	def _makeControls(self) -> None:
		mainSizer = wx.BoxSizer(wx.VERTICAL)
		helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
		description = wx.StaticText(
			self,
			label=_(
				# Translators: Explains ChatGPT plan usage in the account dialog.
				"Complete eligible AI requests in Vis Aware with usage included in your ChatGPT plan "
				"or credits balance. This is separate from OpenAI API billing.",
			),
		)
		description.Wrap(self.scaleSize(500))
		helper.addItem(description)
		# Translators: The list of saved ChatGPT accounts.
		self._accountList = helper.addLabeledControl(_("&Account:"), wx.Choice, choices=[])
		self._accountList.Bind(wx.EVT_CHOICE, self._onAccountChanged)
		actions = guiHelper.ButtonHelper(wx.HORIZONTAL)
		# Translators: The button that starts ChatGPT sign-in in the web browser.
		self._signInButton = actions.addButton(self, label=_("&Continue with ChatGPT"))
		self._signInButton.Bind(wx.EVT_BUTTON, self._onSignIn)
		# Translators: The button that uses the selected ChatGPT account for requests.
		self._useButton = actions.addButton(self, label=_("&Use this account"))
		self._useButton.Bind(wx.EVT_BUTTON, self._onUseAccount)
		# Translators: The button that signs out of the selected ChatGPT account.
		self._signOutButton = actions.addButton(self, label=_("Sign &out"))
		self._signOutButton.Bind(wx.EVT_BUTTON, self._onSignOut)
		# Translators: The button that opens ChatGPT usage settings in the web browser.
		self._usageButton = actions.addButton(self, label=_("&Manage usage"))
		self._usageButton.Bind(wx.EVT_BUTTON, self._onManageUsage)
		helper.addItem(actions)
		buttons = guiHelper.ButtonHelper(wx.HORIZONTAL)
		# Translators: The button that closes the ChatGPT account dialog and cancels a pending sign-in.
		self._closeButton = buttons.addButton(self, id=wx.ID_CANCEL, label=_("Close"))
		helper.addDialogDismissButtons(buttons, separated=True)
		self.Bind(wx.EVT_BUTTON, self._onCancel, id=wx.ID_CANCEL)
		self.EscapeId = wx.ID_CANCEL
		# Fill the list before sizing the dialog so long email addresses fit.
		self._refreshAccounts()
		mainSizer.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL)
		mainSizer.Fit(self)
		self.SetSizer(mainSizer)

	def _formatAccount(self, account: ChatGPTAccount) -> str:
		# Translators: A saved ChatGPT account that has no email address.
		label = account.email or _("ChatGPT account")
		if sum(item.email == account.email for item in self._accounts) > 1:
			# One email address can belong to several workspaces.
			label = f"{label} ({account.clientId[-6:]})"
		if not account.isSignedIn:
			# Translators: A saved ChatGPT account that is signed out. {account} is its label.
			return _("{account}, signed out").format(account=label)
		if not account.isPlanEnabled:
			# Translators: A ChatGPT account without permission to use its plan. {account} is its label.
			return _("{account}, plan usage not enabled").format(account=label)
		if account.isActive:
			# Translators: The ChatGPT account used for requests. {account} is its label.
			return _("{account}, using ChatGPT plan").format(account=label)
		return label

	def _refreshAccounts(self) -> None:
		self._accounts = getAccounts()
		self._accountList.Clear()
		self._accountList.AppendItems([self._formatAccount(account) for account in self._accounts])
		# Translators: The choice for signing in to another ChatGPT account.
		self._accountList.Append(_("Add an account"))
		selection = next((index for index, item in enumerate(self._accounts) if item.isActive), 0)
		self._accountList.SetSelection(selection)
		self._updateButtons()

	def _getSelectedAccount(self) -> ChatGPTAccount | None:
		index = self._accountList.GetSelection()
		return self._accounts[index] if 0 <= index < len(self._accounts) else None

	def _updateButtons(self) -> None:
		account = self._getSelectedAccount()
		canSignOut = account is not None and account.isSignedIn
		canUse = account is not None and account.isSignedIn and not account.isActive
		self._accountList.Enable(not self._isBusy)
		self._signInButton.Enable(not self._isBusy)
		self._useButton.Enable(not self._isBusy and canUse)
		self._signOutButton.Enable(not self._isBusy and canSignOut)

	def _onAccountChanged(self, evt: wx.CommandEvent) -> None:
		self._updateButtons()

	def _checkCancelled(self) -> None:
		if self._cancelEvent.is_set():
			raise CancellationError("ChatGPT account action cancelled.", self._cancelEvent)

	def _run(self, action: Callable[[], Any], onSuccess: Callable[[Any], None]) -> None:
		if self._isBusy:
			return
		self._isBusy = True
		# Move focus before disabling the focused button so keyboard users are not stranded.
		self._closeButton.SetFocus()
		self._updateButtons()

		def work() -> None:
			try:
				result = action()
			except CancellationError:
				return
			except OCRError as e:
				log.warning(f"ChatGPT account action failed: {e}")
				wx.CallAfter(self._finish, None, None, str(e))
			except Exception as e:
				# Exception details could contain credentials, so only the type is logged.
				log.error(f"Unexpected ChatGPT account failure: {type(e).__name__}")
				# Translators: An unexpected error while managing a ChatGPT account.
				wx.CallAfter(self._finish, None, None, _("The ChatGPT account action failed unexpectedly."))
			else:
				wx.CallAfter(self._finish, onSuccess, result, None)

		Thread(target=work, name="ChatGPTAccount", daemon=True).start()

	def _finish(self, onSuccess: Callable[[Any], None] | None, result: Any, error: str | None) -> None:
		if not self or self._isClosing:
			return
		self._isBusy = False
		self._refreshAccounts()
		self._accountList.SetFocus()
		if error is not None:
			self._showMessage(error, wx.ICON_ERROR)
		elif onSuccess is not None:
			onSuccess(result)

	def _showMessage(self, message: str, icon: int) -> None:
		gui.messageBox(message, self.GetTitle(), wx.OK | icon, self)

	def _onSignIn(self, evt: wx.CommandEvent) -> None:
		account = self._getSelectedAccount()
		clientId = account.clientId if account else None
		# Translators: Reported when the web browser opens for ChatGPT sign-in.
		ui.message(_("Continue signing in to ChatGPT in your web browser"))

		def action() -> tuple[ChatGPTAccount, str]:
			signedIn = signIn(clientId, self._checkCancelled)
			if not signedIn.isPlanEnabled:
				return signedIn, ""
			try:
				fetchModels(self._checkCancelled)
			except CancellationError:
				raise
			except OCRError as e:
				# The sign-in is already saved, so this can be retried with Fetch models.
				return signedIn, str(e)
			return signedIn, ""

		self._run(action, self._onSignedIn)

	def _onSignedIn(self, result: tuple[ChatGPTAccount, str]) -> None:
		account, modelError = result
		self.Raise()
		if not account.isPlanEnabled:
			self._showMessage(
				_(
					# Translators: Shown when the user signed in without allowing ChatGPT plan usage.
					"You are signed in, but ChatGPT plan usage is not enabled. To use this engine, "
					"choose Continue with ChatGPT again and allow plan usage, or use another engine "
					"with your own API key.",
				),
				wx.ICON_WARNING,
			)
			return
		if modelError:
			self._showMessage(
				# Translators: Shown when sign-in succeeded but models could not be loaded.
				_("You are signed in, but the models could not be loaded: {message}").format(
					message=modelError,
				),
				wx.ICON_WARNING,
			)
			return
		# The web browser usually still has focus, so report success before showing a dialog.
		# Translators: Reported after signing in to ChatGPT.
		ui.message(_("Signed in to ChatGPT"))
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

	def _onUseAccount(self, evt: wx.CommandEvent) -> None:
		account = self._getSelectedAccount()
		if account is None:
			return

		def action() -> None:
			setActiveAccount(account.clientId)
			if account.isPlanEnabled:
				fetchModels(self._checkCancelled)

		# Translators: Reported after switching to another ChatGPT account.
		self._run(action, lambda result: ui.message(_("ChatGPT account switched")))

	def _onSignOut(self, evt: wx.CommandEvent) -> None:
		account = self._getSelectedAccount()
		if account is None:
			return
		if (
			gui.messageBox(
				# Translators: Confirmation before signing out of a ChatGPT account.
				_("Are you sure you want to sign out of this ChatGPT account?"),
				# Translators: Title of the ChatGPT sign-out confirmation.
				_("Sign out of ChatGPT"),
				wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
				self,
			)
			!= wx.YES
		):
			return
		# Not cancellable: closing the dialog must not leave the account half signed out.
		self._run(lambda: signOut(account.clientId), self._onSignedOut)

	def _onSignedOut(self, isRevoked: bool) -> None:
		if isRevoked:
			# Translators: Reported after signing out of ChatGPT.
			ui.message(_("Signed out of ChatGPT"))
			return
		self._showMessage(
			_(
				# Translators: Shown when local sign-out succeeded but OpenAI did not confirm it.
				"You are signed out on this computer, but OpenAI did not confirm it. "
				"You can disconnect Vis Aware in ChatGPT settings.",
			),
			wx.ICON_WARNING,
		)

	def _onManageUsage(self, evt: wx.CommandEvent) -> None:
		try:
			os.startfile(USAGE_SETTINGS_URL)
		except OSError:
			log.warning("Could not open ChatGPT usage settings.", exc_info=True)
			# Translators: An error when the browser cannot be opened. {url} is a web address.
			self._showMessage(_("Could not open {url}").format(url=USAGE_SETTINGS_URL), wx.ICON_ERROR)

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
