"""Tests for runner_modal.reconcile — lost deliveries, completion guard, failures."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import modal
import pytest

from runner_modal.exceptions import AuthError
from runner_modal.meta import RunnerMeta
from runner_modal.reconcile import Reconciler
from runner_modal.runner import Runner

POOL_LABELS = ["self-hosted", "modal", "acme"]
REPO = "acme/api"
NOW = datetime(2026, 12, 1, 18, 35, tzinfo=UTC)


def stamp(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(job_id: int, run_id: int, minutes_ago: float, **fields: Any) -> dict[str, Any]:
    return {
        "id": job_id,
        "run_id": run_id,
        "status": "queued",
        "created_at": stamp(minutes_ago),
        "labels": [*POOL_LABELS, f"job-{run_id}-1-{job_id}"],
        **fields,
    }


def run(run_id: int, minutes_ago: float) -> dict[str, Any]:
    return {"id": run_id, "run_started_at": stamp(minutes_ago)}


def github(
    runs: dict[str, list[dict[str, Any]]], jobs: dict[int, list[dict[str, Any]]]
) -> httpx.MockTransport:
    """GitHub's Actions API paging every list two at a time; a status or run it
    lacks answers 502."""

    def page(request: httpx.Request, key: str, items: list[Any]) -> httpx.Response:
        n = int(request.url.params.get("page", "1"))
        headers = {}
        if len(items) > 2 * n:
            following = request.url.copy_set_param("page", str(n + 1))
            headers["Link"] = f'<{following}>; rel="next"'
        return httpx.Response(
            200, json={key: items[2 * (n - 1) : 2 * n]}, headers=headers
        )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer pat"
        parts = request.url.path.strip("/").split("/")
        if parts[-1] == "runs":
            status = request.url.params["status"]
            if status not in runs:
                return httpx.Response(502)
            return page(request, "workflow_runs", runs[status])
        assert request.url.params["filter"] == "latest"
        if int(parts[-2]) not in jobs:
            return httpx.Response(502)
        return page(request, "jobs", jobs[int(parts[-2])])

    return httpx.MockTransport(handler)


class Pool:
    """Modal stand-ins: live Sandbox names, recorded creates, completion records."""

    def __init__(self) -> None:
        self.sandboxes: set[str] = set()
        self.created: list[tuple[str, list[str]]] = []
        self.terminated: list[str] = []
        self.completed: set[int] = set()
        self.completes_on_create: set[int] = set()
        self.fail: dict[str, Exception] = {}

    def from_name(self, app_name: str, name: str, **_: Any) -> MagicMock:
        assert app_name == "acme-ci"
        if name in self.fail and isinstance(
            self.fail[name], modal.exception.InternalError
        ):
            raise self.fail[name]
        if name not in self.sandboxes:
            raise modal.exception.NotFoundError(name)
        return MagicMock()

    def create(self, runner: Runner, **kwargs: Any) -> MagicMock:
        assert kwargs["github_token"] == "pat" and kwargs["repository"] == REPO
        name = kwargs["name"]
        if name in self.fail:
            raise self.fail[name]
        self.created.append((name, kwargs["labels"]))
        self.sandboxes.add(name)
        self.completed |= self.completes_on_create
        handle = MagicMock()
        handle.terminate.side_effect = lambda: self.terminated.append(name)
        return handle

    def job_completed(self, repository: str, job_id: int) -> bool:
        return job_id in self.completed


@pytest.fixture
def pool() -> Iterator[Pool]:
    state = Pool()
    with (
        patch.object(Runner.Job, "from_name", side_effect=state.from_name),
        patch.object(Runner.Job, "create", side_effect=state.create),
        patch("runner_modal.webhook.modal.Dict.from_name", return_value=MagicMock()),
    ):
        yield state


def reconcile(pool: Pool, transport: httpx.MockTransport) -> list[int]:
    reconciler = Reconciler("acme", github_token="pat", transport=transport)
    reconciler.runner.meta = RunnerMeta(
        name="acme", labels=POOL_LABELS, repositories=[REPO], app_name="acme-ci"
    )
    reconciler.runner.hydrated = True
    reconciler.deliveries = MagicMock(job_completed=pool.job_completed)
    with patch.object(reconciler.runner, "job_app", return_value=MagicMock()):
        return reconciler.run(NOW)


def test_lost_delivery_gets_its_runner(
    pool: Pool, caplog: pytest.LogCaptureFixture
) -> None:
    # botika-io/forge, 2026-12-01: job 142881606604 got no runner; its siblings did.
    stranded = job(142881606604, 46714109484, 11.5)
    transport = github(
        {"queued": [], "in_progress": [run(46714109484, 12)]},
        {46714109484: [stranded]},
    )

    with caplog.at_level(logging.WARNING, logger="runner_modal.reconcile"):
        assert reconcile(pool, transport) == [142881606604]

    assert pool.created == [("job-142881606604", stranded["labels"])]
    assert "job_id=142881606604" in caplog.text


def test_jobs_the_webhook_handled_or_may_still_handle_are_left_alone(
    pool: Pool,
) -> None:
    pool.sandboxes.add("job-11")
    transport = github(
        {"queued": [run(1, 20), run(2, 1)], "in_progress": [run(3, 30)]},
        {
            1: [
                job(11, 1, 10),  # its Sandbox is up
                job(12, 1, 2),  # within the grace period
                job(13, 1, 10, labels=["ubuntu-latest"]),  # not admitted
                job(14, 1, 10, status="in_progress"),
            ],
            2: [job(21, 2, 10)],  # its run started within the grace period
            3: [job(31, 3, 25), job(32, 3, 6), job(33, 3, 9), job(34, 3, 1)],
        },
    )

    assert reconcile(pool, transport) == [31, 32, 33]


def test_cancelled_job_gets_no_runner_and_a_racing_one_is_terminated(
    pool: Pool,
) -> None:
    pool.completed = {81}
    pool.completes_on_create = {82}
    transport = github(
        {"queued": [], "in_progress": [run(8, 20)]},
        {8: [job(81, 8, 10), job(82, 8, 10)]},
    )

    assert reconcile(pool, transport) == []
    assert [name for name, _ in pool.created] == ["job-82"]
    assert pool.terminated == ["job-82"]


def test_one_failure_never_hides_the_rest(
    pool: Pool, caplog: pytest.LogCaptureFixture
) -> None:
    pool.fail = {
        "job-41": ValueError("generate-jitconfig: HTTP 422"),
        "job-42": modal.exception.AlreadyExistsError("job-42"),  # the webhook won
        "job-43": modal.exception.InternalError("lookup"),  # Sandbox lookup fails
    }
    transport = github(
        {"in_progress": [run(4, 20), run(5, 20)]},  # the queued listing answers 502
        {4: [job(41, 4, 10), job(42, 4, 10), job(43, 4, 10), job(44, 4, 10)]},
    )  # run 5's jobs answer 502

    with caplog.at_level(logging.WARNING, logger="runner_modal.reconcile"):
        assert reconcile(pool, transport) == [44]

    assert "job_id=41" in caplog.text and "HTTP 422" in caplog.text
    assert "job_id=43" in caplog.text
    assert "job_id=42" not in caplog.text
    assert "url=/repos/acme/api/actions/runs " in caplog.text
    assert "url=/repos/acme/api/actions/runs/5/jobs " in caplog.text


def test_run_listed_under_both_statuses_is_started_once(pool: Pool) -> None:
    transport = github(
        {"queued": [run(6, 20)], "in_progress": [run(6, 20)]}, {6: [job(61, 6, 10)]}
    )

    assert reconcile(pool, transport) == [61]


def test_requires_github_token() -> None:
    with pytest.raises(AuthError):
        Reconciler("acme", github_token="")
