"""Structured JSON-lines logging: one file per run, one event per line."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOG_EVENTS = frozenset(
    {
        "step_start",
        "step_ok",
        "step_fail",
        "heal_requested",
        "heal_rejected",
        "heal_applied",
        "run_end",
    }
)


class JsonlLogger:
    """Append structured events for a single run to ``<log_dir>/<run_id>.jsonl``."""

    def __init__(self, run_id: str, log_dir: str | Path = "logs") -> None:
        self.run_id = run_id
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.log_dir / f"{run_id}.jsonl"

    def emit(
        self,
        event: str,
        *,
        step_id: str | None = None,
        failure_class: str | None = None,
        selector: str | None = None,
        latency_ms: float | None = None,
        llm_latency_ms: float | None = None,
        reason: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Write one event and return the serialized record.

        ``event`` is validated against the known event names so a typo fails at
        the call site instead of producing an unqueryable log file.
        """
        if event not in LOG_EVENTS:
            raise ValueError(f"unknown log event {event!r}; expected one of {sorted(LOG_EVENTS)}")

        record: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "step_id": step_id,
            "event": event,
            "failure_class": failure_class,
            "selector": selector,
            "latency_ms": _round(latency_ms),
            "llm_latency_ms": _round(llm_latency_ms),
            "reason": reason,
        }
        record.update(extra)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")
        return record


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)
