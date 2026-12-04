-- Runs only when the PostgreSQL data volume is initialised for the first time.
-- For an already initialised volume run manually:
--   docker compose exec postgres psql -U orders -d orders -c "CREATE DATABASE mlflow;"
CREATE DATABASE mlflow;
