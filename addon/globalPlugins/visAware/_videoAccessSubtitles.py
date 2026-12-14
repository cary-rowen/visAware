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
from typing import Any, cast


_SUBTITLE_PUNCTUATION = str.maketrans("：，；？！“”＂‘’＇", ":,;?!\"\"\"'''")


def _subtitleComparisonKey(text: str) -> str:
	text = unicodedata.normalize("NFC", text).translate(_SUBTITLE_PUNCTUATION)
	text = " ".join(text.split())
	# 引号方向和两侧空白会随 OCR 抖动；保留引号本身及引号内的词间空格。
	text = re.sub(r'\s*"\s*', '"', text)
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


def _matchReblockedLines(current: list[SubtitleLine], previous: list[SubtitleLine]) -> None:
	if not current or not previous or len(current) == len(previous) == 1:
		return

	def overlapping(lines: list[SubtitleLine], row: list[SubtitleLine]) -> list[SubtitleLine]:
		return [line for line in lines if line.box and any(line.overlaps(part) for part in row)]

	def rowKey(row: list[SubtitleLine]) -> str:
		ordered = sorted(row, key=lambda line: line.box or ())
		return _subtitleComparisonKey(" ".join(line.text for line in ordered))

	# 从一个旧框出发，交替查找两帧中相交的字框，直到覆盖整段重新分块的文字。
	remaining = [line for line in previous if line.box]
	while remaining:
		before = [remaining.pop()]
		after = overlapping(current, before)
		while more := overlapping(remaining, after):
			before.extend(more)
			for line in more:
				remaining.remove(line)
			after = overlapping(current, before)
		if not after or len(before) == len(after) == 1:
			continue
		# 偏高的框可能横跨两行，整组必须有共同的纵向覆盖。
		boxes = [line.box for line in before + after if line.box]
		if max(box[1] for box in boxes) >= min(box[3] for box in boxes):
			continue
		if rowKey(before) != rowKey(after):
			continue
		for line in before:
			previous.remove(line)
		for line in after:
			current.remove(line)


class SubtitleDeduplicator:
	def __init__(self) -> None:
		self._previous: list[tuple[SubtitleLine, int]] = []

	def select(self, lines: list[SubtitleLine]) -> str:
		unique: list[SubtitleLine] = []
		for line in lines:
			if line.box is not None and any(
				line.key == other.key and line.overlaps(other) for other in unique
			):
				continue
			unique.append(line)
		unmatched = self._previous.copy()
		currentCounts = Counter(line.key for line in unique)
		previousCounts = Counter(line.key for line, _ in self._previous)
		current: list[tuple[SubtitleLine, int]] = []
		spoken: list[SubtitleLine] = []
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
				spoken.append(line)
			else:
				del unmatched[match]
			current.append((line, 0))
		# 只保留一次漏识别，不能把不同时刻出现的片段拼成一句。
		missingOnce = [line for line, missing in unmatched if not missing]
		_matchReblockedLines(spoken, missingOnce)
		_matchReblockedLines(spoken, [line for line, missing in unmatched if missing])
		current.extend((line, 1) for line in missingOnce)
		self._previous = current
		return "\n".join(line.text for line in spoken)


def _chineseEnglishLanguage(text: str) -> str | None:
	# shortcut: 纯数字、标点行暂不分配语言；支持这类字幕时需结合上下文。
	language = None
	for character in unicodedata.normalize("NFKC", text):
		if not character.isalpha():
			continue
		name = unicodedata.name(character, "")
		if name.startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")) or character == "〇":
			language = "zh"
		elif name.startswith("LATIN "):
			language = language or "en"
		else:
			return None
	return language


def selectSubtitleLines(
	value: Any,
	preference: str,
	*,
	regions: list[SubtitleRegion] | None = None,
	cropTop: int = 0,
	cropLeft: int = 0,
) -> list[SubtitleLine]:
	languages = {region.language for region in regions or ()}
	# 已确认的中英字幕按当前文字区分；滚动、换行后不能再把旧位置当作语言。
	useTextLanguage = bool(languages and preference in ("zh", "en") and languages <= {"zh", "en"})
	if preference != "both" and not useTextLanguage and preference not in languages:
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
			box = None
		if regions is not None:
			if box is None:
				continue
			screenBox = (box[0] + cropLeft, box[1] + cropTop, box[2] + cropLeft, box[3] + cropTop)
			matching = [region for region in regions if _overlap(screenBox, region.box) >= 0.5]
			if not matching or (
				preference != "both"
				and not useTextLanguage
				and not any(region.language == preference for region in matching)
			):
				continue
		if useTextLanguage and _chineseEnglishLanguage(lineText) != preference:
			continue
		selected.append(SubtitleLine(lineText, box))
	return selected


@dataclass
class SubtitleRegion:
	box: tuple[int, int, int, int]
	language: str


@dataclass
class SubtitleLocation:
	box: tuple[int, int, int, int]
	languageTops: dict[str, int]
	regions: list[SubtitleRegion]


def subtitleCandidates(lines: list[SubtitleLine], width: int, height: int) -> str:
	candidates: list[dict[str, Any]] = []
	for index, line in enumerate(lines):
		if line.box is None:
			continue
		left, top, right, bottom = line.box
		candidates.append(
			{
				"id": index,
				"box_2d": [
					max(0, min(1000, round(value * 1000 / size)))
					for value, size in ((top, height), (left, width), (bottom, height), (right, width))
				],
				"text": line.text,
			},
		)
	return json.dumps(candidates, ensure_ascii=False, separators=(",", ":"))


def _overlap(first: tuple[float, ...], second: tuple[float, ...]) -> float:
	# 小号按钮可能落在大字幕框内；字号变化超过一倍时需要重新定位。
	if first[3] - first[1] < (second[3] - second[1]) / 2:
		return 0
	intersection = max(0, min(first[2], second[2]) - max(first[0], second[0])) * max(
		0,
		min(first[3], second[3]) - max(first[1], second[1]),
	)
	# 允许后续句子变长；贯穿多行的背景误检仍须有半高落在一个已确认区域内。
	area = min(first[2] - first[0], second[2] - second[0]) * (first[3] - first[1])
	return intersection / area if area > 0 else 0


def parseLocation(value: str, width: int, height: int, lines: list[SubtitleLine]) -> SubtitleLocation | None:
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
	if not isinstance(result, dict):
		return None
	result = cast(dict[str, Any], result)
	groups = result.get("regions")
	if not isinstance(groups, list) or not groups:
		return None
	regions: list[SubtitleRegion] = []
	tops: dict[str, int] = {}
	used: set[int] = set()
	for group in cast(list[Any], groups):
		if not isinstance(group, dict):
			return None
		group = cast(dict[str, Any], group)
		language = _languageCode(group.get("language"))
		indices = group.get("line_ids")
		if language is None or not isinstance(indices, list) or not indices:
			return None
		for index in cast(list[Any], indices):
			if type(index) is not int or index < 0 or index >= len(lines) or index in used:
				return None
			used.add(index)
			box = lines[index].box
			if box is None or not all(math.isfinite(value) for value in box):
				return None
			if not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height):
				return None
			textLanguage = _chineseEnglishLanguage(lines[index].text)
			if (
				language == "en"
				and textLanguage == "zh"
				and any(unicodedata.name(char, "").startswith("LATIN ") for char in lines[index].text)
			):
				# 英文字幕与中文界面叠层合并后，不能将混合行重新解释成中文字幕。
				continue
			margin = max(1, math.ceil((box[3] - box[1]) / 8))
			regionBox = (
				max(0, math.floor(box[0]) - margin),
				max(0, math.floor(box[1]) - margin),
				min(width, math.ceil(box[2]) + margin),
				min(height, math.ceil(box[3]) + margin),
			)
			# 保留独立字框，避免模型把多段字幕之间的无关文字合并进阅读区。
			lineLanguage = (textLanguage or language) if language in ("zh", "en") else language
			regions.append(SubtitleRegion(regionBox, lineLanguage))
			tops[lineLanguage] = min(tops.get(lineLanguage, regionBox[1]), regionBox[1])
	if not regions:
		return None
	box = (
		min(region.box[0] for region in regions),
		min(region.box[1] for region in regions),
		max(region.box[2] for region in regions),
		max(region.box[3] for region in regions),
	)
	return SubtitleLocation(box, tops, regions)


def _languageCode(value: Any) -> str | None:
	if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{2,8})*", value):
		return None
	code = value.replace("_", "-").split("-")[0].lower()
	code = {"eng": "en", "zho": "zh", "chi": "zh"}.get(code, code)
	return code if code not in ("und", "mul", "zxx") else None
