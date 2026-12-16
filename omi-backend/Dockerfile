# syntax=docker/dockerfile:1.7
ARG PYTHON_BASE_IMAGE=python:3.11-slim-bookworm
ARG UV_VERSION=0.11.13
ARG OMI_UPSTREAM_REPO=https://github.com/BasedHardware/omi.git
ARG OMI_UPSTREAM_SHA=ffa1426a0f64551837f35cf261c4758c14b10b31

FROM ${PYTHON_BASE_IMAGE} AS builder

ARG UV_VERSION
ARG OMI_UPSTREAM_REPO
ARG OMI_UPSTREAM_SHA

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    gcc \
    g++ \
    python3-dev \
    pkg-config \
    libopus-dev \
    libsndfile1-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv && \
    python3 -m pip install --no-cache-dir "uv==${UV_VERSION}"
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /src/omi
RUN git init . && \
    git remote add origin "${OMI_UPSTREAM_REPO}" && \
    git fetch --depth 1 origin "${OMI_UPSTREAM_SHA}" && \
    git checkout --detach FETCH_HEAD

COPY patches/backend/ /tmp/patches/backend/
COPY patches/auth/ /tmp/patches/auth/
RUN for patch in /tmp/patches/backend/*.patch /tmp/patches/auth/*.patch; do \
      [ -e "$patch" ] || continue; \
      git apply --check "$patch"; \
      git apply "$patch"; \
    done

RUN uv pip install \
    --python /opt/venv/bin/python \
    --no-cache \
    --compile-bytecode \
    -r /src/omi/backend/requirements.txt

FROM ${PYTHON_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    libjemalloc2 \
    libopus0 \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

ENV LD_PRELOAD="libjemalloc.so.2"

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /src/omi/.github/scripts/desktop_release_manifest.py /app/desktop_release_manifest_contract.py
COPY --from=builder /src/omi/backend/ /app/

RUN printf '[]\n' > /app/selfhost-releases.json && \
    python -m compileall -q -j 0 -x '(^|/)tests/' /app && \
    groupadd --system --gid 10001 omi && \
    useradd --system --uid 10001 --gid omi --no-create-home omi && \
    chown -R omi:omi /app

USER omi

EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--loop", "uvloop", "--timeout-graceful-shutdown", "60"]
