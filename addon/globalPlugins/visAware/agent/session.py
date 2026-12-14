# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Agent session loop for foreground-window computer use."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event, Thread
import time
from typing import TYPE_CHECKING

import addonHandler
from logHandler import log
import ui
import wx

from ..requestLogging import isVerboseDebugLoggingEnabled
from ..exceptions import ApiError, AuthenticationError, CancellationError, NetworkError
from ..cues import CueType
from .actions import (
	ActionExecutionError,
	AgentAction,
	captureScreen,
	executeAction,
	getActiveAgentWindow,
	getForegroundWindowInfo,
	isScreenshotCurrent,
	waitSeconds,
	releaseHeldInputs,
)
from .client import createAgentClient
from .decision import AgentDecision

if TYPE_CHECKING:
	from .._taskCues import TaskCueManager
	from .actions import ActionResult, BoundWindow, Screenshot

addonHandler.initTranslation()

MAX_STEPS = 25
UNCHANGED_SCREEN_LIMIT = 3
ACTION_DELAY_SECONDS = 2.5
ACTION_FAILURE_LIMIT = 3
WAIT_FOR_CHANGE_POLL_SECONDS = 0.25
REQUEST_THREAD_JOIN_TIMEOUT_SECONDS = 0.2
AskUserCallback = Callable[[str, Event], str | None]
ConfirmCallback = Callable[[str, Event], bool]
_WAIT_ACTIONS = ("wait", "wait_5_seconds", "wait_for_change")
_PASSIVE_ACTIONS = (
	*_WAIT_ACTIONS,
	"key_down",
	"key_up",
	"mouse_down",
	"mouse_up",
	"left_mouse_down",
	"left_mouse_up",
)


class AgentSession:
	def __init__(
		self,
		goal: str,
		taskCues: TaskCueManager,
		onDone: Callable[["AgentSession"], None] | None = None,
		askUser: AskUserCallback | None = None,
		confirm: ConfirmCallback | None = None,
	) -> None:
		self.goal = goal
		self._taskCues = taskCues
		self._cueHandle: Event | None = None
		self._onDone = onDone
		self._askUser = askUser
		self._confirm = confirm
		self._cancelEvent = Event()
		self._thread: Thread | None = None
		self._requestThread: Thread | None = None

	def start(self) -> None:
		self._thread = Thread(target=self._run, daemon=True)
		self._thread.start()

	def cancel(self) -> bool:
		wasCancelling = self._cancelEvent.is_set()
		self._cancelEvent.set()
		self._taskCues.stop(self._cueHandle)
		releaseHeldInputs()
		return not wasCancelling

	@property
	def isRunning(self) -> bool:
		return self._thread is not None and self._thread.is_alive()

	def _run(self) -> None:
		try:
			log.info("Vis Aware agent session starting.")
			self._message(_("Agent started."))
			client = createAgentClient()
			boundWindow = getForegroundWindowInfo()
			log.info(
				f"Vis Aware agent bound to hwnd={boundWindow.hwnd}, app={boundWindow.appName!r}, "
				f"title={boundWindow.title!r}, goalLength={len(self.goal)}",
			)
			history: list[str] = []
			lastDigest = ""
			lastWindowKey = None
			previousActionName = ""
			unchangedCount = 0
			actionFailureCount = 0
			for stepIndex in range(1, MAX_STEPS + 1):
				self._checkCancelled()
				activeWindow = getActiveAgentWindow()
				log.info(f"Agent step {stepIndex}/{MAX_STEPS}: capturing screen.")
				screenshot = captureScreen(activeWindow, quality=client.imageQuality)
				self._checkCancelled()
				if lastDigest:
					screenChanged = screenshot.digest != lastDigest
					windowKey = _windowKey(screenshot.window)
					windowChanged = windowKey != lastWindowKey
					log.info(
						f"Agent observation after action={previousActionName or 'unknown'}: "
						f"screenChanged={screenChanged}, "
						f"windowChanged={windowChanged}, "
						f"digest={screenshot.digest[:12]}, "
						f"foreground={screenshot.window.appName!r}/{screenshot.window.title!r}",
					)
					history.append(
						_formatObservationHistoryEntry(
							previousActionName,
							screenChanged,
							windowChanged,
							unchangedCount,
						),
					)
					if screenChanged or windowChanged:
						unchangedCount = 0
					elif previousActionName not in (*_PASSIVE_ACTIONS, "refresh"):
						unchangedCount += 1
				else:
					unchangedCount = 0
				lastDigest = screenshot.digest
				lastWindowKey = _windowKey(screenshot.window)
				if isVerboseDebugLoggingEnabled():
					log.debug(
						f"Agent screenshot: size={screenshot.width}x{screenshot.height}, "
						f"screenBounds=({screenshot.screenLeft}, {screenshot.screenTop}, "
						f"{screenshot.screenWidth}, {screenshot.screenHeight}), "
						f"digest={screenshot.digest}, unchangedCount={unchangedCount}",
					)
				if unchangedCount >= UNCHANGED_SCREEN_LIMIT:
					log.warning("Agent stopped because the screen did not change.")
					self._taskCues.play(CueType.ERROR)
					self._message(_("Agent stopped because the screen did not change."))
					return
				self._message(_("Analyzing screen."))
				log.info(f"Agent step {stepIndex}/{MAX_STEPS}: requesting next action.")
				decision = self._requestNextAction(client, screenshot, history)
				self._checkCancelled()
				actions = _decisionActions(decision)
				log.info(
					f"Agent step {stepIndex}/{MAX_STEPS}: status={decision.status}, "
					f"actions={','.join(action.name for action in actions) or None}, "
					f"message={decision.message!r}",
				)
				if decision.confirmation:
					releaseHeldInputs()
					self._taskCues.play(CueType.QUESTION)
					if not self._confirm or not self._confirm(decision.confirmation, self._cancelEvent):
						raise CancellationError("Agent action declined.", self._cancelEvent)
					self._checkCancelled()
					client.acknowledgeSafetyChecks()
				if decision.status in ("finish", "failed", "unverified"):
					cue = {"finish": CueType.SUCCESS, "failed": CueType.ERROR, "unverified": CueType.INFO}
					self._taskCues.play(cue[decision.status])
					self._message(decision.message or _("Agent finished."))
					return
				if decision.status == "refresh":
					previousActionName = "refresh"
					continue
				if decision.status == "ask_user":
					releaseHeldInputs()
					if self._handleUserQuestion(
						decision.message or _("Agent needs more information."),
						history,
					):
						boundWindow = self._getReboundWindow(boundWindow)
						previousActionName = "ask_user"
						lastDigest = ""
						continue
					return
				if not actions:
					log.warning("Agent returned action status without an action.")
					self._taskCues.play(CueType.ERROR)
					self._message(_("Agent did not return an action."))
					return
				executedActions: list[AgentAction] = []
				skippedStale = False
				for action in actions:
					self._checkCancelled()
					releaseOnly = action.name == "key_up" or (
						action.name in ("mouse_up", "left_mouse_up")
						and "x" not in action.arguments
						and "y" not in action.arguments
					)
					if (
						not releaseOnly
						and action.name not in _WAIT_ACTIONS
						and not isScreenshotCurrent(screenshot)
					):
						releaseHeldInputs()
						log.info("Agent foreground or desktop changed. Refreshing before further input.")
						history.append(
							f"Window or desktop changed. Skipped {action.name} and remaining actions. "
							+ "Held inputs released. Re-evaluate the new screenshot.",
						)
						lastDigest = ""
						skippedStale = True
						break
					if not executedActions:
						self._taskCues.play(CueType.ACTION)
					self._message(_formatActionProgress(action, action.message or decision.message))
					try:
						result = self._executeAction(action, screenshot, client.imageQuality)
					except ActionExecutionError as e:
						self._checkCancelled()
						releaseHeldInputs()
						actionFailureCount += 1
						log.warning("Agent action failed; asking model to recover.", exc_info=True)
						history.append(_formatFailureHistoryEntry(action, e))
						self._message(str(e))
						if actionFailureCount >= ACTION_FAILURE_LIMIT:
							raise
						lastDigest = ""
						break
					executedActions.append(action)
					history.append(_formatHistoryEntry(stepIndex, action, result))
				else:
					actionFailureCount = 0
				if executedActions:
					previousActionName = _primaryExecutedActionName(executedActions)
				if len(executedActions) != len(actions):
					if executedActions and skippedStale:
						actionFailureCount = 0
						if _needsDelay(executedActions):
							self._sleepAfterAction()
						self._message(_("Checking result."))
						boundWindow = self._getReboundWindow(boundWindow)
					continue
				if decision.finishAfterAction:
					history.append(
						"The previous action was marked final. Verify completion before finishing.",
					)
				if _needsDelay(executedActions):
					self._sleepAfterAction()
				self._message(_("Checking result."))
				boundWindow = self._getReboundWindow(boundWindow)
			self._taskCues.play(CueType.ERROR)
			log.warning("Agent stopped after reaching the maximum number of steps.")
			self._message(_("Agent stopped after reaching the maximum number of steps."))
		except CancellationError:
			log.info("Vis Aware agent session cancelled.")
			self._taskCues.play(CueType.CANCEL)
			self._message(_("Agent stopped."))
		except (AuthenticationError, NetworkError, ApiError, ActionExecutionError) as e:
			log.warning("Vis Aware agent session stopped with an expected error.", exc_info=True)
			self._taskCues.play(CueType.ERROR)
			self._message(str(e))
		except Exception:
			log.error("Unexpected agent error", exc_info=True)
			self._taskCues.play(CueType.ERROR)
			self._message(_("Agent failed."))
		finally:
			releaseHeldInputs()
			self._joinPendingRequestThread()
			log.info("Vis Aware agent session ended.")
			if self._onDone:
				wx.CallAfter(self._onDone, self)

	def _checkCancelled(self) -> None:
		if self._cancelEvent.is_set():
			raise CancellationError("Agent session was cancelled.", self._cancelEvent)

	def _requestNextAction(self, client, screenshot: Screenshot, history: list[str]) -> AgentDecision:
		self._checkCancelled()
		doneEvent = Event()
		result: dict[str, AgentDecision | Exception] = {}
		setCancellationChecker = getattr(client, "setCancellationChecker", None)
		if callable(setCancellationChecker):
			setCancellationChecker(self._checkCancelled)

		def request() -> None:
			try:
				result["decision"] = client.nextAction(self.goal, screenshot, history)
			except Exception as e:
				result["error"] = e
			finally:
				doneEvent.set()

		requestThread = Thread(target=request, name="VisAwareAgentRequest", daemon=True)
		self._cueHandle = self._taskCues.start()
		try:
			self._checkCancelled()
			self._requestThread = requestThread
			try:
				requestThread.start()
			except Exception:
				self._requestThread = None
				raise
			while not doneEvent.wait(0.05):
				self._checkCancelled()
			error = result.get("error")
			if isinstance(error, Exception):
				raise error
			decision = result.get("decision")
			if isinstance(decision, AgentDecision):
				return decision
			raise ApiError(_("Agent did not return an action."))
		finally:
			self._taskCues.stop(self._cueHandle)
			self._cueHandle = None
			if doneEvent.is_set() and self._requestThread is requestThread:
				self._requestThread = None

	def _joinPendingRequestThread(self) -> None:
		requestThread = self._requestThread
		if not requestThread:
			return
		requestThread.join(REQUEST_THREAD_JOIN_TIMEOUT_SECONDS)
		if requestThread.is_alive():
			log.warning("Agent request thread is still running after session ended.")
		if self._requestThread is requestThread:
			self._requestThread = None

	def _handleUserQuestion(self, question: str, history: list[str]) -> bool:
		self._taskCues.play(CueType.QUESTION)
		self._message(question)
		if not self._askUser:
			return False
		answer = self._askUser(question, self._cancelEvent)
		self._checkCancelled()
		if not answer:
			self._taskCues.play(CueType.CANCEL)
			self._message(_("Agent stopped."))
			return False
		history.append(f"Agent asked user: {question}")
		history.append(f"User answered: {answer}")
		return True

	def _executeAction(
		self,
		action: AgentAction,
		screenshot: Screenshot,
		imageQuality: int,
	) -> ActionResult | None:
		if action.name == "wait":
			self._sleepForSeconds(waitSeconds(action.arguments))
			return
		if action.name == "wait_for_change":
			changed = self._waitForScreenChange(
				screenshot,
				waitSeconds(action.arguments),
				imageQuality,
			)
			action.arguments["screen_changed"] = changed
			return
		return executeAction(action, screenshot, checkCancelled=self._checkCancelled)

	def _waitForScreenChange(self, screenshot: Screenshot, seconds: float, imageQuality: int) -> bool:
		deadline = time.monotonic() + max(0.0, seconds)
		checkCount = 0
		while True:
			self._checkCancelled()
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				log.info(f"Agent wait_for_change ended: changed=False, checks={checkCount}")
				return False
			self._sleepForSeconds(min(WAIT_FOR_CHANGE_POLL_SECONDS, remaining))
			activeWindow = getActiveAgentWindow()
			try:
				newScreenshot = captureScreen(activeWindow, quality=imageQuality)
			except ActionExecutionError as e:
				# Retrying a model action cannot fix a failed screen capture.
				raise ApiError(str(e)) from e
			self._checkCancelled()
			checkCount += 1
			changed = newScreenshot.digest != screenshot.digest
			log.info(
				f"Agent wait_for_change check: changed={changed}, check={checkCount}, "
				f"digest={newScreenshot.digest[:12]}, "
				f"foreground={newScreenshot.window.appName!r}/{newScreenshot.window.title!r}",
			)
			if changed:
				return True

	def _sleepAfterAction(self) -> None:
		self._sleepForSeconds(ACTION_DELAY_SECONDS)

	def _sleepForSeconds(self, seconds: float) -> None:
		self._cancelEvent.wait(max(0.0, seconds))
		self._checkCancelled()

	def _getReboundWindow(self, previousWindow: BoundWindow) -> BoundWindow:
		newWindow = getForegroundWindowInfo()
		if (
			newWindow.hwnd != previousWindow.hwnd
			or newWindow.processID != previousWindow.processID
			or newWindow.appName != previousWindow.appName
		):
			log.info(
				f"Agent rebound foreground window after action: "
				f"{previousWindow.appName!r}/{previousWindow.title!r} -> "
				f"{newWindow.appName!r}/{newWindow.title!r}",
			)
		return newWindow

	def _message(self, text: str) -> None:
		if text:
			wx.CallAfter(ui.message, text)


def _decisionActions(decision: AgentDecision) -> list[AgentAction]:
	if decision.actions:
		return decision.actions
	if decision.action:
		return [decision.action]
	return []


def _primaryExecutedActionName(actions: list[AgentAction]) -> str:
	for action in reversed(actions):
		if action.name not in _PASSIVE_ACTIONS:
			return action.name
	return actions[-1].name


def _needsDelay(actions: list[AgentAction]) -> bool:
	for action in reversed(actions):
		if action.name != "key_up":
			return action.name not in (*_WAIT_ACTIONS, "mouse_down", "left_mouse_down", "key_down")
	return True


def _formatHistoryEntry(stepIndex: int, action: AgentAction, result: ActionResult | None) -> str:
	args = action.arguments
	if action.name == "type_text_at":
		summary = (
			f"type_text_at: textLength={len(str(args.get('text') or ''))}, "
			f"pressEnter={bool(args.get('press_enter', False))}"
		)
	elif action.name in ("drag_and_drop", "drag_by", "drag_path"):
		summary = f"{action.name}: {_formatDragScreenDistance(result)}"
	elif result is not None:
		summary = f"{action.name}: screenPoint={result.end or 'unknown'}, message={action.message}"
		if action.name in ("scroll_at", "scroll_document", "scroll"):
			summary += (
				f", direction={args.get('direction', 'down')}, magnitude={args.get('magnitude', 'default')}"
			)
	elif action.name in ("key_combination", "press_key", "hotkey", "key_down", "key_up"):
		summary = f"{action.name}: keys={args.get('keys') or args.get('key') or ''}"
	elif action.name == "wait_for_change":
		summary = (
			f"wait_for_change: seconds={args.get('seconds')}, screenChanged={args.get('screen_changed')}"
		)
	else:
		summary = f"{action.name}: {action.message}"
	if "x" in args and "y" in args and action.name != "type_text_at":
		space = args.get("coordinate_space", "normalized")
		summary += f", requested {space} point=({args['x']}, {args['y']})"
	return f"{stepIndex}. Action performed. Checking result. Previous action: {summary}"


def _formatDragScreenDistance(result: ActionResult | None) -> str:
	if result is None or result.start is None or result.end is None:
		return "screenDistance=unknown"
	startX, startY = result.start
	endX, endY = result.end
	return (
		f"screenStart=({startX}, {startY}), screenEnd=({endX}, {endY}), "
		f"screenDelta=({endX - startX}, {endY - startY})"
	)


def _windowKey(window: BoundWindow) -> tuple[int, int]:
	return window.hwnd, window.processID


def _formatObservationHistoryEntry(
	actionName: str,
	screenChanged: bool,
	windowChanged: bool,
	unchangedCount: int,
) -> str:
	windowText = "foreground window changed" if windowChanged else "foreground window stayed the same"
	if actionName in ("drag_and_drop", "drag_by", "drag_path"):
		change = "full screenshot changed" if screenChanged else "no visible screen change"
		return (
			f"Observation after drag: {change} and {windowText}. "
			"Check the actual control position or value against the goal. If already correct, finish. "
			"Otherwise re-estimate the handle center and remaining distance from the current screenshot."
		)
	if actionName in (*_PASSIVE_ACTIONS, "ask_user", "refresh"):
		return f"Observation after {actionName}: screenChanged={screenChanged}, {windowText}."
	if (
		actionName
		in (
			"click_at",
			"double_click_at",
			"triple_click_at",
			"right_click_at",
			"middle_click_at",
		)
		and screenChanged
		and not windowChanged
	):
		return (
			f"Observation after {actionName}: screenshot changed but foreground window stayed the same. "
			"This may only be selection, focus, hover, or animation. "
			"If the intended result is not visible, do not repeat the same coordinates; "
			"retarget the current visible control center or use a different action."
		)
	if screenChanged:
		return (
			f"Observation after {actionName or 'previous action'}: screen changed and {windowText}. "
			"Do not infer completion from screen change alone; verify the intended visible state."
		)
	return (
		f"Observation after {actionName or 'previous action'}: no visible screen change "
		f"and {windowText} (repeat {unchangedCount + 1}). "
		"Try a different target, drag distance, or strategy."
	)


def _formatFailureHistoryEntry(action: AgentAction, error: Exception) -> str:
	return (
		f"Previous action failed: action={action.name}, error={str(error).rstrip('.')}. "
		"Remaining actions were skipped and held inputs released. Check the screenshot and retry "
		"with valid parameters in the tool's coordinate system."
	)


def _formatActionProgress(action: AgentAction, message: str) -> str:
	if message:
		# Translators: Reported before the Agent performs an action. {} is the action description.
		return _("Executing: {}").format(message)
	if action.name == "type_text_at":
		# Translators: Reported before the Agent types text.
		return _("Typing text.")
	if "click" in action.name:
		# Translators: Reported before the Agent clicks the mouse.
		return _("Clicking.")
	if action.name in ("key_combination", "press_key", "hotkey", "key_down", "key_up"):
		# Translators: Reported before the Agent presses keys.
		return _("Pressing keys.")
	if action.name in ("scroll_at", "scroll_document", "scroll"):
		# Translators: Reported before the Agent scrolls.
		return _("Scrolling.")
	if action.name in ("wait", "wait_for_change"):
		# Translators: Reported when the Agent waits.
		return _("Waiting.")
	# Translators: Reported before the Agent performs an unspecified action.
	return _("Executing action.")
