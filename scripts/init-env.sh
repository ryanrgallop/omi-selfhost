#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/init-env.sh [options]

Generate a .env file from .env.example with cryptographically random secrets
(OMI_ENCRYPTION_SECRET, OMI_AUTH_JWT_SECRET, POSTGRES_PASSWORD, TYPESENSE_API_KEY)
and a ready-to-use BYO LLM/embeddings provider preset.

Refuses to overwrite an existing .env file unless --force is passed.

Options:
      --provider NAME  LLM/voice preset: ollama (default), vllm, openrouter, mlx
  -o, --output PATH    Destination env file (default: ./.env)
  -f, --force          Overwrite existing destination file
  -h, --help           Show this help message
EOF
}

die() {
  printf '[init-env ERROR] %s\n' "$*" >&2
  exit 1
}

PROVIDER="ollama"
OUTPUT_FILE="$ROOT_DIR/.env"
FORCE=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --provider)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      PROVIDER="$2"
      shift 2
      ;;
    --provider=*)
      PROVIDER="${1#*=}"
      shift
      ;;
    -o|--output)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      OUTPUT_FILE="$2"
      shift 2
      ;;
    -f|--force)
      FORCE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1"
      ;;
  esac
done

case "$PROVIDER" in
  ollama|vllm|openrouter|mlx) ;;
  *)
    die "Unsupported --provider '$PROVIDER' (expected ollama, vllm, openrouter, or mlx)"
    ;;
esac

command -v python3 >/dev/null 2>&1 || die "python3 is required"

TEMPLATE_FILE="$ROOT_DIR/.env.example"
[ -f "$TEMPLATE_FILE" ] || die "Template file not found: $TEMPLATE_FILE"

if [ -e "$OUTPUT_FILE" ] && [ "$FORCE" -ne 1 ]; then
  die "$OUTPUT_FILE already exists; refusing to overwrite without --force"
fi

OUT_DIR="$(dirname "$OUTPUT_FILE")"
mkdir -p "$OUT_DIR"

TMP_FILE="$(mktemp "$OUT_DIR/.env.init.XXXXXX")"
chmod 600 "$TMP_FILE"
cleanup() {
  rm -f "$TMP_FILE"
}
trap cleanup EXIT

python3 - "$TEMPLATE_FILE" "$TMP_FILE" "$PROVIDER" <<'PY'
from __future__ import annotations

import secrets
import sys
from pathlib import Path

template_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
provider = sys.argv[3]

replacements: dict[str, str] = {
    "OMI_ENCRYPTION_SECRET": secrets.token_hex(32),
    "OMI_AUTH_JWT_SECRET": secrets.token_hex(32),
    "POSTGRES_PASSWORD": secrets.token_hex(24),
    "TYPESENSE_API_KEY": secrets.token_hex(24),
}

extra_lines: list[str] = []

if provider == "ollama":
    replacements.update(
        {
            "LLM_BASE_URL": "http://host.docker.internal:11434/v1",
            "LLM_API_KEY": "local",
            "LLM_MODEL": "qwen3:32b",
            "LLM_TIMEOUT_SECONDS": "300",
            "EMBED_BASE_URL": "http://host.docker.internal:11434/v1",
            "EMBED_API_KEY": "local",
            "EMBED_MODEL": "nomic-embed-text",
            "EMBED_DIMS": "768",
        }
    )
elif provider == "vllm":
    replacements.update(
        {
            "LLM_BASE_URL": "http://host.docker.internal:8001/v1",
            "LLM_API_KEY": "local",
            "LLM_MODEL": "Qwen/Qwen3-32B-AWQ",
            "LLM_TIMEOUT_SECONDS": "300",
            "EMBED_BASE_URL": "http://host.docker.internal:8002/v1",
            "EMBED_API_KEY": "local",
            "EMBED_MODEL": "BAAI/bge-base-en-v1.5",
            "EMBED_DIMS": "768",
        }
    )
elif provider == "openrouter":
    replacements.update(
        {
            "LLM_BASE_URL": "https://openrouter.ai/api/v1",
            "LLM_API_KEY": "sk-or-v1-your-key",
            "LLM_MODEL": "qwen/qwen3-32b",
            "LLM_TIMEOUT_SECONDS": "120",
            "EMBED_BASE_URL": "http://host.docker.internal:11434/v1",
            "EMBED_API_KEY": "local",
            "EMBED_MODEL": "nomic-embed-text",
            "EMBED_DIMS": "768",
        }
    )
elif provider == "mlx":
    replacements.update(
        {
            "LLM_BASE_URL": "http://host.docker.internal:8800/v1",
            "LLM_API_KEY": "local",
            "LLM_MODEL": "mlx-community/Qwen3-30B-A3B-4bit",
            "LLM_TIMEOUT_SECONDS": "300",
            "EMBED_BASE_URL": "http://host.docker.internal:11434/v1",
            "EMBED_API_KEY": "local",
            "EMBED_MODEL": "nomic-embed-text",
            "EMBED_DIMS": "768",
            "STT_MODE": "external",
            "STT_EXTERNAL_URL": "http://host.docker.internal:19081",
            "STT_MODEL": "mlx-community/parakeet-tdt-0.6b-v3",
        }
    )
    extra_lines = [
        "",
        "# --- Apple Silicon MLX Overlay (docker-compose.mlx.yml) ---",
        "MLX_LLM_BASE_URL=http://host.docker.internal:8800/v1",
        "MLX_LLM_API_KEY=local",
        "MLX_LLM_MODEL=mlx-community/Qwen3-30B-A3B-4bit",
        "MLX_EMBED_BASE_URL=http://host.docker.internal:11434/v1",
        "MLX_EMBED_API_KEY=local",
        "MLX_EMBED_MODEL=nomic-embed-text",
        "MLX_STT_MODE=external",
        "MLX_STT_URL=http://host.docker.internal:19081",
        "MLX_STT_MODEL=mlx-community/parakeet-tdt-0.6b-v3",
    ]

lines = template_path.read_text(encoding="utf-8").splitlines()
out_lines: list[str] = [f"# Generated by scripts/init-env.sh (--provider {provider})"]
seen: set[str] = set()

for idx, line in enumerate(lines):
    if idx < 2 and line.startswith("# "):
        continue
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in line:
        key = line.split("=", 1)[0].strip()
        if key in replacements:
            out_lines.append(f"{key}={replacements[key]}")
            seen.add(key)
            continue
    out_lines.append(line)

for key, val in replacements.items():
    if key not in seen:
        out_lines.append(f"{key}={val}")

out_lines.extend(extra_lines)
out_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PY

chmod 600 "$TMP_FILE"
mv -f "$TMP_FILE" "$OUTPUT_FILE"
chmod 600 "$OUTPUT_FILE"

printf 'Generated %s (provider=%s, permissions=0600).\n' "$OUTPUT_FILE" "$PROVIDER"
printf 'Keep OMI_ENCRYPTION_SECRET and OMI_AUTH_JWT_SECRET backed up in a safe vault.\n'
if [ "$PROVIDER" = "openrouter" ]; then
  printf 'Next: set LLM_API_KEY in %s to your OpenRouter API key before starting the stack.\n' "$OUTPUT_FILE"
elif [ "$PROVIDER" = "mlx" ]; then
  printf 'Next: start with: docker compose -f docker-compose.yml -f docker-compose.mlx.yml up -d --wait\n'
fi
