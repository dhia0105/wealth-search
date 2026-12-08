import json
import logging

from app.observability import JsonFormatter, TextFormatter, request_id_var


def _record(**extra) -> logging.LogRecord:
    record = logging.makeLogRecord({"name": "test", "levelname": "INFO", "msg": "hello %s"})
    record.args = ("world",)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_includes_message_extras_and_request_id():
    token = request_id_var.set("req-123")
    try:
        line = JsonFormatter().format(_record(document_id="abc", duration_ms=12.5))
    finally:
        request_id_var.reset(token)
    payload = json.loads(line)
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["request_id"] == "req-123"
    assert payload["document_id"] == "abc"
    assert payload["duration_ms"] == 12.5
    assert "args" not in payload and "msg" not in payload


def test_json_formatter_includes_exception():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record()
        record.exc_info = sys.exc_info()
    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exception"]


def test_text_formatter_shows_dash_without_request_id():
    assert "[-]" in TextFormatter().format(_record())
