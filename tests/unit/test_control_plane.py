"""Tests for runner_modal.control_plane — the Cls, the schedule, one runner per job."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import modal
import pytest
from fastapi.responses import JSONResponse

from runner_modal.control_plane import ControlPlane, reconcile
from runner_modal.meta import RunnerMeta
from runner_modal.reconcile import Reconciler
from runner_modal.runner import Runner
from runner_modal.webhook import WebhookApp

POOL_LABELS = ["self-hosted", "modal", "acme"]
REPO = "acme/api"
HOOK = "hook"


class MemoryDict:
    """In-memory ``modal.Dict``, shared by the webhook and the reconcile."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        return self.data.get(key)

    def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        with self.lock:
            if skip_if_exists and key in self.data:
                return False
            self.data[key] = value
            return True

    def __setitem__(self, key: str, value: Any) -> None:
        self.data[key] = value

    def __delitem__(self, key: str) -> None:
        del self.data[key]


class Sandboxes:
    """Modal's Sandbox names: unique among running Sandboxes, so a second create of a
    name raises ``AlreadyExistsError``. Creates are slow, to widen every race."""

    def __init__(self) -> None:
        self.live: dict[str, MagicMock] = {}
        self.lock = threading.Lock()

    def create(self, runner: Runner, **kwargs: Any) -> MagicMock:
        time.sleep(0.02)
        with self.lock:
            if kwargs["name"] in self.live:
                raise modal.exception.AlreadyExistsError(kwargs["name"])
            job = MagicMock(object_id=f"sb-{len(self.live)}")
            self.live[kwargs["name"]] = job
            return job

    def from_name(self, app_name: str, name: str, **_: Any) -> MagicMock:
        with self.lock:
            if name not in self.live:
                raise modal.exception.NotFoundError(name)
            return self.live[name]


@pytest.fixture
def runner() -> Iterator[Runner]:
    handle = Runner.from_name("acme", labels=POOL_LABELS, repositories=[REPO])
    handle.meta = RunnerMeta(
        name="acme", labels=POOL_LABELS, repositories=[REPO], app_name="acme-ci"
    )
    handle.hydrated = True
    with (
        patch.object(Runner, "from_name", return_value=handle),
        patch.object(handle, "job_app", return_value=MagicMock()),
    ):
        yield handle


def delivery(job_id: int, delivery_id: str) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(
        {
            "action": "queued",
            "workflow_job": {"id": job_id, "run_id": 1, "labels": POOL_LABELS},
            "repository": {"full_name": REPO},
        }
    ).encode()
    return body, {
        "X-GitHub-Event": "workflow_job",
        "X-GitHub-Delivery": delivery_id,
        "X-Hub-Signature-256": "sha256="
        + hmac.new(HOOK.encode(), body, hashlib.sha256).hexdigest(),
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize("attempt", range(10))
def test_webhook_deliveries_and_reconcile_racing_start_one_runner(
    runner: Runner, attempt: int
) -> None:
    sandboxes = Sandboxes()
    store = MemoryDict()
    with (
        patch("runner_modal.webhook.modal.Dict.from_name", return_value=store),
        patch.object(Runner.Job, "create", side_effect=sandboxes.create),
        patch.object(Runner.Job, "from_name", side_effect=sandboxes.from_name),
    ):
        webhook = WebhookApp("acme", webhook_secret=HOOK, github_token="pat")
        reconciler = Reconciler("acme", github_token="pat")
        job = {
            "id": 7,
            "run_id": 1,
            "labels": POOL_LABELS,
            "created_at": "2026-12-01T18:30:00Z",
        }
        start = threading.Barrier(5)
        answers: list[Any] = []
        started: list[bool] = []

        def deliver(delivery_id: str) -> None:
            start.wait()
            answers.append(webhook.process_webhook(*delivery(7, delivery_id)))

        def recover() -> None:
            start.wait()
            started.append(reconciler.start(REPO, job))

        threads = [
            threading.Thread(target=deliver, args=(d,)) for d in ("d1", "d2", "d3")
        ] + [threading.Thread(target=recover) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert list(sandboxes.live) == ["job-7"]
    object_id = sandboxes.live["job-7"].object_id
    assert all(isinstance(a, JSONResponse) for a in answers)
    assert {json.loads(bytes(a.body))["object_id"] for a in answers} == {object_id}
    assert started.count(True) <= 1


def test_enter_builds_webhook_and_reconciler_from_mounted_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUNNER_MODAL_NAME", "acme")
    monkeypatch.setenv("GITHUB_TOKEN", "pat")
    monkeypatch.setenv("WEBHOOK_SECRET", HOOK)
    plane = ControlPlane()
    with patch("runner_modal.webhook.modal.Dict.from_name", return_value=MemoryDict()):
        plane.connect()

    assert plane.webhook() is plane.webhook_app.fastapi
    assert plane.webhook_app.webhook_secret == HOOK
    assert plane.reconciler.github_token == "pat"
    with patch.object(plane.reconciler, "run", return_value=[7]) as run:
        assert plane.reconcile() == [7]
    assert datetime.now(UTC) - run.call_args.args[0] < timedelta(seconds=5)


def test_enter_requires_mounted_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNNER_MODAL_NAME", raising=False)
    plane = ControlPlane()
    with pytest.raises(KeyError):
        plane.connect()


def test_schedule_spawns_reconcile_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUNNER_MODAL_APP", "acme-ci")
    with patch("runner_modal.control_plane.modal.Cls.from_name") as lookup:
        reconcile()

    lookup.assert_called_once_with("acme-ci", "ControlPlane")
    method = lookup.return_value.return_value.reconcile
    method.spawn.assert_called_once_with()
    method.remote.assert_not_called()
