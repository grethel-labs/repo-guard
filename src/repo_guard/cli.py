"""The command line: ``repo-guard server``, ``repo-guard runner``, ``repo-guard version``."""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import logging
import os
import sys

from repo_guard import __version__

# Loaded when they are asked for: a runner does not need the web server.
PROGRAMS = {"server": "repo_guard.server.main", "runner": "repo_guard.runner.start"}
# Every IPv4 address: the server is reached from outside its container.
ANY_ADDRESS = str(ipaddress.IPv4Address(0))


def _environment(name: str, default: str = "") -> str:
    return os.environ.get(f"REPO_GUARD_{name}", default)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="repo-guard", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the version")

    server = commands.add_parser("server", help="run the server and the web app")
    server.add_argument("--data", default=_environment("DATA", "/data"), help="data directory")
    server.add_argument("--host", default=_environment("HOST", ANY_ADDRESS))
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
    runner.add_argument(
        "--nested",
        action="store_true",
        default=_environment("NESTED") == "yes",
        help="the runner is in an unprivileged container without subordinate IDs (OpsTend)",
    )
    runner.add_argument("--bubblewrap", default=_environment("BUBBLEWRAP", "bwrap"))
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
    for noisy in ("httpx", "httpcore"):  # one line for every question to the server
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if options.command == "version":
        print(__version__)
        return 0
    result: int = importlib.import_module(PROGRAMS[options.command]).run(options)
    return result


if __name__ == "__main__":
    sys.exit(main())
