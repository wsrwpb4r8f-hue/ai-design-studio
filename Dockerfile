# syntax=docker/dockerfile:1.7
# AI Design Studio — local-first web workbench image
#
# Runs the FastAPI backend + static Web UI as a non-root user, listening on port 8000,
# with all paid / external-call switches OFF by default:
#   AIS_ENABLE_LIVE_VLM=0            (mode=live fails closed with 403)
#   AIS_ENABLE_MULTI_ENGINE_EXECUTE=0 (multi-engine execute fails closed with 403)
#   AIS_ENABLE_RENDER_EXECUTE=0      (Blender execute fails closed with 403)
# LLM / VLM keys are NOT baked into the image; pass them at runtime via env or a mounted .env
# if you explicitly want live cloud calls.
#
# Build: docker build -t ai-design-studio:local .
# Run:   docker run --rm -p 127.0.0.1:8000:8000 ai-design-studio:local
# Health endpoint: GET /api/health
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONNOUSERSITE=1 \
    AIS_DATA_DIR=/data \
    AIS_ENABLE_LIVE_VLM=0 \
    AIS_ENABLE_MULTI_ENGINE_EXECUTE=0 \
    AIS_ENABLE_RENDER_EXECUTE=0

# Headless runtime libraries needed by the OCCT / build123d wheels (no GUI, no apt cache).
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libxrender1 libxext6 \
 && rm -rf /var/lib/apt/lists/*

# Unprivileged numeric user (UID/GID 10001), owns only the data volume.
RUN groupadd --gid 10001 ais \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data --shell /usr/sbin/nologin ais \
 && mkdir -p /app /data \
 && chown -R 10001:10001 /data

WORKDIR /app

# Install the package in editable mode so the bundled Web UI assets under ais/web stay in place.
COPY pyproject.toml README.md LICENSE ./
COPY ais ./ais
RUN pip install --no-cache-dir -e . \
 && chmod -R a+rX /app

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

CMD ["ais", "serve", "--host", "0.0.0.0", "--port", "8000", "--data-dir", "/data"]
