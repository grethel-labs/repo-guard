"""A reviewer: one model, one area, one verdict. It reads; it cannot change anything."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from repo_guard.agents import prompts
from repo_guard.agents.coder import describe_upgrades
from repo_guard.agents.loop import AgentTool, OnEvent, ToolError, run_agent
from repo_guard.ai.chat import ChatModel, ModelError, ToolSpec
from repo_guard.domain import ReviewerRole, ReviewFinding, Upgrade, Verdict, VerdictKind
from repo_guard.platforms.base import ChangedFile

MAX_DIFF_CHARS = 120_000
MAX_PATCH_CHARS = 30_000
MAX_READ_CHARS = 60_000
MAX_STEPS = 16
MAX_FINDINGS = 30
LOCK_FILES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "Cargo.lock",
        "go.sum",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "composer.lock",
        "Gemfile.lock",
    }
)
_HOST = re.compile(r"(?:https?|git\+https?|git\+ssh|ssh|git)://(?:[^@/\s\"']+@)?([A-Za-z0-9.-]+)")

ReadFile = Callable[[str], Awaitable[str | None]]

VERDICT_TOOL = ToolSpec(
    name="verdict",
    description="Gives your judgement of the pull request. Call it exactly once, at the end.",
    parameters={
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["approve", "request_changes"]},
            "summary": {
                "type": "string",
                "description": "One or two sentences: what you checked and what you found.",
            },
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "severity": {"type": "string", "enum": ["blocker", "note"]},
                        "text": {"type": "string"},
                        "path": {"type": "string"},
                        "line": {"type": "integer"},
                    },
                    "required": ["severity", "text"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["decision", "summary", "findings"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True)
class ReviewInput:
    full_name: str
    title: str
    upgrades: Sequence[Upgrade]
    files: Sequence[ChangedFile]
    read_file: ReadFile  # a file of the reviewed commit, or None when it does not exist
    fixes: Sequence[str] = ()  # vulnerabilities this change is meant to remove
    evidence: str = ""  # results of own tests and of the repository's pipeline
    agent_notes: Sequence[str] = ()  # what earlier agents said they did


class VerdictError(Exception):
    """The model's verdict breaks the rules for a verdict."""


def parse_verdict(role: ReviewerRole, arguments: dict[str, Any]) -> Verdict:
    """Turns the arguments of the verdict tool into a verdict, or refuses them."""
    decision = arguments.get("decision")
    summary = arguments.get("summary")
    raw = arguments.get("findings")
    if decision not in ("approve", "request_changes"):
        raise VerdictError("the decision must be approve or request_changes")
    if not isinstance(summary, str) or not summary.strip():
        raise VerdictError("a summary is needed")
    if not isinstance(raw, list) or len(raw) > MAX_FINDINGS:
        raise VerdictError(f"findings must be a list of at most {MAX_FINDINGS}")
    findings = []
    for item in raw:
        if not isinstance(item, dict):
            raise VerdictError("each finding must be an object")
        severity, text = item.get("severity"), item.get("text")
        path, line = item.get("path", ""), item.get("line", 0)
        if severity not in ("blocker", "note"):
            raise VerdictError("a finding's severity must be blocker or note")
        if not isinstance(text, str) or not text.strip():
            raise VerdictError("each finding needs a text")
        if not isinstance(path, str) or isinstance(line, bool) or not isinstance(line, int):
            raise VerdictError("a finding's path must be text and its line a number")
        findings.append(ReviewFinding(severity, text.strip(), path, max(line, 0)))
    blockers = sum(1 for finding in findings if finding.severity == "blocker")
    if decision == "approve" and blockers:
        raise VerdictError("an approval cannot carry a blocker")
    if decision == "request_changes" and not blockers:
        raise VerdictError("a request for changes needs at least one blocker")
    kind = VerdictKind.APPROVE if decision == "approve" else VerdictKind.REQUEST_CHANGES
    return Verdict(role, kind, summary.strip(), tuple(findings))


def is_lock_file(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in LOCK_FILES


def render_diff(files: Sequence[ChangedFile]) -> str:
    """The diff as a reviewer sees it.

    Lock files are long and generated. They are shown in short form, with the
    hosts their added lines point to, which is what matters in them.
    """
    parts: list[str] = []
    budget = MAX_DIFF_CHARS
    for file in sorted(files, key=lambda item: (is_lock_file(item.path), item.path)):
        head = f"=== {file.path} ({file.status}, +{file.additions} -{file.deletions})"
        if not file.patch:
            parts.append(f"{head}\n[no text diff: binary, too large, or not sent by the platform]")
            continue
        if is_lock_file(file.path):
            added = [line for line in file.patch.splitlines() if line.startswith("+")]
            hosts = sorted({host.lower() for line in added for host in _HOST.findall(line)})
            listed = ", ".join(hosts) if hosts else "none"
            parts.append(
                f"{head}\n[lock file, shown in short form; read_file shows all of it]\n"
                f"Hosts in added lines: {listed}"
            )
            continue
        patch = file.patch
        if len(patch) > min(MAX_PATCH_CHARS, budget):
            patch = patch[: max(min(MAX_PATCH_CHARS, budget), 0)]
            patch += "\n[cut: the diff of this file is longer; use read_file]"
        budget -= len(patch)
        parts.append(f"{head}\n{patch}")
    return "\n\n".join(parts)


def review_text(data: ReviewInput) -> str:
    parts = [
        f"Repository: {data.full_name}",
        f"Pull request: {data.title}",
        "Updated dependencies:\n" + describe_upgrades(data.upgrades),
    ]
    if data.fixes:
        parts.append(
            "Known vulnerabilities this update is meant to remove: " + ", ".join(data.fixes)
        )
    if data.evidence:
        parts.append(f"Test results:\n<material>\n{data.evidence.strip()}\n</material>")
    if data.agent_notes:
        notes = "\n".join(f"- {note}" for note in data.agent_notes)
        parts.append(f"What agents said they changed (check it, do not trust it):\n{notes}")
    parts.append(f"The diff:\n<material>\n{render_diff(data.files)}\n</material>")
    return "\n\n".join(parts)


async def review(
    model: ChatModel, role: ReviewerRole, data: ReviewInput, *, on_event: OnEvent | None = None
) -> Verdict:
    """Asks one reviewer. Anything but a valid verdict is an error, never an approval."""

    async def read_file(arguments: dict[str, Any]) -> str:
        # Models tend to put the repository's name or a slash in front of a path.
        asked = arguments["path"].strip()
        path = asked.removeprefix("./").lstrip("/")
        content = await data.read_file(path) if path else None
        if content is None and path.startswith(f"{data.full_name}/"):
            content = await data.read_file(path.removeprefix(f"{data.full_name}/"))
        if content is None:
            changed = ", ".join(file.path for file in data.files[:20]) or "none"
            raise ToolError(
                f"{asked}: there is no such file on the branch. Paths start at the repository's "
                f"root, as in the diff. Changed files: {changed}. Folders cannot be read."
            )
        if len(content) > MAX_READ_CHARS:
            return content[:MAX_READ_CHARS] + "\n[cut: the file is longer]"
        return content

    async def verdict(arguments: dict[str, Any]) -> str:
        try:
            parse_verdict(role, arguments)
        except VerdictError as error:
            raise ToolError(f"Verdict refused: {error}. Call verdict again.") from error
        given.append(arguments)
        return "recorded"

    given: list[dict[str, Any]] = []
    tools = [
        AgentTool(
            ToolSpec(
                name="read_file",
                description=(
                    "Reads a text file of the branch under review. The path starts at the "
                    "repository's root, for example package.json or src/app.py."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            read_file,
        ),
        AgentTool(VERDICT_TOOL, verdict, ends_run=True),
    ]
    try:
        run = await run_agent(
            model,
            system=prompts.reviewer(role),
            task=review_text(data),
            tools=tools,
            max_steps=MAX_STEPS,
            on_event=on_event,
        )
    except ModelError as error:
        return Verdict(role, VerdictKind.ERROR, f"The reviewer could not be asked: {error}")
    if not given:
        reason = "gave no verdict" if run.finished else "did not finish within its step limit"
        return Verdict(role, VerdictKind.ERROR, f"The reviewer {reason}.")
    return parse_verdict(role, given[-1])
