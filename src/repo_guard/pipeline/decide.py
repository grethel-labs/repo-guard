"""The next step of a change, decided from facts alone.

``decide`` is a pure function. Everything it reads is in the ``Snapshot``; every fact in
the snapshot belongs to the commit named by ``head_sha``. The server builds a snapshot,
calls ``decide`` and carries out the action it returns.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from repo_guard.domain import (
    AgentRole,
    CheckState,
    CiState,
    PrState,
    ReviewerRole,
    UpdateKind,
    Verdict,
    VerdictKind,
)
from repo_guard.platforms.base import CiStatus
from repo_guard.policy import Policy, RequiredCheck, allows_automerge


@dataclass(frozen=True)
class Snapshot:
    pr_state: PrState
    head_sha: str
    policy: Policy
    kinds: frozenset[UpdateKind]
    touches_ci: bool = False
    conflicted: bool = False
    agent_commits: bool = False  # an agent pushed to the branch, so Renovate leaves it alone
    job_running: bool = False
    rounds: int = 0  # fixer rounds used so far
    tester_done: bool = False
    own_tests: CheckState = CheckState.NONE
    own_tests_log: str = ""
    agent_failed: str = ""  # an agent's job for this commit ended in an error
    fixer_stuck: str = ""  # the fixer's words when it changed nothing for this commit
    ci_required: bool = False
    ci: CiState = CiState.NONE
    ci_summary: str = ""
    ci_waited_out: bool = False
    required: CiState = CiState.NONE  # of the policy's required checks; NONE: there are none
    required_summary: str = ""
    verdicts: Mapping[ReviewerRole, Verdict] = field(default_factory=dict)
    review_retried: bool = False
    models: frozenset[AgentRole] = frozenset()
    merge_refused: str = ""  # the platform's answer when it refused to merge this commit


@dataclass(frozen=True)
class Wait:
    reason: str


@dataclass(frozen=True)
class RunTester:
    pass


@dataclass(frozen=True)
class RunVerify:
    pass


@dataclass(frozen=True)
class RunFixer:
    cause: str  # "own tests", "CI" or "review"
    feedback: str


@dataclass(frozen=True)
class RunReviews:
    roles: tuple[ReviewerRole, ...]


@dataclass(frozen=True)
class Merge:
    sha: str


@dataclass(frozen=True)
class AskHuman:
    reason: str
    ready: bool = False  # every gate is green; only the policy keeps the merge for a person


@dataclass(frozen=True)
class Finished:
    outcome: PrState


Action = Wait | RunTester | RunVerify | RunFixer | RunReviews | Merge | AskHuman | Finished


def decide(s: Snapshot) -> Action:
    if s.pr_state is not PrState.OPEN:
        return Finished(s.pr_state)
    if s.job_running:
        return Wait("a job for this change is running")
    if s.conflicted:
        if s.agent_commits:
            return AskHuman("the branch conflicts with its base and carries agent commits")
        return Wait("Renovate rebases the branch at the next scan")
    if s.agent_failed:
        return AskHuman(s.agent_failed)
    if s.policy.own_tests == "required":
        if s.policy.write_tests and not s.tester_done:
            if AgentRole.TESTER not in s.models:
                return AskHuman("no model is set for the tester")
            return RunTester()
        if s.own_tests is CheckState.NONE:
            return RunVerify()
        if s.own_tests is CheckState.ERROR:
            return AskHuman(f"own tests could not run: {s.own_tests_log}")
        if s.own_tests is CheckState.FAILED:
            return _fix(s, "own tests", s.own_tests_log)

    if s.ci_required:
        if s.ci is CiState.FAILURE:
            return _fix(s, "CI", s.ci_summary)
        if s.ci is not CiState.SUCCESS:
            if s.ci_waited_out:
                return AskHuman("CI gave no result for this commit in time")
            return Wait("CI has not finished")

    if s.required is CiState.FAILURE:
        return AskHuman(f"a required check did not succeed: {s.required_summary}")
    if s.required is CiState.PENDING:
        if s.ci_waited_out:
            return AskHuman(f"a required check gave no result in time: {s.required_summary}")
        return Wait(f"waiting for a required check: {s.required_summary}")

    if s.policy.review == "agents":
        reviewed = _reviews(s)
        if reviewed is not None:
            return reviewed

    if s.merge_refused:
        return AskHuman(f"the platform refused the merge: {s.merge_refused}")
    gate = allows_automerge(s.policy, s.kinds, s.touches_ci)
    if not gate.allowed:
        return AskHuman(gate.reason, ready=True)
    return Merge(s.head_sha)


def required_state(required: tuple[RequiredCheck, ...], ci: CiStatus) -> tuple[CiState, str]:
    """What the checks of one commit say about the required ones, and which are not met.

    Only the expected app's checks count, and of those only a success. No result is
    "pending", so it never passes.
    """
    states: set[CiState] = set()
    unmet: list[str] = []
    for wanted in required:
        label = f"{wanted.name} ({wanted.app})"
        found = [c for c in ci.checks if (c.name, c.app) == (wanted.name, wanted.app)]
        bad = [c for c in found if c.state is not CiState.PENDING and c.outcome != "success"]
        if bad:
            states.add(CiState.FAILURE)
            unmet.append(f"{label}: {bad[0].outcome or bad[0].state.value}")
        elif not found or any(c.state is CiState.PENDING for c in found):
            states.add(CiState.PENDING)
            unmet.append(f"{label}: {'not finished' if found else 'no result'}")
        else:
            states.add(CiState.SUCCESS)
    for state in (CiState.FAILURE, CiState.PENDING, CiState.SUCCESS):
        if state in states:
            return state, ", ".join(unmet)
    return CiState.NONE, ""


def _reviews(s: Snapshot) -> Action | None:
    """The step the reviews call for, or None when every reviewer approved."""
    roles = s.policy.reviewers
    if not roles:
        return None
    if AgentRole.REVIEWER not in s.models:
        return AskHuman("no model is set for the reviewers")
    missing = tuple(role for role in roles if role not in s.verdicts)
    if missing:
        return RunReviews(missing)
    failed = tuple(role for role in roles if s.verdicts[role].kind is VerdictKind.ERROR)
    if failed:
        if s.review_retried:
            names = ", ".join(role.value for role in failed)
            return AskHuman(f"no valid verdict from the reviewer for {names}")
        return RunReviews(failed)
    objecting = tuple(
        role for role in roles if s.verdicts[role].kind is VerdictKind.REQUEST_CHANGES
    )
    objections = [s.verdicts[role] for role in objecting]
    if objections and s.fixer_stuck and not s.review_retried:
        # The fixer found nothing to change: the objection may rest on a mistake. The same
        # reviewers look once more and get the fixer's words; only they can withdraw it.
        return RunReviews(objecting)
    if objections:
        return _fix(s, "review", "\n\n".join(v.as_feedback() for v in objections))
    return None


def _fix(s: Snapshot, cause: str, feedback: str) -> Action:
    if s.fixer_stuck:
        return AskHuman(f"{cause} failed and the fixer could not repair it: {s.fixer_stuck}")
    if s.rounds >= s.policy.max_rounds:
        return AskHuman(f"{cause} still not green after {s.rounds} rounds")
    if AgentRole.FIXER not in s.models:
        return AskHuman(f"{cause} failed and no model is set for the fixer")
    return RunFixer(cause, feedback)
