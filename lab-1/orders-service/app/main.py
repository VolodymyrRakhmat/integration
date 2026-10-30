import logging
import os

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy.orm import Session
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from . import crud, schemas
from .database import Base, engine, get_db

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logger = logging.getLogger("orders-api")

FORECAST_URL = os.getenv(
    "FORECAST_URL",
    "http://forecast-api:8001",
)

FORECAST_TIMEOUT = float(
    os.getenv("FORECAST_TIMEOUT", "3.0")
)

FORECAST_RETRIES = int(os.getenv("FORECAST_RETRIES", "2"))

# Fields that are sent to the forecasting service.
FEATURE_FIELDS = (
    "gr_liv_area",
    "total_bsmt_sf",
    "garage_area",
    "year_built",
    "overall_qual",
    "ms_zoning",
)

# Tables are created automatically for the initial version.
# In production, replace this with Alembic migrations.
Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="Orders API",
    version="0.1.0",
)


@retry(
    stop=stop_after_attempt(FORECAST_RETRIES),
    wait=wait_exponential(multiplier=0.3, max=2),
    retry=retry_if_exception_type(
        (httpx.ConnectError, httpx.TimeoutException)
    ),
    reraise=True,
)
def _request_prediction(payload: dict) -> float:
    """Request a price prediction from the forecasting service.

    Retry only transient network failures such as connection errors
    and timeouts. HTTP errors are not retried.
    """
    response = httpx.post(
        f"{FORECAST_URL}/predict",
        json=payload,
        timeout=FORECAST_TIMEOUT,
    )
    response.raise_for_status()

    return float(response.json()["predicted_price"])


def _try_predict(payload: dict, context: str) -> float | None:
    """Return a prediction, or None if the forecast service can't answer.

    Only network/HTTP failures and malformed responses are swallowed, so
    genuine bugs in our own code are not hidden as "forecast unavailable".
    """
    try:
        return _request_prediction(payload)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.error("Forecast unavailable (%s): %s", context, exc)
        return None


@app.get("/health")
def health() -> dict[str, str]:
    """Return the health status of the Orders API."""
    return {"status": "ok"}


@app.post(
    "/orders",
    response_model=schemas.OrderRead,
    status_code=201,
)
def create_order(
    data: schemas.OrderCreate,
    db: Session = Depends(get_db),
):
    """Create an order and attempt to obtain a price prediction.

    If the forecasting service is unavailable, the order is still
    persisted with a null predicted price.
    """
    price = _try_predict(
        {f: getattr(data, f) for f in FEATURE_FIELDS},
        "create",
    )

    return crud.create_order(
        db,
        data,
        price,
    )


@app.get(
    "/orders",
    response_model=list[schemas.OrderRead],
)
def list_orders(
    limit: int = 20,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Return a paginated list of orders."""
    if limit < 1 or limit > 100:
        raise HTTPException(
            status_code=400,
            detail="Limit must be between 1 and 100.",
        )

    if offset < 0:
        raise HTTPException(
            status_code=400,
            detail="Offset must be non-negative.",
        )

    return crud.list_orders(
        db,
        limit,
        offset,
    )


@app.get(
    "/orders/{oid}",
    response_model=schemas.OrderRead,
)
def get_order(
    oid: int,
    db: Session = Depends(get_db),
):
    """Return a single order by ID."""
    order = crud.get_order(db, oid)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found.",
        )

    return order


@app.patch(
    "/orders/{oid}",
    response_model=schemas.OrderRead,
)
def update_order(
    oid: int,
    data: schemas.OrderUpdate,
    db: Session = Depends(get_db),
):
    """Update an existing order.

    The price is re-forecast only if a property parameter actually
    changes value. When the forecasting service is unavailable the
    changes are still saved and ``predicted_price`` is reset to null
    (it would be stale).
    """
    order = crud.get_order(db, oid)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found.",
        )

    changes = data.model_dump(exclude_unset=True)

    # Re-forecast only when a feature value really differs from the stored one.
    changed_features = {
        f: v
        for f, v in changes.items()
        if f in FEATURE_FIELDS and v != getattr(order, f)
    }
    reprice = bool(changed_features)
    price = None

    if reprice:
        payload = {
            f: changes.get(f, getattr(order, f))
            for f in FEATURE_FIELDS
        }
        price = _try_predict(payload, f"patch order {oid}")

    return crud.update_order(
        db,
        order,
        data,
        price,
        reprice,
    )


@app.post(
    "/orders/{oid}/reprice",
    response_model=schemas.OrderRead,
)
def reprice_order(
    oid: int,
    db: Session = Depends(get_db),
):
    """Recompute the forecast for an order.

    Useful for orders that were created while the forecasting service
    was down and therefore have a null predicted price.
    """
    order = crud.get_order(db, oid)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found.",
        )

    price = _try_predict(
        {f: getattr(order, f) for f in FEATURE_FIELDS},
        f"reprice {oid}",
    )

    if price is None:
        raise HTTPException(
            status_code=503,
            detail="Forecast service is unavailable.",
        )

    return crud.set_price(db, order, price)


@app.delete(
    "/orders/{oid}",
    status_code=204,
)
def delete_order(
    oid: int,
    db: Session = Depends(get_db),
) -> None:
    """Delete an existing order."""
    order = crud.get_order(db, oid)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found.",
        )

    crud.delete_order(db, order)
