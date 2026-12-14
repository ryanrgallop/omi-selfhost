# syntax=docker/dockerfile:1.7
ARG PYTHON_BASE_IMAGE=python:3.11-slim-bookworm
ARG TORCH_FLAVOR=cpu

FROM ${PYTHON_BASE_IMAGE}
ARG TORCH_FLAVOR=cpu

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/data/hf-cache \
    SPEECH_HOST=0.0.0.0 \
    SPEECH_PORT=8080 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --index-url "https://download.pytorch.org/whl/${TORCH_FLAVOR}" \
    "torch==2.8.0" "torchaudio==2.8.0"

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && \
    pip install --no-cache-dir --no-deps "pyannote-audio==4.0.3" && \
    if [ "${TORCH_FLAVOR}" != "cpu" ]; then \
      python3 -c 'import glob, pathlib; libs = sorted(set(glob.glob("/usr/local/lib/python*/site-packages/nvidia/*/lib"))); pathlib.Path("/etc/ld.so.conf.d/nvidia-pip.conf").write_text("\n".join(libs) + "\n")' && \
      ldconfig; \
    fi

COPY app/ /app/app/

RUN python3 -m compileall -q /app/app && \
    groupadd --system --gid 10001 speech && \
    useradd --system --uid 10001 --gid speech --no-create-home speech && \
    mkdir -p /data/hf-cache && \
    chown -R speech:speech /app /data

USER speech

EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=5s --start-period=180s --retries=24 \
  CMD curl -fsS "http://127.0.0.1:${SPEECH_PORT:-8080}/health" >/dev/null || exit 1

CMD ["python3", "-m", "app.main"]
