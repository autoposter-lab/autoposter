FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
ENV PATH="/app/.venv/bin:$PATH"
COPY alembic.ini .
COPY migrations migrations
COPY src src
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--no-access-log"]
