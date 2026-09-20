# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.

"""Video Access startup location and continuous subtitle recognition."""

from __future__ import annotations

import time
from threading import Event, Thread
from typing import Any

import addonHandler
import config
import languageHandler
import ui
import wx
from contentRecog import RecogImageInfo
from gui.message import ReturnCode
from logHandler import log
from PIL import Image, ImageGrab
from winAPI.winUser.constants import SystemMetrics
from winBindings import user32

from .exceptions import ApiError, CancellationError
from .cues import Beep, CueType
from .recogHandler import AUTO_RECOGNITION_CURRENT_ENGINE_NAME, CustomOCRHandler, ImageDescriberHandler
from ._screenCapture import ScreenCaptureError, captureNvdaPixels, imageFromNvdaPixels
from ._videoAccessGui import SubtitleLanguageDialog, getLocatorEngineChoices, languageLabel
from ._videoAccessSubtitles import SubtitleDeduplicator, alignLanguageTops, parseLocation, selectSubtitleLines

try:
	from ._videoAccessDebug import VideoAccessDebug
except ModuleNotFoundError as error:
	if error.name != f"{__package__}._videoAccessDebug":
		raise
	VideoAccessDebug = None

addonHandler.initTranslation()

VIDEO_ACCESS_PROMPT = """Find visible dialogue or narration subtitles.
Return only valid JSON with found (boolean) and, when found is true, top (integer).
top is the pixel row just above the highest subtitle line. Include all subtitle lines below it. Ignore logos, watermarks, menus, controls, titles, and credits.
Use the original screenshot's {width} by {height} pixel coordinate system, with the origin at the top left. Include languageTops, mapping each identified subtitle language's ISO 639-1 code (ISO 639-3 only if no two-letter code exists) to the pixel row just above its highest line. Include languageTexts with the exact visible subtitle text for each language. Only include languages whose lines form separate vertical groups. Do not guess languages, text, or coordinates."""
VIDEO_ACCESS_DESCRIPTION_PROMPT = """Describe the main content of this full screenshot in one short sentence. Do not give instructions or return JSON. Respond in {language}."""


class VideoAccessController:
	def __init__(self) -> None:
		self._stopEvent = Event()
		# 引擎 terminate 会取消请求；与用户停止分开，避免吞掉正常结束时排队的状态提示。
		self._requestEvent = Event()
		self._waitingCue: Event | None = None
		self._thread: Thread | None = None
		self._locator: Any = None
		self._ocr: Any = None
		self._box = (0, 0, 1, 1)
		self._languageTops: dict[str, int] = {}
		self._languageTexts: dict[str, str] = {}
		self._subtitleLanguage: str | None = None
		self._languageDialog: SubtitleLanguageDialog | None = None
		self._deduplicator = SubtitleDeduplicator()
		self._debug: Any = None

	@property
	def isRunning(self) -> bool:
		return bool(self._thread and self._thread.is_alive() and not self._stopEvent.is_set())

	def start(self) -> bool:
		if self._thread and self._thread.is_alive():
			if self._stopEvent.is_set():
				# Translators: A previous subtitle request is still returning after cancellation.
				ui.message(_("Video Access is stopping. Try again shortly."))
			return False
		self._stopEvent.set()
		engineName = str(
			config.conf["visAwareGeneral"].get(
				"videoAccessLocatorEngine", AUTO_RECOGNITION_CURRENT_ENGINE_NAME
			)
		)
		if engineName == AUTO_RECOGNITION_CURRENT_ENGINE_NAME:
			currentEngine = ImageDescriberHandler.getCurrentEngine()
			engineName = currentEngine.name if currentEngine else ""
		try:
			if (
				engineName not in dict(getLocatorEngineChoices())
				or engineName == AUTO_RECOGNITION_CURRENT_ENGINE_NAME
			):
				raise ValueError(f"Subtitle locator is unavailable: {engineName!r}")
			self._locator = ImageDescriberHandler.getEngineInstance(engineName)
			self._ocr = CustomOCRHandler.getEngineInstance("rapidOCR")
			if not self._locator or not self._ocr or self._ocr.name == "empty":
				raise ValueError("Video Access engines are unavailable")
			self._locator.textResult = True
			self._locator.streamResult = False
			self._ocr.textResult = False
			self._ocr.streamResult = False
		except Exception:
			log.warning("Video Access engines could not be initialized.", exc_info=True)
			self._releaseEngines()
			ui.message(_("Video Access requires the selected subtitle locator and RapidOCR."))
			return False
		self._stopEvent = Event()
		self._requestEvent = Event()
		self._deduplicator = SubtitleDeduplicator()
		self._languageTops = {}
		self._languageTexts = {}
		self._subtitleLanguage = None
		self._debug = None
		if VideoAccessDebug is not None:
			try:
				self._debug = VideoAccessDebug()
			except Exception:
				log.warning("Video Access diagnostics could not be started.", exc_info=True)
		self._observe(
			"session", status="started", engine=engineName, model=getattr(self._locator, "model", None)
		)
		self._thread = Thread(target=self._run, name="VideoAccess", daemon=True)
		self._thread.start()
		return True

	def stop(self, isUserInitiated: bool = True) -> bool:
		wasRunning = self.isRunning
		self._stopEvent.set()
		self._requestEvent.set()
		if self._waitingCue is not None:
			self._waitingCue.set()
		if self._languageDialog:
			try:
				self._languageDialog.Close()
			except Exception:
				log.warning("Could not close Video Access language dialog.", exc_info=True)
		if wasRunning:
			self._observe("session", status="stop-requested")
			if isUserInitiated:
				ui.message(_("Video Access stopped."))
		return wasRunning

	def terminate(self) -> None:
		self.stop(isUserInitiated=False)

	def _releaseEngines(self) -> None:
		for engine in (self._locator, self._ocr):
			if engine:
				try:
					engine.terminate()
				except Exception:
					log.warning("Could not terminate Video Access engine.", exc_info=True)
		self._locator = self._ocr = None

	def _observe(self, kind: str, **fields: Any) -> None:
		if self._debug is None:
			return
		try:
			self._debug.record(kind, **fields)
		except Exception:
			self._debug = None
			log.warning("Video Access diagnostics disabled after a recording failure.", exc_info=True)

	def _notify(self, text: str, *, cycle: int = 0, cue: str | None = None) -> None:
		stopEvent = self._stopEvent

		def speak() -> None:
			if stopEvent is not self._stopEvent:
				return
			discarded = stopEvent.is_set()
			if not discarded:
				ui.message(text)
				if cue:
					Beep.play(cue)
			self._observe(
				"speech", cycle=cycle, status="discarded" if discarded else "submitted", text=text, cue=cue
			)

		wx.CallAfter(speak)

	def _checkStopped(self) -> None:
		if self._stopEvent.is_set():
			raise CancellationError("Video Access stopped.", self._stopEvent)

	def _request(self, engine: Any, image: Image.Image, kind: str, cycle: int = 0) -> Any:
		self._checkStopped()
		result: list[Any] = []
		done = Event()
		startedAt = time.perf_counter()

		def receive(value: Any) -> None:
			result.append(value)
			done.set()

		self._observe("request", cycle=cycle, operation=kind, prompt=getattr(engine, "prompt", None))
		waitingCue = None
		try:
			if kind in ("location", "description"):
				self._waitingCue = waitingCue = Beep.startPeriodic(CueType.WAITING, 1000, 1000)
				self._observe("cue", cycle=cycle, operation=kind, status="waiting")
			self._checkStopped()
			engine.recognizeImage(
				image,
				receive,
				isAutomaticRecognition=True,
				runInBackground=False,
				cancellationEvent=self._requestEvent,
			)
			# 网络请求已在本线程结束，只等待 NVDA 主线程交付回调。
			deadline = time.monotonic() + 10
			while not done.wait(0.05):
				self._checkStopped()
				if time.monotonic() >= deadline:
					raise TimeoutError("NVDA did not deliver the recognition callback")
			self._checkStopped()
			value = result[0]
			if isinstance(value, Exception):
				raise value
			if not isinstance(getattr(value, "text", None), str):
				raise ValueError("Recognition result has no text")
			if kind == "ocr" and not isinstance(getattr(value, "data", None), list):
				raise ApiError(_("Recognition returned an unknown result type."))
		except Exception as error:
			self._observe(
				kind, cycle=cycle, status="error", error=error, elapsed=time.perf_counter() - startedAt
			)
			raise
		finally:
			if waitingCue is not None:
				waitingCue.set()
				self._waitingCue = None
				self._observe("cue", cycle=cycle, operation=kind, status="stopped")
		self._observe(
			kind, cycle=cycle, status="response", result=value, elapsed=time.perf_counter() - startedAt
		)
		return value

	def _capture(self) -> Image.Image:
		imageInfo = RecogImageInfo(
			user32.GetSystemMetrics(SystemMetrics.X_VIRTUAL_SCREEN),
			user32.GetSystemMetrics(SystemMetrics.Y_VIRTUAL_SCREEN),
			user32.GetSystemMetrics(SystemMetrics.CX_VIRTUAL_SCREEN),
			user32.GetSystemMetrics(SystemMetrics.CY_VIRTUAL_SCREEN),
			1,
		)
		pixels = captureNvdaPixels(imageInfo)
		if pixels is None:
			return ImageGrab.grab(all_screens=True).convert("RGB")
		return imageFromNvdaPixels(pixels, imageInfo)

	def _run(self) -> None:
		cycle = 0
		try:
			self._checkStopped()
			# Translators: Video Access is beginning to locate subtitles in the screenshot.
			self._notify(_("Looking for subtitle area."))
			image = self._capture()
			Beep.playRising(self._stopEvent)
			self._checkStopped()
			imageSize = image.size
			self._observe("capture", fullImage=image)
			if not self._locate(image):
				self._describeStartupImage(image)
				return
			cycle = 1
			if not self._recognize(image, cycle):
				return
			errorReported = False
			delay = 0.5
			while not self._stopEvent.wait(delay):
				cycle += 1
				startedAt = time.perf_counter()
				try:
					image = self._capture()
					if image.size != imageSize:
						self._observe("capture", cycle=cycle, status="size-changed", fullImage=image)
						# Translators: Saved subtitle coordinates are invalid after a screen size change.
						self._notify(_("Screen size changed. Start Video Access again."))
						return
					self._recognize(image, cycle)
					errorReported = False
				except (CancellationError, ScreenCaptureError):
					raise
				except Exception as error:
					log.warning("Video Access subtitle recognition failed.", exc_info=True)
					self._observe("cycle", cycle=cycle, status="error", error=error)
					if not errorReported:
						# Translators: A temporary failure during continuous subtitle recognition.
						self._notify(_("Subtitle recognition failed. Retrying."))
						errorReported = True
				self._observe(
					"cycle", cycle=cycle, status="complete", elapsed=time.perf_counter() - startedAt
				)
				delay = max(0, 0.5 - (time.perf_counter() - startedAt))
		except CancellationError:
			if not self._stopEvent.is_set():
				log.warning("Video Access recognition was cancelled unexpectedly.", exc_info=True)
				self._notify(_("Video Access stopped."))
		except ScreenCaptureError as error:
			log.warning("Video Access screen capture failed with Screen Curtain active.", exc_info=True)
			self._observe("capture", cycle=cycle, status="error", error=error)
			self._notify(
				_("Video Access stopped: {error}").format(
					error=_("Please disable screen curtain before recognition.")
				)
			)
		except Exception as error:
			log.warning("Video Access could not continue.", exc_info=True)
			self._observe("session", status="error", error=error)
			# Translators: A failure that prevents subtitle recognition from starting or continuing.
			self._notify(_("Video Access stopped: {error}").format(error=error))
		finally:
			self._releaseEngines()
			self._observe("session", status="finished", cycle=cycle)
			self._thread = None

	def _locate(self, image: Image.Image) -> bool:
		self._locator.prompt = VIDEO_ACCESS_PROMPT.format(width=image.width, height=image.height)
		value = self._request(self._locator, image, "location")
		location = parseLocation(value.text, image.width, image.height)
		self._observe(
			"location",
			status="located" if location else "not-located",
			box=location.box if location else None,
			languageTops=location.languageTops if location else {},
			languageTexts=location.languageTexts if location else {},
		)
		if location is None:
			return False
		self._box = location.box
		self._languageTops = location.languageTops
		self._languageTexts = location.languageTexts
		return True

	def _describeStartupImage(self, image: Image.Image) -> None:
		# Translators: No subtitle area was found; followed by a short description of the screenshot.
		message = _("No subtitles found.")
		try:
			self._locator.prompt = VIDEO_ACCESS_DESCRIPTION_PROMPT.format(
				language=languageHandler.getLanguage()
			)
			value = self._request(self._locator, image, "description")
			message += "\n" + value.text.strip()
		except CancellationError:
			raise
		except Exception:
			log.warning("Video Access startup image description failed.", exc_info=True)
		self._notify(message)

	def _chooseSubtitleLanguage(self) -> bool:
		stopEvent = self._stopEvent
		languages = sorted(self._languageTops, key=self._languageTops.__getitem__)
		if len(set(self._languageTops.values())) != len(languages):
			languages = []
		result: list[dict[str, Any]] = []
		done = Event()
		failure: Exception | None = None

		def choose() -> None:
			nonlocal failure
			dialog = None
			try:
				if stopEvent.is_set() or stopEvent is not self._stopEvent:
					return
				if len(languages) <= 1:
					result.append(
						{"language": languages[0] if languages else "both", "source": "only-option"}
					)
					return
				preference = str(config.conf["visAwareGeneral"].get("videoAccessSubtitleLanguage", ""))
				if preference in languages or preference == "both":
					result.append({"language": preference, "source": "remembered"})
					return
				dialog = self._languageDialog = SubtitleLanguageDialog(languages)
				self._observe("language-selection", status="prompting", available=languages)
				Beep.play(CueType.SUCCESS)
				confirmed = dialog.ShowModal() == ReturnCode.OK
				if confirmed and dialog.selection and not stopEvent.is_set() and stopEvent is self._stopEvent:
					language, remember = dialog.selection
					if remember:
						config.conf["visAwareGeneral"]["videoAccessSubtitleLanguage"] = language
					result.append({"language": language, "source": "dialog", "remember": remember})
			except Exception as error:
				failure = error
			finally:
				if self._languageDialog is dialog:
					self._languageDialog = None
				done.set()

		wx.CallAfter(choose)
		while not done.wait(0.05):
			self._checkStopped()
		self._checkStopped()
		if failure is not None:
			# Translators: Subtitle reading cannot start because its language dialog failed.
			raise RuntimeError(_("Could not select a subtitle language. Video Access stopped.")) from failure
		self._observe(
			"language-selection",
			available=languages,
			languageTops=self._languageTops,
			status="selected" if result else "cancelled",
			**(result[0] if result else {}),
		)
		if not result:
			self._notify(_("Video Access stopped."))
			return False
		language = result[0]["language"]
		self._subtitleLanguage = language
		# Translators: Announces the language selected for subtitle reading.
		message = _("Reading subtitles: {language}.").format(language=languageLabel(language))
		if result[0]["source"] == "dialog":
			self._notify(message)
		else:
			# Translators: Subtitle coordinates are ready for continuous reading.
			self._notify(_("Subtitle area locked.") + "\n" + message, cue=CueType.SUCCESS)
		return True

	def _recognize(self, image: Image.Image, cycle: int) -> bool:
		crop = image.crop(self._box)
		self._observe(
			"capture",
			cycle=cycle,
			fullImage=image,
			cropImage=crop,
			box=self._box,
			languageTops=self._languageTops,
		)
		value = self._request(self._ocr, crop, "ocr", cycle)
		top = self._box[1]
		if self._subtitleLanguage is None:
			allLines = selectSubtitleLines(value, "both", crop.height, top)
			aligned = alignLanguageTops(allLines, self._languageTops, self._languageTexts, top)
			self._observe(
				"language-alignment",
				cycle=cycle,
				modelTops=self._languageTops,
				modelTexts=self._languageTexts,
				languageTops=aligned,
			)
			self._languageTops = aligned
			if not self._chooseSubtitleLanguage():
				return False
		preference = self._subtitleLanguage
		assert preference is not None
		lines = selectSubtitleLines(value, preference, crop.height, top, self._languageTops)
		trace = [] if self._debug is not None else None
		speechText = self._deduplicator.select(lines, trace)
		self._observe(
			"ocr",
			cycle=cycle,
			status="ok",
			box=self._box,
			language=preference,
			rawText=value.text,
			lines=lines,
			speechText=speechText,
			trace=trace,
		)
		if speechText:
			self._notify(speechText, cycle=cycle)
		return True
