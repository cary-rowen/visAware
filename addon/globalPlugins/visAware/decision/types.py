# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol


@dataclass(frozen=True)
class DecisionImage:
	data: bytes = field(repr=False)
	mimeType: Literal["image/png", "image/jpeg", "image/webp"]
	resolution: Literal["low", "medium", "high", "ultra_high"] = "high"


@dataclass(frozen=True)
class YesNoQuestion:
	instructions: str


@dataclass(frozen=True)
class ChoiceQuestion:
	instructions: str
	criteria: Mapping[str, str]

	def __post_init__(self) -> None:
		object.__setattr__(self, "criteria", MappingProxyType(dict(self.criteria)))


@dataclass(frozen=True)
class ScoreQuestion:
	instructions: str
	criteria: Sequence[str]

	def __post_init__(self) -> None:
		if isinstance(self.criteria, str):
			raise ValueError("Score criteria must be a sequence of level descriptions, not a string.")
		object.__setattr__(self, "criteria", tuple(self.criteria))


type DecisionQuestion = YesNoQuestion | ChoiceQuestion | ScoreQuestion


@dataclass(frozen=True)
class DecisionRequest:
	input: str | Sequence[str | DecisionImage] = field(repr=False)
	questions: Mapping[str, DecisionQuestion]

	def __post_init__(self) -> None:
		object.__setattr__(self, "input", (self.input,) if isinstance(self.input, str) else tuple(self.input))
		object.__setattr__(self, "questions", MappingProxyType(dict(self.questions)))


@dataclass(frozen=True)
class YesNoAnswer:
	probabilityYes: float
	confidence: float


@dataclass(frozen=True)
class ChoiceAnswer:
	choice: str
	probabilities: Mapping[str, float]
	confidence: float


@dataclass(frozen=True)
class ScoreAnswer:
	score: float
	probabilities: Mapping[str, float]
	legend: Mapping[str, str]
	confidence: float


type DecisionAnswer = YesNoAnswer | ChoiceAnswer | ScoreAnswer


@dataclass(frozen=True)
class DecisionUsage:
	inputTokens: int
	inputTokensByModality: Mapping[str, int]


@dataclass(frozen=True)
class DecisionResult:
	answers: Mapping[str, DecisionAnswer]
	model: str
	usage: DecisionUsage
	elapsedSeconds: float


class DecisionClient(Protocol):
	def evaluate(
		self,
		request: DecisionRequest,
		*,
		timeout: float,
		cancelCheck: Callable[[], None] | None = None,
		retry: bool = False,
	) -> DecisionResult: ...
