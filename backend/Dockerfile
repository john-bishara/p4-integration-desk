FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
# /var/lib/p4desk/outbox: mount point for the webhook outbox volume (WEBHOOK_OUTBOX_DIR, DECISIONS #69), created
# here so a fresh named volume inherits the app user's ownership.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app /models /var/lib/p4desk/outbox && chown app:app /app /models /var/lib/p4desk/outbox
WORKDIR /app
USER app
COPY --chown=app:app pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app src ./src
COPY --chown=app:app prompts ./prompts
COPY --chown=app:app runbooks ./runbooks
RUN uv sync --frozen --no-dev
ENV PATH="/app/.venv/bin:$PATH" FASTEMBED_CACHE_PATH=/models
EXPOSE 8080
CMD ["uvicorn", "p4desk.api.main:app", "--host", "0.0.0.0", "--port", "8080"]
