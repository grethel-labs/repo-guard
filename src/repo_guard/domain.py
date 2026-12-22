"""The words of the domain, shared by server and runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class PlatformKind(StrEnum):
    GITHUB = "github"
    GITLAB = "gitlab"
    FORGEJO = "forgejo"
    GITEA = "gitea"


class UpdateKind(StrEnum):
    """What an update changes, in Renovate's terms, reduced to what a policy can name."""

    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"
    PIN = "pin"
    DIGEST = "digest"
    LOCKFILE = "lockfile"
    OTHER = "other"

    @classmethod
    def from_renovate(cls, update_type: str | None) -> UpdateKind:
        return _RENOVATE_KINDS.get(update_type or "", cls.OTHER)


_RENOVATE_KINDS = {
    "major": UpdateKind.MAJOR,
    "minor": UpdateKind.MINOR,
    "patch": UpdateKind.PATCH,
    "bump": UpdateKind.PATCH,
    "pin": UpdateKind.PIN,
    "pinDigest": UpdateKind.PIN,
    "digest": UpdateKind.DIGEST,
    "lockFileMaintenance": UpdateKind.LOCKFILE,
}


class ReviewerRole(StrEnum):
    SECURITY = "security"
    BEHAVIOUR = "behaviour"
    SCOPE = "scope"


class AgentRole(StrEnum):
    """The roles a model can be set for. Reviewers share one setting."""

    FIXER = "fixer"
    TESTER = "tester"
    REVIEWER = "reviewer"


class PrState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class CheckState(StrEnum):
    """The result of repo-guard's own tests for one commit."""

    NONE = "none"
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"  # the tests could not be run at all; nothing is known about the code


class CiState(StrEnum):
    """The platform's CI result for one commit."""

    NONE = "none"
    PENDING = "pending"
    SUCCESS = "success"
    FAILURE = "failure"


class VerdictKind(StrEnum):
    APPROVE = "approve"
    REQUEST_CHANGES = "request_changes"
    ERROR = "error"


class ChangeState(StrEnum):
    """Where a change stands, as the web app shows it."""

    WORKING = "working"
    WAITING = "waiting"
    READY = "ready"  # every gate is green; the policy leaves the merge to a person
    NEEDS_HUMAN = "needs_human"
    MERGED = "merged"
    CLOSED = "closed"
    REVERT_PROPOSED = "revert_proposed"


class JobKind(StrEnum):
    SCAN = "scan"
    UPDATE = "update"
    VERIFY = "verify"
    AGENT = "agent"
    REVERT = "revert"
    CHECK = "check"  # a pipeline asks about one commit


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class ReviewFinding:
    severity: str  # "blocker" or "note"
    text: str
    path: str = ""
    line: int = 0


@dataclass(frozen=True)
class Verdict:
    role: ReviewerRole
    kind: VerdictKind
    summary: str
    findings: tuple[ReviewFinding, ...] = ()

    def as_feedback(self) -> str:
        lines = [f"Reviewer {self.role.value}: {self.summary}"]
        for finding in self.findings:
            where = f" ({finding.path}:{finding.line})" if finding.path else ""
            lines.append(f"- [{finding.severity}]{where} {finding.text}")
        return "\n".join(lines)


@dataclass(frozen=True)
class Package:
    """One dependency at an exact version, as found in a repository."""

    ecosystem: str  # OSV ecosystem name
    name: str
    version: str
    manager: str = ""
    package_file: str = ""
    dep_type: str = ""


@dataclass(frozen=True)
class Finding:
    """One known vulnerability that affects one package of a repository."""

    vuln_id: str
    package: Package
    summary: str = ""
    aliases: tuple[str, ...] = ()
    severity: str = ""  # CVSS vector or the database's own word; empty when not given
    fixed_versions: tuple[str, ...] = ()
    url: str = ""
    branch: str = ""  # the watched branch it is on; "" is the default branch


@dataclass(frozen=True)
class Upgrade:
    """One dependency moved by a change."""

    name: str
    datasource: str
    current: str
    new: str
    kind: UpdateKind
    package_file: str = ""


@dataclass(frozen=True)
class Checks:
    """How repo-guard tests a repository itself."""

    image: str
    install: tuple[str, ...] = ()  # with the registries reachable
    test: tuple[str, ...] = ()  # without a way out
    extra_hosts: tuple[str, ...] = field(default=())
    prepare: tuple[str, ...] = ()  # after the installation, without a way out
    registries: tuple[str, ...] = ()  # which registries the installation needs; () is all
