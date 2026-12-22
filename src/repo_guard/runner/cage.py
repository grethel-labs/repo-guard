"""A cage for programs of ours that read a foreign repository, such as Renovate.

The sandbox (``sandbox.py``) is for the repository's own code, in an image of its
choice. The cage is for tools of the runner's image that have to work on a checkout and
may start package managers there: they see the image's files read-only, one writable
folder, no other process of the runner, none of its keys, and no network but the proxy.

It is made by bubblewrap, which needs user namespaces and nothing else, so it works on a
host and inside a container alike.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from repo_guard.runner.proxy import AllowlistProxy
from repo_guard.runner.sandbox import RELAY_PORT, proxy_environment

TAIL_LINES = 40
SOCKET_DIR = str(Path("/", "tmp", "repo-guard-proxy"))  # in the cage's own, empty /tmp
RELAY = str(Path("/", "tmp", "repo-guard-relay"))


class CageError(Exception):
    """The cage could not be made, or its program did not end in time."""


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    tail: str  # the last lines the program printed


@dataclass(frozen=True)
class Cage:
    relay: Path
    bubblewrap: str = "bwrap"
    # Folders that hold keys or other jobs. They look empty from inside.
    hidden: Sequence[Path] = field(default=())

    async def check(self, folder: Path) -> None:
        """Makes a cage once, to find out at the start what would fail in every job."""
        if shutil.which(self.bubblewrap) is None:
            raise CageError(
                f"{self.bubblewrap} is not installed; the runner starts Renovate only inside it"
            )
        with tempfile.TemporaryDirectory(dir=folder, prefix="cage-") as name:
            outcome = await self.run(["true"], Path(name), {}, seconds=60, network_hosts=[])
        if outcome.exit_code != 0:
            raise CageError(f"no cage can be made here: {outcome.tail.strip()[-500:]}")

    def command(self, argv: Sequence[str], work: Path, socket: Path | None) -> list[str]:
        """``work`` is the one folder the program can write to, at the same path."""
        arguments = [
            self.bubblewrap,
            "--unshare-user",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-net",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            *("--tmpfs", str(Path("/", "tmp"))),
            "--tmpfs",  # the host's devices and network cards are nobody's business here
            "/sys",
        ]
        for path in self.hidden:
            if path.is_dir():
                arguments += ["--tmpfs", str(path.resolve())]
        folder = str(work.resolve())
        arguments += ["--bind", folder, folder, "--chdir", folder]
        if socket is None:
            return [*arguments, "--", *argv]
        # Mounted into the cage's own /tmp, whatever hides their usual places.
        arguments += ["--ro-bind", str(socket.parent.resolve()), SOCKET_DIR]
        arguments += ["--ro-bind", str(self.relay.resolve()), RELAY]
        # The relay returns once its port is open. It ends with the process namespace,
        # when the program does.
        script = '"$0" --background "$1" "$2" && shift 2 && exec "$@"'
        relay = [RELAY, f"{SOCKET_DIR}/{socket.name}", str(RELAY_PORT)]
        return [*arguments, "--", "/bin/sh", "-c", script, *relay, *argv]

    async def run(
        self,
        argv: Sequence[str],
        work: Path,
        environment: Mapping[str, str],
        *,
        seconds: float,
        network_hosts: Sequence[str] | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> Outcome:
        """Runs a program. ``network_hosts`` None means no network at all; otherwise every
        public host is reachable, and these ones wherever they are."""
        if network_hosts is None:
            command = self.command(argv, work, None)
            return await _run(command, environment, seconds, on_output)
        folder = work / "proxy"
        folder.mkdir()
        proxy = AllowlistProxy(folder / "s", (), local_hosts=network_hosts, any_public=True)
        await proxy.start()
        try:
            env = {**environment, **proxy_environment()}
            command = self.command(argv, work, folder / "s")
            outcome = await _run(command, env, seconds, on_output)
        finally:
            await proxy.stop()
        if proxy.refused and on_output:
            on_output(f"refused connections: {', '.join(dict.fromkeys(proxy.refused))}\n")
        return outcome


async def _run(
    command: Sequence[str],
    environment: Mapping[str, str],
    seconds: float,
    on_output: Callable[[str], None] | None,
) -> Outcome:
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            env=dict(environment),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=2**20,
        )
    except OSError as error:
        raise CageError(f"{command[0]} could not be started: {error}") from error
    assert process.stdout is not None
    output = process.stdout
    tail: list[str] = []

    async def read() -> None:
        while chunk := await output.read(8192):
            text = chunk.decode(errors="replace")
            tail[:] = "".join([*tail, text]).splitlines(keepends=True)[-TAIL_LINES:]
            if on_output:
                on_output(text)

    try:
        async with asyncio.timeout(seconds):
            await asyncio.gather(read(), process.wait())
    except TimeoutError as error:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise CageError(
            f"the program in the cage did not finish in {seconds / 60:.0f} minutes"
        ) from error
    return Outcome(process.returncode or 0, "".join(tail))
