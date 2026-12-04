FROM python:3.14-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

COPY pyproject.toml uv.lock ./

RUN uv sync --frozen --no-install-project

COPY training-service/app ./app
COPY training-service/data ./data

RUN uv sync --frozen

# Training is NOT done at build time: run it on demand with
#   docker compose run --rm trainer
CMD ["uv", "run", "python", "-m", "app.train"]
