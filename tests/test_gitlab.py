from collections.abc import AsyncIterator

import pytest

from fake_http import FakeHttp
from repo_guard.domain import CiState, PrState
from repo_guard.platforms.base import IncompleteListError
from repo_guard.platforms.gitlab import GitLab

PROJECT = "/api/v4/projects/acme%2Ftools%2Fapp"


def merge_request(
    iid: int = 7, branch: str = "repo-guard/lodash-4.x", **over: object
) -> dict[str, object]:
    return {
        "iid": iid,
        "title": "Update lodash to 4.17.21",
        "description": "notes",
        "web_url": f"https://gitlab.example/acme/tools/app/-/merge_requests/{iid}",
        "state": "opened",
        "source_branch": branch,
        "target_branch": "main",
        "source_project_id": 5,
        "target_project_id": 5,
        "sha": "abc",
        "has_conflicts": False,
        **over,
    }


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp()


@pytest.fixture
async def gitlab(http: FakeHttp) -> AsyncIterator[GitLab]:
    client = GitLab(
        "https://gitlab.example", "acme/tools/app", token="glpat-x", transport=http.transport()
    )
    yield client
    await client.aclose()


async def test_repository_in_a_subgroup(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "GET",
        PROJECT,
        {
            "path_with_namespace": "acme/tools/app",
            "default_branch": "main",
            "http_url_to_repo": "https://gitlab.example/acme/tools/app.git",
            "web_url": "https://gitlab.example/acme/tools/app",
        },
    )
    info = await gitlab.repository()
    assert info.clone_url.endswith("app.git")
    assert http.requests[0].headers["private-token"] == "glpat-x"
    assert http.requests[0].url.raw_path.decode() == PROJECT


async def test_open_changes_pages_and_leaves_forks(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "GET",
        f"{PROJECT}/merge_requests?state=opened&per_page=100&page=1",
        [merge_request(7), merge_request(8, source_project_id=6), merge_request(9, branch="x")],
        headers={"x-next-page": "2"},
    )
    http.on(
        "GET",
        f"{PROJECT}/merge_requests?state=opened&per_page=100&page=2",
        [merge_request(10)],
        headers={"x-next-page": ""},
    )
    assert [c.number for c in await gitlab.open_changes("repo-guard/")] == [7, 10]


async def test_merge_request_states(http: FakeHttp, gitlab: GitLab) -> None:
    http.on("GET", f"{PROJECT}/merge_requests/7", merge_request(has_conflicts=True))
    assert (await gitlab.pull_request(7)).conflicted
    http.on(
        "GET",
        f"{PROJECT}/merge_requests/7",
        merge_request(state="merged", merge_commit_sha=None, squash_commit_sha="s1"),
    )
    merged = await gitlab.pull_request(7)
    assert merged.state is PrState.MERGED
    assert merged.merge_sha == "s1"
    http.on("GET", f"{PROJECT}/merge_requests/7", merge_request(state="closed"))
    assert (await gitlab.pull_request(7)).state is PrState.CLOSED


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        ([], CiState.NONE),
        ([("test", "running", False)], CiState.PENDING),
        ([("test", "success", False), ("lint", "failed", False)], CiState.FAILURE),
        ([("test", "success", False), ("flaky", "failed", True)], CiState.SUCCESS),
        ([("test", "success", False), ("deploy", "manual", False)], CiState.SUCCESS),
        ([("deploy", "manual", False)], CiState.NONE),
        ([("test", "canceled", False)], CiState.FAILURE),
    ],
)
async def test_ci(
    http: FakeHttp, gitlab: GitLab, jobs: list[tuple[str, str, bool]], expected: CiState
) -> None:
    http.on(
        "GET",
        f"{PROJECT}/repository/commits/abc/statuses",
        [{"name": n, "status": s, "allow_failure": a, "target_url": "u"} for n, s, a in jobs],
    )
    assert (await gitlab.ci_status("abc")).state is expected


async def test_changed_files_count_lines(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "GET",
        f"{PROJECT}/merge_requests/7/diffs",
        [
            {
                "new_path": "a.txt",
                "diff": "@@ -1,2 +1,2 @@\n-old\n+new\n same\n",
                "new_file": False,
            },
            {"new_path": "b.txt", "diff": "@@ -0,0 +1 @@\n+x\n", "new_file": True},
        ],
    )
    http.on("GET", f"{PROJECT}/merge_requests/7", {"changes_count": "2"})
    first, second = await gitlab.changed_files(7)
    assert (first.additions, first.deletions, first.status) == (1, 1, "modified")
    assert second.status == "added"


async def test_file_path_is_encoded(http: FakeHttp, gitlab: GitLab) -> None:
    http.on("GET", f"{PROJECT}/repository/files/src%2Fa.py/raw", "x = 1\n")
    assert await gitlab.file("src/a.py", "abc") == "x = 1\n"
    assert await gitlab.file("nope.py", "abc") is None


async def test_comment_is_created_then_replaced(http: FakeHttp, gitlab: GitLab) -> None:
    notes = f"{PROJECT}/merge_requests/7/notes"
    http.on("GET", notes, [])
    http.on("POST", notes, {"id": 3}, status=201)
    await gitlab.upsert_comment(7, "<!-- rg -->", "<!-- rg --> one")
    http.on("GET", notes, [{"id": 3, "body": "<!-- rg --> one"}])
    http.on("PUT", f"{notes}/3", {"id": 3})
    await gitlab.upsert_comment(7, "<!-- rg -->", "<!-- rg --> two")
    assert http.sent_json("PUT", f"{notes}/3") == {"body": "<!-- rg --> two"}


async def test_merge_names_the_reviewed_commit(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "PUT",
        f"{PROJECT}/merge_requests/7/merge",
        merge_request(state="merged", merge_commit_sha="m1"),
    )
    result = await gitlab.merge(7, "abc", "squash")
    assert result.merged
    assert result.sha == "m1"
    sent = http.sent_json("PUT", f"{PROJECT}/merge_requests/7/merge")
    assert sent["sha"] == "abc"
    assert sent["squash"] is True


async def test_merge_refused_because_the_head_moved(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "PUT",
        f"{PROJECT}/merge_requests/7/merge",
        {"message": "SHA does not match HEAD of source branch"},
        status=409,
    )
    result = await gitlab.merge(7, "abc", "merge")
    assert not result.merged
    assert result.head_moved


async def test_merge_refused_for_another_reason(http: FakeHttp, gitlab: GitLab) -> None:
    http.on(
        "PUT",
        f"{PROJECT}/merge_requests/7/merge",
        {"message": "405 Method Not Allowed"},
        status=405,
    )
    result = await gitlab.merge(7, "abc", "merge")
    assert not result.merged
    assert not result.head_moved
    assert "405" in result.message


async def test_ci_checks_name_the_account_that_set_them(http: FakeHttp, gitlab: GitLab) -> None:
    job = {"name": "scan", "status": "skipped", "allow_failure": False, "target_url": "u"}
    http.on(
        "GET",
        f"{PROJECT}/repository/commits/abc/statuses",
        [{**job, "author": {"username": "scanner"}}],
    )
    (check,) = (await gitlab.ci_status("abc")).checks
    assert (check.app, check.outcome) == ("scanner", "skipped")


@pytest.mark.parametrize("count", ["3", "1000+"])
async def test_fewer_diffs_than_changed_files_is_not_a_result(
    http: FakeHttp, gitlab: GitLab, count: str
) -> None:
    diffs = [{"new_path": "a", "diff": ""}, {"new_path": "b", "diff": ""}]
    http.on("GET", f"{PROJECT}/merge_requests/7/diffs", diffs)
    http.on("GET", f"{PROJECT}/merge_requests/7", {"changes_count": count})
    with pytest.raises(IncompleteListError):
        await gitlab.changed_files(7)


async def test_a_list_that_goes_on_past_the_limit_is_not_cut_off(
    http: FakeHttp, gitlab: GitLab
) -> None:
    http.on("GET", f"{PROJECT}/repository/commits/abc/statuses", [], headers={"x-next-page": "2"})
    with pytest.raises(IncompleteListError):
        await gitlab.ci_status("abc")
