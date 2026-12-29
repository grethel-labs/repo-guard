from collections.abc import AsyncIterator

import pytest

from fake_http import FakeHttp
from repo_guard.domain import CiState, PlatformKind, PrState
from repo_guard.platforms.base import IncompleteListError, PlatformError
from repo_guard.platforms.diff import split_diff
from repo_guard.platforms.factory import build_platform
from repo_guard.platforms.forgejo import Forgejo

REPO = "/api/v1/repos/acme/app"

DIFF = """diff --git a/package.json b/package.json
index 1111111..2222222 100644
--- a/package.json
+++ b/package.json
@@ -3,3 +3,3 @@
   "dependencies": {
-    "lodash": "4.17.20"
+    "lodash": "4.17.21"
   }
diff --git a/logo.png b/logo.png
new file mode 100644
Binary files /dev/null and b/logo.png differ
"""


def pull(number: int = 7, ref: str = "repo-guard/lodash-4.x", **over: object) -> dict[str, object]:
    return {
        "number": number,
        "title": "Update lodash to 4.17.21",
        "body": "notes",
        "html_url": f"https://git.example/acme/app/pulls/{number}",
        "state": "open",
        "merged": False,
        "mergeable": True,
        "head": {"ref": ref, "sha": "abc", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
        **over,
    }


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp()


@pytest.fixture
async def forgejo(http: FakeHttp) -> AsyncIterator[Forgejo]:
    client = Forgejo("https://git.example", "acme/app", token="t0ken", transport=http.transport())
    yield client
    await client.aclose()


def test_split_diff_gives_one_patch_per_file() -> None:
    patches = split_diff(DIFF)
    assert patches["package.json"].startswith("@@ -3,3 +3,3 @@")
    assert '+    "lodash": "4.17.21"' in patches["package.json"]
    assert patches["logo.png"] == ""


async def test_open_changes(http: FakeHttp, forgejo: Forgejo) -> None:
    fork = pull(9)
    fork["head"] = {"ref": "repo-guard/x", "sha": "x", "repo": {"full_name": "mallory/app"}}
    http.on_list(f"{REPO}/pulls", [pull(7), pull(8, ref="feature"), fork])
    changes = await forgejo.open_changes("repo-guard/")
    assert [c.number for c in changes] == [7]
    assert http.requests[0].headers["authorization"] == "token t0ken"


async def test_pull_request_states(http: FakeHttp, forgejo: Forgejo) -> None:
    http.on("GET", f"{REPO}/pulls/7", pull(mergeable=False))
    assert (await forgejo.pull_request(7)).conflicted
    http.on("GET", f"{REPO}/pulls/7", pull(state="closed", merged=True, merge_commit_sha="m1"))
    merged = await forgejo.pull_request(7)
    assert merged.state is PrState.MERGED
    assert merged.merge_sha == "m1"
    assert not merged.conflicted


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], CiState.NONE),
        ([("ci/test", "pending")], CiState.PENDING),
        ([("ci/test", "success"), ("ci/lint", "failure")], CiState.FAILURE),
        ([("ci/test", "success"), ("ci/test", "failure")], CiState.FAILURE),  # the newer one
        ([("ci/test", "pending"), ("ci/test", "success")], CiState.SUCCESS),
        ([("ci/test", "error")], CiState.FAILURE),
    ],
)
async def test_ci(
    http: FakeHttp, forgejo: Forgejo, statuses: list[tuple[str, str]], expected: CiState
) -> None:
    http.on_list(
        f"{REPO}/commits/abc/statuses",
        [
            {"id": number, "context": c, "status": s, "target_url": "u"}
            for number, (c, s) in enumerate(statuses, 1)
        ],
    )
    assert (await forgejo.ci_status("abc")).state is expected


async def test_changed_files_take_their_patch_from_the_diff(
    http: FakeHttp, forgejo: Forgejo
) -> None:
    http.on_list(
        f"{REPO}/pulls/7/files",
        [
            {"filename": "package.json", "status": "changed", "additions": 1, "deletions": 1},
            {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
        ],
    )
    http.on("GET", f"{REPO}/pulls/7.diff", DIFF)
    first, second = await forgejo.changed_files(7)
    assert first.status == "modified"
    assert "4.17.21" in first.patch
    assert second.status == "added"
    assert second.patch == ""


async def test_file(http: FakeHttp, forgejo: Forgejo) -> None:
    http.on("GET", f"{REPO}/raw/src/a.py", "x = 1\n")
    assert await forgejo.file("src/a.py", "abc") == "x = 1\n"
    assert await forgejo.file("nope", "abc") is None


async def test_merge_names_the_reviewed_commit(http: FakeHttp, forgejo: Forgejo) -> None:
    http.on("POST", f"{REPO}/pulls/7/merge", "")
    http.on("GET", f"{REPO}/pulls/7", pull(state="closed", merged=True, merge_commit_sha="m1"))
    result = await forgejo.merge(7, "abc", "squash")
    assert result.merged
    assert result.sha == "m1"
    sent = http.sent_json("POST", f"{REPO}/pulls/7/merge")
    assert sent["Do"] == "squash"
    assert sent["head_commit_id"] == "abc"


async def test_merge_refused_because_the_head_moved(http: FakeHttp, forgejo: Forgejo) -> None:
    http.on("POST", f"{REPO}/pulls/7/merge", {"message": "head out of date"}, status=409)
    result = await forgejo.merge(7, "abc", "squash")
    assert not result.merged
    assert result.head_moved


async def test_merge_refused_for_a_conflict_is_not_a_moved_head(
    http: FakeHttp, forgejo: Forgejo
) -> None:
    http.on("POST", f"{REPO}/pulls/7/merge", {"message": "merge conflict"}, status=409)
    result = await forgejo.merge(7, "abc", "squash")
    assert not result.merged
    assert not result.head_moved


async def test_comment(http: FakeHttp, forgejo: Forgejo) -> None:
    http.on_list(f"{REPO}/issues/7/comments", [{"id": 4, "body": "<!-- rg --> one"}])
    http.on("PATCH", f"{REPO}/issues/comments/4", {"id": 4})
    await forgejo.upsert_comment(7, "<!-- rg -->", "<!-- rg --> two")
    assert http.sent_json("PATCH", f"{REPO}/issues/comments/4") == {"body": "<!-- rg --> two"}


async def test_the_factory_builds_each_kind() -> None:
    http = FakeHttp()
    for kind in PlatformKind:
        platform = build_platform(
            kind, "https://x.example", "a/b", auth="token", secret="t", transport=http.transport()
        )
        assert platform.kind is kind
        await platform.aclose()
    with pytest.raises(ValueError, match="token"):
        build_platform(
            PlatformKind.GITLAB, "https://x.example", "a/b", auth="github_app", secret="{}"
        )


async def test_ci_checks_name_the_account_that_set_them(http: FakeHttp, forgejo: Forgejo) -> None:
    status = {"id": 1, "context": "scan", "status": "warning", "target_url": "u"}
    http.on_list(f"{REPO}/commits/abc/statuses", [{**status, "creator": {"login": "scanner"}}])
    (check,) = (await forgejo.ci_status("abc")).checks
    assert (check.app, check.outcome) == ("scanner", "warning")


@pytest.mark.parametrize("newest_first", [False, True])
async def test_the_newest_status_counts_whatever_the_order(
    http: FakeHttp, forgejo: Forgejo, newest_first: bool
) -> None:
    listed = [
        {"id": 7, "context": "scan", "status": "success", "target_url": "u"},
        {"id": 8, "context": "scan", "status": "failure", "target_url": "u"},
    ]
    http.on_list(f"{REPO}/commits/abc/statuses", listed[::-1] if newest_first else listed)
    assert (await forgejo.ci_status("abc")).state is CiState.FAILURE


@pytest.mark.parametrize("page_size", [50, 30], ids=["pages", "a server with smaller pages"])
async def test_a_newer_status_on_a_later_page_is_read(
    http: FakeHttp, forgejo: Forgejo, page_size: int
) -> None:
    old = [
        {"id": n, "context": "scan", "status": "success", "target_url": "u"} for n in range(1, 61)
    ]
    newer = {"id": 61, "context": "scan", "status": "failure", "target_url": "u"}
    http.on_list(f"{REPO}/commits/abc/statuses", [*old, newer], page_size)
    assert (await forgejo.ci_status("abc")).state is CiState.FAILURE


async def test_more_statuses_than_are_read_is_an_error_not_a_result(
    http: FakeHttp, forgejo: Forgejo
) -> None:
    status = {"context": "scan", "status": "success", "target_url": "u"}
    http.on_list(f"{REPO}/commits/abc/statuses", [{"id": n, **status} for n in range(1, 1102)])
    with pytest.raises(PlatformError, match="more than"):
        await forgejo.ci_status("abc")


async def test_more_changed_files_than_are_read_are_not_cut_off(
    http: FakeHttp, forgejo: Forgejo
) -> None:
    item = {"status": "changed", "additions": 1, "deletions": 1}
    http.on_list(f"{REPO}/pulls/7/files", [{"filename": f"f{n}", **item} for n in range(1001)])
    http.on("GET", f"{REPO}/pulls/7.diff", "")
    with pytest.raises(IncompleteListError):
        await forgejo.changed_files(7)
    http.on_list(f"{REPO}/pulls/7/files", [{"filename": f"f{n}", **item} for n in range(120)], 30)
    assert len(await forgejo.changed_files(7)) == 120
