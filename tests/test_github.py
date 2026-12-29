import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from fake_http import FakeHttp
from repo_guard.domain import CiState, PrState
from repo_guard.platforms.base import IncompleteListError, PlatformError
from repo_guard.platforms.github import AppAuth, GitHub

REPO = "/repos/acme/app"


def pull(number: int = 7, ref: str = "repo-guard/lodash-4.x", **over: object) -> dict[str, object]:
    return {
        "number": number,
        "title": "Update lodash to 4.17.21",
        "body": "notes",
        "html_url": f"https://github.com/acme/app/pull/{number}",
        "state": "open",
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": "tmp",
        "head": {"ref": ref, "sha": "abc", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
        **over,
    }


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp()


@pytest.fixture
async def github(http: FakeHttp) -> AsyncIterator[GitHub]:
    client = GitHub("https://api.github.com", "acme/app", token="ghp_x", transport=http.transport())
    yield client
    await client.aclose()


async def test_repository(http: FakeHttp, github: GitHub) -> None:
    http.on(
        "GET",
        REPO,
        {
            "full_name": "acme/app",
            "default_branch": "main",
            "clone_url": "https://github.com/acme/app.git",
            "html_url": "https://github.com/acme/app",
            "archived": False,
        },
    )
    info = await github.repository()
    assert info.default_branch == "main"
    assert http.requests[0].headers["authorization"] == "Bearer ghp_x"
    assert http.requests[0].headers["x-github-api-version"] == "2022-11-28"


async def test_open_changes_keeps_own_branches_and_leaves_forks(
    http: FakeHttp, github: GitHub
) -> None:
    fork = pull(9)
    fork["head"] = {"ref": "repo-guard/evil", "sha": "x", "repo": {"full_name": "mallory/app"}}
    http.on(
        "GET",
        f"{REPO}/pulls?state=open&per_page=100",
        [pull(7), pull(8, ref="feature/x"), fork],
        headers={"link": '<https://api.github.com/repos/acme/app/pulls?page=2>; rel="next"'},
    )
    http.on("GET", f"{REPO}/pulls?page=2", [pull(10, ref="repo-guard/react-19.x")])
    changes = await github.open_changes("repo-guard/")
    assert [c.number for c in changes] == [7, 10]
    assert changes[0].head_sha == "abc"
    assert changes[0].state is PrState.OPEN


async def test_pull_request_states(http: FakeHttp, github: GitHub) -> None:
    http.on("GET", f"{REPO}/pulls/7", pull(mergeable=False))
    assert (await github.pull_request(7)).conflicted
    http.on("GET", f"{REPO}/pulls/7", pull(state="closed", merged=True, merge_commit_sha="m1"))
    merged = await github.pull_request(7)
    assert merged.state is PrState.MERGED
    assert merged.merge_sha == "m1"
    http.on("GET", f"{REPO}/pulls/7", pull(state="closed"))
    assert (await github.pull_request(7)).state is PrState.CLOSED


def ci_routes(
    http: FakeHttp, runs: list[dict[str, object]], statuses: list[dict[str, object]]
) -> None:
    http.on("GET", f"{REPO}/commits/abc/check-runs", {"total_count": len(runs), "check_runs": runs})
    http.on("GET", f"{REPO}/commits/abc/statuses", statuses)


async def test_ci_none(http: FakeHttp, github: GitHub) -> None:
    ci_routes(http, [], [])
    assert (await github.ci_status("abc")).state is CiState.NONE


async def test_ci_pending_while_a_run_is_in_progress(http: FakeHttp, github: GitHub) -> None:
    ci_routes(
        http,
        [
            {"name": "test", "status": "in_progress", "conclusion": None, "html_url": "u"},
            {"name": "lint", "status": "completed", "conclusion": "success", "html_url": "u"},
        ],
        [],
    )
    assert (await github.ci_status("abc")).state is CiState.PENDING


async def test_ci_failure_names_the_check(http: FakeHttp, github: GitHub) -> None:
    ci_routes(
        http,
        [{"name": "lint", "status": "completed", "conclusion": "success", "html_url": "u"}],
        [
            {"context": "deploy/preview", "state": "error", "target_url": "https://ci/1"},
            {"context": "deploy/preview", "state": "pending", "target_url": "https://ci/0"},
        ],
    )
    status = await github.ci_status("abc")
    assert status.state is CiState.FAILURE
    assert status.summary() == "deploy/preview: failure https://ci/1"


async def test_ci_success_counts_skipped_and_neutral(http: FakeHttp, github: GitHub) -> None:
    ci_routes(
        http,
        [
            {"name": "test", "status": "completed", "conclusion": "success", "html_url": "u"},
            {"name": "docs", "status": "completed", "conclusion": "skipped", "html_url": "u"},
        ],
        [{"context": "license", "state": "success", "target_url": ""}],
    )
    assert (await github.ci_status("abc")).state is CiState.SUCCESS


async def test_changed_files_and_file_content(http: FakeHttp, github: GitHub) -> None:
    http.on(
        "GET",
        f"{REPO}/pulls/7/files",
        [
            {
                "filename": "package.json",
                "status": "modified",
                "patch": "@@ -1 +1 @@",
                "additions": 1,
                "deletions": 1,
            },
            {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
        ],
    )
    files = await github.changed_files(7)
    assert files[0].patch == "@@ -1 +1 @@"
    assert files[1].patch == ""
    http.on("GET", f"{REPO}/contents/src/a.py", "print(1)\n")
    assert await github.file("src/a.py", "abc") == "print(1)\n"
    assert http.requests[-1].url.params["ref"] == "abc"
    assert await github.file("missing.py", "abc") is None


async def test_comment_is_created_then_replaced(http: FakeHttp, github: GitHub) -> None:
    http.on("GET", f"{REPO}/issues/7/comments", [{"id": 1, "body": "hello"}])
    http.on("POST", f"{REPO}/issues/7/comments", {"id": 2}, status=201)
    await github.upsert_comment(7, "<!-- repo-guard -->", "<!-- repo-guard -->\nround 1")
    assert http.sent_json("POST", f"{REPO}/issues/7/comments")["body"].endswith("round 1")
    http.on("GET", f"{REPO}/issues/7/comments", [{"id": 2, "body": "<!-- repo-guard -->\nround 1"}])
    http.on("PATCH", f"{REPO}/issues/comments/2", {"id": 2})
    await github.upsert_comment(7, "<!-- repo-guard -->", "<!-- repo-guard -->\nround 2")
    assert http.sent_json("PATCH", f"{REPO}/issues/comments/2")["body"].endswith("round 2")


async def test_merge_names_the_reviewed_commit(http: FakeHttp, github: GitHub) -> None:
    http.on("PUT", f"{REPO}/pulls/7/merge", {"merged": True, "sha": "m1", "message": "ok"})
    result = await github.merge(7, "abc", "squash")
    assert result.merged
    assert result.sha == "m1"
    assert http.sent_json("PUT", f"{REPO}/pulls/7/merge") == {
        "sha": "abc",
        "merge_method": "squash",
    }


async def test_merge_refused_because_the_head_moved(http: FakeHttp, github: GitHub) -> None:
    http.on(
        "PUT",
        f"{REPO}/pulls/7/merge",
        {"message": "Head branch was modified. Review and try the merge again."},
        status=409,
    )
    result = await github.merge(7, "abc", "squash")
    assert not result.merged
    assert result.head_moved


async def test_merge_refused_by_branch_protection(http: FakeHttp, github: GitHub) -> None:
    http.on(
        "PUT",
        f"{REPO}/pulls/7/merge",
        {"message": "At least 1 approving review is required."},
        status=405,
    )
    result = await github.merge(7, "abc", "squash")
    assert not result.merged
    assert not result.head_moved
    assert "approving review" in result.message


async def test_errors_carry_the_platforms_words(http: FakeHttp, github: GitHub) -> None:
    http.on("GET", REPO, {"message": "Bad credentials"}, status=401)
    with pytest.raises(PlatformError, match="401: Bad credentials"):
        await github.repository()


async def test_a_github_app_gets_a_token_for_this_repository_only(http: FakeHttp) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    app = AppAuth("12345", pem, clock=lambda: now)

    def check_jwt(request: httpx.Request) -> httpx.Response:
        signed, _, signature = (
            request.headers["authorization"].removeprefix("Bearer ").rpartition(".")
        )
        key.public_key().verify(
            base64.urlsafe_b64decode(signature + "=="),
            signed.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        claims = json.loads(base64.urlsafe_b64decode(signed.split(".")[1] + "=="))
        assert claims["iss"] == "12345"
        assert claims["exp"] - claims["iat"] <= 600
        return httpx.Response(200, json={"id": 99})

    http.on_call("GET", f"{REPO}/installation", check_jwt)
    http.on(
        "POST",
        "/app/installations/99/access_tokens",
        {"token": "ghs_short", "expires_at": "2026-12-06T13:00:00Z"},
        status=201,
    )
    github = GitHub("https://api.github.com", "acme/app", app=app, transport=http.transport())
    credential = await github.credential()
    assert credential.token == "ghs_short"
    assert credential.expires_at == datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
    assert http.sent_json("POST", "/app/installations/99/access_tokens") == {
        "repositories": ["app"]
    }
    await github.credential()
    assert len(http.sent("POST", "/app/installations/99/access_tokens")) == 1  # cached
    await github.aclose()


def test_token_and_app_exclude_each_other() -> None:
    with pytest.raises(ValueError, match="either"):
        GitHub("https://api.github.com", "acme/app")


async def test_ci_checks_say_who_made_them_and_how_they_ended(
    http: FakeHttp, github: GitHub
) -> None:
    run = {"name": "scan", "status": "completed", "conclusion": "neutral", "html_url": "u"}
    ci_routes(
        http,
        [{**run, "app": {"slug": "scanner"}}],
        [{"context": "scan", "state": "success", "target_url": ""}],
    )
    checks = (await github.ci_status("abc")).checks
    # A commit status names no app, so it can never stand in for an app's check.
    assert [(c.app, c.outcome) for c in checks] == [("scanner", "neutral"), ("", "success")]


async def test_a_list_that_goes_on_past_the_limit_is_not_cut_off(
    http: FakeHttp, github: GitHub
) -> None:
    link = '<https://api.github.com/repos/acme/app/pulls/7/files?page=2>; rel="next"'
    one = {"filename": "a", "status": "modified"}
    http.on("GET", f"{REPO}/pulls/7/files", [one], headers={"link": link})
    with pytest.raises(IncompleteListError):
        await github.changed_files(7)


async def test_fewer_check_runs_than_there_are_is_not_a_result(
    http: FakeHttp, github: GitHub
) -> None:
    run = {"name": "test", "status": "completed", "conclusion": "success", "html_url": "u"}
    http.on("GET", f"{REPO}/commits/abc/check-runs", {"total_count": 2, "check_runs": [run]})
    http.on("GET", f"{REPO}/commits/abc/statuses", [])
    with pytest.raises(IncompleteListError):
        await github.ci_status("abc")
