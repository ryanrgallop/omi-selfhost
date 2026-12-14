#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

python3 - <<'PY'
import os
import re
import sys

BLOCKED = re.compile(
    r"(/Users/[a-zA-Z0-9._-]+|/home/[a-zA-Z0-9._-]+|\.ts\.net\b|"
    r"\b100\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\.\d+\.\d+\b|"
    r"\b(reWORK|omi-lab|local-active|mac-active)\b|"
    r"\bBIZ-\d+\b|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|rwk_[A-Za-z0-9_-]{20,}|rwo_[A-Za-z0-9_-]{20,})",
)

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "data", "logs", "work"}
SKIP_FILES = {".git", "hygiene.sh", "LICENSE"}

hits: list[tuple[str, str]] = []
for root, dirs, files in os.walk("."):
    dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
    for name in files:
        if name in SKIP_FILES:
            continue
        path = os.path.join(root, name)
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="ignore")
        except OSError:
            continue
        for match in BLOCKED.finditer(text):
            hits.append((path, match.group(0)))

if hits:
    print("HYGIENE CHECK FAILED:")
    for path, token in hits[:40]:
        print(f"  {path}: {token}")
    sys.exit(1)

print("Hygiene check passed (0 blocked patterns).")
PY
