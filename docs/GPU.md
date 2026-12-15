# Linux NVIDIA GPU (CUDA) Overlay Guide

`docker-compose.gpu.yml` enables NVIDIA CUDA acceleration for the bundled `speech` container on Linux hosts (`faster-whisper` STT, WeSpeaker speaker embeddings and diarization, and the Whisper-base language gate). On macOS Apple Silicon, use [`docs/APPLE_SILICON.md`](APPLE_SILICON.md) (`docker-compose.mlx.yml`) instead.

## Prerequisites

1. A Linux host with an NVIDIA GPU and a recent NVIDIA driver (`>= 525` for `cu126`; `>= 570` for `cu128` / Blackwell RTX 50-series).
2. Docker Engine with the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) installed and configured (`nvidia-ctk runtime configure --runtime=docker`).

Verify Docker can see your GPU before starting the stack:

```bash
docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```

## Quickstart

### 1. Choose Your CUDA PyTorch Wheel Flavor

The `speech` Dockerfile defaults to CPU wheels (`TORCH_FLAVOR=cpu`) so CPU-only and ARM64 builds stay small. `docker-compose.gpu.yml` overrides the build arg to `TORCH_FLAVOR=cu126` and tags the resulting image `omi-selfhost-speech:gpu-cu126` so it never collides with a cached CPU image.

- **Ampere, Ada Lovelace, Turing, Hopper (RTX 20/30/40-series, L4, A10G, A100, H100):** leave the default `GPU_TORCH_FLAVOR=cu126`.
- **Blackwell (RTX 50-series):** set `GPU_TORCH_FLAVOR=cu128` in `.env`.

When `TORCH_FLAVOR` is not `cpu`, the `speech` image installs PyTorch + torchaudio CUDA wheels and registers pip's bundled NVIDIA cuBLAS and cuDNN shared libraries via `ldconfig`, so both PyTorch (WeSpeaker, Whisper-base LID) and CTranslate2 (`faster-whisper`) run on CUDA without requiring a multi-gigabyte `nvidia/cuda` base image.

### 2. Validate and Launch

```bash
./scripts/init-env.sh --provider ollama
# Or copy .env.example to .env and set your secrets and LLM_BASE_URL / EMBED_BASE_URL

docker compose -f docker-compose.yml -f docker-compose.gpu.yml config > /dev/null
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build --wait
```

To apply the GPU overlay automatically on every `docker compose` command, export or add to `.env`:

```env
COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml
```

### 3. Verify CUDA Is Active

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml exec -T speech \
  curl -fsS http://127.0.0.1:8080/health
```

Confirm the JSON response includes `"ready": true`, `"stt_device": "cuda"`, `"stt_compute_type": "float16"`, and `"stt_model": "whisper-large-v3-turbo"`.

## Overlay Environment Variables

All `GPU_*` variables are optional and can be set in `.env`:

| Variable | Default in `docker-compose.gpu.yml` | Purpose |
| --- | --- | --- |
| `GPU_TORCH_FLAVOR` | `cu126` | PyTorch wheel index flavor (`cu126` or `cu128`) |
| `GPU_COUNT` | `1` | Number of NVIDIA GPUs reserved by `speech` (`1`, `2`, or `all`) |
| `NVIDIA_VISIBLE_DEVICES` | `all` | GPU index list visible to `speech` (for example `0` or `1`) |
| `GPU_STT_MODE` | `local` | Local CUDA `faster-whisper` (`local`) or external URL (`external`) |
| `GPU_STT_MODEL` | `whisper-large-v3-turbo` | Local `faster-whisper` model loaded on CUDA |
| `GPU_STT_DEVICE` | `cuda` | CTranslate2 device (`cuda` or `auto`) |
| `GPU_STT_COMPUTE_TYPE` | `float16` | CTranslate2 precision (`float16`, `int8_float16`, or `float32`) |
| `GPU_SPEECH_MAX_CONCURRENCY` | `2` | Concurrent STT decodes on GPU |
| `GPU_LID_DEVICE` | `cuda` | Device for Whisper-base language gate (`cuda` or `cpu`) |

## Pairing with a Local GPU LLM

`omi-selfhost` keeps LLM inference bring-your-own so you can run Ollama, vLLM, or `llama.cpp` on the host (or a dedicated GPU) and point `llm-shim` at it via `.env`:

```env
LLM_BASE_URL=http://host.docker.internal:11434/v1
LLM_MODEL=qwen3:32b
EMBED_BASE_URL=http://host.docker.internal:11434/v1
EMBED_MODEL=nomic-embed-text
EMBED_DIMS=768
```

On a multi-GPU host, pin `speech` to a specific GPU with `NVIDIA_VISIBLE_DEVICES=1` while reserving GPU `0` for your LLM server.

## VRAM Sizing

`speech` on CUDA (`whisper-large-v3-turbo` `float16` + WeSpeaker ResNet34-LM + `whisper-base` LID) uses roughly **2.5-3.5 GB VRAM** (estimated from model weights and runtime buffers).

| GPU VRAM | Recommended Layout |
| --- | --- |
| **8 GB** | `speech` (`whisper-large-v3-turbo` or `whisper-medium` `int8_float16`) + small/cloud LLM |
| **12-16 GB** | `speech` (`whisper-large-v3-turbo` `float16`) + 7B-8B quantized host LLM |
| **24 GB** | `speech` (`whisper-large-v3-turbo` `float16`) + 14B-32B quantized host LLM |
| **48 GB+ / Multi-GPU** | `speech` (`whisper-large-v3-turbo` `float16`) + 32B-70B host LLM |

If VRAM is tight when sharing one GPU with an LLM, set `GPU_STT_COMPUTE_TYPE=int8_float16` and `GPU_LID_DEVICE=cpu` in `.env`.

## CPU vs GPU/MLX STT Performance

Omi's live window lane dispatches roughly 6-second audio windows with an 8-second queue budget (`LIVE_QUEUE_BUDGET_CAP_SECONDS=8.0`). Real-time transcription therefore requires a Real-Time Factor (`RTF = wall_seconds / audio_seconds`) well below `1.0x`.

### Measured CPU Performance (4 vCPU ARM64 Linux Docker VM, `int8`)

Measured directly inside the `omi-selfhost-speech` container using `faster-whisper` (`int8`) on two synthetic speech fixtures: a **19.84s** 4-turn English dialogue (`language="en"`) and an **8.69s** live window (`language=auto`, matching `/v1/transcribe`).

| Model | `STT_CPU_THREADS` | 19.84s Dialogue (warm) | 8.69s Auto-Lang Window | Peak RSS | Notes |
| --- | --- | --- | --- | --- | --- |
| `whisper-tiny` | 4 (auto) | 0.49s (`0.02x` RTF) | n/a | ~250 MB | Fastest, noticeable word errors |
| `whisper-base` | 4 (auto) | 0.77s (`0.04x` RTF) | 0.78s (`0.09x` RTF) | 511 MB | Recommended for 1-2 vCPU or < 4 GB RAM hosts |
| `whisper-small` *(CPU default)* | 1 (`OMP_NUM_THREADS=1`) | 3.52s (`0.18x` RTF) | 5.09s (`0.59x` RTF) | 1.42 GB | Single-threaded baseline |
| `whisper-small` *(CPU default)* | 4 (auto) | 2.02-2.23s (`0.10-0.11x` RTF) | 2.48s (`0.29x` RTF) | 1.42 GB | Default CPU setting: multilingual, verbatim match on 4-turn fixture |
| `whisper-large-v3-turbo` | 1 (`OMP_NUM_THREADS=1`) | n/a | 21.71s (`2.50x` RTF) | 2.62 GB | Exceeds real-time and 8s live window budget |
| `whisper-large-v3-turbo` | 4 (auto) | 4.32-4.44s (`0.22x` RTF) | 8.85s (`1.02x` RTF) | 3.65 GB | Slower than real-time on auto-lang CPU windows; use CUDA or MLX |

Notes on CPU tuning:
- Because the container sets `OMP_NUM_THREADS=1` to prevent BLAS thread oversubscription across services, `speech` now explicitly sets CTranslate2 `cpu_threads = min(4, cpu_count)` when `STT_DEVICE=cpu` and `STT_CPU_THREADS=0` (auto). That cuts CPU latency roughly in half compared to single-threaded CTranslate2.
- On 1-2 vCPU hosts or constrained VPS instances, set `STT_MODEL=whisper-base` in `.env`.

### Reference GPU and Apple Silicon MLX Ranges (Unmeasured in CPU VM)

Exact GPU and MLX latency depends on the host GPU and driver; the ranges below are typical reference expectations rather than measurements from this CPU-only test environment:

| Backend | Typical Model | Expected RTF (estimate) | Overlay |
| --- | --- | --- | --- |
| NVIDIA CUDA (`float16`, RTX 3060 / L4 / 4090) | `whisper-large-v3-turbo` | `~0.02x-0.08x` | `docker-compose.gpu.yml` |
| Apple Silicon Metal (M2/M3/M4 host MLX) | `parakeet-tdt-0.6b-v3` or `whisper-large-v3-turbo` | `~0.01x-0.05x` | `docker-compose.mlx.yml` |

## Troubleshooting

- **`could not select device driver "nvidia"`:** Install `nvidia-container-toolkit`, run `sudo nvidia-ctk runtime configure --runtime=docker`, and restart the Docker daemon (`sudo systemctl restart docker`).
- **`CUDA error: no kernel image is available for execution on the device` on RTX 50-series:** Set `GPU_TORCH_FLAVOR=cu128` in `.env` and rebuild (`docker compose -f docker-compose.yml -f docker-compose.gpu.yml build speech`).
- **`libcublas.so.12` or `libcudnn_ops.so.9` not found:** Rebuild the GPU image with `--no-cache` (`docker compose -f docker-compose.yml -f docker-compose.gpu.yml build --no-cache speech`) so `/etc/ld.so.conf.d/nvidia-pip.conf` and `ldconfig` run with `TORCH_FLAVOR=cu126` (or `cu128`).
- **GPU out of memory when running a local LLM on the same card:** Set `GPU_STT_COMPUTE_TYPE=int8_float16`, `GPU_SPEECH_MAX_CONCURRENCY=1`, and `GPU_LID_DEVICE=cpu` in `.env`, or switch `GPU_STT_MODEL=whisper-small`.
