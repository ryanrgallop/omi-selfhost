# syntax=docker/dockerfile:1.7
ARG PYTHON_BASE_IMAGE=python:3.11-slim-bookworm

FROM ${PYTHON_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache \
    SHIM_HOST=0.0.0.0 \
    SHIM_PORT=8085 \
    SHIM_FILES_DIR=/data/files

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && \
    mkdir -p "${TIKTOKEN_CACHE_DIR}" && \
    python3 -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" && \
    chmod -R a+rX "${TIKTOKEN_CACHE_DIR}"

COPY app/ /app/app/

RUN python3 -m compileall -q /app/app && \
    groupadd --system --gid 10001 shim && \
    useradd --system --uid 10001 --gid shim --no-create-home shim && \
    mkdir -p /data/files && \
    chown -R shim:shim /app /data && \
    chmod 700 /data/files

USER shim

EXPOSE 8085

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=6 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"SHIM_PORT\", \"8085\")}/health', timeout=2)" || exit 1

CMD ["python3", "-m", "app.shim"]
