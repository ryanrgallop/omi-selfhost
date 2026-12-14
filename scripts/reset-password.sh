#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/reset-password.sh [options] [EMAIL]

Operator CLI to reset a locked-out native self-hosted user's password and
revoke all existing access and refresh tokens (plus clear login rate limits).

Options:
  -e, --email EMAIL        Account email address (or pass as positional arg)
      --password PASS      New password (prefer --password-stdin or interactive prompt)
      --password-stdin     Read the new password from standard input
  -p, --project NAME       Docker Compose project name (default: $COMPOSE_PROJECT_NAME)
  -f, --file FILE          Compose file (repeatable; default: docker-compose.yml)
  -h, --help               Show this help message
EOF
}

die() {
  printf '[reset-password ERROR] %s\n' "$*" >&2
  exit 1
}

PROJECT="${COMPOSE_PROJECT_NAME:-}"
COMPOSE_FILES=()
EMAIL=""
NEW_PASSWORD=""
HAS_PASSWORD=0
PASSWORD_STDIN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    -e|--email)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      EMAIL="$2"
      shift 2
      ;;
    --password)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      NEW_PASSWORD="$2"
      HAS_PASSWORD=1
      shift 2
      ;;
    --password-stdin)
      PASSWORD_STDIN=1
      shift
      ;;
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
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      die "Unknown option: $1"
      ;;
    *)
      [ -z "$EMAIL" ] || die "Unexpected positional argument: $1"
      EMAIL="$1"
      shift
      ;;
  esac
done

command -v docker >/dev/null 2>&1 || die "docker CLI is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required"

[ -n "$EMAIL" ] || { usage >&2; die "Account email is required"; }

if [ "$PASSWORD_STDIN" -eq 1 ] && [ "$HAS_PASSWORD" -eq 1 ]; then
  die "Specify either --password or --password-stdin, not both"
fi

if [ "$PASSWORD_STDIN" -eq 1 ]; then
  IFS= read -r NEW_PASSWORD || true
  NEW_PASSWORD="${NEW_PASSWORD%$'\r'}"
  HAS_PASSWORD=1
elif [ "$HAS_PASSWORD" -eq 0 ]; then
  if [ ! -t 0 ]; then
    die "Non-interactive invocation requires --password-stdin or --password"
  fi
  printf 'New password for %s: ' "$EMAIL" >&2
  IFS= read -rs NEW_PASSWORD
  printf '\n' >&2
  printf 'Confirm new password: ' >&2
  IFS= read -rs CONFIRM_PASSWORD
  printf '\n' >&2
  [ "$NEW_PASSWORD" = "$CONFIRM_PASSWORD" ] || die "Passwords do not match"
  unset CONFIRM_PASSWORD
fi

[ -n "$NEW_PASSWORD" ] || die "New password must not be empty"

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

BACKEND_CID="$(compose ps -q omi-backend 2>/dev/null | head -n 1 | tr -d '[:space:]')"
[ -n "$BACKEND_CID" ] || die "omi-backend container is not running in Compose project '$PROJECT'. Start the stack or pass -p <project>."

JSON_PAYLOAD="$(EMAIL="$EMAIL" NEW_PASSWORD="$NEW_PASSWORD" python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["NEW_PASSWORD"]}))')"
unset NEW_PASSWORD

printf '%s' "$JSON_PAYLOAD" | docker exec -i "$BACKEND_CID" python3 -c '
import json
import sys
from firebase_admin import auth as firebase_auth
from utils import selfhost_auth

payload = json.load(sys.stdin)
email_val = payload["email"]
try:
    record = selfhost_auth.reset_password_by_email(email_val, payload["password"])
except firebase_auth.UserNotFoundError:
    print(f"[reset-password ERROR] No user found for {email_val}", file=sys.stderr)
    raise SystemExit(1)
except selfhost_auth.SelfhostAuthError as exc:
    print(f"[reset-password ERROR] {exc}", file=sys.stderr)
    raise SystemExit(1)

print(f"Password reset for uid={record.uid} email={record.email}; all existing sessions revoked.")
'
