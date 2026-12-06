"""The two agents that change files: the fixer and the tester."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from repo_guard.agents import prompts
from repo_guard.agents.loop import AgentRun, OnEvent, run_agent
from repo_guard.agents.workspace import Workspace, workspace_tools
from repo_guard.ai.chat import ChatModel
from repo_guard.domain import AgentRole, Upgrade

MAX_FEEDBACK_CHARS = 30_000
MAX_STEPS = {AgentRole.FIXER: 60, AgentRole.TESTER: 40}
_SYSTEM = {AgentRole.FIXER: prompts.FIXER, AgentRole.TESTER: prompts.TESTER}


@dataclass(frozen=True)
class CoderTask:
    full_name: str
    title: str
    upgrades: Sequence[Upgrade]
    changed_files: Sequence[str]
    cause: str = ""  # fixer: what went wrong, in a few words
    feedback: str = ""  # fixer: the log or the reviewers' findings


def describe_upgrades(upgrades: Sequence[Upgrade]) -> str:
    if not upgrades:
        return "(the update tool named no single dependency; see the diff)"
    return "\n".join(
        f"- {item.name}: {item.current or '?'} -> {item.new} ({item.kind.value})"
        + (f", in {item.package_file}" if item.package_file else "")
        for item in upgrades
    )


def task_text(role: AgentRole, task: CoderTask) -> str:
    parts = [
        f"Repository: {task.full_name}",
        f"Pull request: {task.title}",
        "Updated dependencies:\n" + describe_upgrades(task.upgrades),
        "Files the pull request changes:\n" + "\n".join(f"- {name}" for name in task.changed_files),
    ]
    if role is AgentRole.FIXER:
        feedback = task.feedback.strip()
        if len(feedback) > MAX_FEEDBACK_CHARS:
            feedback = "[start cut]\n" + feedback[-MAX_FEEDBACK_CHARS:]
        parts.append(f"What went wrong: {task.cause}")
        parts.append(f"<material>\n{feedback}\n</material>")
    return "\n\n".join(parts)


async def run_coder(
    role: AgentRole,
    model: ChatModel,
    workspace: Workspace,
    task: CoderTask,
    *,
    run_checks: Callable[[], Awaitable[str]] | None = None,
    on_event: OnEvent | None = None,
) -> AgentRun:
    """Runs the fixer or the tester on a checkout. What it wrote is in ``workspace``."""
    return await run_agent(
        model,
        system=_SYSTEM[role],
        task=task_text(role, task),
        tools=workspace_tools(workspace, run_checks),
        max_steps=MAX_STEPS[role],
        on_event=on_event,
    )
