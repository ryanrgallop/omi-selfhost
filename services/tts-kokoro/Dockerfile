# syntax=docker/dockerfile:1.7
ARG PYTHON_BASE_IMAGE=python:3.11-slim-bookworm

FROM ${PYTHON_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TTS_HOST=0.0.0.0 \
    TTS_PORT=8095 \
    TTS_MODE=local \
    KOKORO_CACHE_DIR=/data/kokoro-cache \
    OMP_NUM_THREADS=2 \
    OPENBLAS_NUM_THREADS=2 \
    MKL_NUM_THREADS=2

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libespeak-ng1 \
    espeak-ng-data \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/ /app/app/

RUN python3 -m compileall -q /app/app && \
    groupadd --system --gid 10001 tts && \
    useradd --system --uid 10001 --gid tts --no-create-home tts && \
    mkdir -p /data/kokoro-cache && \
    chown -R tts:tts /app /data

USER tts

EXPOSE 8095

HEALTHCHECK --interval=5s --timeout=5s --start-period=120s --retries=24 \
  CMD curl -fsS "http://127.0.0.1:${TTS_PORT:-${OMI_TTS_PORT:-8095}}/health" >/dev/null || exit 1

CMD ["python3", "-m", "app.main"]
