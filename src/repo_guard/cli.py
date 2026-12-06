"""The command line: ``repo-guard server``, ``repo-guard runner``, ``repo-guard version``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

from repo_guard import __version__

log = logging.getLogger("repo_guard")
RUNNER_TOKEN_FILE = "runner.token"  # noqa: S105 - a file name
CA_FILE = "ca.pem"
LOCAL_RUNNER = "local"


def _environment(name: str, default: str = "") -> str:
    return os.environ.get(f"REPO_GUARD_{name}", default)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="repo-guard", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the version")

    server = commands.add_parser("server", help="run the server and the web app")
    server.add_argument("--data", default=_environment("DATA", "/data"), help="data directory")
    server.add_argument("--host", default=_environment("HOST", "0.0.0.0"))  # noqa: S104
    server.add_argument("--port", type=int, default=int(_environment("PORT", "8443")))
    server.add_argument(
        "--tls",
        default=_environment("TLS", "auto"),
        help='"auto" (own authority, the default), "off" (behind a proxy that does TLS), '
        'or "CERT:KEY" for files of your own',
    )
    server.add_argument(
        "--name",
        action="append",
        default=[name for name in _environment("NAMES").split(",") if name],
        help="a host name or address the certificate should carry (repeatable)",
    )
    server.add_argument(
        "--handover",
        default=_environment("HANDOVER"),
        help="directory shared with a local runner: gets its token and the authority's certificate",
    )

    runner = commands.add_parser("runner", help="run a runner that carries out jobs")
    runner.add_argument("--server", default=_environment("SERVER"), help="address of the server")
    runner.add_argument("--token-file", default=_environment("TOKEN_FILE"))
    runner.add_argument("--ca-file", default=_environment("CA_FILE"))
    runner.add_argument(
        "--handover",
        default=_environment("HANDOVER"),
        help="directory where a local server left the token and its authority's certificate",
    )
    runner.add_argument("--work", default=_environment("WORK", "/work"), help="scratch directory")
    runner.add_argument("--renovate", default=_environment("RENOVATE", "renovate"))
    runner.add_argument("--podman", default=_environment("PODMAN", "podman"))
    runner.add_argument(
        "--relay", default=_environment("RELAY", "/usr/local/libexec/repo-guard/relay")
    )
    runner.add_argument(
        "--sbom",
        default=_environment("SBOM", "syft"),
        help='the SBOM tool, or "none"; without one only direct dependencies are checked',
    )
    return parser


def main(arguments: list[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if options.command == "version":
        print(__version__)
        return 0
    if options.command == "server":
        return _server(options)
    return _runner(options)


def _server(options: argparse.Namespace) -> int:
    import uvicorn  # noqa: PLC0415 - a runner does not need the web server

    from repo_guard.secretbox import SecretBox, new_token, token_hash  # noqa: PLC0415
    from repo_guard.server.app import create_app  # noqa: PLC0415
    from repo_guard.server.state import AppState  # noqa: PLC0415
    from repo_guard.server.tls import ensure_certificate  # noqa: PLC0415
    from repo_guard.store import Store  # noqa: PLC0415

    data = Path(options.data)
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data / "repo-guard.db")
    state = AppState(store, SecretBox.from_file(data / "secret.key"))
    certificate_file: str | None = None
    key_file: str | None = None
    handover = Path(options.handover) if options.handover else None
    if options.tls == "auto":
        certificate, key, authority = ensure_certificate(data / "tls", tuple(options.name))
        certificate_file, key_file = str(certificate), str(key)
        if handover:
            handover.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(authority, handover / CA_FILE)
    elif options.tls != "off":
        certificate_file, _, key_file = options.tls.partition(":")
        if not (Path(certificate_file).is_file() and Path(key_file).is_file()):
            log.error('--tls needs "auto", "off" or CERT:KEY with two files that exist')
            return 2
    if handover:
        handover.mkdir(parents=True, exist_ok=True)
        token_file = handover / RUNNER_TOKEN_FILE
        known = {runner.name: runner.id for runner in store.runners()}
        if not token_file.is_file() or LOCAL_RUNNER not in known:
            if LOCAL_RUNNER in known:
                store.delete_runner(known[LOCAL_RUNNER])
            token = new_token("rgr")
            store.create_runner(LOCAL_RUNNER, token_hash(token))
            descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as file:
                file.write(token)
            log.info("registered the local runner; its token is in %s", token_file)
    if certificate_file is None:
        log.warning("TLS is off: put a proxy that does TLS in front of this server")
    uvicorn.run(
        create_app(state),
        host=options.host,
        port=options.port,
        log_level="warning",
        ssl_certfile=certificate_file,
        ssl_keyfile=key_file,
    )
    store.close()
    return 0


def _runner(options: argparse.Namespace) -> int:
    from repo_guard.runner.client import ServerClient  # noqa: PLC0415
    from repo_guard.runner.jobs import Tools  # noqa: PLC0415
    from repo_guard.runner.main import Runner  # noqa: PLC0415
    from repo_guard.runner.sandbox import PodmanSandbox  # noqa: PLC0415

    handover = Path(options.handover) if options.handover else None
    token_file = Path(options.token_file) if options.token_file else None
    ca_file = Path(options.ca_file) if options.ca_file else None
    if handover:
        token_file = token_file or handover / RUNNER_TOKEN_FILE
        if ca_file is None and options.server.startswith("https://"):
            ca_file = handover / CA_FILE
    if not options.server or token_file is None:
        log.error("a runner needs --server and --token-file (or --handover)")
        return 2
    for _ in range(60):
        if token_file.is_file() and (ca_file is None or ca_file.is_file()):
            break
        log.info("waiting for %s", token_file)
        time.sleep(2)
    else:
        log.error("%s did not appear", token_file)
        return 2
    relay = Path(options.relay)
    if not relay.is_file():
        log.error("the relay program is missing at %s", relay)
        return 2
    sbom = None if options.sbom == "none" else shlex.split(options.sbom)
    if sbom and shutil.which(sbom[0]) is None:
        log.warning("%s is not installed: only direct dependencies are checked", sbom[0])
        sbom = None
    client = ServerClient(
        options.server,
        token_file.read_text().strip(),
        ca_pem=ca_file.read_text() if ca_file else "",
    )
    tools = Tools(
        renovate=shlex.split(options.renovate),
        sandbox=lambda: PodmanSandbox(relay, podman=options.podman),
        sbom=sbom,
        model=client.model,
    )
    try:
        asyncio.run(Runner(client, Path(options.work), tools).run_forever())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
