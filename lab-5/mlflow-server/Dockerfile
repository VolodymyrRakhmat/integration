# Pinned MLflow server image + the PostgreSQL driver it does not ship with.
# The MLflow version MUST equal the one in uv.lock (trainer and forecast service).
FROM ghcr.io/mlflow/mlflow:v3.17.2
RUN pip install --no-cache-dir psycopg2-binary==2.9.10
