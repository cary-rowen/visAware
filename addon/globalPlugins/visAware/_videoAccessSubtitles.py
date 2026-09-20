# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.

"""Subtitle coordinates, language selection and deduplication."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from typing import Any


def _subtitleComparisonKey(text: str) -> str:
	text = unicodedata.normalize("NFC", text).translate(str.maketrans("：，；？！", ":,;?!"))
	text = " ".join(text.split())
	text = re.sub(r"(?<=[\u3400-\u4dbf\u4e00-\u9fff]) (?=[\u3400-\u4dbf\u4e00-\u9fff])", "", text)
	text = re.sub(r"\s*:\s*", ":", text)
	text = re.sub(r"\s+([,;?!。])", r"\1", text)
	# 忽略句尾句号、省略号的抖动，保留问号、叹号、词间空格和数字中的小数点。
	return re.sub(r"(?:[…。·]+|\.{2,}|(?<!\d)\.)$", "", text).rstrip() or text


@dataclass
class SubtitleLine:
	text: str
	box: tuple[float, float, float, float] | None = None

	@cached_property
	def key(self) -> str:
		return _subtitleComparisonKey(self.text)

	def overlaps(self, other: SubtitleLine) -> bool:
		if self.box is None or other.box is None:
			return True
		left, top, right, bottom = self.box
		otherLeft, otherTop, otherRight, otherBottom = other.box
		return (
			min(right, otherRight) - max(left, otherLeft) > 0
			and min(bottom, otherBottom) - max(top, otherTop) >= min(bottom - top, otherBottom - otherTop) / 2
		)


class SubtitleDeduplicator:
	def __init__(self) -> None:
		self._previous: list[tuple[SubtitleLine, int]] = []

	def select(
		self,
		lines: list[SubtitleLine],
		trace: list[tuple[str, SubtitleLine, tuple[SubtitleLine, int] | None]] | None = None,
	) -> str:
		unique: list[SubtitleLine] = []
		for line in lines:
			if line.box is not None and any(
				line.key == other.key and line.overlaps(other) for other in unique
			):
				if trace is not None:
					trace.append(("duplicate-block", line, None))
			else:
				unique.append(line)
		unmatched = self._previous.copy()
		currentCounts = Counter(line.key for line in unique)
		previousCounts = Counter(line.key for line, _ in self._previous)
		current: list[tuple[SubtitleLine, int]] = []
		spoken: list[str] = []
		for line in unique:
			key = line.key
			match = next(
				(
					index
					for index, (other, _) in enumerate(unmatched)
					if key == other.key and line.overlaps(other)
				),
				None,
			)
			if match is None and currentCounts[key] == previousCounts[key] == 1:
				# 同一句持续出现时允许滚动换行；不合并同时出现的多条相同字幕。
				match = next(
					(
						index
						for index, (other, missing) in enumerate(unmatched)
						if missing == 0 and key == other.key
					),
					None,
				)
			if match is None:
				spoken.append(line.text)
				if trace is not None:
					trace.append(("new-line", line, None))
			else:
				previous = unmatched.pop(match)
				if trace is not None:
					trace.append(("matched", line, previous))
			current.append((line, 0))
		for previous, missing in unmatched:
			# ponytail: 单帧漏行或异文不结束原句；真正只间隔一帧的重现也会去重，后续据观测调整。
			if missing >= 1:
				if trace is not None:
					trace.append(("missing-two-results", previous, None))
			else:
				current.append((previous, missing + 1))
		self._previous = current
		return "\n".join(spoken)


def selectSubtitleLines(
	value: Any,
	preference: str,
	imageHeight: int,
	cropTop: int = 0,
	languageTops: dict[str, int] | None = None,
) -> list[SubtitleLine]:
	if preference != "both" and (not languageTops or preference not in languageTops):
		return []
	try:
		resizeFactor = float(getattr(getattr(value, "imageInfo", None), "resizeFactor", 1.0))
	except (TypeError, ValueError):
		resizeFactor = 1.0
	if not math.isfinite(resizeFactor) or resizeFactor <= 0:
		resizeFactor = 1.0
	selected: list[SubtitleLine] = []
	for line in value.data:
		if not isinstance(line, list):
			continue
		words = [word for word in line if isinstance(word, dict)]
		lineText = "".join(str(word.get("text", "")) for word in words).strip()
		if not lineText:
			continue
		try:
			lineTop = min(int(int(word["y"]) / resizeFactor) for word in words)
			lineBottom = max(int((int(word["y"]) + int(word["height"])) / resizeFactor) for word in words)
			lineLeft = min(int(word["x"]) / resizeFactor for word in words)
			lineRight = max((int(word["x"]) + int(word["width"])) / resizeFactor for word in words)
			box = (lineLeft, lineTop, lineRight, lineBottom)
			if lineRight <= lineLeft or lineBottom <= lineTop:
				box = None
		except (KeyError, TypeError, ValueError, OverflowError):
			lineTop = lineBottom = 0
			box = None
		if preference != "both" and languageTops:
			if box is None:
				continue
			targetTop = languageTops[preference]
			nextTop = min(
				(top for language, top in languageTops.items() if language != preference and top > targetTop),
				default=cropTop + imageHeight,
			)
			lineScreenTop = cropTop + lineTop
			# 按顶边分区，避免 OCR 框的下沿越界导致整行被丢弃。
			if lineScreenTop < targetTop or lineScreenTop >= nextTop:
				continue
		selected.append(SubtitleLine(lineText, box))
	return selected


@dataclass
class SubtitleLocation:
	box: tuple[int, int, int, int]
	languageTops: dict[str, int]
	languageTexts: dict[str, str]


def parseLocation(value: str, width: int, height: int) -> SubtitleLocation | None:
	if width <= 0 or height <= 0:
		return None
	try:
		result = json.loads(value)
	except json.JSONDecodeError:
		match = re.search(r"\{.*\}", value, re.DOTALL)
		if not match:
			return None
		try:
			result = json.loads(match.group())
		except json.JSONDecodeError:
			return None
	if not isinstance(result, dict) or result.get("found") is not True:
		return None
	top = _pixelRow(result.get("top"), height)
	if top is None:
		return None
	tops = _parseLanguageTops(result, height)
	texts: dict[str, str] = {}
	if isinstance(result.get("languageTexts"), dict):
		for language, text in result["languageTexts"].items():
			code = _languageCode(language)
			if isinstance(text, list) and all(isinstance(line, str) for line in text):
				text = "\n".join(text)
			if code and code in tops and isinstance(text, str) and text.strip():
				texts[code] = text.strip()
	return SubtitleLocation((0, min(top, *tops.values()) if tops else top, width, height), tops, texts)


def _pixelRow(value: Any, height: int) -> int | None:
	if isinstance(value, str) and value.isascii() and value.isdigit():
		try:
			value = int(value)
		except ValueError:
			return None
	if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < height:
		return value
	return None


def _parseLanguageTops(result: dict[str, Any], height: int) -> dict[str, int]:
	value = result.get("languageTops")
	if not isinstance(value, dict):
		return {}
	tops: dict[str, int] = {}
	for language, top in value.items():
		language = _languageCode(language)
		top = _pixelRow(top, height)
		if language and top is not None:
			tops[language] = min(top, tops.get(language, top))
	return tops


def _languageCode(value: Any) -> str | None:
	if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{2,8})*", value):
		return None
	code = value.replace("_", "-").split("-")[0].lower()
	return code if code not in ("und", "mul", "zxx") else None


def alignLanguageTops(
	lines: list[SubtitleLine],
	tops: dict[str, int],
	texts: dict[str, str],
	cropTop: int,
) -> dict[str, int]:
	if len(tops) <= 1:
		return dict.fromkeys(tops, cropTop)
	positioned = sorted(
		((line.box, line.text) for line in lines if line.box is not None),
		key=lambda item: item[0][1],
	)
	keys = ["".join(_subtitleComparisonKey(text).split()) for _, text in positioned]
	groups: list[tuple[int, int, str]] = []
	for language in tops:
		key = "".join(_subtitleComparisonKey(texts.get(language, "")).split())
		if not key:
			return {}
		matches = [
			(start, end, language)
			for start in range(len(positioned))
			for end in range(start, len(positioned))
			if "".join(keys[start : end + 1]) == key
		]
		if len(matches) != 1:
			return {}
		groups.append(matches[0])
	groups.sort()
	boundaries: dict[str, int] = {groups[0][2]: cropTop}
	for previous, current in zip(groups, groups[1:]):
		if previous[1] >= current[0]:
			return {}
		previousTop = positioned[previous[1]][0][1]
		currentTop = positioned[current[0]][0][1]
		if previousTop >= currentTop:
			return {}
		# 以已核对的相邻 OCR 行顶边中点分区，容纳检测框抖动，不猜固定像素边距。
		boundaries[current[2]] = cropTop + int((previousTop + currentTop) / 2)
	return boundaries
