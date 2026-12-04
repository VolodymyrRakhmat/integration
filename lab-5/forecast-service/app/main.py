"""Forecast service (forecast-api): serves the model of the MLflow registry."""
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import mlflow
import mlflow.artifacts
import mlflow.pyfunc
import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, Header
from mlflow import MlflowClient
from prometheus_fastapi_instrumentator import Instrumentator

from .observability import log_event
from .schemas import PredictRequest, PredictResponse

# Used for local runs outside Docker. In the container, orchestrator
# environment variables are already present, and load_dotenv() does not
# override existing environment variables.
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("forecast-api")

MODEL_NAME = os.getenv("MODEL_NAME", "house-price")
MODEL_ALIAS = os.getenv("MODEL_ALIAS", "prod")
# Simulates a slow model for the concurrency experiments (0 = disabled).
SIMULATED_DELAY_S = float(os.getenv("FORECAST_DELAY_MS", "0")) / 1000

# Feature columns of the model signature.
NUMERIC = ["GrLivArea", "TotalBsmtSF", "GarageArea", "YearBuilt", "OverallQual"]
CATEGORICAL = ["MSZoning"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Resolve the registry alias and load the model once at startup.

    If the alias does not resolve the service refuses to start (fail-fast).
    """
    client = MlflowClient()
    try:
        mv = client.get_model_version_by_alias(MODEL_NAME, MODEL_ALIAS)
        model_uri = f"models:/{MODEL_NAME}@{MODEL_ALIAS}"
        model = mlflow.pyfunc.load_model(model_uri)
        stats_path = mlflow.artifacts.download_artifacts(
            run_id=mv.run_id, artifact_path="data_stats.json"
        )
        data_stats = json.loads(Path(stats_path).read_text())
    except Exception as exc:
        raise RuntimeError(
            f"Cannot load model '{MODEL_NAME}@{MODEL_ALIAS}' from the MLflow "
            f"registry ({os.getenv('MLFLOW_TRACKING_URI')}): {exc}. "
            "Run the trainer (docker compose run --rm trainer) or check "
            "MODEL_NAME / MODEL_ALIAS; refusing to start."
        ) from exc

    app.state.model = model
    app.state.model_version = str(mv.version)
    app.state.data_stats = data_stats
    log_event(
        "model_loaded",
        model_name=MODEL_NAME,
        model_alias=MODEL_ALIAS,
        model_version=str(mv.version),
        run_id=mv.run_id,
    )

    yield

    app.state.model = None


app = FastAPI(
    title="Forecast API",
    version="0.4.0",
    lifespan=lifespan,
)

# GET /metrics: HTTP request metrics (no authentication; the service has no
# published port, Prometheus scrapes it over the Compose network).
Instrumentator(excluded_handlers=["/metrics"]).instrument(app).expose(
    app, include_in_schema=False
)


@app.get("/health")
def health():
    """Health check; reports the version actually resolved from the registry."""
    return {
        "status": "ok",
        "model_name": MODEL_NAME,
        "model_alias": MODEL_ALIAS,
        "model_version": app.state.model_version,
    }


@app.get("/model/data-stats")
def data_stats():
    """Descriptive statistics of the data the served model was trained on."""
    return app.state.data_stats


@app.post("/predict", response_model=PredictResponse)
def predict(
    req: PredictRequest,
    x_order_id: int | None = Header(default=None, include_in_schema=False),
):
    """Predict a house sale price from the provided Ames Housing features.

    This is a regular synchronous endpoint rather than ``async def``.
    FastAPI executes synchronous endpoints in a thread pool, preventing
    CPU-bound inference from blocking the event loop.

    The optional ``X-Order-Id`` header (sent by orders-api) is only
    copied into the ``predict`` event for correlation.
    """
    t0 = time.perf_counter()

    if SIMULATED_DELAY_S:
        time.sleep(SIMULATED_DELAY_S)

    # Wire contract -> exact Ames dataset column names (signature types).
    df = pd.DataFrame([{
        "GrLivArea": float(req.gr_liv_area),
        "TotalBsmtSF": float(req.total_bsmt_sf),
        "GarageArea": float(req.garage_area),
        "YearBuilt": float(req.year_built),
        "OverallQual": float(req.overall_qual),
        "MSZoning": req.ms_zoning,
    }])

    # The log1p/expm1 transformation is inside the saved pipeline.
    price = float(app.state.model.predict(df[NUMERIC + CATEGORICAL])[0])
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    log_event(
        "predict",
        order_id=x_order_id,
        predicted_price=round(price, 2),
        latency_ms=latency_ms,
        model_version=app.state.model_version,
        model_alias=MODEL_ALIAS,
    )

    return PredictResponse(
        predicted_price=price,
        model_version=app.state.model_version,
        latency_ms=latency_ms,
    )
