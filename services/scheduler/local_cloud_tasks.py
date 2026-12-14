from __future__ import annotations

import heapq
import itertools
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import local_task_auth

logger = logging.getLogger("omi_selfhost.local_cloud_tasks")

DEDUPE_SECONDS = 3600
SERVED_QUEUE_ENVS = ("LISTEN_FINALIZATION_TASKS_QUEUE", "AUDIO_MERGE_TASKS_QUEUE")
BACKOFF_SECONDS = (10, 20, 40, 80, 160)
REQUEST_TIMEOUT_SECONDS = 1500


def served_queues() -> set[str]:
    project = os.getenv("SYNC_TASKS_PROJECT", "").strip()
    location = os.getenv("SYNC_TASKS_LOCATION", "").strip()
    if not (project and location):
        return set()
    return {
        LocalCloudTasks.queue_path(project, location, os.environ[env].strip())
        for env in SERVED_QUEUE_ENVS
        if os.getenv(env, "").strip()
    }


class LocalCloudTasks:
    """Loopback Cloud Tasks stand-in delivering only to http://127.0.0.1."""

    def __init__(self, secret: bytes) -> None:
        self._secret = secret
        self._heap: list[tuple[float, int, dict[str, Any]]] = []
        self._names: dict[str, float] = {}
        self._seq = itertools.count()
        self._cv = threading.Condition()
        threading.Thread(
            target=self._run,
            name="omi-selfhost-local-cloud-tasks",
            daemon=True,
        ).start()

    @staticmethod
    def queue_path(project: str, location: str, queue: str) -> str:
        return f"projects/{project}/locations/{location}/queues/{queue}"

    @staticmethod
    def task_path(project: str, location: str, queue: str, task: str) -> str:
        return f"projects/{project}/locations/{location}/queues/{queue}/tasks/{task}"

    def create_task(self, *, parent: str, task: Any, **_kwargs: Any) -> Any:
        from google.api_core.exceptions import AlreadyExists

        if parent not in served_queues():
            raise RuntimeError(
                f"local Cloud Tasks serves only {', '.join(SERVED_QUEUE_ENVS)}, not {parent}"
            )
        request = task.http_request
        url = str(request.url)
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.username or parts.password:
            raise RuntimeError("local Cloud Tasks delivers only to http://127.0.0.1")

        name = str(task.name)
        at = task.schedule_time.timestamp() if task.schedule_time else time.time()
        item = {
            "name": name,
            "url": url,
            "body": bytes(request.body),
            "audience": request.oidc_token.audience,
            "identity": request.oidc_token.service_account_email,
            "attempt": 0,
        }
        with self._cv:
            now = time.time()
            for old in [n for n, t in self._names.items() if t < now - DEDUPE_SECONDS]:
                del self._names[old]
            if name in self._names:
                raise AlreadyExists(f"task {name} already exists")
            self._names[name] = max(now, at)
            heapq.heappush(self._heap, (at, next(self._seq), item))
            self._cv.notify()
        return task

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._heap or self._heap[0][0] > time.time():
                    timeout = None if not self._heap else max(0.05, self._heap[0][0] - time.time())
                    self._cv.wait(timeout=timeout)
                _, _, item = heapq.heappop(self._heap)
            self._deliver(item)

    def _deliver(self, item: dict[str, Any]) -> None:
        token = local_task_auth.mint(self._secret, item["audience"], item["identity"], ttl=600)
        queue_name = item["name"].split("/queues/", 1)[-1].split("/", 1)[0]
        task_id = item["name"].rsplit("/", 1)[-1]
        req = urllib.request.Request(
            item["url"],
            data=item["body"],
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "X-CloudTasks-TaskName": task_id,
                "X-CloudTasks-TaskRetryCount": str(item["attempt"]),
                "X-CloudTasks-QueueName": queue_name,
            },
        )
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                status, body = resp.status, resp.read(400)
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read(400)
        except Exception as exc:
            status, body = 0, type(exc).__name__.encode("utf-8")

        try:
            outcome = json.loads(body or b"{}").get("status")
        except Exception:
            outcome = None

        logger.info(
            "event=local_cloud_task task=%s attempt=%s http=%s status=%s seconds=%.1f",
            task_id,
            item["attempt"],
            status,
            outcome,
            time.time() - started,
        )
        if 200 <= status < 300:
            return

        max_attempts = int(os.getenv("LISTEN_FINALIZATION_TASKS_MAX_ATTEMPTS", "5"))
        item["attempt"] += 1
        if item["attempt"] >= max_attempts:
            logger.warning("event=local_cloud_task task=%s outcome=attempts_exhausted", task_id)
            return

        backoff = BACKOFF_SECONDS[min(item["attempt"] - 1, len(BACKOFF_SECONDS) - 1)]
        at = time.time() + backoff
        with self._cv:
            self._names[item["name"]] = at
            heapq.heappush(self._heap, (at, next(self._seq), item))
            self._cv.notify()


def install() -> bool:
    secret = local_task_auth.load_secret()
    if secret is None:
        return False
    import utils.cloud_tasks as cloud_tasks

    cloud_tasks._tasks_client = LocalCloudTasks(secret)
    return True
