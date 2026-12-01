"""The Runner's control plane: one Modal Cls for webhook and reconcile (not exported).

``Runner.create`` registers ``ControlPlane`` with ``@modal.concurrent``. Each container
builds its ``WebhookApp`` and ``Reconciler`` once, on enter. Modal cannot schedule a Cls
or one of its methods, so a scheduled Function, ``reconcile``, only spawns
``ControlPlane.reconcile``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import modal
from fastapi import FastAPI

from runner_modal.meta import CONTROL_PLANE_CLASS
from runner_modal.reconcile import Reconciler
from runner_modal.webhook import WebhookApp


class ControlPlane:
    """Mounted env only (KeyError if missing): ``RUNNER_MODAL_NAME``, ``GITHUB_TOKEN``,
    ``WEBHOOK_SECRET``."""

    @modal.enter()
    def connect(self) -> None:
        name = os.environ["RUNNER_MODAL_NAME"]
        token = os.environ["GITHUB_TOKEN"]
        self.webhook_app = WebhookApp(
            name, webhook_secret=os.environ["WEBHOOK_SECRET"], github_token=token
        )
        self.reconciler = Reconciler(name, github_token=token)

    @modal.asgi_app()
    def webhook(self) -> FastAPI:
        return self.webhook_app.fastapi

    @modal.method()
    def reconcile(self) -> list[int]:
        return self.reconciler.run(datetime.now(UTC))


def reconcile() -> None:
    """Scheduled entry: spawns ``ControlPlane.reconcile`` (App ``RUNNER_MODAL_APP``)."""
    control_plane = modal.Cls.from_name(
        os.environ["RUNNER_MODAL_APP"], CONTROL_PLANE_CLASS
    )
    control_plane().reconcile.spawn()
