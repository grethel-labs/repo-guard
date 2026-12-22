"""Running Renovate, the program that finds updates and writes the pull requests.

Renovate is a separate program with its own licence (AGPL-3.0). repo-guard starts
it unchanged, gives it a configuration file and reads the report it writes.

It runs in the cage (``cage.py``): to renew a lock file it starts package managers on
the repository's files, and some of those evaluate what they read (a Gemfile is Ruby).
So it sees neither the runner's own keys nor the local network, and it only holds the
credential of the one connection it works for.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from repo_guard.runner.cage import Cage, CageError
from repo_guard.wire import GitCredential, RenovateBody

RENOVATE_SECONDS = 45 * 60

# What the image Renovate comes in says about itself, and nothing else of the runner's
# environment: Renovate gets the tools it was built with (RENOVATE_BINARY_SOURCE=global
# means "they are installed", otherwise it looks them up on github.com) and the setup
# that puts them on the path.
IMAGE_SETTINGS = (
    "RENOVATE_BINARY_SOURCE",
    "BASH_ENV",
    "ENV",
    "CONTAINERBASE",
    "CONTAINERBASE_ENV",
    "USER_NAME",
    "USER_ID",
    "PRIMARY_GROUP_ID",
    "USER_HOME",
    "LANG",
    "LC_ALL",
)


class RenovateError(Exception):
    """Renovate did not run to the end, or left no report."""


async def run_renovate(
    cage: Cage,
    command: Sequence[str],
    body: RenovateBody,
    credential: GitCredential,
    work: Path,
    *,
    ca_file: Path | None = None,
    on_output: Callable[[str], None] | None = None,
    seconds: int = RENOVATE_SECONDS,
) -> dict[str, Any]:
    """Runs Renovate once and returns its report.

    ``work`` is an empty directory that the command can read and write. The token is
    given in the environment, not in the configuration file.
    """
    work.mkdir(parents=True, exist_ok=True)
    report = work / "report.json"
    config = {**body.config, "reportPath": str(report)}
    config_file = work / "config.json"
    config_file.write_text(json.dumps(config))
    environment = {name: os.environ[name] for name in IMAGE_SETTINGS if name in os.environ}
    environment |= {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(work / "home"),
        "RENOVATE_CONFIG_FILE": str(config_file),
        "RENOVATE_BASE_DIR": str(work / "base"),
        "RENOVATE_TOKEN": credential.token,
        "LOG_LEVEL": "info",
    }
    if body.github_com_token:
        # Renovate reads release notes and tool versions from github.com; without a
        # token GitHub limits those requests. Both names are set: the older one is
        # what earlier Renovate versions read.
        environment["RENOVATE_GITHUB_COM_TOKEN"] = body.github_com_token
        environment["GITHUB_COM_TOKEN"] = body.github_com_token
    if ca_file:
        environment["NODE_EXTRA_CA_CERTS"] = str(ca_file)
        environment["GIT_SSL_CAINFO"] = str(ca_file)
    (work / "home").mkdir(exist_ok=True)
    try:
        outcome = await cage.run(
            command,
            work,
            environment,
            seconds=seconds,
            network_hosts=platform_hosts(body.config),
            on_output=on_output,
        )
    except CageError as error:
        raise RenovateError(str(error)) from error
    if not report.is_file():
        last = outcome.tail.strip()[-1500:]
        raise RenovateError(f"Renovate (exit {outcome.exit_code}) left no report: {last}")
    try:
        data = json.loads(report.read_text())
    except ValueError as error:
        raise RenovateError("Renovate's report is not JSON") from error
    if not isinstance(data, dict):
        raise RenovateError("Renovate's report is not an object")
    return data


def platform_hosts(config: dict[str, Any]) -> list[str]:
    """The platform's own address, which may be in the local network."""
    address = urlsplit(str(config.get("endpoint", "")))
    if not address.hostname:
        return []
    port = address.port or (80 if address.scheme == "http" else 443)
    return [f"{address.hostname}:{port}"]
