"""Structured JSON events of the forecast service (one object per line)."""

import json
import logging
import sys
from datetime import datetime, timezone

_events = logging.getLogger("forecast-api.events")
_events.setLevel(logging.INFO)
_events.propagate = False  # never formatted by the root (plain-text) handler
if not _events.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _events.addHandler(_handler)

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


def log_event(event: str, level: str = "info", **fields) -> None:
    """Emit one structured event: ``{"ts", "level", "event", **fields}``."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": level,
        "event": event,
        **fields,
    }
    _events.log(_LEVELS[level], json.dumps(record, default=str))


class _SkipMetricsAccessLog(logging.Filter):
    """Drop uvicorn access lines of Prometheus scrapes (every 5 s)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/metrics" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_SkipMetricsAccessLog())
