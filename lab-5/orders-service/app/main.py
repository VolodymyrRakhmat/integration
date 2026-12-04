import asyncio
import logging
import os
from contextlib import asynccontextmanager

import httpx
from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from . import auth, crud, models, schemas
from .database import Base, engine, get_db, SessionLocal
from .forecasting import (
    FEATURE_FIELDS,
    FORECAST_TIMEOUT,
    process_order,
    run_forecast_task,
)
from .observability import log_event
from .security import get_current_user

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logger = logging.getLogger("orders-api")

BATCH_MAX_ITEMS = int(os.getenv("BATCH_MAX_ITEMS", "50"))


def migrate() -> None:
    """Create tables and add the ``status`` column to a Lab 1/2 database.

    In production, replace this with Alembic migrations.
    """
    Base.metadata.create_all(bind=engine)

    columns = {c["name"] for c in inspect(engine).get_columns("orders")}

    if "model_version" not in columns:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE orders "
                    "ADD COLUMN model_version VARCHAR(32)"
                )
            )
        logger.info("migration: added orders.model_version column")

    if "status" in columns:
        return

    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE orders "
                "ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'pending'"
            )
        )
        conn.execute(
            text(
                "UPDATE orders SET status = CASE "
                "WHEN predicted_price IS NULL THEN 'failed' "
                "ELSE 'priced' END"
            )
        )
    logger.info("migration: added orders.status column")


@asynccontextmanager
async def lifespan(app: FastAPI):
    migrate()
    # One shared client (connection pool) for batch forecasting.
    app.state.http = httpx.AsyncClient(timeout=FORECAST_TIMEOUT)
    yield
    await app.state.http.aclose()


app = FastAPI(
    title="Orders API",
    version="0.3.0",
    lifespan=lifespan,
)

app.include_router(auth.router)

# GET /metrics (no authentication; Prometheus scrapes it over the Compose
# network): domain metrics orders_total, pricing_seconds (forecasting.py)
# plus HTTP request metrics of the instrumentator.
Instrumentator(excluded_handlers=["/metrics"]).instrument(app).expose(
    app, include_in_schema=False
)

# All /orders routes require an authenticated user (401 otherwise).
protected = [Depends(get_current_user)]


@app.get("/health")
def health() -> dict[str, str]:
    """Return the health status of the Orders API."""
    return {"status": "ok"}


@app.post(
    "/orders",
    response_model=schemas.OrderRead,
    status_code=202,
    dependencies=protected,
)
def create_order(
    data: schemas.OrderCreate,
    background: BackgroundTasks,
    response: Response,
    db: Session = Depends(get_db),
):
    """Create an order and compute its price in the background.

    The order is saved as ``pending`` and returned immediately with
    202 Accepted; poll ``Location`` to see it become ``priced`` or
    ``failed``.
    """
    order = crud.create_order(db, data)
    response.headers["Location"] = f"/orders/{order.id}"
    background.add_task(run_forecast_task, order.id)
    log_event("order_accepted", order_id=order.id)
    return order


@app.post(
    "/orders/batch",
    response_model=schemas.BatchResponse,
    dependencies=protected,
)
async def create_orders_batch(
    request: Request,
    items: list[schemas.OrderCreate],
):
    """Create many orders and fetch their forecasts concurrently.

    The endpoint stays synchronous for the client: one response with a
    result per element. Valid orders are always stored, even when the
    forecast for them fails.
    """
    if not items:
        raise HTTPException(422, "Batch must contain at least one order.")
    if len(items) > BATCH_MAX_ITEMS:
        raise HTTPException(
            422,
            f"Batch is limited to {BATCH_MAX_ITEMS} orders "
            f"(got {len(items)}).",
        )

    def _save() -> list[tuple[int, dict]]:
        with SessionLocal() as db:
            orders = crud.create_orders(db, items)
            return [
                (o.id, {f: getattr(o, f) for f in FEATURE_FIELDS})
                for o in orders
            ]

    saved = await run_in_threadpool(_save)
    client: httpx.AsyncClient = request.app.state.http

    # Concurrent forecasts; process_order never raises, so one failing
    # order cannot affect the others.
    outcomes = await asyncio.gather(
        *(process_order(oid, client) for oid, _ in saved)
    )

    def _read() -> dict[int, tuple[str, float | None, str | None]]:
        with SessionLocal() as db:
            return {
                oid: (o.status, o.predicted_price, o.model_version)
                for oid, _ in saved
                if (o := db.get(models.Order, oid)) is not None
            }

    state = await run_in_threadpool(_read)

    results = []
    for index, ((oid, _), outcome) in enumerate(zip(saved, outcomes)):
        status, price, version = state.get(oid, ("failed", None, None))
        item = schemas.BatchItemResult(
            index=index,
            order_id=oid,
            status=status,
            predicted_price=price,
            model_version=version,
        )
        if status == "failed":
            item.error = outcome.split(":", 1)[-1]
        results.append(item)

    return schemas.BatchResponse(total=len(results), results=results)


@app.get(
    "/orders",
    response_model=list[schemas.OrderRead],
    dependencies=protected,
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
    dependencies=protected,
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
    dependencies=protected,
)
def update_order(
    oid: int,
    data: schemas.OrderUpdate,
    background: BackgroundTasks,
    response: Response,
    db: Session = Depends(get_db),
):
    """Update an existing order.

    If any property parameter changes, the order becomes ``pending``,
    the old price is cleared and a new forecast is computed in the
    background (202 + Location). Client-only changes return 200 and do
    not trigger a forecast.
    """
    order = crud.get_order(db, oid)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found.",
        )

    changes = data.model_dump(exclude_unset=True)
    reprice = any(f in changes for f in FEATURE_FIELDS)

    order = crud.update_order(db, order, data, reprice)

    if reprice:
        response.status_code = 202
        response.headers["Location"] = f"/orders/{oid}"
        background.add_task(run_forecast_task, oid)
        log_event("reprice_accepted", order_id=oid)

    return order


@app.delete(
    "/orders/{oid}",
    status_code=204,
    dependencies=protected,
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
