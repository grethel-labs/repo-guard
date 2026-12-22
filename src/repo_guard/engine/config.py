"""The configuration repo-guard gives Renovate for one repository and one run."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, Literal

from repo_guard.domain import Finding, PlatformKind
from repo_guard.policy import Policy
from repo_guard.vulns.ecosystems import ECOSYSTEM_DATASOURCE

BRANCH_PREFIX = "repo-guard/"
# Renovate leaves a branch alone once it carries a commit by another author. The agents
# commit as AGENT_AUTHOR, so their work is never overwritten by a rebase.
RENOVATE_AUTHOR = "repo-guard <repo-guard@users.noreply.invalid>"
AGENT_NAME = "repo-guard agent"
AGENT_EMAIL = "repo-guard-agent@users.noreply.invalid"
SECURITY_LABEL = "security"

_API_PATH = {
    PlatformKind.GITHUB: "",
    PlatformKind.GITLAB: "/api/v4",
    PlatformKind.FORGEJO: "/api/v1",
    PlatformKind.GITEA: "/api/v1",
}


def renovate_endpoint(kind: PlatformKind, base_url: str) -> str:
    """The API address as Renovate wants it, from a connection's address."""
    return base_url.rstrip("/") + _API_PATH[kind] + "/"


def renovate_config(
    *,
    kind: PlatformKind,
    base_url: str,
    full_name: str,
    policy: Policy,
    mode: Literal["lookup", "update"],
    report_path: str,
    findings: Iterable[Finding] = (),
    direct: Iterable[tuple[str, str]] = (),
    branches: Iterable[str] = (),
    default_branch: str = "",
) -> dict[str, Any]:
    """``direct`` names the (ecosystem, name) pairs Renovate itself can update.

    A finding in any other package can only be fixed by renewing the lock file.
    ``branches`` are watched besides the default branch and get updates of their own.
    """
    direct_set = set(direct)
    vulnerable = sorted({(f.package.ecosystem, f.package.name) for f in findings})
    rules = [
        {
            "matchDatasources": [ECOSYSTEM_DATASOURCE[ecosystem]],
            "matchPackageNames": [name],
            "minimumReleaseAge": None,
            "addLabels": [SECURITY_LABEL],
            "prPriority": 10,
            "schedule": ["at any time"],
        }
        for ecosystem, name in vulnerable
        if (ecosystem, name) in direct_set and ecosystem in ECOSYSTEM_DATASOURCE
    ]
    config: dict[str, Any] = {
        "platform": kind.value,
        "endpoint": renovate_endpoint(kind, base_url),
        "repositories": [full_name],
        "onboarding": False,
        "requireConfig": "optional",
        "gitAuthor": RENOVATE_AUTHOR,
        "reportType": "file",
        "reportPath": report_path,
        "persistRepoData": False,
        # Renovate's own defaults, written down because they matter here: nothing the
        # repository brings along is run, neither install scripts nor its build wrappers.
        "allowScripts": False,
        "allowPlugins": False,
        "allowedCommands": [],
        "allowedUnsafeExecutions": ["gradleWrapper"] if policy.build_wrappers else [],
        "exposeAllEnv": False,
        "prHourlyLimit": 0,
        "prConcurrentLimit": policy.max_open_changes,
        "labels": ["dependencies"],
        "packageRules": rules,
        # What a repository's own Renovate file must not change: repo-guard finds its
        # pull requests by the prefix, and it alone decides about merging.
        "force": {
            "branchPrefix": BRANCH_PREFIX,
            "automerge": False,
            "platformAutomerge": False,
            "dependencyDashboard": {"enabled": False},
        },
    }
    if watched := sorted(set(branches)):
        config["force"]["baseBranchPatterns"] = ["$default", *watched]
        # The forced prefix takes the place of Renovate's own one per base branch. Without
        # this, the same update for two bases would share one branch. Those for the default
        # branch keep their names, so that their pull requests stay when others are added.
        config["force"]["additionalBranchPrefix"] = (
            f"{{{{#if (equals baseBranch {json.dumps(default_branch)})}}}}{{{{else}}}}"
            "{{{baseBranch}}}-{{/if}}"
        )
    if policy.minimum_release_age_days:
        config["minimumReleaseAge"] = f"{policy.minimum_release_age_days} days"
    if any(pair not in direct_set for pair in vulnerable):
        config["lockFileMaintenance"] = {"enabled": True, "schedule": ["at any time"]}
    if mode == "lookup":
        config["dryRun"] = "lookup"
    return config
