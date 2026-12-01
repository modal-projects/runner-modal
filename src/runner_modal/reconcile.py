"""Scheduled reconcile: runners for queued jobs whose delivery was lost (not exported).

GitHub never redelivers a ``workflow_job`` delivery that failed or timed out, and each
job's unique label means no other runner takes it: one lost delivery leaves the job
queued until GitHub's 24 h limit. On a schedule, ``Reconciler.run`` lists the queued
jobs of every admitted repository and starts the missing runners through the webhook's
own ``Runner.Job.create``, named ``job-<id>`` as the webhook names them, under the
webhook's completion guard.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import modal

from runner_modal.exceptions import AuthError
from runner_modal.runner import Runner
from runner_modal.webhook import DeliveryStore

#: Longer than a burst's job takes to get its runner through the webhook (measured on
#: botika-io/forge, 2026-12-01: at most 153 s over 1,418 jobs), so the reconcile never
#: races a delivery still in flight.
GRACE_SECONDS = 5 * 60
#: A 100-job page of a 130-job run came back 502 from GitHub (2026-12-01).
PAGE_SIZE = 50

log = logging.getLogger("runner_modal.reconcile")


def reconcile() -> None:
    """Modal scheduled entry — mounted env only (KeyError if missing)."""
    Reconciler(
        os.environ["RUNNER_MODAL_NAME"], github_token=os.environ["GITHUB_TOKEN"]
    ).run(datetime.now(UTC))


class Reconciler:
    """Starts the runners lost deliveries never started, for one named Runner."""

    def __init__(
        self,
        runner_name: str,
        *,
        github_token: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not github_token:
            raise AuthError("github_token is required")
        self.github_token = github_token
        self.runner = Runner.from_name(runner_name)
        self.deliveries = DeliveryStore(runner_name)
        self.transport = transport

    def run(self, now: datetime) -> list[int]:
        """Start a runner for each admitted job queued past ``GRACE_SECONDS`` with no
        job Sandbox. Returns the job IDs started. A failed listing or job is logged and
        skipped; the next run retries it.
        """
        self.runner.hydrate()
        domain = self.runner.meta.github_enterprise_domain
        started: list[int] = []
        with httpx.Client(
            base_url=f"https://{domain}/api/v3" if domain else "https://api.github.com",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.github_token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "runner-modal",
            },
            timeout=30.0,
            transport=self.transport,
        ) as github:
            for repository in self.runner.meta.repositories:
                for job in self.stale_jobs(github, repository, now):
                    if self.start(repository, job):
                        started.append(job["id"])
        return started

    def stale_jobs(
        self, github: httpx.Client, repository: str, now: datetime
    ) -> Iterator[dict[str, Any]]:
        """Jobs queued past the grace period, each once. A run holding a queued job is
        ``queued``, or ``in_progress`` once another of its jobs started; an attempt that
        started within the grace period holds no older job, so it is not listed."""
        grace = timedelta(seconds=GRACE_SECONDS)
        seen: set[int] = set()
        for status in ("queued", "in_progress"):
            runs = self.listing(
                github,
                f"/repos/{repository}/actions/runs",
                "workflow_runs",
                {"status": status},
            )
            for run in runs:
                started_at = datetime.fromisoformat(run["run_started_at"])
                if run["id"] in seen or now - started_at < grace:
                    continue
                seen.add(run["id"])
                jobs = self.listing(
                    github,
                    f"/repos/{repository}/actions/runs/{run['id']}/jobs",
                    "jobs",
                    {"filter": "latest"},
                )
                for job in jobs:
                    created_at = datetime.fromisoformat(job["created_at"])
                    if job["status"] == "queued" and now - created_at >= grace:
                        yield job

    def listing(
        self, github: httpx.Client, url: str, key: str, params: dict[str, str]
    ) -> list[dict[str, Any]]:
        """Every page of a GitHub list, or those before a failing page (logged)."""
        items: list[dict[str, Any]] = []
        try:
            response = github.get(url, params={**params, "per_page": str(PAGE_SIZE)})
            while True:
                response.raise_for_status()
                items.extend(response.json()[key])
                if "next" not in response.links:
                    return items
                response = github.get(response.links["next"]["url"])
        except httpx.HTTPError as e:
            log.warning(
                "reconcile listing_failed runner=%s url=%s detail=%s",
                self.runner.name,
                url,
                e,
            )
            return items

    def start(self, repository: str, job: dict[str, Any]) -> bool:
        """Start ``job``'s runner unless it is not admitted, completed, or has its
        Sandbox; True if started."""
        name = f"job-{job['id']}"
        try:
            if (
                self.runner.admit_reason(job["labels"], repository) is not None
                or self.deliveries.job_completed(repository, job["id"])
                or self.has_sandbox(name)
            ):
                return False
            created = Runner.Job.create(
                self.runner,
                app=self.runner.job_app(),
                repository=repository,
                labels=job["labels"],
                name=name,
                github_token=self.github_token,
            )
            if self.deliveries.job_completed(repository, job["id"]):
                created.terminate()
                return False
        except modal.exception.AlreadyExistsError:
            return False
        except Exception:
            log.exception(
                "reconcile start_failed runner=%s repo=%s job_id=%s",
                self.runner.name,
                repository,
                job["id"],
            )
            return False
        log.warning(
            "reconcile started runner=%s repo=%s job_id=%s run_id=%s queued_since=%s "
            "(its webhook delivery was lost)",
            self.runner.name,
            repository,
            job["id"],
            job["run_id"],
            job["created_at"],
        )
        return True

    def has_sandbox(self, name: str) -> bool:
        try:
            Runner.Job.from_name(
                self.runner.meta.app_name or "",
                name,
                environment_name=self.runner.environment_name,
                client=self.runner.client,
            )
        except (LookupError, modal.exception.NotFoundError):
            return False
        return True
