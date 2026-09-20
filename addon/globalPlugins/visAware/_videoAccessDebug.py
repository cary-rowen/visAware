# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.

"""临时观测模块：删除本文件即可关闭记录，放回后重启插件即可恢复。

每次启动独立建目录，observations.jsonl 中的 id/cycle 关联请求、截图和朗读提交。
speech/submitted 表示已交给 NVDA，并不代表语音已经播放完毕。
"""

import json
from datetime import datetime
from pathlib import Path
from threading import Lock
from traceback import format_exception
from typing import Any

from logHandler import log
from NVDAState import WritePaths

from .recogHistory import getAttachedEntry
from ._videoAccessSubtitles import SubtitleLine


def _formatDeduplication(
	trace: list[tuple[str, SubtitleLine, tuple[SubtitleLine, int] | None]],
) -> list[dict[str, Any]]:
	decisions: list[dict[str, Any]] = []
	for reason, line, previous in trace:
		decision: dict[str, Any] = {
			"text": line.text,
			"key": line.key,
			"box": line.box,
			"reason": reason,
			"action": "speak"
			if reason == "new-line"
			else "expire"
			if reason == "missing-two-results"
			else "suppress",
		}
		if previous is not None:
			other, missing = previous
			decision.update(
				reason=(
					"same-text-moved"
					if not line.overlaps(other)
					else "same-line"
					if line.text == other.text
					else "format-only"
				),
				previousText=other.text,
				previousBox=other.box,
				previousMissingResults=missing,
			)
		decisions.append(decision)
	return decisions


class VideoAccessDebug:
	def __init__(self) -> None:
		self._session = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
		self.directory = (
			Path(WritePaths.configDir) / "addons" / "visAware" / "videoAccess-observations" / self._session
		)
		self.directory.mkdir(parents=True)
		self._lock = Lock()
		log.info("Video Access observation directory: %s", self.directory)

	def record(self, kind: str, *, cycle: int = 0, **fields: Any) -> None:
		now = datetime.now()
		observationId = f"{self._session}-cycle{cycle:06d}"
		lines = fields.pop("lines", None)
		if lines is not None:
			text = "\n".join(line.text for line in lines)
			fields.update(
				text=text,
				deduplicated=bool(text and not fields["speechText"]),
				deduplication=_formatDeduplication(fields.pop("trace")),
			)
		for key, suffix in (("fullImage", "full"), ("cropImage", "crop")):
			image = fields.pop(key, None)
			if image is not None:
				path = self.directory / f"{now.strftime('%Y%m%d-%H%M%S-%f')}-cycle{cycle:06d}-{suffix}.png"
				image.save(path, format="PNG", compress_level=1)
				fields[suffix] = str(path)
				fields[f"{suffix}Size"] = image.size
		result = fields.pop("result", None)
		if result is not None:
			fields["rawText"] = result.text
			fields["blocks"] = getattr(result, "data", None)
			fields["resizeFactor"] = getattr(getattr(result, "imageInfo", None), "resizeFactor", 1)
			entry = getAttachedEntry(result)
			if entry is not None:
				fields["response"] = entry.response
		error = fields.pop("error", None)
		if error is not None:
			fields.update(
				errorType=type(error).__name__, error=str(error), traceback="".join(format_exception(error))
			)
		record = {
			"time": now.isoformat(timespec="milliseconds"),
			"id": observationId,
			"cycle": cycle,
			"kind": kind,
			**fields,
		}
		with self._lock:
			with (self.directory / "observations.jsonl").open("a", encoding="utf-8") as stream:
				stream.write(json.dumps(record, ensure_ascii=False) + "\n")
