# syntax=docker/dockerfile:1.7
ARG PYTHON_BASE_IMAGE=python:3.11-slim-bookworm

FROM ${PYTHON_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PINECONE_HOST=0.0.0.0 \
    PINECONE_PORT=8090 \
    QDRANT_URL=http://qdrant:6333 \
    EMBED_DIMS=768 \
    PINECONE_INDEX_NAME=omi-local

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/ /app/app/

RUN python3 -m compileall -q /app/app && \
    groupadd --system --gid 10001 vector && \
    useradd --system --uid 10001 --gid vector --no-create-home vector && \
    chown -R vector:vector /app

USER vector

EXPOSE 8090

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=6 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PINECONE_PORT\", os.environ.get(\"OMI_VECTOR_PORT\", \"8090\"))}/health', timeout=2)" || exit 1

CMD ["python3", "-m", "app.main"]
