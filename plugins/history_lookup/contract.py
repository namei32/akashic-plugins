"""Public history lookup capability; queries do not mutate original messages."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from agent.plugin_composition import ServiceKey


class HistoryLookup(Protocol):
    async def search(self, key: str, session_id: str, arguments: Mapping[str, object]) -> dict[str, object]: ...
    async def fetch(self, key: str, session_id: str, arguments: Mapping[str, object]) -> dict[str, object]: ...


HISTORY_LOOKUP = ServiceKey[HistoryLookup]("history-lookup.read.v1")
