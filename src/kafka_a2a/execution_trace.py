"""Redacted, low-cardinality execution trace events for A2A turns."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kafka_a2a.ops import trace_id_from_metadata


logger = logging.getLogger("kafka_a2a.execution_trace")
_TRACE_METADATA_KEY = "urn:ka2a:trace"
_MAX_TEXT = 160
_MAX_ITEMS = 24
_EXPORT_LOCK = threading.Lock()


def _safe_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item) for item in list(value)[:_MAX_ITEMS]]
    if isinstance(value, dict):
        return {
            str(key)[:80]: _safe_value(item)
            for key, item in list(value.items())[:_MAX_ITEMS]
            if str(key).lower() not in {"token", "access_token", "refresh_token", "authorization", "password", "secret"}
        }
    return str(value)[:_MAX_TEXT]


def emit_execution_trace(
    *,
    event: str,
    agent: str | None,
    task_id: str | None,
    context_id: str | None,
    metadata: dict[str, Any] | None = None,
    outcome: str | None = None,
    fields: dict[str, Any] | None = None,
) -> None:
    """Emit one safe trace event; trace logging must never affect user work."""
    metadata = metadata or {}
    trace_id = trace_id_from_metadata(metadata) or metadata.get("trace_id")
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": str(event or "unknown")[:80],
        "traceId": _safe_value(trace_id),
        "taskId": _safe_value(task_id),
        "contextId": _safe_value(context_id),
        "agent": _safe_value(agent),
        "outcome": _safe_value(outcome),
        "fields": _safe_value(fields or {}),
    }
    try:
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        logger.info("a2a_execution_trace %s", serialized)
        export_path = str(os.getenv("KA2A_TRACE_EXPORT_PATH") or "").strip()
        if export_path:
            with _EXPORT_LOCK:
                with Path(export_path).open("a", encoding="utf-8") as handle:
                    handle.write(serialized + "\n")
    except Exception:
        # Observability is deliberately fail-open.
        return
