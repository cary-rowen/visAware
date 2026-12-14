# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Local desktop actions for the Vis Aware computer-use agent."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
import contextlib
from contextlib import AbstractContextManager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import io
import math
from threading import Event, Lock
import time
from typing import Any, cast

import addonHandler
import api
import gui
import keyboardHandler
from logHandler import log
import mouseHandler
import winUser
import wx

addonHandler.initTranslation()

JPEG_QUALITY = 90
NORMALIZED_SCALE = 1000
DEFAULT_SCROLL_DELTA = winUser.WHEEL_DELTA * 4
CLICK_RELEASE_DELAY_SECONDS = 0.04
CLICK_SEQUENCE_DELAY_SECONDS = 0.12
DRAG_MIN_STEPS = 8
DRAG_MAX_STEPS = 40
DRAG_PIXELS_PER_STEP = 16
DRAG_START_DELAY_SECONDS = 0.18
DRAG_HOLD_DELAY_SECONDS = 0.18
DRAG_STEP_DELAY_SECONDS = 0.025
DRAG_RELEASE_DELAY_SECONDS = 0.2
DRAG_CURVE_MAX_PIXELS = 3
SCROLL_STEP_DELAY_SECONDS = 0.04
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CXSCREEN = 0
SM_CYSCREEN = 1
TEXT_CLEAR_BACKSPACE_COUNT = 30
CLIPBOARD_RETRY_COUNT = 3
CLIPBOARD_RETRY_DELAY_SECONDS = 0.05
GMEM_MOVEABLE = 0x0002
_clipboardApisInitialized = False
_heldKeyGestures: dict[str, keyboardHandler.KeyboardInputGesture] = {}
_heldMouseUp: int | None = None
_inputLock = Lock()
CheckCancelled = Callable[[], None]


class ActionExecutionError(Exception):
	"""Raised when a local desktop action cannot be executed."""


@dataclass
class AgentAction:
	name: str
	arguments: dict[str, Any]
	message: str = ""


@dataclass
class ActionResult:
	end: tuple[int, int] | None
	start: tuple[int, int] | None = None


@dataclass
class BoundWindow:
	hwnd: int
	processID: int
	appName: str
	title: str
	left: int
	top: int
	width: int
	height: int


@dataclass
class Screenshot:
	imageBase64: str
	mimeType: str
	width: int
	height: int
	screenLeft: int
	screenTop: int
	screenWidth: int
	screenHeight: int
	digest: str
	window: BoundWindow


@dataclass
class _ClipboardFormatData:
	formatID: int
	data: bytes


def formatScreenshotPromptContext(screenshot: Screenshot, *, imagePixels: bool = False) -> str:
	window = screenshot.window
	title = " ".join(window.title.split())
	titleText = f"Foreground window title: {title[:160]!r}. " if title else ""
	if imagePixels:
		imgLeft, imgTop, imgRight, imgBottom = _imageWindowBounds(screenshot)
		return (
			f"Screenshot size: {screenshot.width}x{screenshot.height}. {titleText}"
			f"Foreground screenshot bounds (image pixels): "
			f"left={imgLeft}, top={imgTop}, right={imgRight}, bottom={imgBottom}. "
			f"Measured screen positions use desktop pixels. Screenshot origin on desktop: "
			f"({screenshot.screenLeft}, {screenshot.screenTop}), extent: "
			f"{screenshot.screenWidth}x{screenshot.screenHeight}. "
			f"Foreground desktop bounds: left={window.left}, top={window.top}, "
			f"right={window.left + window.width}, bottom={window.top + window.height}."
		)
	left, top, right, bottom = _normalizedWindowBounds(screenshot)
	return (
		f"Screenshot is full screen ({screenshot.screenWidth}x{screenshot.screenHeight}). "
		f"{titleText}"
		f"Foreground window bounds: pixels left={window.left}, top={window.top}, "
		f"right={window.left + window.width}, bottom={window.top + window.height}; "
		f"normalized x={left}-{right}, y={top}-{bottom}."
	)


def getForegroundWindowInfo() -> BoundWindow:
	hwnd = winUser.getForegroundWindow()
	processID = 0
	title = ""
	left = top = width = height = 0
	if hwnd:
		try:
			processID, _threadID = winUser.getWindowThreadProcessID(hwnd)
			left, top, width, height = _getWindowBounds(hwnd)
			title = winUser.getWindowText(hwnd)
		except Exception:
			log.debugWarning("Could not get foreground window info.", exc_info=True)
	if width <= 0 or height <= 0:
		left, top, width, height = _getDesktopBounds()
	return BoundWindow(
		hwnd=hwnd or 0,
		processID=processID,
		appName=_getForegroundAppName(),
		title=title,
		left=left,
		top=top,
		width=width,
		height=height,
	)


def getActiveAgentWindow() -> BoundWindow:
	return getForegroundWindowInfo()


def isScreenshotCurrent(screenshot: Screenshot) -> bool:
	window = screenshot.window
	if _getDesktopBounds() != (
		screenshot.screenLeft,
		screenshot.screenTop,
		screenshot.screenWidth,
		screenshot.screenHeight,
	):
		return False
	active = getForegroundWindowInfo()
	return (
		active.hwnd == window.hwnd
		and active.processID == window.processID
		and (active.left, active.top, active.width, active.height)
		== (window.left, window.top, window.width, window.height)
	)


def captureScreen(window: BoundWindow, quality: int = JPEG_QUALITY) -> Screenshot:
	if not wx.IsMainThread():
		return _callOnMainThread(_captureScreenOnMainThread, window, quality)
	return _captureScreenOnMainThread(window, quality)


def _captureScreenOnMainThread(window: BoundWindow, quality: int = JPEG_QUALITY) -> Screenshot:
	screenLeft, screenTop, screenWidth, screenHeight = _getDesktopBounds()
	bbox = (
		screenLeft,
		screenTop,
		screenLeft + screenWidth,
		screenTop + screenHeight,
	)
	quality = max(1, min(int(quality or JPEG_QUALITY), 95))
	log.debug(
		f"Agent capturing screen: hwnd={window.hwnd}, app={window.appName!r}, "
		f"title={window.title!r}, screenBounds={bbox}, foregroundBounds="
		f"({window.left}, {window.top}, {window.width}, {window.height}), quality={quality}",
	)
	from .._screenCapture import (
		ScreenCaptureError,
		captureNvdaPixels,
		createScreenImageInfo,
		hasNvdaCapture,
		imageFromNvdaPixels,
		isScreenCurtainCaptureSupported,
	)

	try:
		imageInfo = None
		pixels = None
		if hasNvdaCapture():
			imageInfo = createScreenImageInfo(screenLeft, screenTop, screenWidth, screenHeight, 1)
			pixels = captureNvdaPixels(imageInfo)
		elif not isScreenCurtainCaptureSupported():
			raise ScreenCaptureError("Screen Curtain capture is unavailable in this NVDA version.")
		if pixels is None:
			bitmap = wx.Bitmap(screenWidth, screenHeight)
			memoryDC = wx.MemoryDC(bitmap)
			memoryDC.Blit(0, 0, screenWidth, screenHeight, wx.ScreenDC(), screenLeft, screenTop)
			memoryDC.SelectObject(wx.NullBitmap)
			image = bitmap.ConvertToImage()
			image.SetOption("quality", quality)
			buffer = io.BytesIO()
			image.SaveFile(buffer, wx.BITMAP_TYPE_JPEG)
		else:
			assert imageInfo is not None
			image = imageFromNvdaPixels(pixels, imageInfo)
			buffer = io.BytesIO()
			image.save(buffer, "JPEG", quality=quality, optimize=True)
	except ScreenCaptureError as e:
		raise ActionExecutionError(
			_("Please disable screen curtain before starting the AI Agent."),
		) from e
	except Exception as e:
		log.error("Agent screenshot failed", exc_info=True)
		raise ActionExecutionError(_("Failed to capture the foreground window.")) from e
	imageWidth = image.GetWidth() if pixels is None else image.width
	imageHeight = image.GetHeight() if pixels is None else image.height
	rawImage = buffer.getvalue()
	return Screenshot(
		imageBase64=base64.b64encode(rawImage).decode("ascii"),
		mimeType="image/jpeg",
		width=imageWidth,
		height=imageHeight,
		screenLeft=screenLeft,
		screenTop=screenTop,
		screenWidth=screenWidth,
		screenHeight=screenHeight,
		digest=hashlib.sha1(rawImage).hexdigest(),
		window=window,
	)


def _callOnMainThread(func, *args):
	doneEvent = Event()
	result: dict[str, Any] = {}

	def run():
		try:
			result["value"] = func(*args)
		except Exception as e:
			result["error"] = e
		finally:
			doneEvent.set()

	wx.CallAfter(run)
	if not doneEvent.wait(10):
		raise ActionExecutionError(_("Failed to capture the foreground window."))
	if "error" in result:
		raise result["error"]
	return result["value"]


def executeAction(
	action: AgentAction,
	screenshot: Screenshot,
	checkCancelled: CheckCancelled | None = None,
) -> ActionResult | None:
	if checkCancelled is None:
		checkCancelled = _checkNotCancelled
	checkCancelled()
	name = action.name
	args = action.arguments
	result = None
	log.debug(f"Executing agent action: {name}, args={_safeActionArgsForLog(args)}")
	if name == "invalid":
		raise ActionExecutionError(action.message)
	if name in ("click_at", "click"):
		result = _clickAt(screenshot, args, checkCancelled=checkCancelled)
	elif name in ("double_click_at", "double_click"):
		result = _clickAt(screenshot, args, clickCount=2, checkCancelled=checkCancelled)
	elif name in ("triple_click_at", "triple_click"):
		result = _clickAt(screenshot, args, clickCount=3, checkCancelled=checkCancelled)
	elif name in ("right_click_at", "right_click"):
		result = _clickAt(screenshot, args, button="secondary", checkCancelled=checkCancelled)
	elif name in ("middle_click_at", "middle_click", "back_click_at", "forward_click_at"):
		result = _clickAt(screenshot, args, button=name.split("_")[0], checkCancelled=checkCancelled)
	elif name in ("hover_at", "move_to", "move"):
		_target = _moveTo(screenshot, args, checkCancelled)
		result = ActionResult(_cursorPoint())
	elif name == "type_text_at":
		_typeTextAt(screenshot, args, checkCancelled)
	elif name in ("key_combination", "press_key", "hotkey"):
		_sendKeyCombination(str(args.get("keys") or args.get("key") or ""), checkCancelled)
	elif name == "key_down":
		_sendKeyDown(str(args.get("key") or ""), checkCancelled)
	elif name == "key_up":
		_sendKeyUp(str(args.get("key") or ""), checkCancelled)
	elif name in ("scroll_at", "scroll_document", "scroll"):
		result = _scroll(screenshot, args, checkCancelled)
	elif name in ("drag_and_drop", "drag_to", "drag_by", "drag_path"):
		points = _dragPoints(screenshot, action)
		result = _dragFromScreenPoints(points, screenshot.window.hwnd, checkCancelled)
	elif name in ("mouse_down", "left_mouse_down"):
		_target = _moveTo(screenshot, args, checkCancelled)
		_inputGuard(screenshot.window.hwnd, checkCancelled)()
		_checkPointer(_target)
		result = ActionResult(_mouseDown(checkCancelled))
	elif name in ("mouse_up", "left_mouse_up"):
		if "x" in args or "y" in args:
			_target = _moveTo(screenshot, args, checkCancelled)
		result = ActionResult(_mouseUp(checkCancelled))
	elif name in ("wait", "wait_5_seconds"):
		_sleep(waitSeconds(args), checkCancelled)
	elif name == "go_back":
		_sendKeyCombination("alt+leftArrow", checkCancelled)
	elif name == "go_forward":
		_sendKeyCombination("alt+rightArrow", checkCancelled)
	elif name == "navigate":
		_navigate(args, _inputGuard(screenshot.window.hwnd, checkCancelled))
	else:
		raise ActionExecutionError(_("Unsupported agent action: {}").format(name))
	log.debug(f"Agent action completed: {name}")
	return result


def _checkNotCancelled() -> None:
	pass


def _sleep(seconds: float, checkCancelled: CheckCancelled) -> None:
	endTime = time.monotonic() + max(0.0, seconds)
	while True:
		checkCancelled()
		remaining = endTime - time.monotonic()
		if remaining <= 0:
			return
		time.sleep(min(0.05, remaining))


def releaseHeldInputs() -> None:
	"""Releases keys or mouse buttons pressed by Agent down-only actions."""
	with _inputLock:
		for key, gesture in list(_heldKeyGestures.items()):
			try:
				_sendGestureKeyEvent(gesture, isDown=False)
				del _heldKeyGestures[key]
			except Exception:
				log.debugWarning(f"Could not release held Agent key: {key}", exc_info=True)
	try:
		_mouseUp(onlyHeld=True)
	except Exception:
		log.debugWarning("Could not release held Agent mouse button.", exc_info=True)


def _safeActionArgsForLog(args: dict[str, Any]) -> dict[str, Any]:
	return {
		key: f"<{len(str(value))} chars>" if key in {"text", "url"} else value for key, value in args.items()
	}


def _getWindowBounds(hwnd: int) -> tuple[int, int, int, int]:
	rect = wintypes.RECT()
	if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
		raise ctypes.WinError()
	return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _getDesktopBounds() -> tuple[int, int, int, int]:
	left = ctypes.windll.user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
	top = ctypes.windll.user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
	width = ctypes.windll.user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
	height = ctypes.windll.user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
	if width <= 0 or height <= 0:
		left = 0
		top = 0
		width = ctypes.windll.user32.GetSystemMetrics(SM_CXSCREEN)
		height = ctypes.windll.user32.GetSystemMetrics(SM_CYSCREEN)
	if width <= 0 or height <= 0:
		raise ActionExecutionError(_("Failed to capture the foreground window."))
	return left, top, width, height


def _getForegroundAppName() -> str:
	try:
		return api.getForegroundObject().appModule.appName or ""
	except Exception:
		return ""


def _number(value: Any) -> float:
	try:
		number = float(value)
	except (TypeError, ValueError, OverflowError) as e:
		raise ActionExecutionError(_("Invalid agent action parameter.")) from e
	if isinstance(value, bool) or not math.isfinite(number):
		raise ActionExecutionError(_("Invalid agent action parameter."))
	return number


def waitSeconds(args: dict[str, Any]) -> float:
	seconds = _number(args.get("seconds", 5))
	if not 0 < seconds <= 10:
		raise ActionExecutionError(_("Invalid agent action parameter."))
	return seconds


def _pointFromArgs(
	screenshot: Screenshot,
	args: dict[str, Any],
	xName: str = "x",
	yName: str = "y",
) -> tuple[int, int]:
	if args.get(xName) is None or args.get(yName) is None:
		raise ActionExecutionError(_("Agent action is missing screen coordinates."))
	x, y = _number(args[xName]), _number(args[yName])
	if args.get("coordinate_space") == "image":
		width, height = screenshot.width, screenshot.height
		valid = 0 <= x < width and 0 <= y < height
	else:
		width = height = NORMALIZED_SCALE
		valid = 0 <= x <= width and 0 <= y <= height
	if not valid:
		raise ActionExecutionError(_("Agent coordinates are outside the screenshot."))
	screenX, screenY = _clampScreenPoint(
		screenshot,
		screenshot.screenLeft + round(x * screenshot.screenWidth / width),
		screenshot.screenTop + round(y * screenshot.screenHeight / height),
	)
	log.debug(
		f"Agent coordinate resolved: ({x}, {y})/{width}x{height}, screen=({screenX}, {screenY}), "
		f"insideForeground={_pointInWindow(screenshot.window, screenX, screenY)}",
	)
	return screenX, screenY


def _imageWindowBounds(screenshot: Screenshot) -> tuple[int, int, int, int]:
	window = screenshot.window
	return (
		_screenScalarToImage(window.left, screenshot.screenLeft, screenshot.screenWidth, screenshot.width),
		_screenScalarToImage(window.top, screenshot.screenTop, screenshot.screenHeight, screenshot.height),
		_screenScalarToImage(
			window.left + window.width,
			screenshot.screenLeft,
			screenshot.screenWidth,
			screenshot.width,
		),
		_screenScalarToImage(
			window.top + window.height,
			screenshot.screenTop,
			screenshot.screenHeight,
			screenshot.height,
		),
	)


def _screenScalarToImage(value: int, origin: int, screenSize: int, imageSize: int) -> int:
	if screenSize <= 0 or imageSize <= 0:
		return 0
	return min(max(round((value - origin) * imageSize / screenSize), 0), imageSize)


def _normalizedWindowBounds(screenshot: Screenshot) -> tuple[int, int, int, int]:
	window = screenshot.window
	return (
		_screenScalarToNormalized(window.left, screenshot.screenLeft, screenshot.screenWidth),
		_screenScalarToNormalized(window.top, screenshot.screenTop, screenshot.screenHeight),
		_screenScalarToNormalized(window.left + window.width, screenshot.screenLeft, screenshot.screenWidth),
		_screenScalarToNormalized(window.top + window.height, screenshot.screenTop, screenshot.screenHeight),
	)


def _screenScalarToNormalized(value: int, origin: int, size: int) -> int:
	return _screenScalarToImage(value, origin, size, NORMALIZED_SCALE)


def _pointInWindow(window: BoundWindow, x: int, y: int) -> bool:
	return window.left <= x < window.left + window.width and window.top <= y < window.top + window.height


def _moveTo(
	screenshot: Screenshot,
	args: dict[str, Any],
	checkCancelled: CheckCancelled,
) -> tuple[int, int]:
	checkCancelled()
	x, y = _pointFromArgs(screenshot, args)
	if _heldMouseUp is not None:
		try:
			startX, startY = winUser.getCursorPos()
		except Exception:
			startX, startY = x, y
		log.info(f"Agent mouse move while held: start=({startX}, {startY}), end=({x}, {y})")
		_dragMouseTo([(startX, startY), (x, y)], checkCancelled)
	else:
		log.info(f"Agent mouse move: target=({x}, {y})")
		winUser.setCursorPos(x, y)
		_sleep(0.5, checkCancelled)
	return x, y


def _checkPointer(target: tuple[int, int]) -> tuple[int, int]:
	position = _cursorPoint()
	if position is None or max(abs(a - b) for a, b in zip(target, position)) > 1:
		# Translators: The user or system moved the pointer before an Agent mouse action.
		raise ActionExecutionError(_("The pointer moved. Checking the screen again."))
	return position


def _clickAt(
	screenshot: Screenshot,
	args: dict[str, Any],
	clickCount: int = 1,
	button: str = "primary",
	checkCancelled: CheckCancelled = _checkNotCancelled,
) -> ActionResult:
	target = _moveTo(screenshot, args, checkCancelled)
	_inputGuard(screenshot.window.hwnd, checkCancelled)()
	if args.get("double_click"):
		clickCount = 2
	position = None
	for index in range(clickCount):
		checkCancelled()
		position = _checkPointer(target)
		log.info(f"Agent mouse click: button={button}, index={index + 1}/{clickCount}, position={position}")
		_clickMouseButton(button, checkCancelled)
		if index < clickCount - 1:
			_sleep(CLICK_SEQUENCE_DELAY_SECONDS, checkCancelled)
	return ActionResult(position)


def _clickMouseButton(button: str, checkCancelled: CheckCancelled) -> None:
	if button == "primary":
		_mouseDown(checkCancelled)
		try:
			_sleep(CLICK_RELEASE_DELAY_SECONDS, checkCancelled)
		finally:
			_mouseUp(onlyHeld=True)
		return
	checkCancelled()
	if button == "secondary":
		mouseHandler.doSecondaryClick(releaseDelay=CLICK_RELEASE_DELAY_SECONDS)
		return
	if button == "middle":
		down, up, data = winUser.MOUSEEVENTF_MIDDLEDOWN, winUser.MOUSEEVENTF_MIDDLEUP, 0
	elif button in ("back", "forward"):
		down, up = winUser.MOUSEEVENTF_XDOWN, winUser.MOUSEEVENTF_XUP
		data = 1 if button == "back" else 2
	else:
		raise ActionExecutionError(_("Invalid agent action parameter."))
	mouseHandler.executeMouseEvent(down, 0, 0, data=data)
	try:
		_sleep(CLICK_RELEASE_DELAY_SECONDS, checkCancelled)
	finally:
		mouseHandler.executeMouseEvent(up, 0, 0, data=data)


def _inputGuard(hwnd: int, checkCancelled: CheckCancelled) -> CheckCancelled:
	def check() -> None:
		checkCancelled()
		if not hwnd or winUser.getForegroundWindow() != hwnd:
			# Translators: Input was interrupted because a different window became active.
			raise ActionExecutionError(_("The input window changed. Checking the screen again."))

	return check


def _typeTextAt(screenshot: Screenshot, args: dict[str, Any], checkCancelled: CheckCancelled) -> None:
	if not isinstance(args.get("text"), str):
		raise ActionExecutionError(_("Invalid agent action parameter."))
	target = screenshot.window.hwnd
	if "x" in args or "y" in args:
		point = _pointFromArgs(screenshot, args)
		from winBindings import user32

		# A click may intentionally activate another window. Identify it before the click.
		hit = user32.WindowFromPoint(winUser.POINT(*point))
		target = winUser.getAncestor(hit, winUser.GA_ROOT) if hit else 0
		_clickAt(screenshot, args, checkCancelled=checkCancelled)
		_sleep(0.8, checkCancelled)
	checkInput = _inputGuard(target, checkCancelled)
	checkInput()
	if args.get("clear_before_typing", True):
		_clearTextField(checkInput)
	if args["text"]:
		_pasteText(args["text"], checkInput)
	if args.get("press_enter", False):
		_sleep(0.5, checkInput)
		_sendKeyCombination("enter", checkInput)


def _pasteText(text: str, checkCancelled: CheckCancelled) -> None:
	oldClipboard = _snapshotClipboard()
	oldText = None if oldClipboard is not None else _getClipboardText()
	try:
		checkCancelled()
		_setClipboardText(text)
		_sleep(0.5, checkCancelled)
		_pasteClipboard(checkCancelled)
		_sleep(0.4, checkCancelled)
	finally:
		if oldClipboard is not None:
			try:
				_restoreClipboard(oldClipboard)
			except Exception:
				log.debugWarning("Could not restore clipboard after agent paste.", exc_info=True)
		elif oldText is not None:
			try:
				_setClipboardText(oldText)
			except Exception:
				log.debugWarning("Could not restore clipboard text after agent paste.", exc_info=True)


def _clearTextField(checkCancelled: CheckCancelled) -> None:
	# ponytail: WeChat-style edit boxes can ignore Ctrl+A; bounded Backspace matches VA's stable path.
	checkCancelled()
	_sendKeyCombination("end", checkCancelled)
	_sleep(0.1, checkCancelled)
	for _index in range(TEXT_CLEAR_BACKSPACE_COUNT):
		checkCancelled()
		_sendKeyCombination("backspace", checkCancelled)
		_sleep(0.01, checkCancelled)


def _ignoreKeyInjection() -> AbstractContextManager[Any]:
	ignore = getattr(keyboardHandler, "ignoreInjection", None)
	if callable(ignore):
		return cast(AbstractContextManager[Any], ignore())
	return contextlib.nullcontext()


def _sendKeyEvent(vkCode: int, scanCode: int, flags: int) -> None:
	with _ignoreKeyInjection():
		winUser.keybd_event(vkCode, scanCode, flags, 0)


def _pasteClipboard(checkCancelled: CheckCancelled) -> None:
	checkCancelled()
	_sendKeyCombination("control+v", checkCancelled)


def _getClipboardText() -> str | None:
	try:
		return api.getClipData()
	except Exception:
		return None


def _snapshotClipboard() -> list[_ClipboardFormatData] | None:
	_ensureClipboardApiTypes()
	for attempt in range(CLIPBOARD_RETRY_COUNT):
		try:
			with winUser.openClipboard(gui.mainFrame.Handle):
				formats: list[_ClipboardFormatData] = []
				formatID = 0
				while True:
					formatID = ctypes.windll.user32.EnumClipboardFormats(formatID)
					if not formatID:
						break
					handle = ctypes.windll.user32.GetClipboardData(formatID)
					if not handle:
						continue
					size = ctypes.windll.kernel32.GlobalSize(handle)
					if not size:
						continue
					address = ctypes.windll.kernel32.GlobalLock(handle)
					if not address:
						continue
					try:
						formats.append(_ClipboardFormatData(formatID, ctypes.string_at(address, size)))
					finally:
						ctypes.windll.kernel32.GlobalUnlock(handle)
				return formats
		except PermissionError:
			if attempt == CLIPBOARD_RETRY_COUNT - 1:
				log.debugWarning("Could not snapshot clipboard before agent paste.", exc_info=True)
				return None
			time.sleep(CLIPBOARD_RETRY_DELAY_SECONDS)
		except Exception:
			log.debugWarning("Could not snapshot clipboard before agent paste.", exc_info=True)
			return None
	return None


def _restoreClipboard(formats: list[_ClipboardFormatData]) -> None:
	_ensureClipboardApiTypes()
	for attempt in range(CLIPBOARD_RETRY_COUNT):
		try:
			with winUser.openClipboard(gui.mainFrame.Handle):
				winUser.emptyClipboard()
				for item in formats:
					try:
						_setClipboardFormatData(item)
					except Exception:
						log.debugWarning(
							f"Could not restore clipboard format {item.formatID}.",
							exc_info=True,
						)
			return
		except PermissionError:
			if attempt == CLIPBOARD_RETRY_COUNT - 1:
				raise
			time.sleep(CLIPBOARD_RETRY_DELAY_SECONDS)


def _ensureClipboardApiTypes() -> None:
	global _clipboardApisInitialized
	if _clipboardApisInitialized:
		return
	ctypes.windll.user32.EnumClipboardFormats.argtypes = (wintypes.UINT,)
	ctypes.windll.user32.EnumClipboardFormats.restype = wintypes.UINT
	ctypes.windll.user32.GetClipboardData.argtypes = (wintypes.UINT,)
	ctypes.windll.user32.GetClipboardData.restype = wintypes.HANDLE
	ctypes.windll.user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
	ctypes.windll.user32.SetClipboardData.restype = wintypes.HANDLE
	ctypes.windll.kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
	ctypes.windll.kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
	ctypes.windll.kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
	ctypes.windll.kernel32.GlobalFree.restype = wintypes.HGLOBAL
	ctypes.windll.kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
	ctypes.windll.kernel32.GlobalLock.restype = wintypes.LPVOID
	ctypes.windll.kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
	ctypes.windll.kernel32.GlobalUnlock.restype = wintypes.BOOL
	ctypes.windll.kernel32.GlobalSize.argtypes = (wintypes.HGLOBAL,)
	ctypes.windll.kernel32.GlobalSize.restype = ctypes.c_size_t
	_clipboardApisInitialized = True


def _setClipboardFormatData(item: _ClipboardFormatData) -> None:
	handle = ctypes.windll.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(item.data))
	if not handle:
		raise ctypes.WinError()
	address = ctypes.windll.kernel32.GlobalLock(handle)
	if not address:
		ctypes.windll.kernel32.GlobalFree(handle)
		raise ctypes.WinError()
	try:
		ctypes.memmove(address, item.data, len(item.data))
	finally:
		ctypes.windll.kernel32.GlobalUnlock(handle)
	if not ctypes.windll.user32.SetClipboardData(item.formatID, handle):
		ctypes.windll.kernel32.GlobalFree(handle)
		raise ctypes.WinError()


def _setClipboardText(text: str) -> None:
	for attempt in range(CLIPBOARD_RETRY_COUNT):
		try:
			with winUser.openClipboard(gui.mainFrame.Handle):
				winUser.emptyClipboard()
				winUser.setClipboardData(winUser.CF_UNICODETEXT, text)
			return
		except PermissionError:
			if attempt == CLIPBOARD_RETRY_COUNT - 1:
				raise
			time.sleep(CLIPBOARD_RETRY_DELAY_SECONDS)


def _sendKeyCombination(keys: str, checkCancelled: CheckCancelled) -> None:
	keys = _normalizeKeyCombination(keys)
	if not keys:
		raise ActionExecutionError(_("Agent action is missing a key name."))
	if sum(key not in MODIFIER_KEYS for key in keys.split("+")) > 1:
		# Translators: A model sent a sequence of keys in a single shortcut.
		raise ActionExecutionError(_("Use separate key presses for multiple non-modifier keys."))
	try:
		gesture = keyboardHandler.KeyboardInputGesture.fromName(keys)
	except Exception as e:
		raise ActionExecutionError(_("Could not press key: {}").format(keys)) from e
	checkCancelled()
	try:
		gesture.send()
	except Exception as e:
		raise ActionExecutionError(_("Could not press key: {}").format(keys)) from e


def _getKeyGesture(key: str) -> tuple[str, keyboardHandler.KeyboardInputGesture]:
	key = _normalizeKeyCombination(key)
	if not key:
		raise ActionExecutionError(_("Agent action is missing a key name."))
	if "+" in key:
		raise ActionExecutionError(_("Agent key down/up only supports a single key."))
	try:
		gesture = keyboardHandler.KeyboardInputGesture.fromName(key)
	except Exception as e:
		raise ActionExecutionError(_("Could not press key: {}").format(key)) from e
	return key, gesture


def _sendKeyDown(key: str, checkCancelled: CheckCancelled = _checkNotCancelled) -> None:
	key, gesture = _getKeyGesture(key)
	with _inputLock:
		checkCancelled()
		_sendGestureKeyEvent(gesture, isDown=True)
		_heldKeyGestures[key] = gesture


def _sendKeyUp(key: str, checkCancelled: CheckCancelled) -> None:
	key, gesture = _getKeyGesture(key)
	with _inputLock:
		checkCancelled()
		_sendGestureKeyEvent(_heldKeyGestures.get(key, gesture), isDown=False)
		_heldKeyGestures.pop(key, None)


def _sendGestureKeyEvent(gesture: keyboardHandler.KeyboardInputGesture, isDown: bool) -> None:
	extended = 1 if gesture.isExtended else 0
	flag = 0 if isDown else 2
	_sendKeyEvent(gesture.vkCode, gesture.scanCode, extended | flag)


def _cursorPoint() -> tuple[int, int] | None:
	try:
		x, y = winUser.getCursorPos()
		return x, y
	except Exception:
		log.debug("Could not read the cursor position.", exc_info=True)
		return None


def _mouseDown(checkCancelled: CheckCancelled) -> tuple[int, int] | None:
	global _heldMouseUp
	position = _cursorPoint()
	with _inputLock:
		checkCancelled()
		if _heldMouseUp is None:
			buttons = mouseHandler.getLogicalButtonFlags()
			mouseHandler.executeMouseEvent(buttons.primaryDown, 0, 0)
			_heldMouseUp = buttons.primaryUp
	return position


def _mouseUp(
	checkCancelled: CheckCancelled = _checkNotCancelled,
	*,
	onlyHeld: bool = False,
) -> tuple[int, int] | None:
	global _heldMouseUp
	with _inputLock:
		checkCancelled()
		if onlyHeld and _heldMouseUp is None:
			return None
		position = _cursorPoint()
		up = _heldMouseUp or mouseHandler.getLogicalButtonFlags().primaryUp
		mouseHandler.executeMouseEvent(up, 0, 0)
		_heldMouseUp = None
	return position


MODIFIER_KEYS = frozenset(
	{"control", "shift", "alt", "windows", "nvda"}
	| {side + key for side in ("left", "right") for key in ("Control", "Shift", "Alt", "Windows")},
)


def _splitKeyCombination(keys: str) -> list[str]:
	if keys == " ":
		return ["space"]
	if not keys.strip():
		return []
	parts: list[str] = []
	while keys:
		if keys.strip() in ("+", "-"):
			parts.append(keys.strip())
			break
		head, sep, tail = keys.partition("-")
		if sep and "+" not in head and _keyName(head) in MODIFIER_KEYS:
			parts.append(head.strip())
			keys = tail
			continue
		head, sep, tail = keys.partition("+")
		if head.strip():
			parts.append(head.strip())
		if sep and tail and not tail.strip():
			parts.append("space")
			break
		keys = tail
	return parts


def _keyName(part: str) -> str:
	if part == "+":
		return "plus"
	if len(part) == 1:
		return part
	replacements = {
		"ctrl": "control",
		"control": "control",
		"alt": "alt",
		"option": "alt",
		"opt": "alt",
		"shift": "shift",
		"cmd": "windows",
		"command": "windows",
		"meta": "windows",
		"super": "windows",
		"win": "windows",
		"windows": "windows",
		"esc": "escape",
		"escape": "escape",
		"return": "enter",
		"enter": "enter",
		"del": "delete",
		"delete": "delete",
		"ins": "insert",
		"insert": "insert",
		"bs": "backspace",
		"backspace": "backspace",
		"spacebar": "space",
		"space": "space",
		"pgup": "pageUp",
		"pageup": "pageUp",
		"pgdn": "pageDown",
		"pagedown": "pageDown",
		"left": "leftArrow",
		"arrowleft": "leftArrow",
		"leftarrow": "leftArrow",
		"right": "rightArrow",
		"arrowright": "rightArrow",
		"rightarrow": "rightArrow",
		"up": "upArrow",
		"arrowup": "upArrow",
		"uparrow": "upArrow",
		"down": "downArrow",
		"arrowdown": "downArrow",
		"downarrow": "downArrow",
		"capslock": "capsLock",
		"numlock": "numLock",
		"scrolllock": "scrollLock",
		"printscreen": "printScreen",
		"prtsc": "printScreen",
		"plus": "plus",
		"minus": "-",
	}
	compact = part.replace(" ", "").replace("_", "").replace("-", "").lower()
	for side in ("left", "right"):
		if compact.startswith(side):
			key = replacements.get(compact[len(side) :])
			if key in ("shift", "control", "alt", "windows"):
				return side + key.capitalize()
	return replacements.get(compact, compact)


def normalizeKeys(keys: str | list[str], *, physical: bool = False) -> list[str]:
	tokens = [keys] if isinstance(keys, str) else keys
	parts = [_keyName(part) for token in tokens for part in _splitKeyCombination(token)]
	modifiers = list(dict.fromkeys(part for part in parts if part in MODIFIER_KEYS))
	main = [part for part in parts if part not in MODIFIER_KEYS]
	# VkKeyScanEx adds Shift for uppercase letters. Preserve literal single-character input.
	if modifiers or physical:
		main = [part.lower() if len(part) == 1 and part.isascii() else part for part in main]
	return modifiers + main


def _normalizeKeyCombination(keys: str) -> str:
	return "+".join(normalizeKeys(keys))


def _scroll(screenshot: Screenshot, args: dict[str, Any], checkCancelled: CheckCancelled) -> ActionResult:
	direction = str(args.get("direction", "down")).strip().lower()
	magnitude = _number(args.get("magnitude", DEFAULT_SCROLL_DELTA))
	if direction not in {"up", "down", "left", "right"} or not 0 <= magnitude <= 1000:
		raise ActionExecutionError(_("Invalid agent action parameter."))
	if "x" in args or "y" in args:
		targetX, targetY = _moveTo(screenshot, args, checkCancelled)
	else:
		window = screenshot.window
		left = max(window.left, screenshot.screenLeft)
		top = max(window.top, screenshot.screenTop)
		right = min(window.left + window.width, screenshot.screenLeft + screenshot.screenWidth)
		bottom = min(window.top + window.height, screenshot.screenTop + screenshot.screenHeight)
		if left >= right or top >= bottom:
			raise ActionExecutionError(_("Agent coordinates are outside the screenshot."))
		targetX, targetY = (left + right) // 2, (top + bottom) // 2
		winUser.setCursorPos(targetX, targetY)
	ticks = max(1, round(max(0, magnitude) / 1000 * (DEFAULT_SCROLL_DELTA / winUser.WHEEL_DELTA)))
	delta = ticks * winUser.WHEEL_DELTA
	if direction in ("down", "left"):
		delta = -delta
	isVertical = direction not in ("left", "right")
	log.info(
		f"Agent mouse scroll: target=({targetX}, {targetY}), direction={direction}, "
		f"magnitude={magnitude}, ticks={ticks}, totalDelta={delta}, isVertical={isVertical}",
	)
	_inputGuard(screenshot.window.hwnd, checkCancelled)()
	position = _checkPointer((targetX, targetY))
	for stepDelta in _iterScrollDeltas(delta):
		checkCancelled()
		log.debug(f"Agent mouse scroll step: delta={stepDelta}, isVertical={isVertical}")
		mouseHandler.scrollMouseWheel(stepDelta, isVertical=isVertical)
		_sleep(SCROLL_STEP_DELAY_SECONDS, checkCancelled)
	return ActionResult(position)


def _iterScrollDeltas(delta: int) -> Iterator[int]:
	sign = 1 if delta >= 0 else -1
	remaining = abs(delta)
	while remaining:
		stepDelta = min(winUser.WHEEL_DELTA, remaining)
		remaining -= stepDelta
		yield stepDelta * sign


def _dragPoints(screenshot: Screenshot, action: AgentAction) -> list[tuple[int, int]]:
	args = action.arguments
	if action.name == "drag_path":
		path = args.get("path")
		if not isinstance(path, list):
			raise ActionExecutionError(_("OpenAI returned malformed drag action data."))
		points: list[tuple[int, int]] = []
		for item in cast(list[Any], path):
			if isinstance(item, dict):
				point = cast(dict[str, Any], item)
				x, y = point.get("x"), point.get("y")
			elif isinstance(item, list | tuple):
				pair = cast(list[Any] | tuple[Any, ...], item)
				if len(pair) < 2:
					raise ActionExecutionError(_("OpenAI returned malformed drag action data."))
				x, y = pair[:2]
			else:
				raise ActionExecutionError(_("OpenAI returned malformed drag action data."))
			points.append(_pointFromArgs(screenshot, {"x": x, "y": y, "coordinate_space": "image"}))
		if len(points) < 2:
			raise ActionExecutionError(_("OpenAI returned malformed drag action data."))
		return points
	start = _pointFromArgs(screenshot, args)
	if action.name != "drag_by":
		return [start, _pointFromArgs(screenshot, args, "destination_x", "destination_y")]
	if "delta_x" not in args and "delta_y" not in args:
		raise ActionExecutionError(_("Agent action is missing screen coordinates."))
	deltaX = round(_number(args.get("delta_x", 0)))
	deltaY = round(_number(args.get("delta_y", 0)))
	end = _clampScreenPoint(screenshot, start[0] + deltaX, start[1] + deltaY)
	return [start, end]


def _clampScreenPoint(screenshot: Screenshot, x: int, y: int) -> tuple[int, int]:
	return (
		min(max(x, screenshot.screenLeft), screenshot.screenLeft + max(screenshot.screenWidth - 1, 0)),
		min(max(y, screenshot.screenTop), screenshot.screenTop + max(screenshot.screenHeight - 1, 0)),
	)


def _dragFromScreenPoints(
	points: list[tuple[int, int]],
	hwnd: int,
	checkCancelled: CheckCancelled,
) -> ActionResult:
	log.info(f"Agent mouse drag: start={points[0]}, end={points[-1]}, points={len(points)}")
	checkCancelled()
	winUser.setCursorPos(*points[0])
	_sleep(DRAG_START_DELAY_SECONDS, checkCancelled)
	_inputGuard(hwnd, checkCancelled)()
	_checkPointer(points[0])
	start = _mouseDown(checkCancelled)
	try:
		_sleep(DRAG_HOLD_DELAY_SECONDS, checkCancelled)
		_dragMouseTo(points, checkCancelled)
		_sleep(DRAG_RELEASE_DELAY_SECONDS, checkCancelled)
	finally:
		end = _mouseUp(onlyHeld=True)
	return ActionResult(start=start, end=end)


def _dragMouseTo(points: list[tuple[int, int]], checkCancelled: CheckCancelled) -> None:
	current = points[0]
	steps = sum(_dragStepCount(*a, *b, len(points) > 2) for a, b in zip(points, points[1:]))
	delay = DRAG_STEP_DELAY_SECONDS * min(1, DRAG_MAX_STEPS / steps)
	deadline = time.monotonic()
	for start, end in zip(points, points[1:]):
		for target in _iterDragPoints(*start, *end, followPath=len(points) > 2):
			checkCancelled()
			if target != current:
				winUser.setCursorPos(*target)
				current = target
				deadline += delay
				_sleep(min(delay, max(0, deadline - time.monotonic())), checkCancelled)


def _iterDragPoints(
	startX: int,
	startY: int,
	endX: int,
	endY: int,
	*,
	followPath: bool = False,
) -> Iterator[tuple[int, int]]:
	steps = _dragStepCount(startX, startY, endX, endY, followPath)
	deltaX = endX - startX
	deltaY = endY - startY
	distance = math.hypot(deltaX, deltaY)
	curveAmplitude = _dragCurveAmplitude(distance) if deltaX and deltaY and not followPath else 0
	curveSign = -1 if (startX + startY + endX + endY) % 2 else 1
	perpendicularX = -deltaY / distance if distance else 0
	perpendicularY = deltaX / distance if distance else 0
	for stepIndex in range(1, steps + 1):
		progress = stepIndex / steps
		easedProgress = progress if followPath else progress * progress * (3 - 2 * progress)
		curveOffset = math.sin(math.pi * progress) * curveAmplitude * curveSign
		yield (
			round(startX + deltaX * easedProgress + perpendicularX * curveOffset),
			round(startY + deltaY * easedProgress + perpendicularY * curveOffset),
		)


def _dragStepCount(startX: int, startY: int, endX: int, endY: int, followPath: bool) -> int:
	distance = max(abs(endX - startX), abs(endY - startY))
	if distance <= 0:
		return 1
	return min(DRAG_MAX_STEPS, max(1 if followPath else DRAG_MIN_STEPS, distance // DRAG_PIXELS_PER_STEP))


def _dragCurveAmplitude(distance: float) -> int:
	if distance < 80:
		return 0
	return min(DRAG_CURVE_MAX_PIXELS, max(1, round(distance / 250)))


def _navigate(args: dict[str, Any], checkCancelled: CheckCancelled) -> None:
	url = str(args.get("url") or args.get("text") or "").strip()
	if not url:
		raise ActionExecutionError(_("Agent action is missing a URL."))
	checkCancelled()
	_sendKeyCombination("control+l", checkCancelled)
	checkCancelled()
	_pasteText(url, checkCancelled)
	checkCancelled()
	_sendKeyCombination("enter", checkCancelled)
