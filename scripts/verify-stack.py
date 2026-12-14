#!/usr/bin/env python3
"""Self-contained end-to-end verification runner for omi-selfhost.

Pure Python 3 stdlib on the host (no host pip installs required). Executes the 6 E2E proofs
inside the Compose network using the stack's own omi-selfhost-runtime image:

1) Live /v4/listen -> finalized conversation (title, summary, memories, tasks)
2) Offline /v2/sync-local-files incl. packed Opus ring frame
3) Speaker enrolment + 2-speaker diarization -> wearer tasks
4) Typesense + Qdrant search across conversations, memories, tasks
5) Ask Omi chat + PDF attachment + Kokoro TTS reply
6) Daily summary + full account storage purge

Examples:
  # Clean isolated stack with built-in mock LLM (default when no stack is running):
  python3 scripts/verify-stack.py

  # Against an already-running Compose stack (using its configured LLM):
  COMPOSE_PROJECT_NAME=omi-selfhost python3 scripts/verify-stack.py --use-running

  # Clean isolated stack using your configured .env LLM:
  python3 scripts/verify-stack.py --llm-mode configured
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_COMPOSE = REPO_ROOT / "docker-compose.yml"
MOCK_LLM_COMPOSE = REPO_ROOT / "tests" / "e2e" / "docker-compose.mock-llm.yml"
E2E_DIR = REPO_ROOT / "tests" / "e2e"


def _pick_free_port(preferred: int = 8000) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    raise RuntimeError("Could not allocate a free local port")


def _run(
    cmd: List[str],
    *,
    env: Optional[Dict[str, str]] = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
        capture_output=capture,
        check=check,
    )


def _compose_cmd(project: str, compose_files: List[Path], extra: List[str]) -> List[str]:
    cmd = ["docker", "compose", "-p", project]
    for path in compose_files:
        cmd.extend(["-f", str(path)])
    cmd.extend(extra)
    return cmd


def _get_service_container_id(project: str, compose_files: List[Path], service: str) -> Optional[str]:
    proc = _run(
        _compose_cmd(project, compose_files, ["ps", "-q", service]),
        capture=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    cid = proc.stdout.strip().splitlines()
    return cid[0].strip() if cid and cid[0].strip() else None


def _inspect_container(cid: str) -> Dict[str, object]:
    proc = _run(["docker", "inspect", cid], capture=True, check=True)
    data = json.loads(proc.stdout)
    return data[0] if data else {}


def _container_is_healthy(cid: str) -> bool:
    info = _inspect_container(cid)
    state = info.get("State") or {}
    if not isinstance(state, dict) or not state.get("Running"):
        return False
    health = state.get("Health")
    if isinstance(health, dict):
        return health.get("Status") == "healthy"
    return True


def _resolve_host_backend_port(backend_cid: str) -> Optional[int]:
    info = _inspect_container(backend_cid)
    net = info.get("NetworkSettings") or {}
    ports = net.get("Ports") if isinstance(net, dict) else {}
    if isinstance(ports, dict):
        bindings = ports.get("8080/tcp") or []
        if isinstance(bindings, list) and bindings:
            hp = bindings[0].get("HostPort")
            if hp:
                return int(hp)
    return None


def _resolve_compose_network(cid: str) -> str:
    info = _inspect_container(cid)
    net = info.get("NetworkSettings") or {}
    networks = net.get("Networks") if isinstance(net, dict) else {}
    if isinstance(networks, dict) and networks:
        return next(iter(networks.keys()))
    raise RuntimeError(f"Could not determine Docker network for container {cid}")


def _extract_container_env(cid: str) -> Dict[str, str]:
    info = _inspect_container(cid)
    cfg = info.get("Config") or {}
    env_list = cfg.get("Env") if isinstance(cfg, dict) else []
    out: Dict[str, str] = {}
    if isinstance(env_list, list):
        for entry in env_list:
            if isinstance(entry, str) and "=" in entry:
                k, v = entry.split("=", 1)
                out[k] = v
    return out


def _wait_host_health(port: int, timeout_s: float = 30.0) -> Dict[str, object]:
    url = f"http://127.0.0.1:{port}/v1/health"
    deadline = time.monotonic() + timeout_s
    last_err: Optional[str] = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(1.0)
    raise RuntimeError(f"Host backend health check failed at {url}: {last_err}")


def _is_missing_or_placeholder(key: str, value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    if lowered.startswith(("change-me", "changeme")):
        return True
    if key in ("OMI_ENCRYPTION_SECRET", "OMI_AUTH_JWT_SECRET") and len(stripped) < 32:
        return True
    return False


def _read_dotenv(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def _ensure_ephemeral_secrets(compose_env: Dict[str, str]) -> None:
    dotenv_vals = _read_dotenv(REPO_ROOT / ".env")
    for key, nbytes in (
        ("OMI_ENCRYPTION_SECRET", 32),
        ("OMI_AUTH_JWT_SECRET", 32),
        ("POSTGRES_PASSWORD", 24),
        ("TYPESENSE_API_KEY", 24),
    ):
        effective = compose_env.get(key) or dotenv_vals.get(key) or ""
        if _is_missing_or_placeholder(key, effective):
            compose_env[key] = secrets.token_hex(nbytes)


def _detect_running_project(requested_project: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    candidates: List[str] = []
    if requested_project:
        candidates.append(requested_project)
    env_proj = os.getenv("COMPOSE_PROJECT_NAME", "").strip()
    if env_proj and env_proj not in candidates:
        candidates.append(env_proj)
    default_proj = REPO_ROOT.name.lower()
    if default_proj not in candidates:
        candidates.append(default_proj)

    for proj in candidates:
        cid = _get_service_container_id(proj, [MAIN_COMPOSE], "omi-backend")
        if cid and _container_is_healthy(cid):
            return proj, cid
    return None, None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run 6-proof end-to-end verification against omi-selfhost")
    parser.add_argument("--project", default=None, help="Docker Compose project name (defaults to COMPOSE_PROJECT_NAME)")
    parser.add_argument(
        "--llm-mode",
        choices=("auto", "mock", "configured"),
        default=os.getenv("OMI_VERIFY_LLM_MODE", "auto"),
        help="mock = start mock-llm overlay; configured = use .env LLM; auto = use running stack or clean mock stack",
    )
    parser.add_argument("--use-running", action="store_true", help="Attach to an already-running Compose stack")
    parser.add_argument("--keep-stack", action="store_true", help="Do not tear down a stack started by this script")
    parser.add_argument("--build", action="store_true", help="Pass --build to docker compose up")
    parser.add_argument("--proofs", default="1,2,3,4,5,6", help="Comma-separated proof numbers to run")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose proof debug logs")
    args = parser.parse_args(argv)

    started_stack = False
    compose_files: List[Path] = [MAIN_COMPOSE]
    project = args.project or os.getenv("COMPOSE_PROJECT_NAME", "").strip() or None
    if project:
        project = project.lower()
    backend_cid: Optional[str] = None

    if args.use_running or args.llm_mode == "auto":
        running_proj, running_cid = _detect_running_project(project)
        if running_proj and running_cid:
            project = running_proj
            backend_cid = running_cid
            print(f"Using running healthy Compose stack: project={project}", flush=True)
        elif args.use_running:
            print("ERROR: --use-running was specified, but no healthy omi-backend container was found.", file=sys.stderr)
            return 2

    compose_env = os.environ.copy()
    if backend_cid is None:
        started_stack = True
        if not project:
            project = f"omi-verify-{uuid.uuid4().hex[:6]}"
        compose_env["COMPOSE_PROJECT_NAME"] = project
        _ensure_ephemeral_secrets(compose_env)
        if args.llm_mode in ("auto", "mock"):
            compose_files.append(MOCK_LLM_COMPOSE)
        if "OMI_BACKEND_PORT" not in compose_env or not compose_env["OMI_BACKEND_PORT"].strip():
            port = _pick_free_port(8000)
            compose_env["OMI_BACKEND_PORT"] = str(port)
            compose_env.setdefault("OMI_PUBLIC_URL", f"http://localhost:{port}")

        if MOCK_LLM_COMPOSE in compose_files:
            _run(_compose_cmd(project, compose_files, ["build", "mock-llm"]), env=compose_env, check=True)
        up_args = ["up", "-d", "--wait"]
        if args.build:
            up_args.append("--build")
        mode_label = "mock-llm" if MOCK_LLM_COMPOSE in compose_files else "configured-llm"
        print(
            f"Starting clean Compose stack: project={project} mode={mode_label} port={compose_env.get('OMI_BACKEND_PORT', '8000')}",
            flush=True,
        )
        _run(_compose_cmd(project, compose_files, up_args), env=compose_env, check=True)
        backend_cid = _get_service_container_id(project, compose_files, "omi-backend")
        if not backend_cid:
            raise RuntimeError("omi-backend container not found after docker compose up --wait")

    assert project is not None and backend_cid is not None
    exit_code = 1
    try:
        host_port = _resolve_host_backend_port(backend_cid)
        if host_port is not None:
            health = _wait_host_health(host_port)
            print(f"Host health check OK at http://127.0.0.1:{host_port}/v1/health -> {health}", flush=True)

        scheduler_cid = _get_service_container_id(project, compose_files, "scheduler")
        if not scheduler_cid:
            raise RuntimeError(f"scheduler container not found in project {project}")

        network = _resolve_compose_network(backend_cid)
        sched_env = _extract_container_env(scheduler_cid)
        runner_env = os.environ.copy()

        # Pass runtime environment keys by name (-e KEY) so values never appear in argv or logs.
        forwarded_keys = [
            "OMI_ENV_STAGE",
            "OMI_AUTH_MODE",
            "OMI_AUTH_JWT_SECRET",
            "ENCRYPTION_SECRET",
            "FIRESTORE_EMULATOR_HOST",
            "FIREBASE_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "REDIS_DB_HOST",
            "REDIS_DB_PORT",
            "TYPESENSE_HOST",
            "TYPESENSE_HOST_PORT",
            "TYPESENSE_PROTOCOL",
            "TYPESENSE_API_KEY",
            "PINECONE_API_KEY",
            "PINECONE_INDEX_NAME",
            "PINECONE_CONTROLLER_HOST",
            "OPENAI_BASE_URL",
            "OPENAI_API_KEY",
            "OMI_LLM_GATEWAY_URL",
            "OMI_LLM_GATEWAY_FEATURE_MODE",
            "OMI_HARNESS_STATE_ROOT",
            "OMI_LOCAL_STORAGE_ROOT",
            "OMI_LOCAL_STORAGE_BASE_URL",
            "OMI_LOCAL_STORAGE_ABSOLUTE_NAMES",
            "OMI_LOCAL_ACCOUNT_STORAGE_PURGE",
            "MEMORY_ENABLED",
        ]
        docker_create_cmd = [
            "docker",
            "create",
            "--network",
            network,
            "--volumes-from",
            f"{scheduler_cid}:ro",
        ]
        for key in forwarded_keys:
            if key in sched_env:
                runner_env[key] = sched_env[key]
                docker_create_cmd.extend(["-e", key])

        docker_create_cmd.extend([
            "omi-selfhost-runtime:local",
            "python3",
            "/tmp/e2e/suite.py",
            "--proofs",
            args.proofs,
        ])
        if args.verbose:
            docker_create_cmd.append("--verbose")

        create_proc = _run(docker_create_cmd, env=runner_env, capture=True, check=True)
        runner_cid = create_proc.stdout.strip()
        try:
            _run(["docker", "cp", str(E2E_DIR), f"{runner_cid}:/tmp/e2e"], check=True)
            res = _run(["docker", "start", "-a", runner_cid], check=False)
            exit_code = res.returncode
        finally:
            _run(["docker", "rm", "-f", runner_cid], capture=True, check=False)
        return exit_code
    finally:
        if started_stack and not args.keep_stack:
            print(f"Tearing down Compose stack: project={project}", flush=True)
            _run(
                _compose_cmd(project, compose_files, ["down", "-v", "--remove-orphans"]),
                env=compose_env,
                check=False,
            )


if __name__ == "__main__":
    raise SystemExit(main())
