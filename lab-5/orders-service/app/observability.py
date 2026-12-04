"""Observability of the pricing path: structured JSON events and metrics.

Events are written by a dedicated logger whose handler prints the JSON
object only, so every event is exactly one JSON line on stdout and never
shares a line with a prefix or another record. Uvicorn's own plain-text
lines go to the same stream; select the events with ``grep '^{'``.
"""

import json
import logging
import sys
from datetime import datetime, timezone

from prometheus_client import Counter, Histogram

_events = logging.getLogger("orders-api.events")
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


# --- domain metrics -----------------------------------------------------

# The client library appends "_total": the exposed name is orders_total.
ORDERS_TOTAL = Counter(
    "orders",
    "Orders that reached a terminal pricing status.",
    ["status"],
)
# Both series exist (value 0) from the start, so rate() and the alert
# see the first failure as an increase instead of a new series.
for _status in ("priced", "failed"):
    ORDERS_TOTAL.labels(status=_status)

PRICING_SECONDS = Histogram(
    "pricing_seconds",
    "Wall time of one pricing operation (forecast request and storing).",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)


class _SkipMetricsAccessLog(logging.Filter):
    """Drop uvicorn access lines of Prometheus scrapes (every 5 s)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/metrics" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_SkipMetricsAccessLog())
