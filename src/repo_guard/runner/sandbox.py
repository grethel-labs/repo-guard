"""One Podman container per check: no network, no capabilities, limits, a time-out."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

RELAY_PORT = 3128
MOUNT_DIR = "/.repo-guard"
WORKSPACE_DIR = "/workspace"
OUTPUT_TAIL_CHARS = 60_000
# Podman prints its own warnings to the stream that carries a command's output.
_QUIET = ("--log-level=error",)

OnOutput = Callable[[str], None]


@dataclass(frozen=True)
class Limits:
    memory_mb: int = 4096  # 0 leaves the limit out, for hosts that cannot set it
    cpus: float = 2.0
    pids: int = 2048
    pull_seconds: int = 900
    # The runner is in an unprivileged container itself (as in OpsTend): it has no
    # subordinate IDs and no cgroups to divide. The outer container's limits hold for
    # everything in it, and a process limit keeps one sandbox from using them all up.
    nested: bool = False


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None  # None: the command did not end by itself
    output: str  # the end of what it printed
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class SandboxError(Exception):
    """The sandbox itself could not be made. This is never the fault of the repository."""


def proxy_environment() -> dict[str, str]:
    """Tells the common package managers where the relay listens."""
    proxy = f"http://127.0.0.1:{RELAY_PORT}"
    java = f"-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort={RELAY_PORT} "
    java += f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={RELAY_PORT}"
    return {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
        "NO_PROXY": "",
        "no_proxy": "",
        "JAVA_TOOL_OPTIONS": java,
    }


class PodmanSandbox:
    """Starts a container whose first process is the relay, and runs commands in it."""

    def __init__(self, relay: Path, limits: Limits | None = None, podman: str = "podman") -> None:
        self._relay = relay.resolve()  # a relative path would be read as a volume name
        self._limits = limits or Limits()
        self._podman = podman
        self._name = ""

    async def start(self, image: str, workspace: Path, socket_dir: Path) -> None:
        """``socket_dir`` holds the proxy's socket; it is mounted read-only with the relay."""
        if not self._relay.is_file():
            raise SandboxError(f"the relay program is missing at {self._relay}")
        code, output = await self._run(
            [self._podman, *_QUIET, "pull", "--quiet", image], self._limits.pull_seconds
        )
        if code != 0:
            raise SandboxError(f"the image {image} could not be pulled: {_last_line(output)}")
        # A tag that moved leaves its old image behind without a name. It only takes space.
        await self._run([self._podman, *_QUIET, "image", "prune", "--force"], 120)
        name = f"rg-{secrets.token_hex(8)}"
        arguments = [
            self._podman,
            *_QUIET,
            "run",
            "--detach",
            "--rm",
            f"--name={name}",
            "--network=none",
            "--cap-drop=all",
            "--user=0:0",  # root without capabilities: it owns the workspace and nothing else
            "--security-opt=no-new-privileges",
            "--security-opt=label=disable",
            *self._limit_flags(),
            f"--volume={workspace.resolve()}:{WORKSPACE_DIR}:rw",
            f"--volume={socket_dir.resolve()}:{MOUNT_DIR}/run:ro",
            f"--volume={self._relay}:{MOUNT_DIR}/relay:ro",
            f"--workdir={WORKSPACE_DIR}",
            f"--entrypoint={MOUNT_DIR}/relay",
        ]
        arguments += [image, f"{MOUNT_DIR}/run/proxy.sock", str(RELAY_PORT)]
        code, output = await self._run(arguments, 120)
        if code != 0:
            raise SandboxError(f"the sandbox did not start: {_last_line(output)}")
        self._name = name

    def _limit_flags(self) -> list[str]:
        if self._limits.nested:
            pids = self._limits.pids
            return ["--cgroups=disabled", "--uts=host", f"--ulimit=nproc={pids}:{pids}"]
        flags = [f"--pids-limit={self._limits.pids}", f"--cpus={self._limits.cpus}"]
        if self._limits.memory_mb:
            flags.append(f"--memory={self._limits.memory_mb}m")
        return flags

    async def exec(
        self,
        command: str,
        timeout_seconds: int,
        environment: dict[str, str],
        on_output: OnOutput | None = None,
    ) -> CommandResult:
        """Runs one shell command in the container. A time-out stops the container."""
        if not self._name:
            raise SandboxError("the sandbox is not running")
        arguments = [self._podman, *_QUIET, "exec"]
        arguments += [f"--env={name}={value}" for name, value in environment.items()]
        arguments += [self._name, "sh", "-c", command]
        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        tail = _Tail(OUTPUT_TAIL_CHARS)

        async def read() -> None:
            assert process.stdout is not None
            while chunk := await process.stdout.read(8192):
                text = chunk.decode(errors="replace")
                tail.add(text)
                if on_output:
                    on_output(text)

        try:
            async with asyncio.timeout(timeout_seconds):
                await read()
                code = await process.wait()
        except TimeoutError:
            await self.stop()
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return CommandResult(None, tail.text(), timed_out=True)
        return CommandResult(code, tail.text())

    async def stop(self) -> None:
        if not self._name:
            return
        name, self._name = self._name, ""
        await self._run([self._podman, *_QUIET, "rm", "--force", "--time=0", name], 60)

    async def _run(self, arguments: list[str], timeout_seconds: int) -> tuple[int, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *arguments,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as error:
            raise SandboxError(f"{arguments[0]} could not be started: {error}") from error
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout_seconds)
        except TimeoutError:
            process.kill()
            await process.wait()
            return 124, f"no answer within {timeout_seconds} seconds"
        return process.returncode or 0, output.decode(errors="replace")


class _Tail:
    """Keeps the end of a stream of text."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._parts: list[str] = []
        self._size = 0

    def add(self, text: str) -> None:
        self._parts.append(text)
        self._size += len(text)
        while self._size - len(self._parts[0]) >= self._limit:
            self._size -= len(self._parts.pop(0))

    def text(self) -> str:
        return "".join(self._parts)[-self._limit :]


def _last_line(output: str) -> str:
    lines = [line for line in output.strip().splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no output"
