"""GitLab.com and self-managed GitLab, through the REST API v4."""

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
from repo_guard.platforms.diff import count_lines

_PENDING = {"created", "pending", "running", "preparing", "scheduled", "waiting_for_resource"}
_FAILED = {"failed", "canceled", "canceling"}
_PASSED = {"success", "skipped"}  # "manual" jobs wait for a person and decide nothing


class GitLab:
    kind = PlatformKind.GITLAB

    def __init__(
        self,
        base_url: str,
        full_name: str,
        *,
        token: str,
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api = Api(
            base_url.rstrip("/") + "/api/v4", {"PRIVATE-TOKEN": token}, ca_pem, transport
        )
        self._token = token
        self._project = f"projects/{quote(full_name, safe='')}"

    async def aclose(self) -> None:
        await self._api.aclose()

    async def credential(self) -> Credential:
        return Credential("oauth2", self._token)

    async def _pages(self, path: str, partial: bool = False, **query: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = "1"
        for _ in range(MAX_PAGES):
            response = await self._api.request(
                "GET", path, params={**query, "per_page": 100, "page": page}
            )
            items.extend(response.json())
            page = response.headers.get("x-next-page", "")
            if not page:
                break
        if page and not partial:
            raise IncompleteListError(
                0, f"{path.rsplit('/', 1)[-1]}: more than {len(items)} entries"
            )
        return items

    async def repository(self) -> RepositoryInfo:
        body = await self._api.get(self._project)
        return RepositoryInfo(
            full_name=body["path_with_namespace"],
            default_branch=body.get("default_branch") or "",
            clone_url=body["http_url_to_repo"],
            web_url=body["web_url"],
            archived=bool(body.get("archived")),
        )

    async def open_changes(self, prefix: str) -> list[PullRequest]:
        requests = await self._pages(f"{self._project}/merge_requests", state="opened")
        return [
            _merge_request(item)
            for item in requests
            if item["source_branch"].startswith(prefix)
            and item["source_project_id"] == item["target_project_id"]
        ]

    async def pull_request(self, number: int) -> PullRequest:
        return _merge_request(await self._api.get(f"{self._project}/merge_requests/{number}"))

    async def resolve(self, ref: str) -> str:
        path = f"{self._project}/repository/commits/{quote(ref, safe='')}"
        return str((await self._api.get(path))["id"])

    async def set_status(
        self, sha: str, context: str, state: StatusState, description: str, url: str
    ) -> None:
        words = {"failure": "failed", "error": "failed"}
        await self._api.post(
            f"{self._project}/statuses/{sha}",
            json={
                "state": words.get(state, state),
                "name": context,
                "description": description[:MAX_STATUS_CHARS],
                **({"target_url": url} if url else {}),
            },
        )

    async def ci_status(self, sha: str) -> CiStatus:
        statuses = await self._pages(f"{self._project}/repository/commits/{sha}/statuses")
        checks = []
        for status in statuses:
            state = _ci_state(status["status"], bool(status.get("allow_failure")))
            if state is not None:
                checks.append(
                    CiCheck(
                        status["name"],
                        state,
                        status.get("target_url") or "",
                        app=(status.get("author") or {}).get("username") or "",
                        outcome=status["status"],
                    )
                )
        return CiStatus(tuple(checks))

    async def changed_files(self, number: int) -> list[ChangedFile]:
        diffs = await self._pages(f"{self._project}/merge_requests/{number}/diffs")
        # The instance's diff limits cut the list short; the request knows the real count.
        request = await self._api.get(f"{self._project}/merge_requests/{number}")
        count = str(request.get("changes_count") or "")
        if count.endswith("+") or (count.isdigit() and int(count) > len(diffs)):
            raise IncompleteListError(0, f"the change has {count} files, {len(diffs)} are given")
        files = []
        for item in diffs:
            patch = item.get("diff") or ""
            added, removed = count_lines(patch)
            files.append(ChangedFile(item["new_path"], _file_status(item), patch, added, removed))
        return files

    async def file(self, path: str, ref: str) -> str | None:
        return await self._api.text(
            f"{self._project}/repository/files/{quote(path, safe='')}/raw", params={"ref": ref}
        )

    async def upsert_comment(self, number: int, marker: str, body: str) -> None:
        notes_path = f"{self._project}/merge_requests/{number}/notes"
        notes = await self._pages(notes_path, partial=True)
        existing = next((n for n in notes if marker in (n.get("body") or "")), None)
        if existing is None:
            await self._api.post(notes_path, json={"body": body})
        else:
            await self._api.request("PUT", f"{notes_path}/{existing['id']}", json={"body": body})

    async def merge(self, number: int, sha: str, method: str) -> MergeResult:
        # GitLab knows "squash" as a flag; a rebase is the project's own merge method.
        request = {"sha": sha, "squash": method == "squash", "should_remove_source_branch": True}
        try:
            response = await self._api.request(
                "PUT",
                f"{self._project}/merge_requests/{number}/merge",
                json=request,
                accept=(401, 403, 405, 409, 422),
            )
        except PlatformError as error:
            return MergeResult(False, message=error.message)
        if response.status_code == 200:
            merged = _merge_request(response.json())
            return MergeResult(merged.state is PrState.MERGED, merged.merge_sha)
        # 409: "SHA does not match HEAD of source branch"
        return MergeResult(
            False, message=error_message(response), head_moved=response.status_code == 409
        )

    async def create_pull_request(self, head: str, base: str, title: str, body: str) -> PullRequest:
        created = await self._api.post(
            f"{self._project}/merge_requests",
            json={
                "source_branch": head,
                "target_branch": base,
                "title": title,
                "description": body,
            },
        )
        return _merge_request(created)


def _merge_request(item: dict[str, Any]) -> PullRequest:
    states = {"opened": PrState.OPEN, "locked": PrState.OPEN, "merged": PrState.MERGED}
    state = states.get(item["state"], PrState.CLOSED)
    # The commit on the target branch: the merge commit, else the squashed one, else (after
    # a fast-forward) the head itself.
    merge_sha = item.get("merge_commit_sha") or item.get("squash_commit_sha") or item.get("sha")
    return PullRequest(
        number=item["iid"],
        title=item["title"],
        body=item.get("description") or "",
        url=item["web_url"],
        branch=item["source_branch"],
        base=item["target_branch"],
        head_sha=item.get("sha") or "",
        state=state,
        conflicted=bool(item.get("has_conflicts")),
        merge_sha=(merge_sha or "") if state is PrState.MERGED else "",
    )


def _ci_state(status: str, allow_failure: bool) -> CiState | None:
    """The state of one job, or None when the job decides nothing."""
    if status in _PENDING:
        return CiState.PENDING
    if status in _FAILED:
        return None if allow_failure else CiState.FAILURE
    if status in _PASSED:
        return CiState.SUCCESS
    return None


def _file_status(item: dict[str, Any]) -> str:
    if item.get("new_file"):
        return "added"
    if item.get("deleted_file"):
        return "removed"
    return "renamed" if item.get("renamed_file") else "modified"
