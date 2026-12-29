"""The policy of a repository and what it lets merge without a person."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from repo_guard.domain import ReviewerRole, UpdateKind

# Files that define what CI runs or how repo-guard itself treats the repository. A change
# to one of them can turn the checks off, so by default a person looks at it.
CI_FILE_PATTERNS = (
    ".github/workflows/*",
    ".github/actions/*",
    ".gitlab-ci.yml",
    ".gitlab-ci.yaml",
    ".gitlab/ci/*",
    ".forgejo/workflows/*",
    ".gitea/workflows/*",
    ".woodpecker.yml",
    ".woodpecker.yaml",
    ".woodpecker/*",
    ".circleci/*",
    ".drone.yml",
    ".travis.yml",
    "Jenkinsfile",
    "azure-pipelines.yml",
    "bitbucket-pipelines.yml",
    "renovate.json",
    "renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
    ".renovaterc.json5",
    ".github/renovate.json",
    ".github/renovate.json5",
    ".gitlab/renovate.json",
    ".gitlab/renovate.json5",
    # Who has to review, which files a diff shows, and what runs on a developer's machine.
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".github/CODEOWNERS",
    ".gitlab/CODEOWNERS",
    ".forgejo/CODEOWNERS",
    ".gitea/CODEOWNERS",
    ".forgejo/actions/*",
    ".gitea/actions/*",
    ".gitattributes",
    ".pre-commit-config.yaml",
)
_NO_PIPELINE = ("renovate", "codeowners", ".gitattributes", ".pre-commit")


def has_pipeline(paths: Iterable[str]) -> bool:
    """Whether a repository with these files has a pipeline of its own."""
    return any(
        is_ci_file(path) and not any(word in path.lower() for word in _NO_PIPELINE)
        for path in paths
    )


def is_ci_file(path: str) -> bool:
    """Whether a path (relative to the repository root) defines CI or repo-guard's rules."""
    clean = path.lstrip("/")
    for pattern in CI_FILE_PATTERNS:
        if pattern.endswith("/*"):
            if clean.startswith(pattern[:-1]):
                return True
        elif fnmatchcase(clean, pattern):
            return True
    return False


class RequiredCheck(BaseModel):
    """A check that has to succeed, and who has to have made it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    app: str = Field(min_length=1, max_length=100)


class Policy(BaseModel):
    """What repo-guard may do in one repository. The defaults are the documented ones."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    automerge: frozenset[UpdateKind] = frozenset(
        {UpdateKind.PATCH, UpdateKind.MINOR, UpdateKind.PIN, UpdateKind.DIGEST}
    )
    review: Literal["agents", "none"] = "agents"
    reviewers: tuple[ReviewerRole, ...] = (
        ReviewerRole.SECURITY,
        ReviewerRole.BEHAVIOUR,
        ReviewerRole.SCOPE,
    )
    max_rounds: int = Field(default=3, ge=0, le=10)
    own_tests: Literal["required", "off"] = "required"
    write_tests: bool = True
    require_ci: Literal["always", "when-present", "never"] = "when-present"
    ci_files: Literal["human", "auto"] = "human"
    required_checks: tuple[RequiredCheck, ...] = Field(default=(), max_length=20)
    merge_method: Literal["merge", "squash", "rebase"] = "squash"
    minimum_release_age_days: int = Field(default=3, ge=0, le=90)
    scan_interval_hours: int = Field(default=6, ge=1, le=24 * 30)
    scan_on_push: bool = True  # look soon after a watched branch moved
    max_open_changes: int = Field(default=5, ge=1, le=50)
    # Whether Renovate may run the repository's Gradle wrapper to renew its files.
    build_wrappers: bool = False

    def merged(self, overrides: dict[str, Any]) -> Policy:
        """This policy with some settings replaced; unknown or invalid settings raise."""
        return Policy.model_validate({**self.model_dump(), **overrides})


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


def allows_automerge(policy: Policy, kinds: frozenset[UpdateKind], touches_ci: bool) -> Decision:
    """Whether a change with these kinds of update may merge without a person."""
    if not kinds:
        return Decision(False, "the kind of update is unknown")
    refused = sorted(kind.value for kind in kinds if kind not in policy.automerge)
    if refused:
        return Decision(False, f"the policy leaves {', '.join(refused)} updates to a person")
    if touches_ci and policy.ci_files == "human":
        return Decision(False, "the change touches CI definitions")
    return Decision(True)
