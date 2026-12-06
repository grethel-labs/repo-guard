"""What a runner does for each kind of job."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo_guard.agents.coder import CoderTask, run_coder
from repo_guard.agents.workspace import Workspace, anything, only_tests
from repo_guard.ai.chat import ChatModel
from repo_guard.domain import AgentRole, CheckState, JobKind, UpdateKind, Upgrade
from repo_guard.engine.config import AGENT_EMAIL, AGENT_NAME
from repo_guard.policy import has_pipeline
from repo_guard.runner.checks import CheckResult, CheckSettings, Sandbox, run_checks
from repo_guard.runner.detect import detect_checks
from repo_guard.runner.git import Git
from repo_guard.runner.proxy import DEFAULT_REGISTRY_HOSTS
from repo_guard.runner.renovate import run_renovate
from repo_guard.wire import (
    AgentBody,
    AgentResult,
    CheckOutcome,
    ChecksSpec,
    Order,
    RenovateBody,
    RevertBody,
    RevertResult,
    ScanResult,
    UpdateResult,
    VerifyBody,
    VerifyResult,
)

SBOM_SECONDS = 600
MAX_LOG_CHARS = 20_000
NO_CHECKS = (
    "no test command is known for this repository: none is set and none could be "
    "guessed from its files"
)


@dataclass(frozen=True)
class Tools:
    """What a runner has at hand, the same for every job."""

    renovate: Sequence[str]
    sandbox: Callable[[], Sandbox]
    sbom: Sequence[str] | None  # the command of an SBOM tool that prints CycloneDX, or None
    model: Callable[[int], ChatModel]


async def run_job(order: Order, work: Path, tools: Tools, log: Callable[[str], None]) -> Any:
    """Carries out one job in the empty directory ``work``. Returns the result to send."""
    job = _Job(order, work, tools, log)
    handlers = {
        JobKind.SCAN: job.scan,
        JobKind.UPDATE: job.update,
        JobKind.VERIFY: job.verify,
        JobKind.AGENT: job.agent,
        JobKind.REVERT: job.revert,
    }
    return await handlers[order.kind]()


class _Job:
    def __init__(self, order: Order, work: Path, tools: Tools, log: Callable[[str], None]) -> None:
        self._order = order
        self._work = work
        self._tools = tools
        self._log = log
        self._ca_file: Path | None = None
        if order.repository.ca_pem:
            self._ca_file = work / "platform-ca.pem"
            self._ca_file.write_text(order.repository.ca_pem)
        self._scratch = 0

    def _git(self) -> Git:
        return Git(
            self._work / "git",
            self._work / "tree",
            self._order.repository.clone_url,
            self._order.credential,
            ca_file=self._ca_file,
            home=self._work / "git-home",
        )

    async def _renovate(self) -> dict[str, Any]:
        body = RenovateBody.model_validate(self._order.body)
        return await run_renovate(
            self._tools.renovate,
            body,
            self._order.credential,
            self._work / "renovate",
            ca_file=self._ca_file,
            on_output=self._log,
        )

    async def scan(self) -> ScanResult:
        git = self._git()
        await git.checkout(self._order.repository.default_branch)
        files = await git.files()
        sbom, note = await self._sbom(git.tree)
        self._log(f"{len(files)} files in the default branch\n")
        report = await self._renovate()
        return ScanResult(report=report, sbom=sbom, has_ci=has_pipeline(files), note=note)

    async def _sbom(self, tree: Path) -> tuple[dict[str, Any] | None, str]:
        """An inventory of everything installed by lock files, when an SBOM tool is there."""
        missing = "no SBOM tool on this runner: only direct dependencies are checked"
        if not self._tools.sbom:
            return None, missing
        try:
            process = await asyncio.create_subprocess_exec(
                *self._tools.sbom,
                f"dir:{tree}",
                "-o",
                "cyclonedx-json",
                "-q",
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "SYFT_CHECK_FOR_APP_UPDATE": "false"},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output, errors = await asyncio.wait_for(process.communicate(), SBOM_SECONDS)
        except (OSError, TimeoutError) as error:
            return None, f"the SBOM tool did not run: {error}"
        if process.returncode != 0:
            return None, f"the SBOM tool failed: {errors.decode(errors='replace')[-300:]}"
        try:
            data = json.loads(output)
        except ValueError:
            return None, "the SBOM tool printed something that is not JSON"
        return (data, "") if isinstance(data, dict) else (None, "the SBOM is not an object")

    async def update(self) -> UpdateResult:
        return UpdateResult(report=await self._renovate())

    async def verify(self) -> VerifyResult:
        body = VerifyBody.model_validate(self._order.body)
        git = self._git()
        head = await git.checkout(body.branch)
        if head != body.sha:
            return VerifyResult(sha=head)
        result = await self._check(git.tree, await git.files(), body.checks)
        return VerifyResult(sha=head, check=_outcome(result))

    async def _check(self, tree: Path, files: list[str], spec: ChecksSpec | None) -> CheckResult:
        checks = spec.to_checks() if spec else None
        if checks is None:
            root = {name for name in files if "/" not in name}
            checks = detect_checks(root, lambda name: (tree / name).read_text(errors="replace"))
        if checks is None:
            return CheckResult(CheckState.ERROR, NO_CHECKS, "")
        self._scratch += 1
        self._log(f"own tests in {checks.image}: {'; '.join(checks.install + checks.test)}\n")
        hosts = (*DEFAULT_REGISTRY_HOSTS, *self._order.registry_hosts)
        return await run_checks(
            checks,
            tree,
            self._work / f"scratch-{self._scratch}",
            self._tools.sandbox(),
            settings=CheckSettings(registry_hosts=hosts),
            on_output=self._log,
        )

    async def agent(self) -> AgentResult:
        body = AgentBody.model_validate(self._order.body)
        git = self._git()
        head = await git.checkout(body.branch)
        if head != body.sha:
            return AgentResult(sha=head)
        files = await git.files()
        tester = body.role is AgentRole.TESTER
        workspace = Workspace(git.tree, only_tests if tester else anything)
        last: list[CheckResult] = []

        async def check() -> str:
            last[:] = [await self._check(git.tree, files, body.checks)]
            return "passed" if last[0].state is CheckState.PASSED else last[0].feedback()

        task = CoderTask(
            self._order.repository.full_name,
            body.title,
            [_upgrade(item) for item in body.upgrades],
            body.changed_files,
            cause=body.cause,
            feedback=body.feedback,
        )
        run = await run_coder(
            body.role,
            self._tools.model(self._order.job_id),
            workspace,
            task,
            run_checks=check,
            on_event=lambda text: self._log(f"{body.role.value}: {text}\n"),
        )
        if not run.finished:
            # Half-done work is not pushed; a person sees that the agent ran out of steps.
            return AgentResult(sha=head, finished=False, summary=run.summary)
        final = await self._check(git.tree, files, body.checks)
        written = sorted(workspace.written | workspace.deleted)
        names = ", ".join(sorted({item.name for item in task.upgrades})) or "dependencies"
        subject = f"test: cover the update of {names}" if tester else f"fix: adapt to {names}"
        message = f"{subject}\n\n{run.summary[:2000]}\n\nWritten by a repo-guard agent."
        new_sha = ""
        if await git.commit(written, message, name=AGENT_NAME, email=AGENT_EMAIL):
            if not await git.push(body.branch):
                self._log("the branch moved while the agent worked; nothing was pushed\n")
                return AgentResult(sha="")
            new_sha = await git.head()
            self._log(f"pushed {new_sha[:10]} with {len(written)} files\n")
        return AgentResult(
            sha=head,
            new_sha=new_sha,
            summary=run.summary,
            written=written if new_sha else [],
            check=_outcome(final),
        )

    async def revert(self) -> RevertResult:
        body = RevertBody.model_validate(self._order.body)
        git = self._git()
        await git.checkout(self._order.repository.default_branch)
        await git.revert(body.merge_sha, name=AGENT_NAME, email=AGENT_EMAIL)
        if not await git.push(body.branch):
            return RevertResult(pushed=False, message="a branch for the revert exists already")
        return RevertResult(pushed=True)


def _outcome(result: CheckResult) -> CheckOutcome:
    return CheckOutcome(
        state=result.state,
        reason=result.reason,
        log=result.log[-MAX_LOG_CHARS:],
        refused_hosts=list(dict.fromkeys(result.refused_hosts)),
    )


def _upgrade(item: dict[str, Any]) -> Upgrade:
    try:
        kind = UpdateKind(item.get("kind", ""))
    except ValueError:
        kind = UpdateKind.OTHER
    return Upgrade(
        name=str(item.get("name", "")),
        datasource=str(item.get("datasource", "")),
        current=str(item.get("current", "")),
        new=str(item.get("new", "")),
        kind=kind,
        package_file=str(item.get("package_file", "")),
    )


def clean(work: Path) -> None:
    shutil.rmtree(work, ignore_errors=True)
