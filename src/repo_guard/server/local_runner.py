"""The runner beside the server, as in an OpsTend application or the Compose example.

Both get the same token from their surroundings. The server registers it as the runner
named ``local``; a new token replaces the old one.

The runner learns the server's own authority over the network, without a shared folder:
the server answers with the authority's certificate and a proof, an HMAC of it under the
token. Only who knows the token can make that proof, so a runner that fetched it without
checking the certificate can still tell the real authority from another (see
``runner.client.fetch_authority``). quality-guard does it the same way.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from repo_guard.secretbox import token_hash
from repo_guard.store import Store
from repo_guard.wire import Authority

LOCAL_RUNNER = "local"
MIN_TOKEN_CHARS = 24

router = APIRouter(prefix="/runner/v1")


def register_local_runner(store: Store, token: str) -> None:
    """Makes ``token`` the token of the runner ``local``. Keeps the runner if it has it."""
    if len(token) < MIN_TOKEN_CHARS:
        raise ValueError(f"the runner's token needs at least {MIN_TOKEN_CHARS} characters")
    hashed = token_hash(token)
    found = store.runner_by_token(hashed)
    if found is not None and found.name == LOCAL_RUNNER:
        return
    for runner in store.runners():
        if runner.name == LOCAL_RUNNER:
            store.delete_runner(runner.id)
    store.create_runner(LOCAL_RUNNER, hashed)


@router.get("/authority")
async def authority(request: Request) -> Authority:
    """The authority and its proof; only on a server with a local runner's token and an
    authority of its own."""
    found: Authority | None = getattr(request.app.state, "authority", None)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no authority is handed to a runner here")
    return found
