from __future__ import annotations

import json
import logging

from kafka_a2a.execution_trace import emit_execution_trace


def test_execution_trace_redacts_secrets_and_bounds_payload(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="kafka_a2a.execution_trace"):
        emit_execution_trace(
            event="turn_finished",
            agent="host",
            task_id="task-1",
            context_id="ctx-1",
            metadata={"urn:ka2a:trace": {"traceId": "trace-1"}, "access_token": "should-not-appear"},
            outcome="completed",
            fields={
                "authorization": "Bearer secret",
                "specialists": ["pos", "inventory"],
            },
        )

    record = next(record for record in caplog.records if record.name == "kafka_a2a.execution_trace")
    payload = json.loads(record.getMessage().split("a2a_execution_trace ", 1)[1])
    assert payload["traceId"] == "trace-1"
    assert payload["taskId"] == "task-1"
    assert payload["fields"] == {"specialists": ["pos", "inventory"]}
    assert "secret" not in record.getMessage()
    assert "should-not-appear" not in record.getMessage()


def test_execution_trace_can_export_jsonl_without_affecting_logging(monkeypatch, tmp_path) -> None:
    export_path = tmp_path / "traces.jsonl"
    monkeypatch.setenv("KA2A_TRACE_EXPORT_PATH", str(export_path))

    emit_execution_trace(
        event="turn_started",
        agent="host",
        task_id="task-2",
        context_id="ctx-2",
        metadata={"urn:ka2a:trace": "trace-2"},
        fields={"message_parts": 1},
    )

    lines = export_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["traceId"] == "trace-2"
