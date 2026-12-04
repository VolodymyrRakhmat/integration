# House Price Forecast & Orders API (Labs 2–5)

Microservice system for property orders and house-price prediction (Ames
Housing). It extends Lab 1 with Docker secrets, user registration/login (JWT)
and a single external entry point.

```text
Client ── Bearer JWT ──▶ Orders API :8000 ──SQL──▶ PostgreSQL (+ users table)
                              │
                              └─ HTTP, internal network only ─▶ Forecast API (not published)

Secrets (host files → read-only mounts at /run/secrets/):
  db_password     → postgres, orders-api
  jwt_secret_key  → orders-api
```

## Lab 5: observability (structured events, metrics, Prometheus, Grafana)

```text
orders-api  :8000/metrics  orders_total{status}, pricing_seconds (histogram), http_* ─┐
forecast-api :8001/metrics http_* (internal only, no host port)                      ├─▶ prometheus (127.0.0.1:9090)
                                                                                     │      scrape/eval 5 s, alerts.yml
                                                                                     └─▶ grafana (127.0.0.1:3000)
                                                                                            provisioned datasource + dashboard
```

- **Structured events (R1, R2).** The pricing path (`orders-service/app/forecasting.py`) logs only
  one-line JSON objects `{"ts","level","event",...}` through `observability.log_event`:
  `pricing_started` (`order_id`), `pricing_succeeded` (`order_id`, `duration_ms`, `predicted_price`,
  `model_version`), `pricing_failed` (`order_id`, `error`, `error_type`, level `error`), and
  `pricing_skipped` when the order was deleted/changed meanwhile. The request handlers emit
  `order_accepted` / `reprice_accepted`. forecast-api emits `predict` (`predicted_price`, `latency_ms`,
  `model_version`, `model_alias`, `order_id`) and `model_loaded`. The event logger has its own
  handler (`%(message)s`, no propagation), so no prefix or other record shares an event line.
- **Domain metrics (R3).** Pricing runs inside orders-api (Lab 3 variant A), so orders-api exposes
  `orders_total{status="priced"|"failed"}` (incremented once when a terminal status is stored) and
  `pricing_seconds` (buckets 0.05 … 5.0 … 30 s; wall time of one pricing operation).
- **/metrics (R3, R4, O1)** on both services via `prometheus-fastapi-instrumentator` (also HTTP
  request metrics), no authentication; Prometheus scrape lines are filtered out of the access log.
- **O2 correlation:** orders-api sends `X-Order-Id`; the `predict` event carries `order_id`.
- **Alert (R8):** `PricingFailures` = `increase(orders_total{status="failed"}[5m]) > 0`.

Files: `monitoring/prometheus.yml`, `monitoring/alerts.yml`,
`monitoring/grafana/provisioning/{datasources,dashboards}/*.yml`, `monitoring/grafana/dashboards/orders.json`.

Grafana admin password (secret, git-ignored, no trailing newline):

```bash
printf '%s' "$(openssl rand -base64 18)" > secrets/grafana_password.txt
```

Image tags: `prom/prometheus:v3.3.1`, `grafana/grafana:11.6.0`, `postgres:16-alpine`,
`ghcr.io/mlflow/mlflow:v3.17.2` (base of `mlflow-server`), `python:3.14-slim`.

```bash
docker compose up -d --build
open http://localhost:3000   # admin / contents of secrets/grafana_password.txt -> dashboard "Orders pricing"
open http://localhost:9090/alerts
docker compose logs --no-log-prefix orders-api | grep '^{' | jq -c 'select(.event=="pricing_failed")'
```

## Lab 4: the model as a managed component (MLflow)

Training is separated from serving. `training-service` trains, tracks and registers models in an
MLflow registry; `forecast-service` contains serving code only and loads `models:/house-price@prod`
at startup. A model replacement or rollback is an alias change plus a restart, never an image rebuild.

```text
docker compose run --rm trainer  (profile "train")
  data -> descriptive stats -> Optuna search (parent + nested child runs)
  -> final run: model + signature, data_stats.json, reference_data.parquet, dataset digest
  -> register new version of "house-price" -> alias @prod
MLflow :5000   backend: PostgreSQL db "mlflow", artifacts: volume "mlartifacts" (served by MLflow)
forecast-api   resolves @prod, /health reports the real version, GET /model/data-stats
orders-api     stores orders.model_version (the version that priced the order)
```

### Startup order

```bash
cp .env.example .env            # secrets as in Lab 2 (secrets/db_password, secrets/jwt_secret_key)
docker compose up -d postgres mlflow orders-api
docker compose run --rm trainer          # ~1 min; registers v1 (Ridge baseline), v2 (XGBoost), alias prod -> v2
docker compose up -d forecast-api        # fail-fast if the alias does not resolve
```

`docker compose up -d` on its own starts everything except the trainer; on an empty registry
`forecast-api` exits with an explicit error (fail-fast) until the trainer has run.

### Promotion and rollback

```bash
# retrain: registers a new version and moves @prod to it
docker compose run --rm trainer && docker compose restart forecast-api
# promote / roll back = reassign the alias (MLflow UI: Models > house-price > Aliases, or API) and restart
python -c "from mlflow import MlflowClient as C; C('http://localhost:5000').set_registered_model_alias('house-price','prod','1')"
docker compose restart forecast-api
curl ... GET /orders/{id}   # model_version shows which version priced each order
```

### Notes

- **mlflow database provisioning:** `postgres-init/01-create-mlflow-db.sql` is executed by the PostgreSQL
  image only when the data volume is created. For an already initialised volume run once:
  `docker compose exec postgres psql -U orders -d orders -c "CREATE DATABASE mlflow;"`.
- **MLflow version:** server image, trainer and forecast service all use MLflow 3.17.2 (`uv.lock`;
  v3.1.0 of the PDF requires `pandas<3`). `mlflow-server/Dockerfile` adds the PostgreSQL driver to the
  pinned image. The database password is read from the `db_password` secret (URL-encoded) at start.
- **UI port 5000** is published for the operator on `127.0.0.1` only (MLflow has no authentication here, and the forecast
  service loads cloudpickle models from it; anyone who can write to the registry can run code in `forecast-api`). This does not violate the single external entry point
  principle: the UI is an operator/administration tool, not a client API; clients still use only the
  Orders API (:8000), and the forecast service has no published ports.
- The Lab 3 system uses FastAPI BackgroundTasks (Variant A) instead of a broker/worker, so the bonus
  drift-monitoring job (Task 4, needs a scheduled queue job) was not implemented.
- `orders.model_version` is added by the startup migration (`ALTER TABLE orders ADD COLUMN model_version`).

## Lab 3: asynchronous and parallel interaction (Variant A, BackgroundTasks)

- `POST /orders` saves the order with `status = pending` and `predicted_price = null`,
  returns `202 Accepted` with a `Location: /orders/{id}` header and computes the forecast
  in a FastAPI `BackgroundTask`. The task opens its own DB session and HTTP client and sets
  `priced` (with the price) or `failed`; each outcome is logged with the order id (and a timestamp).
- `POST /orders/batch` accepts a JSON array of orders (max `BATCH_MAX_ITEMS`, default 50, else 422),
  requests forecasts concurrently (`asyncio.gather`, shared `httpx.AsyncClient`, per-request timeout)
  and returns one result per element (`index`, `order_id`, `status`, `predicted_price` / `error`).
  Every valid order is stored even if its forecast fails. Authentication is required.
- `PATCH /orders/{id}`: changing property parameters sets `pending`, clears the price and starts a new
  background forecast (202 + `Location`); changing only client data returns 200 and does not re-forecast.
- `GET /orders` and `GET /orders/{id}` include `status`. A database from Lab 1/2 is migrated on startup
  (`status` column; `priced` if a price exists, otherwise `failed`).
- `FORECAST_DELAY_MS` (forecast-api, default 0) simulates a slow model for the experiments.

Limitation of Variant A: pending tasks live in the process memory and are lost if `orders-api` restarts
(see the experiments in `Report_Lab3.docx`).

## Run

```bash
# 1. Non-sensitive configuration
cp .env.example .env

# 2. Secrets (see secrets/README.md); files are git-ignored, mode 0600
openssl rand -base64 24 > secrets/db_password
openssl rand -base64 48 | tr -d '\n' > secrets/jwt_secret_key
chmod 600 secrets/db_password secrets/jwt_secret_key

# 3. Dataset: forecast-service/data/ames_train.csv (Kaggle "House Prices")

# 4. Start
docker compose up --build
```

Swagger UI: http://localhost:8000/docs (use **Authorize** with a username and
password). The Forecast API is **not** reachable from the host; it is called by
the Orders API at `http://forecast-api:8001` over the Compose network.

## Configuration vs secrets

| Item | Kind | Where |
|---|---|---|
| `POSTGRES_USER`, `POSTGRES_DB`, `ORDERS_PORT`, `MODEL_VERSION`, `FORECAST_TIMEOUT`, `ACCESS_TOKEN_EXPIRE_MINUTES` | configuration | `.env` |
| `db_password`, `jwt_secret_key` | secrets | `secrets/` → `/run/secrets/` |

Secrets are never in `.env`, environment variables, Dockerfiles or images.
`POSTGRES_PASSWORD_FILE=/run/secrets/db_password` is used for PostgreSQL; the
Orders API reads the files itself (trailing whitespace stripped) and builds the
DSN with `sqlalchemy.URL.create`. If a secret is missing the application
refuses to start with an explicit error.

## Endpoints and access policy

| Method and path | Anonymous | Authenticated | Notes |
|---|---|---|---|
| `GET /health` | 200 | 200 | |
| `POST /auth/register` | 201 | – | 409 username taken, 422 invalid; body `{username, password}` (password 8–72 bytes) |
| `POST /auth/login` | 200 | 200 | form body (`username`, `password`); 401 with identical message for unknown user / wrong password |
| `GET /auth/me` | 401 | 200 | |
| `GET /orders`, `GET /orders/{id}` | 401 | 200 | |
| `POST /orders` | 401 | 201 | price forecast; `predicted_price: null` if Forecast API is down |
| `PATCH /orders/{id}` | 401 | 200 | client and property fields; price re-forecast |
| `DELETE /orders/{id}` | 401 | 204 | |

401 responses carry `WWW-Authenticate: Bearer`.

Tokens: JWT, HS256, claims `sub` (username), `iat`, `exp` (`iat` +
`ACCESS_TOKEN_EXPIRE_MINUTES`, default 30). Decoding whitelists
`algorithms=["HS256"]`. Passwords are hashed with Argon2id (pwdlib).

## Example

```bash
curl -X POST localhost:8000/auth/register -H 'Content-Type: application/json' \
     -d '{"username":"alice","password":"S3cretPass!"}'
TOKEN=$(curl -s -X POST localhost:8000/auth/login -d 'username=alice&password=S3cretPass!' \
        | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -X POST localhost:8000/orders -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"client_name":"John Smith","gr_liv_area":1800,"total_bsmt_sf":1000,"garage_area":500,"year_built":2005,"overall_qual":7,"ms_zoning":"RL"}'
curl -X PATCH localhost:8000/orders/1 -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' -d '{"gr_liv_area":2500,"overall_qual":9}'
```

## Rotation

- `jwt_secret_key`: overwrite the file in place (`>`), then
  `docker compose restart orders-api`; previously issued tokens return 401.
- `db_password`: takes effect for PostgreSQL only when the data volume is first
  initialised. See `REPORT.md` (experiment 3) for the safe procedures.

See `REPORT.md` for experiment logs, acceptance tests T1–T12 and answers to the
control questions.
