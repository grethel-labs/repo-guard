"""The runner's git, against a real git server over HTTP."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from git_server import TOKEN, USERNAME, GitServer
from repo_guard.runner.git import Git, GitError, check_branch, check_sha
from repo_guard.wire import GitCredential

AGENT = {"name": "repo-guard agent", "email": "repo-guard-agent@users.noreply.invalid"}


@pytest.fixture
def server(tmp_path: Path) -> Iterator[GitServer]:
    made = GitServer(tmp_path / "server")
    made.create("demo", {"index.js": "module.exports = 1;\n", "package.json": "{}\n"})
    made.commit("demo", "repo-guard/lodash-4.x", {"package.json": '{"v": 2}\n'}, "update lodash")
    yield made
    made.stop()


def make_git(server: GitServer, work: Path, token: str = TOKEN) -> Git:
    return Git(
        work / "git",
        work / "tree",
        server.url("demo"),
        GitCredential(username=USERNAME, token=token),
        home=work / "home",
    )


async def test_checkout_keeps_gits_data_and_the_token_out_of_the_tree(
    server: GitServer, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    git = make_git(server, work)

    head = await git.checkout("repo-guard/lodash-4.x")

    assert head == server.head("demo", "repo-guard/lodash-4.x")
    assert (work / "tree" / "package.json").read_text() == '{"v": 2}\n'
    assert not (work / "tree" / ".git").exists()
    assert sorted(await git.files()) == ["index.js", "package.json"]
    assert server.unauthorized == 0
    for path in work.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path


async def test_a_wrong_token_fails_without_showing_it(server: GitServer, tmp_path: Path) -> None:
    git = make_git(server, tmp_path / "work", token="wrong-token-123")

    with pytest.raises(GitError) as raised:
        await git.checkout("main")

    assert "wrong-token-123" not in str(raised.value)
    assert server.unauthorized > 0


async def test_only_the_named_paths_are_committed_as_the_agent(
    server: GitServer, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    git = make_git(server, work)
    await git.checkout("repo-guard/lodash-4.x")
    (work / "tree" / "test").mkdir()
    (work / "tree" / "test" / "a.test.js").write_text("test\n")
    (work / "tree" / "index.js").unlink()
    (work / "tree" / "node_modules").mkdir()
    (work / "tree" / "node_modules" / "left-by-install.js").write_text("x\n")
    (work / "tree" / "package.json").write_text('{"changed": "by a test run"}\n')

    committed = await git.commit(
        ["test/a.test.js", "index.js"], "test: cover the update\n\nBody.", **AGENT
    )
    pushed = await git.push("repo-guard/lodash-4.x")

    assert (committed, pushed) == (True, True)
    assert await git.head() == server.head("demo", "repo-guard/lodash-4.x")
    assert sorted(server.changed("demo", "repo-guard/lodash-4.x")) == ["index.js", "test/a.test.js"]
    assert server.show("demo", "repo-guard/lodash-4.x", "package.json") == '{"v": 2}'
    assert server.log("demo", "repo-guard/lodash-4.x")[0] == (
        "repo-guard agent <repo-guard-agent@users.noreply.invalid>|test: cover the update"
    )


async def test_nothing_to_commit_is_not_a_commit(server: GitServer, tmp_path: Path) -> None:
    git = make_git(server, tmp_path / "work")
    before = await git.checkout("main")

    assert await git.commit(["index.js"], "nothing", **AGENT) is False
    assert await git.commit([], "nothing", **AGENT) is False
    assert await git.head() == before


async def test_a_path_is_taken_literally(server: GitServer, tmp_path: Path) -> None:
    work = tmp_path / "work"
    git = make_git(server, work)
    await git.checkout("main")
    (work / "tree" / "a.txt").write_text("a\n")
    (work / "tree" / "b.txt").write_text("b\n")
    (work / "tree" / "*.txt").write_text("star\n")

    await git.commit(["*.txt"], "one file", **AGENT)
    await git.push("literal")

    assert server.changed("demo", "literal") == ["*.txt"]


async def test_a_push_never_overwrites_what_someone_else_pushed(
    server: GitServer, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    git = make_git(server, work)
    await git.checkout("repo-guard/lodash-4.x")
    theirs = server.commit(
        "demo", "repo-guard/lodash-4.x", {"package.json": '{"v": 3}\n'}, "rebase"
    )
    (work / "tree" / "new.js").write_text("x\n")
    await git.commit(["new.js"], "fix", **AGENT)

    assert await git.push("repo-guard/lodash-4.x") is False
    assert server.head("demo", "repo-guard/lodash-4.x") == theirs


async def test_a_revert_undoes_one_commit_on_a_new_branch(
    server: GitServer, tmp_path: Path
) -> None:
    bad = server.commit("demo", "main", {"index.js": "module.exports = 2;\n"}, "Update lodash (#1)")
    git = make_git(server, tmp_path / "work")
    await git.checkout("main")

    await git.revert(bad, **AGENT)
    assert await git.push("repo-guard/revert-1") is True

    assert server.show("demo", "repo-guard/revert-1", "index.js") == "module.exports = 1;"
    assert server.log("demo", "repo-guard/revert-1", "%s")[0] == 'Revert "Update lodash (#1)"'
    assert server.head("demo", "main") == bad


@pytest.mark.parametrize(
    "name", ["--upload-pack=touch x", "-b", "a..b", "a b", "", "x/", "x.lock", "a\nb", "ä"]
)
def test_branch_names_that_could_be_options_or_tricks_are_refused(name: str) -> None:
    with pytest.raises(GitError):
        check_branch(name)


def test_usual_branch_names_and_commit_ids_pass() -> None:
    assert check_branch("repo-guard/lodash-4.x") == "repo-guard/lodash-4.x"
    assert check_sha("0123abcd" * 5) == "0123abcd" * 5
    with pytest.raises(GitError):
        check_sha("0123abc")  # a short id can come to mean another commit
    with pytest.raises(GitError):
        check_sha("HEAD~1")
    with pytest.raises(GitError):
        check_sha("--all")


def test_only_http_addresses_are_used(tmp_path: Path) -> None:
    credential = GitCredential(username="u", token="t")
    for url in ("file:///etc", "ssh://git@host/x.git", "ext::sh -c id", "/srv/git/x.git"):
        with pytest.raises(GitError):
            Git(tmp_path / "g", tmp_path / "t", url, credential, home=tmp_path / "h")
