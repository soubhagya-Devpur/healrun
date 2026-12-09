"""Persistent heal cache keyed by workflow, step id and page signature.

A cached selector is only a hint. The runner re-verifies it against the live
page (exactly one element, right type, visible, enabled) and drops it when the
page has drifted again, so a stale entry can never skip validation.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_CACHE_PATH = Path(".healrun-cache.json")


class CacheEntry(BaseModel):
    """One healed selector and how often it has worked."""

    model_config = ConfigDict(extra="forbid")

    workflow: str
    step_id: str
    page_signature: str
    selector: str
    timestamp: str
    success_count: int = Field(default=1, ge=0)


def cache_key(workflow: str, step_id: str, signature: str) -> str:
    return f"{workflow}::{step_id}::{signature}"


class HealCache:
    """JSON-file-backed cache. Missing or empty files behave as an empty cache."""

    def __init__(self, path: str | Path = DEFAULT_CACHE_PATH) -> None:
        self.path = Path(path)
        self._entries: dict[str, CacheEntry] = self._load()

    def _load(self) -> dict[str, CacheEntry]:
        if not self.path.is_file():
            return {}
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"heal cache {self.path} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"heal cache {self.path} must contain a JSON object")
        entries: dict[str, CacheEntry] = {}
        for key, value in data.items():
            entries[key] = CacheEntry.model_validate(value)
        return entries

    def get(self, workflow: str, step_id: str, signature: str) -> CacheEntry | None:
        return self._entries.get(cache_key(workflow, step_id, signature))

    def put(
        self,
        workflow: str,
        step_id: str,
        signature: str,
        selector: str,
    ) -> CacheEntry:
        """Store a verified heal, bumping the success count for an identical one."""
        key = cache_key(workflow, step_id, signature)
        existing = self._entries.get(key)
        if existing is not None and existing.selector == selector:
            existing.success_count += 1
            entry = existing
        else:
            entry = CacheEntry(
                workflow=workflow,
                step_id=step_id,
                page_signature=signature,
                selector=selector,
                timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
            )
        self._entries[key] = entry
        self.save()
        return entry

    def drop(self, workflow: str, step_id: str, signature: str) -> None:
        if self._entries.pop(cache_key(workflow, step_id, signature), None) is not None:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {key: entry.model_dump() for key, entry in self._entries.items()}
        temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(self.path)

    def __len__(self) -> int:
        return len(self._entries)
