"""The interface every validator implements.

Validating has two halves so that new evidence takes the same route as all other evidence:
  gather - do targeted research and store the discussions it reads;
  (the pipeline then extracts, quote-checks and groups them)
  assess - state what the stored evidence now shows. Plain code, no LLM.
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..core.config import ValidateConfig
from ..core.lens import Lens
from ..llm.client import LLM
from ..sources.base import Source
from ..stages.score import ScoredIdea


@dataclass(frozen=True)
class Research:
    """What a validator may use while gathering."""

    conn: sqlite3.Connection
    llm: LLM
    source: Source
    lens: Lens
    model: str
    limits: ValidateConfig


class Validator(ABC):
    name: str

    @abstractmethod
    def wants(self, idea: ScoredIdea) -> bool:
        """Whether researching this idea could still change the result."""

    @abstractmethod
    def gather(self, research: Research, idea_id: int) -> dict[str, Any]:
        """Research one idea and store what was read. Returns JSON-able notes on what was done.
        Raises SourceError, LLMError or ValueError if it could not be done properly."""

    @abstractmethod
    def assess(self, conn: sqlite3.Connection, idea_id: int, notes: dict[str, Any]) -> dict[str, Any]:
        """The JSON-able result stored in `validations`."""
