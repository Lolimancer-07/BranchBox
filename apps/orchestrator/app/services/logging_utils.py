from __future__ import annotations

import contextvars
import json
import logging
import re
from datetime import UTC, datetime

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
session_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("session_id", default="-")
instance_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("instance_id", default="-")

_TOKEN_REDACT_RE = re.compile(
    r"(Bearer\s+|branchbox_auth=|__Host-branchbox_auth=|token=|X-BranchBox-Admin-Key:\s*)([A-Za-z0-9._\-+=]+)",
    re.IGNORECASE,
)


def redact_sensitive_log_text(message: str) -> str:
    return _TOKEN_REDACT_RE.sub(r"\1***REDACTED***", message)


class JsonLogFormatter(logging.Formatter):
    """Structured JSON formatter injecting correlation IDs and scrubbing auth secrets."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_log_text(record.getMessage()),
            "request_id": getattr(record, "request_id", request_id_var.get()),
            "session_id": getattr(record, "session_id", session_id_var.get()),
            "instance_id": getattr(record, "instance_id", instance_id_var.get()),
        }
        if record.exc_info:
            payload["exception"] = redact_sensitive_log_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=True)


def configure_structured_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root.handlers.clear()
    root.addHandler(handler)
