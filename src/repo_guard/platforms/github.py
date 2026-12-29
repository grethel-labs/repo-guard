"""GitHub and GitHub Enterprise Server, through the REST API."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from repo_guard.clock import Clock, utc_now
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

API_VERSION = "2022-11-28"
_NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
_FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
_TOKEN_MARGIN = timedelta(minutes=5)


class AppAuth:
    """Makes installation tokens of a GitHub App for one repository, valid for one hour."""

    def __init__(self, app_id: str, private_key_pem: str, clock: Clock = utc_now) -> None:
        key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("the private key of a GitHub App is an RSA key")
        self._key = key
        self._app_id = app_id
        self._clock = clock
        self._token: Credential | None = None

    def app_jwt(self) -> str:
        now = int(self._clock().timestamp())
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {"iat": now - 60, "exp": now + 540, "iss": self._app_id}
        signed = f"{_b64(json.dumps(header))}.{_b64(json.dumps(claims))}"
        signature = self._key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signed}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"

    async def token(self, api: Api, full_name: str) -> Credential:
        if (
            self._token
            and self._token.expires_at
            and (self._token.expires_at - self._clock() > _TOKEN_MARGIN)
        ):
            return self._token
        as_app = {"Authorization": f"Bearer {self.app_jwt()}"}
        installation = await api.get(f"repos/{full_name}/installation", headers=as_app)
        answer = await api.post(
            f"app/installations/{installation['id']}/access_tokens",
            json={"repositories": [full_name.split("/", 1)[1]]},
            headers=as_app,
        )
        expires = datetime.fromisoformat(answer["expires_at"].replace("Z", "+00:00"))
        self._token = Credential("x-access-token", answer["token"], expires)
        return self._token


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


class GitHub:
    kind = PlatformKind.GITHUB

    def __init__(
        self,
        base_url: str,
        full_name: str,
        *,
        token: str = "",
        app: AppAuth | None = None,
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if bool(token) == bool(app):
            raise ValueError("give either a token or a GitHub App")
        self._api = Api(
            base_url,
            {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION},
            ca_pem,
            transport,
        )
        self._full_name = full_name
        self._token = token
        self._app = app
        self._repo = f"repos/{full_name}"

    async def aclose(self) -> None:
        await self._api.aclose()

    async def credential(self) -> Credential:
        if self._app is not None:
            return await self._app.token(self._api, self._full_name)
        return Credential("x-access-token", self._token)

    async def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {(await self.credential()).token}"}

    async def _get(self, path: str, **kwargs: Any) -> Any:
        return await self._api.get(path, headers=await self._auth(), **kwargs)

    async def _pages(
        self, path: str, items_key: str = "", partial: bool = False, **query: str
    ) -> list[dict[str, Any]]:
        """Follows ``Link: rel="next"``. Some lists are wrapped in an object, which says
        how many there are. ``partial`` accepts the first pages of a list that goes on."""
        items: list[dict[str, Any]] = []
        url: str = path
        params: dict[str, Any] | None = {**query, "per_page": 100}
        total = 0
        following = None
        for _ in range(MAX_PAGES):
            response = await self._api.request(
                "GET", url, params=params, headers=await self._auth()
            )
            body = response.json()
            items.extend(body[items_key] if items_key else body)
            total = body.get("total_count", 0) if items_key else 0
            following = _NEXT_LINK.search(response.headers.get("link", ""))
            if not following:
                break
            url, params = following[1], None  # the link carries its own query
        if not partial and (following or total > len(items)):
            raise IncompleteListError(
                0, f"{path.rsplit('/', 1)[-1]}: more than {len(items)} entries"
            )
        return items

    async def repository(self) -> RepositoryInfo:
        body = await self._get(self._repo)
        return RepositoryInfo(
            full_name=body["full_name"],
            default_branch=body["default_branch"],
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
        return _pull_request(await self._get(f"{self._repo}/pulls/{number}"))

    async def resolve(self, ref: str) -> str:
        return str((await self._get(f"{self._repo}/commits/{quote(ref, safe='')}"))["sha"])

    async def set_status(
        self, sha: str, context: str, state: StatusState, description: str, url: str
    ) -> None:
        await self._api.post(
            f"{self._repo}/statuses/{sha}",
            json={
                "state": state,
                "context": context,
                "description": description[:MAX_STATUS_CHARS],
                **({"target_url": url} if url else {}),
            },
            headers=await self._auth(),
        )

    async def ci_status(self, sha: str) -> CiStatus:
        runs = await self._pages(f"{self._repo}/commits/{sha}/check-runs", "check_runs")
        statuses = await self._pages(f"{self._repo}/commits/{sha}/statuses")
        checks = [
            CiCheck(
                run["name"],
                _check_run_state(run),
                run.get("html_url") or "",
                app=(run.get("app") or {}).get("slug") or "",
                outcome=run.get("conclusion") or "",
            )
            for run in runs
        ]
        latest: dict[str, dict[str, Any]] = {}
        for status in statuses:  # newest first; the first of a context is the current one
            latest.setdefault(status["context"], status)
        checks += [
            CiCheck(
                context,
                _status_state(status["state"]),
                status.get("target_url") or "",
                outcome=status["state"],
            )
            for context, status in latest.items()
        ]
        return CiStatus(tuple(checks))

    async def changed_files(self, number: int) -> list[ChangedFile]:
        files = await self._pages(f"{self._repo}/pulls/{number}/files")
        return [
            ChangedFile(
                path=item["filename"],
                status=item["status"],
                patch=item.get("patch") or "",
                additions=item.get("additions", 0),
                deletions=item.get("deletions", 0),
            )
            for item in files
        ]

    async def file(self, path: str, ref: str) -> str | None:
        headers = {**await self._auth(), "Accept": "application/vnd.github.raw+json"}
        return await self._api.text(
            f"{self._repo}/contents/{quote(path)}", params={"ref": ref}, headers=headers
        )

    async def upsert_comment(self, number: int, marker: str, body: str) -> None:
        comments = await self._pages(f"{self._repo}/issues/{number}/comments", partial=True)
        existing = next((c for c in comments if marker in (c.get("body") or "")), None)
        if existing is None:
            await self._api.post(
                f"{self._repo}/issues/{number}/comments",
                json={"body": body},
                headers=await self._auth(),
            )
        else:
            await self._api.request(
                "PATCH",
                f"{self._repo}/issues/comments/{existing['id']}",
                json={"body": body},
                headers=await self._auth(),
            )

    async def merge(self, number: int, sha: str, method: str) -> MergeResult:
        try:
            response = await self._api.request(
                "PUT",
                f"{self._repo}/pulls/{number}/merge",
                json={"sha": sha, "merge_method": method},
                headers=await self._auth(),
                accept=(403, 405, 409, 422),
            )
        except PlatformError as error:
            return MergeResult(False, message=error.message)
        if response.status_code == 200:
            body = response.json()
            return MergeResult(
                bool(body.get("merged")), body.get("sha") or "", body.get("message") or ""
            )
        # 409: "Head branch was modified. Review and try the merge again."
        return MergeResult(
            False, message=error_message(response), head_moved=response.status_code == 409
        )

    async def create_pull_request(self, head: str, base: str, title: str, body: str) -> PullRequest:
        created = await self._api.post(
            f"{self._repo}/pulls",
            json={"head": head, "base": base, "title": title, "body": body},
            headers=await self._auth(),
        )
        return _pull_request(created)


def _same_repository(pull: dict[str, Any], full_name: str) -> bool:
    """Pull requests from forks are never repo-guard's own."""
    head_repo = pull["head"].get("repo") or {}
    return str(head_repo.get("full_name", "")).lower() == full_name.lower()


def _pull_request(pull: dict[str, Any]) -> PullRequest:
    if pull.get("merged") or pull.get("merged_at"):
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
        conflicted=pull.get("mergeable") is False,
        merge_sha=(pull.get("merge_commit_sha") or "") if state is PrState.MERGED else "",
    )


def _check_run_state(run: dict[str, Any]) -> CiState:
    if run["status"] != "completed":
        return CiState.PENDING
    return CiState.FAILURE if run.get("conclusion") in _FAILED_CONCLUSIONS else CiState.SUCCESS


def _status_state(state: str) -> CiState:
    if state == "success":
        return CiState.SUCCESS
    return CiState.PENDING if state == "pending" else CiState.FAILURE
