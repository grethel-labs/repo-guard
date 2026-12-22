"""Starting a runner: its token, the server's authority, its tools."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import shlex
import shutil
import time
from pathlib import Path

from repo_guard.runner.cage import Cage, CageError
from repo_guard.runner.client import ProofError, ServerClient, ServerError, fetch_authority
from repo_guard.runner.jobs import Tools
from repo_guard.runner.main import Runner
from repo_guard.runner.sandbox import Limits, PodmanSandbox
from repo_guard.wire import CA_FILE, LOCAL_RUNNER_FILE

log = logging.getLogger("repo_guard")
WAIT_TRIES = 60
WAIT_SECONDS = 2.0
_PR_CAP_AMBIENT = 47  # linux/prctl.h
_PR_CAP_AMBIENT_CLEAR_ALL = 4
NESTED_STORAGE = "/etc/containers/storage-nested.conf"


class _StartError(Exception):
    """The runner cannot start; the text says what to do."""


def run(options: argparse.Namespace) -> int:
    try:
        client, tools = _prepare(options)
    except (_StartError, CageError) as error:
        log.error("%s", error)
        return 2
    try:
        asyncio.run(Runner(client, Path(options.work), tools).run_forever())
    except KeyboardInterrupt:
        return 0
    return 0


def _prepare(options: argparse.Namespace) -> tuple[ServerClient, Tools]:
    if not options.server:
        raise _StartError("a runner needs --server")
    _shed_capabilities()
    if options.nested and Path(NESTED_STORAGE).is_file():
        os.environ.setdefault("CONTAINERS_STORAGE_CONF", NESTED_STORAGE)
    token, ca_pem = _identity(options)
    relay = Path(options.relay)
    if not relay.is_file():
        raise _StartError(f"the relay program is missing at {relay}")
    sbom = None if options.sbom == "none" else shlex.split(options.sbom)
    if sbom and shutil.which(sbom[0]) is None:
        log.warning("%s is not installed: only direct dependencies are checked", sbom[0])
        sbom = None
    hidden = [Path(options.work), Path.home()]
    if options.handover:
        hidden.append(Path(options.handover))
    if options.token_file:
        hidden.append(Path(options.token_file).parent)
    cage = Cage(relay, options.bubblewrap, hidden)
    work = Path(options.work)
    work.mkdir(parents=True, exist_ok=True)
    asyncio.run(cage.check(work))
    client = ServerClient(options.server, token, ca_pem=ca_pem)
    limits = Limits(nested=options.nested)
    tools = Tools(
        renovate=shlex.split(options.renovate),
        cage=cage,
        sandbox=lambda: PodmanSandbox(relay, limits, podman=options.podman),
        sbom=sbom,
        model=client.model,
    )
    return client, tools


def _shed_capabilities() -> None:
    """A container may pass capabilities on to every program started in it. The runner
    needs none, and neither does what it starts."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0) != 0:
        raise _StartError(f"capabilities could not be given up: {os.strerror(ctypes.get_errno())}")


def _identity(options: argparse.Namespace) -> tuple[str, str]:
    """The runner's token and the authority it trusts ("": the system's own)."""
    # Taken out of the environment, so that no program the runner starts can inherit it.
    token = os.environ.pop("REPO_GUARD_RUNNER_TOKEN", "").strip()
    if token:
        if options.ca_file:
            return token, Path(options.ca_file).read_text()
        if not options.server.startswith("https://"):
            return token, ""
        return token, _authority(options.server, token)
    token_file = Path(options.token_file) if options.token_file else None
    ca_file = Path(options.ca_file) if options.ca_file else None
    if options.handover:
        token_file = token_file or Path(options.handover) / LOCAL_RUNNER_FILE
        if ca_file is None and options.server.startswith("https://"):
            ca_file = Path(options.handover) / CA_FILE
    if token_file is None:
        raise _StartError(
            "a runner needs its token: REPO_GUARD_RUNNER_TOKEN, --token-file or --handover"
        )
    for _ in range(WAIT_TRIES):
        if token_file.is_file() and (ca_file is None or ca_file.is_file()):
            return token_file.read_text().strip(), ca_file.read_text() if ca_file else ""
        log.info("waiting for %s", token_file)
        time.sleep(WAIT_SECONDS)
    raise _StartError(f"{token_file} did not appear")


def _authority(server: str, token: str) -> str:
    last = ""
    for _ in range(WAIT_TRIES):
        try:
            return fetch_authority(server, token)
        except ProofError as error:
            raise _StartError(str(error)) from error
        except ServerError as error:
            last = str(error)
            log.info("waiting for the server: %s", last)
            time.sleep(WAIT_SECONDS)
    raise _StartError(f"the server handed out no authority: {last}")
