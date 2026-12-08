# Base images pinned by digest (L-17); the tag is in the comment. To update: docker pull <tag>, then
# docker image inspect --format '{{index .RepoDigests 0}}' <tag>, and paste the new digest here.
# python:3.12-slim
FROM python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# ghcr.io/astral-sh/uv:0.13.9
COPY --from=ghcr.io/astral-sh/uv@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /usr/local/bin/uv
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
# The API's own check (trivy DS-0026). The migrate and arq-worker services run this image without the API, so
# docker-compose.yml turns the check off for them.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]
CMD ["uvicorn", "p4desk.api.main:app", "--host", "0.0.0.0", "--port", "8080"]
