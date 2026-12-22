"""Stand-ins for the outside world in tests of the server."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from repo_guard.domain import CiState, Finding, Package, PlatformKind, PrState
from repo_guard.platforms.base import (
    ChangedFile,
    CiCheck,
    CiStatus,
    Credential,
    MergeResult,
    PlatformError,
    PullRequest,
    RepositoryInfo,
    StatusState,
)
from repo_guard.vulns.osv import OsvError


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakePlatform:
    """One repository on a platform, kept in memory."""

    kind = PlatformKind.FORGEJO

    def __init__(self, full_name: str = "guard/demo") -> None:
        self.full_name = full_name
        self.pulls: dict[int, PullRequest] = {}
        self.files: dict[int, list[ChangedFile]] = {}
        self.ci: dict[str, CiStatus] = {}
        self.contents: dict[tuple[str, str], str] = {}
        self.comments: dict[int, list[str]] = {}
        self.merged: list[tuple[int, str, str]] = []
        self.merge_answers: list[MergeResult] = []
        self.created: list[tuple[str, str, str]] = []
        self.down = False
        self.heads: dict[str, str] = {"main": "main-1"}
        self.statuses: list[tuple[str, str, str, str]] = []
        self.clone_url = f"https://git.example/{full_name}.git"
        self.git_credential = Credential("repo-guard", "one-repository-token")
        self.branch_head: Callable[[str], str] | None = None  # follow a real git server

    def __call__(self, *_args: Any, **_kwargs: Any) -> FakePlatform:
        return self

    def open_pull(self, number: int, branch: str, sha: str, title: str = "Update") -> None:
        self.pulls[number] = PullRequest(
            number,
            title,
            "",
            f"https://git.example/pulls/{number}",
            branch,
            "main",
            sha,
            PrState.OPEN,
        )
        self.files.setdefault(number, [ChangedFile("package.json", "modified", "+x", 1, 1)])

    def push(self, number: int, sha: str) -> None:
        pull = self.pulls[number]
        self.pulls[number] = PullRequest(
            pull.number, pull.title, pull.body, pull.url, pull.branch, pull.base, sha, pull.state
        )

    def close(self, number: int) -> None:
        pull = self.pulls[number]
        self.pulls[number] = PullRequest(
            pull.number,
            pull.title,
            pull.body,
            pull.url,
            pull.branch,
            pull.base,
            pull.head_sha,
            PrState.CLOSED,
        )

    async def resolve(self, ref: str) -> str:
        self._check()
        if ref not in self.heads:
            raise PlatformError(404, f"no commit for {ref}")
        return self.heads[ref]

    async def set_status(
        self, sha: str, context: str, state: StatusState, description: str, url: str
    ) -> None:
        self.statuses.append((sha, context, state, description))

    def set_ci(self, sha: str, state: str) -> None:
        self.ci[sha] = CiStatus((CiCheck("test", CiState(state)),))

    def _check(self) -> None:
        if self.down:
            raise PlatformError(503, "the platform is down")

    async def repository(self) -> RepositoryInfo:
        self._check()
        url = f"https://git.example/{self.full_name}"
        return RepositoryInfo(self.full_name, "main", self.clone_url, url, False)

    async def open_changes(self, prefix: str) -> list[PullRequest]:
        self._check()
        return [
            pull
            for pull in self.pulls.values()
            if pull.state is PrState.OPEN and pull.branch.startswith(prefix)
        ]

    async def pull_request(self, number: int) -> PullRequest:
        self._check()
        pull = self.pulls[number]
        if self.branch_head and pull.state is PrState.OPEN:
            self.push(number, self.branch_head(pull.branch))
        return self.pulls[number]

    async def ci_status(self, sha: str) -> CiStatus:
        self._check()
        return self.ci.get(sha, CiStatus())

    async def changed_files(self, number: int) -> list[ChangedFile]:
        self._check()
        return self.files[number]

    async def file(self, path: str, ref: str) -> str | None:
        return self.contents.get((path, ref))

    async def upsert_comment(self, number: int, marker: str, body: str) -> None:
        assert marker in body
        self.comments.setdefault(number, []).append(body)

    async def merge(self, number: int, sha: str, method: str) -> MergeResult:
        self._check()
        if self.merge_answers:
            return self.merge_answers.pop(0)
        pull = self.pulls[number]
        if pull.head_sha != sha:
            return MergeResult(False, message="head moved", head_moved=True)
        self.merged.append((number, sha, method))
        merge_sha = f"merge-of-{sha}"
        self.pulls[number] = PullRequest(
            pull.number,
            pull.title,
            pull.body,
            pull.url,
            pull.branch,
            pull.base,
            sha,
            PrState.MERGED,
            merge_sha=merge_sha,
        )
        return MergeResult(True, sha=merge_sha)

    async def create_pull_request(self, head: str, base: str, title: str, body: str) -> PullRequest:
        self.created.append((head, base, title))
        number = 900 + len(self.created)
        url = f"https://git.example/pulls/{number}"
        return PullRequest(number, title, body, url, head, base, "revert-sha", PrState.OPEN)

    async def credential(self) -> Credential:
        return self.git_credential

    async def aclose(self) -> None:
        return None


class FakeOsv:
    def __init__(self) -> None:
        self.answers: list[Finding] = []
        self.by_version = False  # answer only for the versions that were asked about
        self.fails = False
        self.asked: list[Package] = []

    def __call__(self, *_args: Any, **_kwargs: Any) -> FakeOsv:
        return self

    async def findings(self, packages: Iterable[Package]) -> list[Finding]:
        if self.fails:
            raise OsvError("no answer")
        self.asked = list(packages)
        if self.by_version:
            asked = {(p.name, p.version) for p in self.asked}
            return [f for f in self.answers if (f.package.name, f.package.version) in asked]
        return self.answers

    async def aclose(self) -> None:
        return None
