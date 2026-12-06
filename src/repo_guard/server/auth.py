"""Who may call the server: a person with a session, a script with a token, a runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fastapi import HTTPException, Request, status

from repo_guard.clock import Clock
from repo_guard.secretbox import token_hash
from repo_guard.store import Runner, Store

SESSION_COOKIE = "rg_session"
SESSION_LIFETIME = timedelta(days=14)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "repo-guard"
MIN_PASSWORD_LENGTH = 10
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=1)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


async def require_caller(request: Request) -> str:
    """A signed-in person or an API token. Returns a name for the record."""
    store: Store = request.app.state.app.store
    token = _bearer(request)
    if token:
        if store.api_token_exists(token_hash(token)):
            return "api token"
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "the token is not valid")
    cookie = request.cookies.get(SESSION_COOKIE, "")
    user = store.session_user(token_hash(cookie)) if cookie else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in first")
    # A browser sends the cookie along with requests another site makes it send; it
    # cannot be made to add this header across sites, because the server allows none.
    if request.method not in _SAFE_METHODS and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the request did not come from the app")
    return user.name


async def require_runner(request: Request) -> Runner:
    store: Store = request.app.state.app.store
    token = _bearer(request)
    runner = store.runner_by_token(token_hash(token)) if token else None
    if runner is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "the runner token is not valid")
    return runner


@dataclass
class LoginGuard:
    """Slows down guessing: after a few wrong passwords a name has to wait."""

    clock: Clock
    _failures: dict[str, list[datetime]] = field(default_factory=dict)

    def blocked(self, name: str) -> bool:
        recent = [at for at in self._failures.get(name, []) if self.clock() - at < LOCKOUT]
        self._failures[name] = recent
        return len(recent) >= MAX_FAILED_LOGINS

    def failed(self, name: str) -> None:
        if len(self._failures) > 10_000:
            self._failures.clear()
        self._failures.setdefault(name, []).append(self.clock())

    def succeeded(self, name: str) -> None:
        self._failures.pop(name, None)
