from __future__ import annotations

import builtins
import importlib.util
from pathlib import Path
import sys
import types
import unittest


class RecogImageInfo:
	def __init__(self, left, top, width, height, resizeFactor):
		if left < 0 or top < 0 or width <= 0 or height <= 0:
			raise ValueError("Image not visible (invalid screen coordinates)")
		self.screenLeft, self.screenTop = left, top
		self.screenWidth, self.screenHeight = width, height
		self.resizeFactor = resizeFactor
		self.recogWidth, self.recogHeight = int(width * resizeFactor), int(height * resizeFactor)


def loadScreenCaptureModule(recogUi, screenCurtain):
	contentRecogModule = types.ModuleType("contentRecog")
	contentRecogModule.recogUi = recogUi
	contentRecogModule.RecogImageInfo = RecogImageInfo
	sys.modules["contentRecog"] = contentRecogModule
	screenCurtainModule = types.ModuleType("screenCurtain")
	screenCurtainModule.screenCurtain = screenCurtain
	sys.modules["screenCurtain"] = screenCurtainModule
	builtins._ = lambda value: value
	modulePath = (
		Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "visAware" / "_screenCapture.py"
	)
	spec = importlib.util.spec_from_file_location("screenCaptureUnderTest", modulePath)
	if spec is None or spec.loader is None:
		raise RuntimeError("Failed to load _screenCapture.py")
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


class ScreenCaptureTestCase(unittest.TestCase):
	def setUp(self) -> None:
		self.recogUi = types.SimpleNamespace()
		self.screenCurtain = types.SimpleNamespace(enabled=False)
		self.module = loadScreenCaptureModule(self.recogUi, self.screenCurtain)
		self.imageInfo = object()

	def test_screen_info_preserves_monitor_origin_and_rejects_empty_images(self):
		for left, top in ((120, 80), (-1920, -200)):
			info = self.module.createScreenImageInfo(left, top, 1920, 1080, 0.5)
			self.assertEqual((left, top), (info.screenLeft, info.screenTop))
			self.assertEqual((1920, 1080), (info.screenWidth, info.screenHeight))
			self.assertEqual((960, 540), (info.recogWidth, info.recogHeight))
			self.assertEqual(0.5, info.resizeFactor)
		for width, height in ((0, 1080), (1920, 0), (-1, 1080)):
			with self.assertRaises(ValueError):
				self.module.createScreenImageInfo(-1920, -200, width, height)

	def test_usesNvdaCaptureWhenAvailable(self) -> None:
		self.recogUi._captureImage = lambda imageInfo: bytearray(b"pixels")

		pixels = self.module.captureNvdaPixels(self.imageInfo)

		self.assertEqual(pixels, b"pixels")

	def test_returnsNoneForOlderNvda(self) -> None:
		self.assertIsNone(self.module.captureNvdaPixels(self.imageInfo))

	def test_screenCurtainRequiresWgc(self) -> None:
		self.screenCurtain.enabled = True
		self.recogUi._isWgcCaptureSupported = lambda: False

		with self.assertRaises(self.module.ScreenCaptureError):
			self.module.captureNvdaPixels(self.imageInfo)

	def test_screenCurtainRequiresNvdaCaptureEntryPoint(self) -> None:
		self.screenCurtain.enabled = True
		self.recogUi._isWgcCaptureSupported = lambda: True

		with self.assertRaises(self.module.ScreenCaptureError):
			self.module.captureNvdaPixels(self.imageInfo)

	def test_wgcFailureDoesNotFallbackWithScreenCurtain(self) -> None:
		self.screenCurtain.enabled = True
		self.recogUi._isWgcCaptureSupported = lambda: True
		self.recogUi._captureImage = lambda _imageInfo: (_ for _ in ()).throw(RuntimeError("failed"))

		with self.assertRaises(self.module.ScreenCaptureError):
			self.module.captureNvdaPixels(self.imageInfo)


if __name__ == "__main__":
	unittest.main()
