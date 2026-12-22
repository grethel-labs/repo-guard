"""Starting the server: data, keys, certificate, the runner beside it."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
from pathlib import Path

import uvicorn

from repo_guard.secretbox import SecretBox, new_token, write_private
from repo_guard.server.app import create_app
from repo_guard.server.local_runner import register_local_runner
from repo_guard.server.setup_code import SetupCode
from repo_guard.server.state import AppState
from repo_guard.server.surroundings import read_surroundings
from repo_guard.server.tls import ensure_certificate
from repo_guard.store import Store
from repo_guard.wire import CA_FILE, LOCAL_RUNNER_FILE, Authority, authority_proof

log = logging.getLogger("repo_guard")


def run(options: argparse.Namespace) -> int:
    data = Path(options.data)
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data / "repo-guard.db")
    state = AppState(
        store,
        SecretBox.from_file(data / "secret.key"),
        surroundings=read_surroundings(os.environ),
    )
    certificate_file: str | None = None
    key_file: str | None = None
    ca_pem = ""
    if options.tls == "auto":
        certificate, key, authority_file = ensure_certificate(data / "tls", tuple(options.name))
        certificate_file, key_file = str(certificate), str(key)
        ca_pem = authority_file.read_text()
        if options.handover:
            Path(options.handover).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(authority_file, Path(options.handover) / CA_FILE)
    elif options.tls == "off":
        log.warning("TLS is off: put a proxy that does TLS in front of this server")
    else:
        certificate_file, _, key_file = options.tls.partition(":")
        if not (Path(certificate_file).is_file() and Path(key_file).is_file()):
            log.error('--tls needs "auto", "off" or CERT:KEY with two files that exist')
            return 2
    try:
        token = _local_runner_token(options)
        if token:
            register_local_runner(store, token)
    except ValueError as error:
        log.error("%s", error)
        return 2
    setup = SetupCode(data)
    if store.user_count() == 0:
        setup.ensure()
        log.info("the first account needs the setup code in %s", setup.path)
    authority = None
    if token and ca_pem:
        authority = Authority(ca_pem=ca_pem, proof=authority_proof(token, ca_pem))
    uvicorn.run(
        create_app(state, setup_code=setup, authority=authority),
        host=options.host,
        port=options.port,
        log_level="warning",
        ssl_certfile=certificate_file,
        ssl_keyfile=key_file,
    )
    store.close()
    return 0


def _local_runner_token(options: argparse.Namespace) -> str:
    """The token shared with the runner beside this server, or "" when there is none."""
    given = os.environ.get("REPO_GUARD_RUNNER_TOKEN", "").strip()
    if given or not options.handover:
        return given
    folder = Path(options.handover)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / LOCAL_RUNNER_FILE
    if not file.is_file():
        write_private(file, new_token("rgr"))
        log.info("made a token for the local runner in %s", file)
    return file.read_text().strip()
