# One image, several roles: api | email-agent | risk-agent | mcp | worker | watcher
# (chosen by the compose command). Build with --build-arg EXTRAS="--extra guard" for the ONNX classifier.
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
ARG EXTRAS=""
WORKDIR /app

# dependencies first, for layer caching
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project ${EXTRAS}

COPY src ./src
COPY evals/golden ./evals/golden
COPY evals/cassettes ./evals/cassettes
RUN uv sync --frozen --no-dev ${EXTRAS}

RUN useradd --create-home --uid 10001 app
USER app
ENV PATH="/app/.venv/bin:$PATH" PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "uvicorn --factory sca.api.app:app --host 0.0.0.0 --port ${PORT}"]
