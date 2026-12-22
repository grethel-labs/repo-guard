"""Agents: what their tools allow, how a run ends, and what counts as a verdict."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from repo_guard.agents.coder import CoderTask, run_coder, task_text
from repo_guard.agents.loop import ToolError, argument_problem, run_agent
from repo_guard.agents.reviewer import (
    ReviewInput,
    VerdictError,
    parse_verdict,
    render_diff,
    review,
)
from repo_guard.agents.workspace import (
    Workspace,
    is_test_path,
    only_tests,
    workspace_tools,
)
from repo_guard.ai.chat import ModelError, Stop
from repo_guard.domain import AgentRole, ReviewerRole, UpdateKind, Upgrade, VerdictKind
from repo_guard.platforms.base import ChangedFile
from scripted_model import ScriptedModel, calls, says

LODASH = Upgrade("lodash", "npm", "4.17.20", "4.17.21", UpdateKind.PATCH, "package.json")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (root / "src" / "app.py").write_text("import lodash\nvalue = 1\nvalue = 1\n")
    (root / "tests").mkdir()
    (tmp_path / "outside.txt").write_text("secret")
    return root


@pytest.mark.parametrize(
    "name",
    [
        "",
        "/etc/passwd",
        "../outside.txt",
        "src/../../outside.txt",
        ".git/config",
        "src/.git/hooks/pre-commit",
    ],
)
def test_paths_outside_the_checkout_and_git_data_are_refused(checkout: Path, name: str) -> None:
    workspace = Workspace(checkout)

    with pytest.raises(ToolError):
        workspace.locate(name)
    with pytest.raises(ToolError):
        workspace.locate(name, write=True)


def test_links_cannot_be_used_to_leave_or_to_reach_refused_places(checkout: Path) -> None:
    (checkout / "out").symlink_to(checkout.parent)
    (checkout / "leak.txt").symlink_to(checkout.parent / "outside.txt")
    (checkout / "g").symlink_to(checkout / ".git")
    (checkout / "ci").symlink_to(checkout / ".github" / "workflows")
    (checkout / "alias.py").symlink_to(checkout / "src" / "app.py")
    workspace = Workspace(checkout)

    with pytest.raises(ToolError, match="leaves the repository"):
        workspace.read("leak.txt")
    with pytest.raises(ToolError, match="leaves the repository"):
        workspace.write("out/new.txt", "x")
    with pytest.raises(ToolError, match="Git's own data"):
        workspace.read("g/config")
    with pytest.raises(ToolError, match="Git's own data"):
        workspace.write("g/hooks/pre-commit", "x")
    with pytest.raises(ToolError, match="pipeline files"):
        workspace.write("ci/extra.yml", "x")
    with pytest.raises(ToolError, match="links are not written through"):
        workspace.write("alias.py", "x")
    assert not (checkout.parent / "new.txt").exists()
    assert workspace.read("alias.py").startswith("import lodash")
    assert not workspace.changed()


def test_pipeline_files_are_never_written(checkout: Path) -> None:
    workspace = Workspace(checkout)

    for name in (".github/workflows/ci.yml", ".gitlab-ci.yml", "renovate.json"):
        with pytest.raises(ToolError, match="pipeline files"):
            workspace.write(name, "x")
    with pytest.raises(ToolError, match="pipeline files"):
        workspace.delete(".github/workflows/ci.yml")
    assert (checkout / ".github" / "workflows" / "ci.yml").read_text() == "on: push\n"


def test_writes_and_deletes_are_recorded_by_path(checkout: Path) -> None:
    workspace = Workspace(checkout)

    workspace.write("src/new/mod.py", "x = 1\n")
    workspace.write("src/app.py", "value = 2\n")
    workspace.delete("src/app.py")

    assert workspace.written == {"src/new/mod.py"}
    assert workspace.deleted == {"src/app.py"}
    assert (checkout / "src" / "new" / "mod.py").read_text() == "x = 1\n"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_app.py", True),
        ("src/app.test.ts", True),
        ("src/__tests__/app.js", True),
        ("pkg/app_test.go", True),
        ("src/main/java/AppTest.java", True),
        ("src/app.py", False),
        ("package.json", False),
        ("contest/app.py", False),
    ],
)
def test_test_paths(path: str, expected: bool) -> None:
    assert is_test_path(path) is expected


def test_the_tester_may_only_write_test_files(checkout: Path) -> None:
    workspace = Workspace(checkout, only_tests)

    with pytest.raises(ToolError, match="only write test files"):
        workspace.write("src/app.py", "value = 3\n")
    with pytest.raises(ToolError, match="only write test files"):
        workspace.delete("src/app.py")
    workspace.write("tests/test_app.py", "def test_it(): pass\n")
    assert workspace.written == {"tests/test_app.py"}


async def test_tools_read_search_and_change_files(checkout: Path) -> None:
    workspace = Workspace(checkout)
    tools = {tool.spec.name: tool for tool in workspace_tools(workspace)}

    assert await tools["list_files"].run({}) == ".github/\nsrc/\ntests/"
    assert await tools["list_files"].run({"path": "src"}) == "src/app.py"
    assert await tools["read_file"].run(
        {"path": "src/app.py", "first_line": 2, "last_line": 2}
    ) == ("[lines 2-2 of 3]\nvalue = 1")
    assert await tools["search"].run({"text": "lodash"}) == "src/app.py:1: import lodash"
    assert await tools["search"].run({"text": "[core]"}) == "No match."
    with pytest.raises(ToolError, match="occurs 2 times"):
        await tools["replace_in_file"].run({"path": "src/app.py", "old": "value = 1", "new": "x"})
    await tools["replace_in_file"].run(
        {"path": "src/app.py", "old": "import lodash", "new": "import lodash as _"}
    )
    assert (checkout / "src" / "app.py").read_text().startswith("import lodash as _\n")
    assert "run_checks" not in tools


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "argument path is missing"),
        ({"path": 3}, "argument path must be of type string"),
        ({"path": "a", "first_line": True}, "argument first_line must be of type integer"),
        ({"path": "a", "mode": "x"}, "argument mode is not known"),
        ({"path": "a", "first_line": 2}, ""),
    ],
)
def test_arguments_are_checked_against_the_schema(arguments: dict[str, Any], expected: str) -> None:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "first_line": {"type": "integer"}},
        "required": ["path"],
    }

    assert argument_problem(schema, arguments) == expected


async def test_a_run_feeds_tool_results_back_and_ends_with_the_models_words(
    checkout: Path,
) -> None:
    model = ScriptedModel(
        calls(
            ("read_file", {"path": "src/app.py"}),
            ("read_file", {"path": "../outside.txt"}),
            ("format_disk", {}),
            ("write_file", {"path": "src/app.py"}),
        ),
        says("Nothing to do."),
    )
    events: list[str] = []

    run = await run_agent(
        model,
        system="s",
        task="t",
        tools=workspace_tools(Workspace(checkout)),
        on_event=events.append,
    )

    assert (run.summary, run.steps, run.finished) == ("Nothing to do.", 2, True)
    results = model.results(1)
    assert results[0][0].startswith("[lines 1-3 of 3]")
    assert results[1] == ("../outside.txt: only paths inside the repository are allowed.", True)
    assert results[2] == ("There is no tool format_disk.", True)
    assert results[3] == ("Call refused: argument content is missing.", True)
    assert events[1].startswith("read_file(path=../outside.txt) -> refused:")


async def test_a_run_stops_at_its_step_limit(checkout: Path) -> None:
    model = ScriptedModel(*(calls(("list_files", {})) for _ in range(3)))

    run = await run_agent(
        model, system="s", task="t", tools=workspace_tools(Workspace(checkout)), max_steps=3
    )

    assert (run.finished, run.steps) == (False, 3)


@pytest.mark.parametrize("stop", [Stop.LENGTH, Stop.REFUSAL])
async def test_a_cut_off_or_refused_answer_is_an_error(stop: Stop) -> None:
    with pytest.raises(ModelError):
        await run_agent(ScriptedModel(says("part", stop)), system="s", task="t", tools=[])


async def test_the_fixer_changes_code_and_can_run_the_checks(checkout: Path) -> None:
    workspace = Workspace(checkout)
    ran: list[str] = []

    async def run_checks() -> str:
        ran.append((checkout / "src" / "app.py").read_text())
        return "passed"

    model = ScriptedModel(
        calls(("write_file", {"path": "src/app.py", "content": "value = 2\n"})),
        calls(("run_checks", {})),
        says("Adapted app.py to the new API."),
    )
    task = CoderTask(
        "guard/demo",
        "Update lodash",
        [LODASH],
        ["package.json"],
        cause="own tests failed",
        feedback="x" * 40_000 + "TypeError: boom",
    )

    run = await run_coder(AgentRole.FIXER, model, workspace, task, run_checks=run_checks)

    assert run.summary == "Adapted app.py to the new API."
    assert ran == ["value = 2\n"]
    assert workspace.written == {"src/app.py"}
    text = model.requests[0].messages[0].text
    assert "- lodash: 4.17.20 -> 4.17.21 (patch), in package.json" in text
    assert "What went wrong: own tests failed" in text
    assert "[start cut]" in text
    assert text.rstrip().endswith("TypeError: boom\n</material>")
    assert "Never weaken a test" in model.requests[0].system


async def test_the_tester_cannot_touch_product_code(checkout: Path) -> None:
    workspace = Workspace(checkout, only_tests)
    model = ScriptedModel(
        calls(
            ("write_file", {"path": "src/app.py", "content": "value = 0\n"}),
            ("write_file", {"path": "tests/test_app.py", "content": "def test_it(): pass\n"}),
        ),
        says("Added one test."),
    )
    task = CoderTask("guard/demo", "Update lodash", [LODASH], ["package.json"])

    await run_coder(AgentRole.TESTER, model, workspace, task)

    assert model.results(1)[0] == ("src/app.py: the tester may only write test files.", True)
    assert workspace.written == {"tests/test_app.py"}
    assert "What went wrong" not in task_text(AgentRole.TESTER, task)


def verdict(decision: str, *findings: dict[str, Any], summary: str = "Looked.") -> dict[str, Any]:
    return {"decision": decision, "summary": summary, "findings": list(findings)}


BLOCKER = {"severity": "blocker", "text": "New host.", "path": "package-lock.json", "line": 4}
NOTE = {"severity": "note", "text": "Minor."}


def test_a_valid_verdict_is_read() -> None:
    approved = parse_verdict(ReviewerRole.SCOPE, verdict("approve", NOTE))
    refused = parse_verdict(ReviewerRole.SECURITY, verdict("request_changes", BLOCKER, NOTE))

    assert approved.kind is VerdictKind.APPROVE
    assert refused.kind is VerdictKind.REQUEST_CHANGES
    assert refused.findings[0].path == "package-lock.json"
    assert "[blocker] (package-lock.json:4) New host." in refused.as_feedback()


@pytest.mark.parametrize(
    "arguments",
    [
        verdict("approve", BLOCKER),
        verdict("request_changes"),
        verdict("request_changes", NOTE),
        verdict("lgtm"),
        verdict("approve", summary="  "),
        verdict("approve", {"severity": "critical", "text": "x"}),
        verdict("approve", {"severity": "note", "text": ""}),
        verdict("approve", {"severity": "note", "text": "x", "line": "4"}),
        {"decision": "approve", "summary": "ok"},
        {"decision": "approve", "summary": "ok", "findings": "none"},
        verdict("approve", *([NOTE] * 31)),
    ],
)
def test_a_verdict_that_breaks_the_rules_is_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(VerdictError):
        parse_verdict(ReviewerRole.SECURITY, arguments)


def review_input(files: dict[str, str | None] | None = None) -> ReviewInput:
    content = files or {}

    async def read_file(path: str) -> str | None:
        return content.get(path)

    return ReviewInput(
        "guard/demo",
        "Update lodash",
        [LODASH],
        [
            ChangedFile(
                "package.json", "modified", '-"lodash": "4.17.20"\n+"lodash": "4.17.21"', 1, 1
            )
        ],
        read_file,
        fixes=["GHSA-35jh-r3h4-6jhm"],
        evidence="own tests: passed",
        agent_notes=["Adapted app.py."],
    )


async def test_a_reviewer_reads_files_and_gives_a_verdict() -> None:
    model = ScriptedModel(
        calls(
            ("read_file", {"path": "index.js"}),
            ("read_file", {"path": "gone.js"}),
            # What a real model did: the repository's name in front, as in the task's text.
            ("read_file", {"path": "guard/demo/index.js"}),
            ("read_file", {"path": "./index.js"}),
        ),
        calls(("verdict", verdict("approve"))),
    )

    result = await review(model, ReviewerRole.BEHAVIOUR, review_input({"index.js": "code"}))

    assert result.kind is VerdictKind.APPROVE
    assert result.role is ReviewerRole.BEHAVIOUR
    found, missing, named, dotted = model.results(1)
    assert found == named == dotted == ("code", False)
    assert missing[1] is True
    assert "gone.js: there is no such file on the branch" in missing[0]
    assert "Changed files: package.json." in missing[0]
    assert "whether the software still does what it did" in model.requests[0].system
    task = model.requests[0].messages[0].text
    assert "GHSA-35jh-r3h4-6jhm" in task
    assert "own tests: passed" in task
    assert '+"lodash": "4.17.21"' in task
    assert [tool.name for tool in model.requests[0].tools] == ["read_file", "verdict"]


async def test_a_refused_verdict_can_be_corrected_once_more() -> None:
    model = ScriptedModel(
        calls(("verdict", verdict("request_changes", NOTE))),
        calls(("verdict", verdict("request_changes", BLOCKER))),
    )

    result = await review(model, ReviewerRole.SECURITY, review_input())

    assert result.kind is VerdictKind.REQUEST_CHANGES
    assert model.results(1)[0] == (
        "Verdict refused: a request for changes needs at least one blocker. Call verdict again.",
        True,
    )


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        ([says("Looks good to me, approve!")], "gave no verdict"),
        ([says("", Stop.REFUSAL)], "could not be asked: the model refused"),
        ([calls(("read_file", {"path": "a"}))] * 16, "did not finish within its step limit"),
        ([calls(("verdict", verdict("approve", BLOCKER)))] * 16, "did not finish"),
    ],
)
async def test_anything_but_a_valid_verdict_is_an_error(replies: list[Any], expected: str) -> None:
    result = await review(ScriptedModel(*replies), ReviewerRole.SCOPE, review_input())

    assert result.kind is VerdictKind.ERROR
    assert expected in result.summary


def test_lock_files_are_shown_short_with_the_hosts_they_add() -> None:
    lock = ChangedFile(
        "web/package-lock.json",
        "modified",
        '-  "resolved": "https://registry.npmjs.org/lodash/-/lodash-4.17.20.tgz"\n'
        '+  "resolved": "https://registry.npmjs.org/lodash/-/lodash-4.17.21.tgz"\n'
        '+  "resolved": "git+ssh://git@evil.example/x.git#abc"',
        2,
        1,
    )
    code = ChangedFile("src/a.js", "modified", "+" + "x" * 40_000, 1, 0)
    binary = ChangedFile("logo.png", "added")

    text = render_diff([lock, code, binary])

    assert text.index("=== logo.png") < text.index("=== src/a.js") < text.index("package-lock")
    assert "Hosts in added lines: evil.example, registry.npmjs.org" in text
    assert "lodash-4.17.21.tgz" not in text
    assert "[cut: the diff of this file is longer; use read_file]" in text
    assert "[no text diff" in text
