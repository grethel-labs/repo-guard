"""What server and runner say to each other.

A runner's answers are checked against these shapes before the server uses them.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from repo_guard.domain import AgentRole, Checks, CheckState, JobKind, PlatformKind

# What a server leaves for the runner beside it in a shared folder.
LOCAL_RUNNER_FILE = "runner.token"
CA_FILE = "ca.pem"

RegistryName = Literal["npm", "pypi", "go", "crates", "maven", "rubygems", "nuget", "packagist"]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepositoryRef(_Wire):
    kind: PlatformKind
    base_url: str
    full_name: str
    clone_url: str
    default_branch: str
    ca_pem: str = ""


class GitCredential(_Wire):
    username: str
    token: str


class ChecksSpec(_Wire):
    image: str
    install: list[str] = []
    prepare: list[str] = []
    test: list[str] = []
    extra_hosts: list[str] = []
    registries: list[RegistryName] = []

    def to_checks(self) -> Checks:
        return Checks(
            self.image,
            tuple(self.install),
            tuple(self.test),
            tuple(self.extra_hosts),
            tuple(self.prepare),
            tuple(self.registries),
        )


class RenovateBody(_Wire):
    """A scan looks things up; an update lets Renovate write branches and pull requests."""

    config: dict[str, Any]
    github_com_token: str = ""


class ScanBody(RenovateBody):
    """``branches`` are looked at besides the default branch, for their installed packages."""

    branches: list[str] = []


class CheckBody(_Wire):
    """What a pipeline asks about: a commit, and the one it is compared with."""

    sha: str
    base_sha: str


class VerifyBody(_Wire):
    branch: str
    sha: str
    checks: ChecksSpec | None = None


class AgentBody(_Wire):
    role: AgentRole
    branch: str
    sha: str
    title: str
    upgrades: list[dict[str, Any]] = []
    changed_files: list[str] = []
    cause: str = ""
    feedback: str = ""
    checks: ChecksSpec | None = None


class RevertBody(_Wire):
    base: str = ""  # the branch that got the merge; empty is the default branch
    merge_sha: str
    branch: str  # the new branch that carries the revert
    title: str


class Order(_Wire):
    """One job as a runner gets it: what to do, where, and the credential for it."""

    job_id: int
    kind: JobKind
    repository: RepositoryRef
    credential: GitCredential
    registry_hosts: list[str] = []
    body: dict[str, Any]


class CheckOutcome(_Wire):
    state: CheckState
    reason: str = ""
    log: str = ""
    refused_hosts: list[str] = []


class ScanResult(_Wire):
    report: dict[str, Any]  # Renovate's report of a lookup
    sbom: dict[str, Any] | None = None  # CycloneDX; None when no SBOM tool is installed
    has_ci: bool = False
    note: str = ""
    branch_sboms: dict[str, dict[str, Any]] = {}  # of the other watched branches
    missing_branches: list[str] = []


class CommitInventory(_Wire):
    """What is installed at a commit and at the one it is compared with (CycloneDX)."""

    sbom: dict[str, Any]
    base_sbom: dict[str, Any]


class UpdateResult(_Wire):
    report: dict[str, Any]


class VerifyResult(_Wire):
    sha: str  # the commit the runner found on the branch
    check: CheckOutcome | None = None  # None when that was not the commit asked for


class AgentResult(_Wire):
    sha: str  # the commit the runner found on the branch
    new_sha: str = ""  # the commit after the agent's push; empty when nothing was pushed
    summary: str = ""
    finished: bool = True
    written: list[str] = []
    check: CheckOutcome | None = None


class RevertResult(_Wire):
    pushed: bool
    message: str = ""


class Completion(_Wire):
    ok: bool
    error: str = ""
    result: dict[str, Any] = {}


class LogLines(_Wire):
    text: str


class Hello(_Wire):
    version: str = ""
    checks_only: bool = False  # a pipeline's question must not wait behind a long scan


class Authority(_Wire):
    """The server's own authority, for the runner beside it."""

    ca_pem: str
    proof: str  # see ``authority_proof``


def authority_proof(token: str, ca_pem: str) -> str:
    """Shows that whoever hands out this certificate knows the runner's token."""
    message = b"repo-guard authority v1\n" + ca_pem.encode()
    return hmac.new(token.encode(), message, hashlib.sha256).hexdigest()
