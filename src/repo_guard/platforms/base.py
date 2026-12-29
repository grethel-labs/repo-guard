"""What the server needs from a platform, for one repository."""

from __future__ import annotations

import ssl
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

import httpx

from repo_guard.domain import CiState, PlatformKind, PrState

MAX_PAGES = 20
MAX_STATUS_CHARS = 140  # GitHub refuses longer descriptions
StatusState = Literal["pending", "success", "failure", "error"]
TIMEOUT = httpx.Timeout(30.0)


class PlatformError(Exception):
    """The platform refused a request or answered with something unexpected."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}" if status else message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class RepositoryInfo:
    full_name: str
    default_branch: str
    clone_url: str
    web_url: str
    archived: bool


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    body: str
    url: str
    branch: str
    base: str
    head_sha: str
    state: PrState
    conflicted: bool = False
    merge_sha: str = ""


class IncompleteListError(PlatformError):
    """A list is longer than what is read or given. Nothing is decided on a part of it."""


@dataclass(frozen=True)
class CiCheck:
    name: str
    state: CiState
    url: str = ""
    # Who made it, as far as the platform can tell: the app's slug on GitHub, the account
    # that set the status elsewhere. "" when nobody is named.
    app: str = ""
    outcome: str = ""  # the platform's own word, so that "skipped" is not taken for success


@dataclass(frozen=True)
class CiStatus:
    checks: tuple[CiCheck, ...] = ()

    @property
    def state(self) -> CiState:
        """Failure beats pending beats success; no check at all is "none"."""
        states = {check.state for check in self.checks}
        for state in (CiState.FAILURE, CiState.PENDING, CiState.SUCCESS):
            if state in states:
                return state
        return CiState.NONE

    def summary(self) -> str:
        """The checks that are not green, one per line."""
        lines = [
            f"{check.name}: {check.state.value} {check.url}".rstrip()
            for check in self.checks
            if check.state is not CiState.SUCCESS
        ]
        return "\n".join(lines)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str  # "added", "modified", "removed" or "renamed"
    patch: str = ""  # empty for binary files and when the platform leaves it out
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class MergeResult:
    merged: bool
    sha: str = ""
    message: str = ""
    head_moved: bool = False


@dataclass(frozen=True)
class Credential:
    """What git needs to clone and push over HTTPS."""

    username: str
    token: str
    expires_at: datetime | None = None


class Platform(Protocol):
    kind: PlatformKind

    async def repository(self) -> RepositoryInfo: ...

    async def open_changes(self, prefix: str) -> list[PullRequest]:
        """Open pull requests from branches of this repository that start with the prefix."""
        ...

    async def pull_request(self, number: int) -> PullRequest: ...

    async def resolve(self, ref: str) -> str:
        """The commit a branch, a tag or a commit id points to."""
        ...

    async def set_status(
        self, sha: str, context: str, state: StatusState, description: str, url: str
    ) -> None: ...

    async def ci_status(self, sha: str) -> CiStatus: ...

    async def changed_files(self, number: int) -> list[ChangedFile]: ...

    async def file(self, path: str, ref: str) -> str | None:
        """The text of a file at a commit, or None when it does not exist."""
        ...

    async def upsert_comment(self, number: int, marker: str, body: str) -> None:
        """Writes the comment that carries the marker, replacing an earlier one."""
        ...

    async def merge(self, number: int, sha: str, method: str) -> MergeResult:
        """Merges if the head is still this commit. Never raises for a refusal."""
        ...

    async def create_pull_request(
        self, head: str, base: str, title: str, body: str
    ) -> PullRequest: ...

    async def credential(self) -> Credential: ...

    async def aclose(self) -> None: ...


class Api:
    """An HTTP client for one platform: JSON in and out, errors as ``PlatformError``."""

    def __init__(
        self,
        base_url: str,
        headers: dict[str, str],
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        verify: ssl.SSLContext | bool = True
        if ca_pem:
            verify = ssl.create_default_context(cadata=ca_pem)
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"User-Agent": "repo-guard", **headers},
            timeout=TIMEOUT,
            verify=verify,
            transport=transport,
        )

    @property
    def headers(self) -> httpx.Headers:
        return self._client.headers

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        accept: tuple[int, ...] = (),
    ) -> httpx.Response:
        """Sends a request. Statuses below 400 and those in ``accept`` are returned."""
        try:
            response = await self._client.request(
                method, path.lstrip("/"), params=params, json=json, headers=headers
            )
        except httpx.HTTPError as error:
            raise PlatformError(0, f"{type(error).__name__}: {error}") from error
        if response.status_code >= 400 and response.status_code not in accept:
            raise PlatformError(response.status_code, error_message(response))
        return response

    async def get(self, path: str, **kwargs: Any) -> Any:
        return (await self.request("GET", path, **kwargs)).json()

    async def post(self, path: str, json: Any = None, **kwargs: Any) -> Any:
        response = await self.request("POST", path, json=json, **kwargs)
        return response.json() if response.content else None

    async def text(self, path: str, **kwargs: Any) -> str | None:
        """The body as text, or None for 404."""
        response = await self.request("GET", path, accept=(404,), **kwargs)
        return None if response.status_code == 404 else response.text


def error_message(response: httpx.Response) -> str:
    """The platform's own words for an error, shortened."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(body, dict):
        message = body.get("message") or body.get("error") or body
        return str(message)[:300]
    return str(body)[:300]
