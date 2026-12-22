"""The runner's loop: ask for a job, do it, hand in the result."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from repo_guard.runner.client import ServerClient, ServerError
from repo_guard.runner.jobs import Tools, clean, run_job
from repo_guard.wire import Completion, Order

log = logging.getLogger(__name__)

IDLE_SECONDS = 5.0
LOG_EVERY_SECONDS = 3.0
ALIVE_EVERY_SECONDS = 30.0
MAX_ERROR_CHARS = 2000


class _LogSender:
    """Collects a job's output and sends it in pieces; secrets are cut out first."""

    def __init__(self, client: ServerClient, job_id: int, secrets: Sequence[str]) -> None:
        self._client = client
        self._job_id = job_id
        self._secrets = [secret for secret in secrets if len(secret) >= 6]
        self._pending: list[str] = []
        self._silent = 0.0

    def add(self, text: str) -> None:
        self._pending.append(self.redact(text))

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    async def flush(self) -> None:
        text, self._pending = "".join(self._pending), []
        self._silent = 0.0 if text else self._silent + LOG_EVERY_SECONDS
        if not text and self._silent < ALIVE_EVERY_SECONDS:
            return
        self._silent = 0.0
        with contextlib.suppress(ServerError):
            await self._client.log(self._job_id, text)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(LOG_EVERY_SECONDS)
            await self.flush()


class Runner:
    def __init__(self, client: ServerClient, work: Path, tools: Tools) -> None:
        self._client = client
        self._work = work
        self._tools = tools

    async def run_forever(self) -> None:
        self._work.mkdir(parents=True, exist_ok=True)
        for leftover in self._work.glob("job-*"):
            await asyncio.to_thread(shutil.rmtree, leftover, ignore_errors=True)
        log.info("the runner is waiting for jobs")
        # Two at a time: everything in turn, and beside it the questions of pipelines,
        # which run no code and would otherwise wait for a scan or an agent to end.
        await asyncio.gather(self._lane(checks_only=False), self._lane(checks_only=True))

    async def _lane(self, *, checks_only: bool) -> None:
        while True:
            try:
                worked = await self.run_once(checks_only=checks_only)
            except ServerError as error:
                log.warning("%s", error)
                worked = False
            if not worked:
                await asyncio.sleep(IDLE_SECONDS)

    async def run_once(self, *, checks_only: bool = False) -> bool:
        """Takes one job if there is one. Returns whether it did."""
        order = await self._client.claim(checks_only=checks_only)
        if order is None:
            return False
        log.info("job %s: %s for %s", order.job_id, order.kind.value, order.repository.full_name)
        completion = await self._carry_out(order)
        log.info("job %s: %s", order.job_id, "done" if completion.ok else completion.error)
        await self._client.complete(order.job_id, completion)
        return True

    async def _carry_out(self, order: Order) -> Completion:
        work = self._work / f"job-{order.job_id}"
        await asyncio.to_thread(clean, work)
        work.mkdir(parents=True)
        secrets = [order.credential.token, str(order.body.get("github_com_token", ""))]
        sender = _LogSender(self._client, order.job_id, secrets)
        sending = asyncio.create_task(sender.run())
        try:
            result = await run_job(order, work, self._tools, sender.add)
        except Exception as error:
            # Whatever went wrong in a job is the job's result; the runner goes on.
            log.exception("job %s failed", order.job_id)
            text = sender.redact(f"{type(error).__name__}: {error}")[:MAX_ERROR_CHARS]
            return Completion(ok=False, error=text)
        finally:
            sending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sending
            await sender.flush()
            await asyncio.to_thread(clean, work)
        assert isinstance(result, BaseModel)
        return Completion(ok=True, result=result.model_dump(mode="json"))
