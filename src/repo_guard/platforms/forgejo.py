"""Forgejo and Gitea, through their API v1 (the two share it)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from repo_guard.domain import CiState, PlatformKind, PrState
from repo_guard.platforms.base import (
    MAX_PAGES,
    MAX_STATUS_CHARS,
    Api,
    ChangedFile,
    CiCheck,
    CiStatus,
    Credential,
    IncompleteListError,
    MergeResult,
    PlatformError,
    PullRequest,
    RepositoryInfo,
    StatusState,
    error_message,
)
from repo_guard.platforms.diff import split_diff

PAGE_SIZE = 50
_FILE_STATUS = {"added": "added", "deleted": "removed", "renamed": "renamed"}


class Forgejo:
    def __init__(
        self,
        base_url: str,
        full_name: str,
        *,
        token: str,
        kind: PlatformKind = PlatformKind.FORGEJO,
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.kind = kind
        self._api = Api(
            base_url.rstrip("/") + "/api/v1", {"Authorization": f"token {token}"}, ca_pem, transport
        )
        self._token = token
        self._full_name = full_name
        self._repo = f"repos/{full_name}"

    async def aclose(self) -> None:
        await self._api.aclose()

    async def credential(self) -> Credential:
        return Credential("repo-guard", self._token)

    async def _pages(self, path: str, partial: bool = False, **query: str) -> list[dict[str, Any]]:
        """Asks page after page until one is empty: a server may send fewer than asked
        for. ``partial`` accepts the first pages of a list that goes on."""
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 2):
            batch = await self._api.get(path, params={**query, "limit": PAGE_SIZE, "page": page})
            if not batch:
                return items
            if len(items) + len(batch) > MAX_PAGES * PAGE_SIZE:
                break
            items.extend(batch)
        if partial:
            return items
        raise IncompleteListError(0, f"{path.rsplit('/', 1)[-1]}: more than {len(items)} entries")

    async def repository(self) -> RepositoryInfo:
        body = await self._api.get(self._repo)
        return RepositoryInfo(
            full_name=body["full_name"],
            default_branch=body.get("default_branch") or "",
            clone_url=body["clone_url"],
            web_url=body["html_url"],
            archived=bool(body.get("archived")),
        )

    async def open_changes(self, prefix: str) -> list[PullRequest]:
        pulls = await self._pages(f"{self._repo}/pulls", state="open")
        return [
            _pull_request(pull)
            for pull in pulls
            if pull["head"]["ref"].startswith(prefix) and _same_repository(pull, self._full_name)
        ]

    async def pull_request(self, number: int) -> PullRequest:
        return _pull_request(await self._api.get(f"{self._repo}/pulls/{number}"))

    async def resolve(self, ref: str) -> str:
        # The commit list starts at any branch, tag or commit; its first entry is that commit.
        params = {"sha": ref, "limit": 1, "stat": "false", "verification": "false"}
        commits = await self._api.get(f"{self._repo}/commits", params=params | {"files": "false"})
        if not commits:
            raise PlatformError(404, f"no commit for {ref!r}")
        return str(commits[0]["sha"])

    async def set_status(
        self, sha: str, context: str, state: StatusState, description: str, url: str
    ) -> None:
        await self._api.post(
            f"{self._repo}/statuses/{sha}",
            json={
                "state": state,
                "context": context,
                "description": description[:MAX_STATUS_CHARS],
                "target_url": url,
            },
        )

    async def ci_status(self, sha: str) -> CiStatus:
        statuses = await self._pages(f"{self._repo}/commits/{sha}/statuses")
        latest: dict[str, dict[str, Any]] = {}
        # The highest number of a context is the current one; the order of the list varies.
        for status in sorted(statuses, key=lambda item: item["id"]):
            latest[status["context"]] = status
        return CiStatus(
            tuple(
                CiCheck(
                    context,
                    _ci_state(status["status"]),
                    status.get("target_url") or "",
                    app=(status.get("creator") or {}).get("login") or "",
                    outcome=status["status"],
                )
                for context, status in latest.items()
            )
        )

    async def changed_files(self, number: int) -> list[ChangedFile]:
        files = await self._pages(f"{self._repo}/pulls/{number}/files")
        diff = await self._api.text(f"{self._repo}/pulls/{number}.diff") or ""
        patches = split_diff(diff)
        return [
            ChangedFile(
                path=item["filename"],
                status=_FILE_STATUS.get(item.get("status", ""), "modified"),
                patch=patches.get(item["filename"], ""),
                additions=item.get("additions", 0),
                deletions=item.get("deletions", 0),
            )
            for item in files
        ]

    async def file(self, path: str, ref: str) -> str | None:
        return await self._api.text(f"{self._repo}/raw/{quote(path)}", params={"ref": ref})

    async def upsert_comment(self, number: int, marker: str, body: str) -> None:
        comments = await self._api.get(f"{self._repo}/issues/{number}/comments")
        existing = next((c for c in comments if marker in (c.get("body") or "")), None)
        if existing is None:
            await self._api.post(f"{self._repo}/issues/{number}/comments", json={"body": body})
        else:
            await self._api.request(
                "PATCH", f"{self._repo}/issues/comments/{existing['id']}", json={"body": body}
            )

    async def merge(self, number: int, sha: str, method: str) -> MergeResult:
        request = {"Do": method, "head_commit_id": sha, "delete_branch_after_merge": True}
        try:
            response = await self._api.request(
                "POST",
                f"{self._repo}/pulls/{number}/merge",
                json=request,
                accept=(403, 405, 409, 422),
            )
        except PlatformError as error:
            return MergeResult(False, message=error.message)
        if response.status_code >= 400:
            message = error_message(response)
            # 409 is also the answer to a conflict; only "head out of date" means a new commit.
            moved = response.status_code == 409 and "head out of date" in message.lower()
            return MergeResult(False, message=message, head_moved=moved)
        merged = await self.pull_request(number)
        return MergeResult(merged.state is PrState.MERGED, merged.merge_sha)

    async def create_pull_request(self, head: str, base: str, title: str, body: str) -> PullRequest:
        created = await self._api.post(
            f"{self._repo}/pulls", json={"head": head, "base": base, "title": title, "body": body}
        )
        return _pull_request(created)


def _same_repository(pull: dict[str, Any], full_name: str) -> bool:
    head_repo = pull["head"].get("repo") or {}
    return str(head_repo.get("full_name", "")).lower() == full_name.lower()


def _pull_request(pull: dict[str, Any]) -> PullRequest:
    if pull.get("merged"):
        state = PrState.MERGED
    elif pull["state"] == "open":
        state = PrState.OPEN
    else:
        state = PrState.CLOSED
    return PullRequest(
        number=pull["number"],
        title=pull["title"],
        body=pull.get("body") or "",
        url=pull["html_url"],
        branch=pull["head"]["ref"],
        base=pull["base"]["ref"],
        head_sha=pull["head"]["sha"],
        state=state,
        # False also while the server still checks the branch; the pipeline allows for that.
        conflicted=state is PrState.OPEN and pull.get("mergeable") is False,
        merge_sha=(pull.get("merge_commit_sha") or "") if state is PrState.MERGED else "",
    )


def _ci_state(status: str) -> CiState:
    if status in {"success", "warning", "skipped"}:
        return CiState.SUCCESS
    return CiState.PENDING if status == "pending" else CiState.FAILURE
