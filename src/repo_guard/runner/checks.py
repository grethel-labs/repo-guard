"""Running a repository's own install and test commands in the sandbox."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from repo_guard.domain import Checks, CheckState
from repo_guard.runner.proxy import DEFAULT_REGISTRY_HOSTS, AllowlistProxy
from repo_guard.runner.sandbox import CommandResult, OnOutput, SandboxError, proxy_environment


class Sandbox(Protocol):
    async def start(self, image: str, workspace: Path, socket_dir: Path) -> None: ...

    async def exec(
        self,
        command: str,
        timeout_seconds: int,
        environment: dict[str, str],
        on_output: OnOutput | None = None,
    ) -> CommandResult: ...

    async def stop(self) -> None: ...


@dataclass(frozen=True)
class CheckSettings:
    install_seconds: int = 900
    test_seconds: int = 1800
    registry_hosts: Sequence[str] = DEFAULT_REGISTRY_HOSTS


@dataclass(frozen=True)
class CheckResult:
    state: CheckState  # PASSED, FAILED or ERROR
    reason: str  # one line: what failed, or empty
    log: str  # the end of the output of the command that decided
    refused_hosts: tuple[str, ...] = ()

    def feedback(self) -> str:
        """What a fixer or a person needs to act on the result."""
        parts = [self.reason, self.log.strip()]
        if self.refused_hosts:
            hosts = ", ".join(dict.fromkeys(self.refused_hosts))
            parts.append(f"The sandbox refused connections to: {hosts}")
        return "\n\n".join(part for part in parts if part)


async def run_checks(
    checks: Checks,
    workspace: Path,
    scratch: Path,
    sandbox: Sandbox,
    *,
    settings: CheckSettings | None = None,
    on_output: OnOutput | None = None,
) -> CheckResult:
    """Installs with the registries reachable, then prepares and tests with no way out.

    The commands run on a copy of the workspace in ``scratch``, so nothing they write
    can end up in a commit. ``scratch`` must not exist; it is removed at the end.
    """
    settings = settings or CheckSettings()
    if not checks.test:
        return CheckResult(CheckState.ERROR, "no test command is set for this repository", "")
    tree, run_dir = scratch / "tree", scratch / "run"
    run_dir.mkdir(parents=True)
    await asyncio.to_thread(shutil.copytree, workspace, tree, symlinks=True)
    proxy = AllowlistProxy(
        run_dir / "proxy.sock", settings.registry_hosts, local_hosts=checks.extra_hosts
    )
    await proxy.start()
    try:
        await sandbox.start(checks.image, tree, run_dir)
        failure = await _phase(
            sandbox,
            "install",
            checks.install,
            seconds=settings.install_seconds,
            environment={"CI": "true", **proxy_environment()},
            on_output=on_output,
        )
        await proxy.stop()
        if failure is None:
            failure = await _phase(
                sandbox,
                "prepare",
                checks.prepare,
                seconds=settings.install_seconds,
                environment={"CI": "true"},
                on_output=on_output,
            )
        if failure is None:
            failure = await _phase(
                sandbox,
                "test",
                checks.test,
                seconds=settings.test_seconds,
                environment={"CI": "true"},
                on_output=on_output,
            )
    except SandboxError as error:
        return CheckResult(CheckState.ERROR, str(error), "", tuple(proxy.refused))
    finally:
        await sandbox.stop()
        await proxy.stop()
        await asyncio.to_thread(shutil.rmtree, scratch, ignore_errors=True)
    if failure is None:
        return CheckResult(CheckState.PASSED, "", "", tuple(proxy.refused))
    reason, log = failure
    return CheckResult(CheckState.FAILED, reason, log, tuple(proxy.refused))


async def _phase(
    sandbox: Sandbox,
    phase: str,
    commands: Sequence[str],
    *,
    seconds: int,
    environment: dict[str, str],
    on_output: OnOutput | None,
) -> tuple[str, str] | None:
    """Runs the commands in order. Returns (reason, log) for the first that fails."""
    for command in commands:
        if on_output:
            on_output(f"\n$ {command}\n")
        result = await sandbox.exec(command, seconds, environment, on_output)
        if result.timed_out:
            return f"{phase}: `{command}` did not end within {seconds} seconds", result.output
        if not result.ok:
            return f"{phase}: `{command}` ended with status {result.exit_code}", result.output
    return None
