FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Only what the desk needs at run time (L-15), so a local .env, .claude/, backend/ or a cache never ends up in it.
COPY start.py ./
COPY desk/ desk/
COPY prompts/ prompts/
COPY evals/cassettes/ evals/cassettes/
COPY evals/results/latest.json evals/results/latest.json
RUN useradd --create-home desk && mkdir -p /app/data && chown -R desk /app/data
USER desk
# Listens on all interfaces inside the container, so it counts as reachable: the app refuses to start with the
# public demo webhook secrets (set STRIPE_WEBHOOK_SECRET / GITHUB_WEBHOOK_SECRET, or ALLOW_DEMO_SECRETS=1), and
# every page except /try and /login needs the reviewer login (PUBLIC_READS=1 opens them).
ENV DESK_NO_VENV=1 DESK_HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1 OPEN_ACTIONS=0 DEMO_FAULTS=0
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4)"]
CMD ["python", "start.py"]
