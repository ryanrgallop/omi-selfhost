#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

usage() {
  cat <<'EOF'
Usage: ./scripts/build-android.sh --api-url <url> [options]

Options:
  --api-url <url>        Backend base URL (required, e.g. https://omi.example.com)
  --app-name <name>      Launcher app name (default: Self-Host Omi for dev flavor)
  --mode <mode>          release | profile | debug (default: release)
  --flavor <flavor>      dev | prod (default: dev)
  --arch <arch>          arm64 | arm32 | x86_64 | all (default: arm64)
  --out <path>           Output APK path (default: dist/omi-selfhost-<flavor>-<mode>.apk)
  --keystore-dir <dir>   Optional directory containing key.properties and keystore file
  --gradle-xmx <size>    Gradle JVM heap size (default: auto)
  --no-gradle-cache      Do not mount persistent Gradle cache volume
  --no-build-image       Reuse existing builder image instead of running docker build
  -h, --help             Show this help
EOF
}

API_URL=""
APP_NAME="${OMI_APP_NAME:-}"
MODE="release"
FLAVOR="dev"
ARCH="arm64"
OUT_PATH=""
KEYSTORE_DIR=""
GRADLE_XMX="${GRADLE_XMX:-}"
USE_GRADLE_CACHE="true"
BUILD_IMAGE="true"
IMAGE_TAG="${OMI_ANDROID_BUILDER_IMAGE:-omi-selfhost-android-builder:local}"

while (($#)); do
  case "$1" in
    --api-url)
      API_URL="${2:-}"
      shift 2
      ;;
    --app-name)
      APP_NAME="${2:-}"
      shift 2
      ;;
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --flavor)
      FLAVOR="${2:-}"
      shift 2
      ;;
    --arch)
      ARCH="${2:-}"
      shift 2
      ;;
    --out)
      OUT_PATH="${2:-}"
      shift 2
      ;;
    --keystore-dir)
      KEYSTORE_DIR="${2:-}"
      shift 2
      ;;
    --gradle-xmx)
      GRADLE_XMX="${2:-}"
      shift 2
      ;;
    --no-gradle-cache)
      USE_GRADLE_CACHE="false"
      shift
      ;;
    --no-build-image)
      BUILD_IMAGE="false"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "$API_URL" ]]; then
  echo "ERROR: --api-url is required." >&2
  usage >&2
  exit 2
fi

if [[ ! "$API_URL" =~ ^https?://[^[:space:]]+$ ]]; then
  echo "ERROR: --api-url must start with http:// or https:// (got '$API_URL')." >&2
  exit 2
fi

if [[ -z "$OUT_PATH" ]]; then
  OUT_PATH="dist/omi-selfhost-${FLAVOR}-${MODE}.apk"
fi

if [[ "$OUT_PATH" != /* ]]; then
  OUT_PATH="$ROOT_DIR/$OUT_PATH"
fi

OUT_DIR="$(dirname "$OUT_PATH")"
OUT_FILE="$(basename "$OUT_PATH")"
mkdir -p "$OUT_DIR"

# Load pinned upstream repo + commit SHA if present
if [[ -f "$ROOT_DIR/patches/upstream.env" ]]; then
  # shellcheck disable=SC1091
  source "$ROOT_DIR/patches/upstream.env"
fi
OMI_UPSTREAM_REPO="${OMI_UPSTREAM_REPO:-https://github.com/BasedHardware/omi.git}"
OMI_UPSTREAM_SHA="${OMI_UPSTREAM_SHA:-ffa1426a0f64551837f35cf261c4758c14b10b31}"

if [[ "$BUILD_IMAGE" == "true" ]] || ! docker image inspect "$IMAGE_TAG" >/dev/null 2>&1; then
  echo "==> Building Android builder image ($IMAGE_TAG)"
  docker build \
    --platform linux/amd64 \
    --network=host \
    -f "$ROOT_DIR/mobile/Dockerfile" \
    --build-arg "OMI_UPSTREAM_REPO=$OMI_UPSTREAM_REPO" \
    --build-arg "OMI_UPSTREAM_SHA=$OMI_UPSTREAM_SHA" \
    -t "$IMAGE_TAG" \
    "$ROOT_DIR"
fi

DOCKER_RUN_ARGS=(
  --rm
  --platform linux/amd64
  --network=host
  -v "${OUT_DIR}:/out"
)

if [[ "$USE_GRADLE_CACHE" == "true" ]]; then
  DOCKER_RUN_ARGS+=(-v "omi-selfhost-gradle-cache:/root/.gradle")
fi

if [[ -n "$KEYSTORE_DIR" ]]; then
  if [[ ! -d "$KEYSTORE_DIR" ]]; then
    echo "ERROR: --keystore-dir does not exist: $KEYSTORE_DIR" >&2
    exit 1
  fi
  KEYSTORE_ABS="$(cd "$KEYSTORE_DIR" && pwd)"
  DOCKER_RUN_ARGS+=(-v "${KEYSTORE_ABS}:/keystore:ro")
fi

echo "==> Running containerized Android APK build"
CMD_ARGS=(
  --api-url "$API_URL"
  --mode "$MODE"
  --flavor "$FLAVOR"
  --arch "$ARCH"
  --out "/out/${OUT_FILE}"
)
if [[ -n "$APP_NAME" ]]; then
  CMD_ARGS+=(--app-name "$APP_NAME")
fi
if [[ -n "$GRADLE_XMX" ]]; then
  CMD_ARGS+=(--gradle-xmx "$GRADLE_XMX")
fi
docker run "${DOCKER_RUN_ARGS[@]}" "$IMAGE_TAG" "${CMD_ARGS[@]}"

echo "==> Done: $OUT_PATH"
