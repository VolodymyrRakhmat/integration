"""Deferred and concurrent price forecasting for orders (the pricing path).

Every log record of this module is a structured JSON event (see
``observability.log_event``); no format-string logging is used here.
"""

import os
import time

import httpx
from fastapi.concurrency import run_in_threadpool

from . import models
from .database import SessionLocal
from .observability import ORDERS_TOTAL, PRICING_SECONDS, log_event

FORECAST_URL = os.getenv("FORECAST_URL", "http://forecast-api:8001")
FORECAST_TIMEOUT = float(os.getenv("FORECAST_TIMEOUT", "3.0"))

# Fields that are sent to the forecasting service.
FEATURE_FIELDS = (
    "gr_liv_area",
    "total_bsmt_sf",
    "garage_area",
    "year_built",
    "overall_qual",
    "ms_zoning",
)


class ForecastError(Exception):
    """Forecast could not be obtained; ``code`` is reported to clients."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail or code


async def request_prediction(
    client: httpx.AsyncClient, payload: dict, order_id: int | None = None
) -> tuple[float, str | None]:
    """Ask the Forecast API for a price and the model version that made it.

    Every call has its own timeout. The order id is forwarded in the
    ``X-Order-Id`` header so the predict event can be joined with ours.
    """
    headers = {"X-Order-Id": str(order_id)} if order_id is not None else None
    try:
        response = await client.post(
            f"{FORECAST_URL}/predict",
            json=payload,
            headers=headers,
            timeout=FORECAST_TIMEOUT,
        )
        response.raise_for_status()
        body = response.json()
        version = body.get("model_version")
        return float(body["predicted_price"]), (
            str(version) if version is not None else None
        )
    except httpx.TimeoutException as exc:
        # httpx timeouts often carry an empty message
        raise ForecastError(
            "ForecastTimeout",
            str(exc) or f"{type(exc).__name__}: no response within "
                        f"{FORECAST_TIMEOUT} s",
        ) from exc
    except httpx.HTTPStatusError as exc:
        raise ForecastError("ForecastError", str(exc)) from exc
    except httpx.HTTPError as exc:
        raise ForecastError(
            "ForecastUnavailable", str(exc) or type(exc).__name__
        ) from exc
    except (KeyError, ValueError) as exc:
        raise ForecastError("ForecastError", repr(exc)) from exc


def _features(order: models.Order) -> dict:
    return {f: getattr(order, f) for f in FEATURE_FIELDS}


def _load_features(oid: int) -> dict | None:
    with SessionLocal() as db:
        order = db.get(models.Order, oid)
        return None if order is None else _features(order)


def _store_result(
    oid: int,
    features: dict,
    status: str,
    price: float | None,
    model_version: str | None,
) -> str:
    """Persist the outcome by updating the EXISTING order (idempotent).

    Returns "deleted" / "stale" / "stored".
    """
    with SessionLocal() as db:
        order = db.get(models.Order, oid)
        if order is None:
            return "deleted"
        if _features(order) != features:
            # Parameters were changed by PATCH while we were computing;
            # the newer task will store the up-to-date result.
            return "stale"
        order.status = status
        order.predicted_price = price
        order.model_version = model_version
        db.commit()
        return "stored"


async def process_order(oid: int, client: httpx.AsyncClient) -> str:
    """Compute the forecast of one order and store the result.

    Never raises: failures are recorded as status ``failed``. Running it
    again for the same order only updates that order (no duplicates).

    Metrics: ``orders_total{status}`` and ``pricing_seconds`` are recorded
    only when a terminal status was actually stored, so each order that
    reaches ``priced``/``failed`` is counted exactly once per pricing.
    """
    t0 = time.perf_counter()
    features = await run_in_threadpool(_load_features, oid)
    if features is None:
        log_event("pricing_skipped", order_id=oid, reason="deleted")
        return "deleted"

    log_event("pricing_started", order_id=oid)

    version = None
    error = None
    try:
        price, version = await request_prediction(client, features, oid)
        status, result = "priced", "priced"
    except ForecastError as exc:
        status, price, result = "failed", None, f"failed:{exc.code}"
        error, error_type = exc.detail, exc.code
    except Exception as exc:  # defensive: a task must never crash silently
        status, price, result = "failed", None, "failed:ForecastError"
        error, error_type = repr(exc), "ForecastError"

    outcome = await run_in_threadpool(
        _store_result, oid, features, status, price, version
    )
    duration = time.perf_counter() - t0

    if outcome != "stored":
        log_event("pricing_skipped", order_id=oid, reason=outcome)
        return result

    ORDERS_TOTAL.labels(status=status).inc()
    PRICING_SECONDS.observe(duration)
    duration_ms = round(duration * 1000, 1)

    if status == "priced":
        log_event(
            "pricing_succeeded",
            order_id=oid,
            duration_ms=duration_ms,
            predicted_price=price,
            model_version=version,
        )
    else:
        log_event(
            "pricing_failed",
            level="error",
            order_id=oid,
            error=error,
            error_type=error_type,
            duration_ms=duration_ms,
        )
    return result


async def run_forecast_task(oid: int) -> None:
    """FastAPI BackgroundTask (variant A).

    Opens its own DB session (inside the helpers) and its own HTTP client,
    because it runs after the request has finished.
    """
    async with httpx.AsyncClient(timeout=FORECAST_TIMEOUT) as client:
        await process_order(oid, client)
