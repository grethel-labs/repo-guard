"""The one comment repo-guard keeps on a pull request: where the change stands and why."""

from __future__ import annotations

import re
from collections.abc import Mapping

from repo_guard.domain import ChangeState, CheckState, CiState, ReviewerRole, Verdict
from repo_guard.policy import Policy

MARKER = "<!-- repo-guard -->"
_MARKDOWN = re.compile(r"[\\`*_\[\]|~!]")
_STATE_WORDS = {
    ChangeState.WORKING: "working",
    ChangeState.WAITING: "waiting",
    ChangeState.READY: "ready for a person to merge",
    ChangeState.NEEDS_HUMAN: "needs a person",
    ChangeState.MERGED: "merged",
    ChangeState.CLOSED: "closed",
    ChangeState.REVERT_PROPOSED: "revert proposed",
}


def render_comment(
    *,
    state: ChangeState,
    reason: str,
    head_sha: str,
    policy: Policy,
    own_tests: CheckState,
    own_tests_reason: str,
    ci_required: bool,
    ci: CiState,
    required: CiState = CiState.NONE,
    verdicts: Mapping[ReviewerRole, Verdict],
    rounds: int,
) -> str:
    lines = [
        MARKER,
        "### repo-guard",
        "",
        f"**State:** {_STATE_WORDS[state]}" + (f" - {_one_line(reason)}" if reason else ""),
        f"Commit `{head_sha[:10]}`, repair rounds used: {rounds} of {policy.max_rounds}",
        "",
        "| Check | Result |",
        "|---|---|",
    ]
    if policy.own_tests == "required":
        tests = "not run yet" if own_tests is CheckState.NONE else own_tests.value
        if own_tests_reason and own_tests is not CheckState.PASSED:
            tests += f" - {_one_line(own_tests_reason)}"
        lines.append(f"| Own tests | {tests} |")
    else:
        lines.append("| Own tests | off by policy |")
    if ci_required:
        lines.append(f"| Pipeline of the repository | {ci.value} |")
    else:
        lines.append("| Pipeline of the repository | not required |")
    if required is not CiState.NONE:
        lines.append(f"| Required checks | {required.value} |")
    if policy.review == "agents":
        for role in policy.reviewers:
            verdict = verdicts.get(role)
            result = "not reviewed yet"
            if verdict:
                result = f"{verdict.kind.value} - {_one_line(verdict.summary)}"
            lines.append(f"| Review: {role.value} | {result} |")
    else:
        lines.append("| Review | off by policy |")
    findings = [
        f"- **{verdict.role.value}**, {finding.severity}"
        + (f", {_one_line(finding.path)}:{finding.line}" if finding.path else "")
        + f": {_one_line(finding.text)}"
        for verdict in verdicts.values()
        for finding in verdict.findings
    ]
    if findings:
        lines += ["", "<details><summary>Findings of the reviewers</summary>", "", *findings]
        lines += ["", "</details>"]
    lines += [
        "",
        "repo-guard merges only the commit named above, and only when its policy allows it.",
    ]
    return "\n".join(lines)


def _one_line(text: str, limit: int = 300) -> str:
    """Text from a model or a log as plain words: no table cells, no HTML, no code spans,
    no links or pictures, and no mention that would notify somebody."""
    flat = " ".join(text.split())
    flat = flat[:limit] + ("..." if len(flat) > limit else "")
    flat = flat.replace("&", "&amp;").replace("<", "&lt;").replace("@", "&#64;")
    flat = _MARKDOWN.sub(r"\\\g<0>", flat)
    return flat.replace("://", ":&#47;&#47;")
