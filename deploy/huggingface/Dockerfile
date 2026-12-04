# Hugging Face Space (Docker type) for the public "Try it" demo. Upload this file and README.md to the Space.
# It builds from the public GitHub repo, so the Space needs no access token and holds no code of its own.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
# Spaces run the container as user id 1000
RUN useradd --create-home --uid 1000 user
ARG REPO=https://github.com/john-bishara/p4-integration-desk.git
ARG REF=main
# changes whenever main moves, so a rebuild picks up the latest commit instead of a cached clone
ADD https://api.github.com/repos/john-bishara/p4-integration-desk/commits/main /tmp/main.json
RUN git clone --depth 1 --branch "$REF" "$REPO" /app && pip install --no-cache-dir -r /app/requirements.txt \
    && mkdir -p /app/data && chown -R user /app
WORKDIR /app
USER user
# Read-only demo: no API key, no live Claude, no faults; only the try-it forms accept a POST.
ENV DESK_NO_VENV=1 DESK_HOST=0.0.0.0 PORT=7860 PYTHONUNBUFFERED=1 \
    DEMO_READ_ONLY=1 DEMO_FAULTS=0 OPEN_ACTIONS=0 DESK_ENGINE=offline TRY_LIVE_CLAUDE=0 \
    RATE_LIMIT_PER_MINUTE=60 SESSION_HTTPS_ONLY=1 CLIENT_IP_HEADER=X-Forwarded-For
EXPOSE 7860
CMD ["sh", "-c", "python -m desk.seed && python start.py"]
