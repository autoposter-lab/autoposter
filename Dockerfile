FROM node:24-slim AS editor
WORKDIR /web
COPY web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
ENV PATH="/app/.venv/bin:$PATH"
ENV PYDANTIC_AI_NO_VERSION_CHECK=1 PYDANTIC_AI_NO_BANNER=1 TIKTOKEN_CACHE_DIR=/app/tokenizer
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"
COPY --from=editor /web/dist web/dist
COPY alembic.ini .
COPY migrations migrations
COPY src src
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--no-access-log"]
