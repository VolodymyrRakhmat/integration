# Report. Practice 4: The Model as a Managed Component

Course: Integration of Information Systems. Lecturer: Bordun I.O. Student: Petriv Volodymyr, group FEI-41.
Environment: Docker Desktop (Compose v2.40.3), Python 3.14, PostgreSQL 16, MLflow 3.17.2, XGBoost 3.4.1, Optuna 5.0.0.
Base system: Lab 3 (deferred order pricing as a FastAPI background task, batch endpoint, JWT, Docker secrets).

## 1. What was implemented

| Requirement | Implementation |
|---|---|
| R1.1, R1.3 | `mlflow` service (pinned base image `ghcr.io/mlflow/mlflow:v3.17.2` in `mlflow-server/Dockerfile`, plus the PostgreSQL driver), backend store: database `mlflow`, `--serve-artifacts`, volume `mlartifacts` mounted only into it; the password is read from the `db_password` secret and URL-encoded at start (no plaintext password in the compose file) |
| R1.2 | `postgres-init/01-create-mlflow-db.sql` mounted into `docker-entrypoint-initdb.d`; limitation and the manual `CREATE DATABASE mlflow;` are documented in the README |
| R1.4-R1.6 | new `training-service` (dataset, training code, statistics, Optuna), profile `train`, run with `docker compose run --rm trainer`; training, dataset and `model.pkl` removed from the forecast Dockerfile and image |
| R1.7-R1.9 | `MLFLOW_TRACKING_URI`, `MLFLOW_EXPERIMENT_NAME=house-price`; one MLflow version (3.17.2) in the server image and in the shared `uv.lock`; the forecast service exits with an explicit error if the alias does not resolve |
| R1.10 | MLflow UI port 5000 published; justification in the README (operator tool, not a client API) |
| R2.1 | `ridge-baseline` run: same data, split (`random_state=42`, 20 % hold-out), metrics (R2, MAE, RMSE, MAPE) |
| R2.2, R2.3 | XGBoost pipeline as specified (median imputer, `OneHotEncoder(handle_unknown="ignore")`, no scaling, `TransformedTargetRegressor` with `log1p`/`expm1` inside the artifact) |
| R2.4, R2.5 | Optuna, 25 trials, `TPESampler(seed=42)`, parent run `optuna-search` with one nested child run per trial, 5-fold CV (`cv_r2`), bounded search space exactly as specified |
| R2.6, R2.7 | final model trained on the train part, hold-out metrics logged; one sklearn-flavor artifact with an inferred signature |
| R2.8-R2.10 | dataset registered as run input (digest visible), `data_stats.json`, scalar metrics (rows, skewness), `target_distributions.png`, `reference_data.parquet` |
| R2.11, R2.12 | model registered as a new version of `house-price`, alias `prod`; forecast service exposes `GET /model/data-stats` loaded from the registry |
| R3.1-R3.3 | forecast service resolves `@prod` in the lifespan; `/health` returns the real version; `MODEL_VERSION` removed from `.env` (`MODEL_NAME`, `MODEL_ALIAS` added); `orders.model_version` column (startup migration), stored from the forecast response and returned by `GET /orders`, `GET /orders/{id}` and the batch items |
| R3.4-R3.6 | replacement and rollback demonstrated below; Lab 2-3 behaviour preserved |

Deviations from the assignment text, with reasons:

- MLflow **3.17.2** instead of 3.1.0: version 3.1.0 requires `pandas<3`, the project uses pandas 3; the image tag and the locked client are identical (R1.8).
- The official MLflow image has no PostgreSQL driver, so `mlflow-server/Dockerfile` adds `psycopg2-binary` on top of the pinned image (URI `postgresql+psycopg2`).
- MLflow 3.17 refuses the default `skops` format for this pipeline (numpy ufuncs in the target transform), so the model is saved with `serialization_format=cloudpickle`.
- MLflow validates the `Host` header; `--allowed-hosts` lists `mlflow:5000` and `localhost:5000`.
- `forecast-api` has `depends_on: mlflow (healthy)` so that an empty registry gives a deterministic fail-fast instead of a connection retry loop.
- The baseline run is registered only once (version 1) and logs the same dataset, statistics and reference data, so that it can be served for the rollback experiment.
- Lab 3 was implemented with FastAPI BackgroundTasks, not a broker/worker: the "worker" that stores `model_version` is the background task of `orders-api`. Hence the bonus task (drift monitoring, scheduled job in the queue) was **not implemented** and T19 is not covered.

## 2. Baseline versus final model (identical conditions)

Same data (1460 rows), same split (`random_state=42`: 1168 train / 292 hold-out), same metrics on the hold-out part.

| Model | R2 | MAE, USD | RMSE, USD | MAPE |
|---|---|---|---|---|
| Ridge (baseline, version 1) | 0.7994 | 24 276 | 39 221 | 0.1441 |
| XGBoost + log1p (final, version 2) | **0.8888** | **18 714** | **29 201** | **0.1106** |

Best Optuna trial: `cv_r2 = 0.8334` (n_estimators 426, max_depth 3, learning_rate 0.061, subsample 0.62, colsample_bytree 0.61, reg_lambda 0.58). The target skewness drops from 1.883 to 0.121 after `log1p`. Dataset digest: `5d35487b`.

Trainer log excerpt:

```text
$ docker compose run --rm trainer
[train] rows: total=1460 train=1168 test=292
[train] dataset digest: 5d35487b
[train] baseline Ridge: R2=0.7994 MAE=24276 RMSE=39221 MAPE=0.1441 (registered as version 1)
[train] optuna: 25 trials, best cv_r2=0.8334 params={'n_estimators': 426, 'max_depth': 3, 'learning_rate': 0.0609, ...}
[train] dataset digest: 5d35487b
[train] xgboost final: R2=0.8888 MAE=18714 RMSE=29201 MAPE=0.1106
[train] registered house-price version 2, alias @prod set
```

## 3. Rollback experiment (R3.5) and replacement without rebuild (R3.4)

Versions: 1 = Ridge baseline, 2 = XGBoost. Prediction for a fixed request (1800 sq ft, basement 1000, garage 500, 2005, quality 7, RL):

```text
[12:17:10] state before: alias prod -> 2        (version 1: ridge-baseline R2=0.7994, version 2: xgboost-final R2=0.8888)
[12:17:13] promote version 1:  set alias prod -> 1
[12:17:17] docker compose restart forecast-api
[12:17:31] /health  -> {"model_name":"house-price","model_alias":"prod","model_version":"1"}
           predict  -> 225874.78 USD, model_version = 1
[12:17:36] new order 13 priced by version 1: 225874.78, model_version = 1
[12:17:37] rollback: set alias prod -> 2
[12:17:40] docker compose restart forecast-api
[12:17:51] /health  -> {"model_name":"house-price","model_alias":"prod","model_version":"2"}
           predict  -> 211146.06 USD, model_version = 2
[12:17:57] new order 14 priced after rollback: 211146.06, model_version = 2
```

Both the reported version and the prediction values reverted. Replacement without a rebuild:

```text
[12:18:38] OPTUNA_TRIALS=20 docker compose run --rm trainer   -> registered house-price version 3, alias @prod set
[12:19:37] docker compose restart forecast-api                -> /health model_version = "3", predict 211146.06 USD
forecast-api container image id (before): sha256:0568f2faff78...
forecast-api container image id (after):  sha256:0568f2faff78...   (identical: no rebuild)
```

## 4. Acceptance tests

| ID | Result | Evidence |
|---|---|---|
| T1 | passed | `docker compose config`: mlflow pinned (`FROM ghcr.io/mlflow/mlflow:v3.17.2`); `mlartifacts` mounted only in `mlflow`; `trainer` has profile `train`; published ports only `orders-api` 8000 and `mlflow` 5000 (none on `forecast-api`, `postgres`); db password value occurs 0 times in the output |
| T2 | passed | `docker compose up -d` started postgres, mlflow, orders-api; the trainer was not started (`forecast-api` exited at once: the registry was still empty, see the note below T19) |
| T3 | passed | experiment `house-price`: 3 parent runs (`ridge-baseline`, `optuna-search`, `xgboost-final`); `optuna-search` has **25 nested child runs** (28 runs in total) |
| T4 | passed | final run artifacts: `model/` (MLmodel with signature, model.pkl, conda.yaml, ...), `data_stats.json`, `target_distributions.png`, `reference_data.parquet` |
| T5 | passed | dataset input `ames_train`, digest `5d35487b`, context `train` |
| T6 | passed | `/health` (inside the network) -> `model_version: "2"`, equal to `get_model_version_by_alias("house-price","prod").version` |
| T7 | passed | `curl http://localhost:8001/health` -> `Failed to connect ... Could not connect to server` |
| T8 | passed | `GET /model/data-stats` -> 200, equals the `data_stats.json` artifact of the `@prod` run (`True`), `n_rows = 1460` |
| T9 | passed | `POST /orders` -> 202, status `pending` |
| T10 | passed | order becomes `priced`; DB row `1 \| priced \| 211146.06 \| 2`; `/health` version 2 |
| T11 | passed | `GET /orders/1` -> `{"status":"priced","predicted_price":211146.06,"model_version":"2"}` |
| T12 | passed | `PATCH` (`gr_liv_area`, `overall_qual`) -> 202 (Lab 3 contract), `pending`, `model_version` cleared, then `priced` 305305.72, `model_version` "2" |
| T13 | passed | `POST /orders/batch` (10 items) -> 200, all items `priced`, `model_version: "2"` |
| T14 | passed | `GET /orders` without token -> 401, `www-authenticate: Bearer` |
| T15 | passed | `docker compose restart forecast-api` -> same version 2; a new order is priced |
| T16 | passed | section 3 |
| T17 | passed | `MODEL_ALIAS=nope`: container `Exited (3)`, `RuntimeError: Cannot load model 'house-price@nope' from the MLflow registry ...: Registered model alias nope not found. ... refusing to start.` |
| T18 | passed | forecast image `/app`: `.venv`, `app`, `pyproject.toml`, `uv.lock` only; no `ames*` file, no `train*.py`, no `model.pkl`; `.env` has `MODEL_NAME`, `MODEL_ALIAS`, no `MODEL_VERSION`; the trainer image holds `data/ames_train.csv` |
| T19 | not done | bonus (needs a scheduled job in a task queue; Lab 3 uses background tasks) |

An empty registry also fails fast: on a fresh volume `docker compose up -d` leaves `forecast-api` as `Exited (3)` with `RuntimeError: ... Registered Model with name=house-price not found. Run the trainer ... refusing to start.`

## 5. Conclusion

The model is now a versioned, traceable artifact: the trainer logs parameters, metrics, the dataset digest, statistics and a reference sample to MLflow and registers the model; the forecast service is a pure consumer of the registry and reports the real version; every order stores the version that priced it. The XGBoost model with a log-transformed target improves the hold-out R2 from 0.799 to 0.889 and MAE from 24.3 to 18.7 thousand USD compared with the Ridge baseline. Promotion, replacement and rollback are alias reassignments plus a restart, shown without rebuilding the image.
