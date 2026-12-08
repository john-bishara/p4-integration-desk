# Hugging Face Space (Docker type) for the public "Try it" demo. Upload this file and README.md to the Space.
# It builds from the public GitHub repo's tarball, so the Space needs no access token and holds no code of its own.
# python:3.12-slim, pinned by digest (L-17). Update: docker pull python:3.12-slim, then copy the digest from
# docker image inspect --format '{{index .RepoDigests 0}}' python:3.12-slim
FROM python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# Spaces run the container as user id 1000
RUN useradd --create-home --uid 1000 user
# A commit SHA, not a branch (L-17): a push to the repo cannot change what the Space runs until this line is
# bumped on purpose. To deploy a new version, set it to the new commit and rebuild the Space.
ARG REF=b36b24020e39d7f2bf452736b713edeb75b8d46b
ADD https://github.com/john-bishara/p4-integration-desk/archive/${REF}.tar.gz /tmp/src.tar.gz
RUN mkdir /app && tar -xzf /tmp/src.tar.gz -C /app --strip-components=1 && rm /tmp/src.tar.gz \
    && pip install --no-cache-dir -r /app/requirements.txt && mkdir -p /app/data && chown -R user /app
WORKDIR /app
USER user
# Read-only demo: no API key, no live Claude, no faults; only the try-it forms accept a POST.
ENV DESK_NO_VENV=1 DESK_HOST=0.0.0.0 PORT=7860 PYTHONUNBUFFERED=1 \
    DEMO_READ_ONLY=1 DEMO_FAULTS=0 OPEN_ACTIONS=0 DESK_ENGINE=offline TRY_LIVE_CLAUDE=0 \
    RATE_LIMIT_PER_MINUTE=60 SESSION_HTTPS_ONLY=1 CLIENT_IP_HEADER=X-Forwarded-For
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '7860') + '/health', timeout=4)"]
CMD ["sh", "-c", "python -m desk.seed && python start.py"]
