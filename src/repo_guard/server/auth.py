"""Who may call the server: a person with a session, a script with a token, a runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fastapi import HTTPException, Request, status

from repo_guard.clock import Clock
from repo_guard.secretbox import hash_password, token_hash
from repo_guard.store import Runner, Store

SESSION_COOKIE = "rg_session"
SESSION_LIFETIME = timedelta(days=14)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "repo-guard"
MIN_PASSWORD_LENGTH = 10
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=1)
MAX_CHECKS_AT_ONCE = 4
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


@dataclass(frozen=True)
class PipelineCaller:
    """Who asks for checks: ``repositories`` None means any."""

    repositories: frozenset[str] | None

    def may(self, full_name: str) -> bool:
        return self.repositories is None or full_name in self.repositories


async def require_pipeline(request: Request) -> PipelineCaller:
    """A pipeline's token, or anybody who may do everything."""
    store: Store = request.app.state.app.store
    token = _bearer(request)
    found = store.api_token(token_hash(token)) if token else None
    if found is not None:
        return PipelineCaller(found.repositories)
    await require_caller(request)
    return PipelineCaller(None)


async def require_caller(request: Request) -> str:
    """A signed-in person or an API token. Returns a name for the record."""
    store: Store = request.app.state.app.store
    token = _bearer(request)
    if token:
        found = store.api_token(token_hash(token))
        if found is not None and found.repositories is None:
            return "api token"
        if found is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "this token can only ask for checks")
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
    """Slows down guessing: after a few wrong passwords a name has to wait, and only a
    few passwords are checked at once, whatever the names."""

    clock: Clock
    nobody: str = field(default_factory=lambda: hash_password("no such account"))
    _failures: dict[str, list[datetime]] = field(default_factory=dict)
    _checking: int = 0

    def enter(self) -> bool:
        if self._checking >= MAX_CHECKS_AT_ONCE:
            return False
        self._checking += 1
        return True

    def leave(self) -> None:
        self._checking -= 1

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
