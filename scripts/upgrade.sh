#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/upgrade.sh [options]

Safely upgrade an omi-selfhost Docker Compose stack:
  1. Takes a pre-upgrade backup via scripts/backup.sh (unless --skip-backup)
  2. Optionally pulls updated registry images (--pull)
  3. Rebuilds local images (unless --no-build)
  4. Recreates containers cleanly with `docker compose up -d --wait`
  5. Prints exact rollback instructions if the upgrade fails

Options:
  -p, --project NAME   Docker Compose project name (default: $COMPOSE_PROJECT_NAME)
  -f, --file FILE      Compose file (repeatable; default: docker-compose.yml)
      --backup-dir DIR Pre-upgrade backup destination (default: ./backups/pre-upgrade-<UTC>)
      --skip-backup    Skip automatic pre-upgrade backup (not recommended)
      --pull           Pull upstream registry images before rebuilding/starting
      --no-build       Skip rebuilding local service images
      --dry-run        Print planned commands without modifying the stack
  -h, --help           Show this help message
EOF
}

log() {
  printf '[omi-upgrade %s] %s\n' "$(date -u +%FT%TZ)" "$*"
}

die() {
  printf '[omi-upgrade ERROR] %s\n' "$*" >&2
  exit 1
}

PROJECT="${COMPOSE_PROJECT_NAME:-}"
COMPOSE_FILES=()
BACKUP_DIR=""
SKIP_BACKUP=0
PULL_IMAGES=0
NO_BUILD=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    -p|--project)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      PROJECT="$2"
      shift 2
      ;;
    -f|--file)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      COMPOSE_FILES+=("$2")
      shift 2
      ;;
    --backup-dir)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      BACKUP_DIR="$2"
      shift 2
      ;;
    --skip-backup)
      SKIP_BACKUP=1
      shift
      ;;
    --pull)
      PULL_IMAGES=1
      shift
      ;;
    --no-build)
      NO_BUILD=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1"
      ;;
  esac
done

command -v docker >/dev/null 2>&1 || die "docker CLI is required"

if [ "${#COMPOSE_FILES[@]}" -eq 0 ]; then
  COMPOSE_FILES=("$ROOT_DIR/docker-compose.yml")
fi

if [ -z "$PROJECT" ]; then
  PROJECT="$(basename "$ROOT_DIR" | tr '[:upper:]' '[:lower:]')"
fi

compose() {
  local args=(docker compose -p "$PROJECT")
  local f
  for f in "${COMPOSE_FILES[@]}"; do
    args+=(-f "$f")
  done
  "${args[@]}" "$@"
}

if [ -z "$BACKUP_DIR" ]; then
  BACKUP_DIR="$ROOT_DIR/backups/pre-upgrade-$(date -u +%Y%m%dT%H%M%SZ)"
fi

BACKUP_TAKEN=0
on_error() {
  local rc=$?
  printf '\n[omi-upgrade ERROR] Upgrade failed (exit %d).\n' "$rc" >&2
  if [ "$BACKUP_TAKEN" -eq 1 ]; then
    printf 'To roll back to the pre-upgrade snapshot, checkout the previous git commit and run:\n' >&2
    printf '  ./scripts/restore.sh -p %q --yes %q\n' "$PROJECT" "$BACKUP_DIR" >&2
  fi
  exit "$rc"
}
trap on_error ERR

PG_RUNNING="$(compose ps -q postgres 2>/dev/null | head -n 1 | tr -d '[:space:]')"

if [ "$SKIP_BACKUP" -eq 0 ]; then
  if [ -n "$PG_RUNNING" ]; then
    backup_args=("$ROOT_DIR/scripts/backup.sh" -p "$PROJECT" -o "$BACKUP_DIR")
    for f in "${COMPOSE_FILES[@]}"; do
      backup_args+=(-f "$f")
    done
    if [ "$DRY_RUN" -eq 1 ]; then
      log "[dry-run] Would run: ${backup_args[*]}"
    else
      log "Taking pre-upgrade backup -> $BACKUP_DIR"
      "${backup_args[@]}"
      BACKUP_TAKEN=1
    fi
  else
    log "Stack is not currently running in project=$PROJECT; skipping pre-upgrade backup"
  fi
else
  log "Skipping pre-upgrade backup (--skip-backup)"
fi

if [ "$PULL_IMAGES" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    log "[dry-run] Would run: docker compose -p $PROJECT pull --ignore-buildable"
  else
    log "Pulling upstream registry images..."
    compose pull --ignore-buildable
  fi
fi

if [ "$NO_BUILD" -eq 0 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    log "[dry-run] Would run: docker compose -p $PROJECT build"
  else
    log "Building local images..."
    compose build
  fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
  log "[dry-run] Would run: docker compose -p $PROJECT up -d --wait --remove-orphans"
  exit 0
fi

log "Applying upgrade and waiting for healthchecks..."
compose up -d --wait --remove-orphans

BACKEND_CID="$(compose ps -q omi-backend 2>/dev/null | head -n 1 | tr -d '[:space:]')"
[ -n "$BACKEND_CID" ] || die "omi-backend container missing after upgrade"
HEALTH="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$BACKEND_CID")"
[ "$HEALTH" = "healthy" ] || die "omi-backend did not report healthy after upgrade (status=$HEALTH)"

log "Upgrade complete for project=$PROJECT (omi-backend=$HEALTH)"
if [ "$BACKUP_TAKEN" -eq 1 ]; then
  log "Pre-upgrade backup saved at: $BACKUP_DIR"
fi
