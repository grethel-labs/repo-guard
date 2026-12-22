"""What a pipeline asks for: which known vulnerabilities would this commit bring in?

A run compares what is installed at a commit with what is installed at another one,
usually the head of the branch the commit is meant for. The runner lists both with the
SBOM tool and runs nothing of the repository; the server asks the vulnerability service.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from repo_guard.domain import Finding, JobKind, Package
from repo_guard.platforms.base import PlatformError, StatusState
from repo_guard.secretbox import SecretError
from repo_guard.server.state import AppState, StateError
from repo_guard.store import Job, Repository, Run
from repo_guard.vulns.osv import OsvError
from repo_guard.vulns.sbom import packages_from_cyclonedx
from repo_guard.wire import CommitInventory, Completion

log = logging.getLogger(__name__)

FailOn = Literal["new", "any", "never"]
STATUS_CONTEXT = "repo-guard/vulnerabilities"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"


@dataclass(frozen=True)
class Question:
    ref: str  # a commit id, a branch or a tag
    base: str = ""  # the default branch when empty
    fail_on: FailOn = "new"
    report_status: bool = False  # whether the commit gets the result as a status


class CommitChecks:
    def __init__(self, state: AppState) -> None:
        self._state = state
        self._store = state.store

    async def start(self, repository: Repository, question: Question) -> tuple[Run, bool]:
        """Queues a run. Returns it, and whether it is a new one: the same question asked
        twice while the first is on its way gets the same run."""
        base = question.base or repository.default_branch
        platform = self._state.platform(repository)
        try:
            sha = await platform.resolve(question.ref)
            base_sha = await platform.resolve(base)
        finally:
            await platform.aclose()
        known = self._store.open_run(repository.id, sha, base_sha, question.fail_on)
        if known is not None:
            return known, False
        run_id = self._store.create_run(
            repository.id,
            sha=sha,
            base=base,
            base_sha=base_sha,
            fail_on=question.fail_on,
            report_status=question.report_status,
        )
        payload = {"run": run_id, "sha": sha, "base_sha": base_sha}
        self._store.enqueue(JobKind.CHECK, repository.id, payload)
        run = self._store.run(run_id)
        assert run is not None
        await self._report(run, "pending", "repo-guard compares the dependencies")
        return run, True

    async def done(self, job: Job, completion: Completion) -> None:
        run = self._store.run(int(job.payload["run"]))
        if run is None:
            return
        try:
            if not completion.ok:
                raise _FailedError(completion.error or "the runner gave no reason")
            await self._judge(run, CommitInventory.model_validate(completion.result))
        except (_FailedError, OsvError, ValueError) as error:
            # What could not be checked is an error, never a pass.
            self._store.finish_run(run.id, error=str(error)[:2000])
            await self._report(run, "error", "the check could not be made")

    async def _judge(self, run: Run, inventory: CommitInventory) -> None:
        here, _ = packages_from_cyclonedx(inventory.sbom)
        there, _ = packages_from_cyclonedx(inventory.base_sbom)
        client = self._state.osv_client()
        try:
            found = await client.findings(_different(here, there) if run.fail_on == "new" else here)
            before = await client.findings(there)
        finally:
            await client.aclose()
        known = {_key(finding) for finding in before}
        listed = [_entry(finding, new=_key(finding) not in known) for finding in found]
        new = sum(1 for entry in listed if entry["new"])
        bad = {"new": new, "any": len(listed), "never": 0}[run.fail_on]
        summary = f"{new} new known vulnerabilities compared with {run.base}"
        if run.fail_on == "any":
            summary = f"{len(listed)} known vulnerabilities, {new} of them new"
        conclusion = "fail" if bad else "pass"
        self._store.finish_run(run.id, conclusion=conclusion, summary=summary, findings=listed)
        await self._report(run, "failure" if bad else "success", summary)

    async def _report(self, run: Run, state: StatusState, text: str) -> None:
        if not run.report_status:
            return
        repository = self._store.repository(run.repository_id)
        if repository is None:
            return
        try:
            platform = self._state.platform(repository)
            try:
                await platform.set_status(run.sha, STATUS_CONTEXT, state, text, "")
            finally:
                await platform.aclose()
        except (PlatformError, StateError, SecretError, OSError) as error:
            log.warning("run %s: the status was not written: %s", run.id, error)


class _FailedError(Exception):
    pass


def _different(here: list[Package], there: list[Package]) -> list[Package]:
    """The packages that are not installed at the base in the same version."""
    known = {(p.ecosystem, p.name, p.version) for p in there}
    return [p for p in here if (p.ecosystem, p.name, p.version) not in known]


def _key(finding: Finding) -> tuple[str, str, str]:
    """A vulnerability that stays while its package moves on is not a new one."""
    return (finding.vuln_id, finding.package.ecosystem, finding.package.name)


def _entry(finding: Finding, *, new: bool) -> dict[str, Any]:
    package = finding.package
    return {
        "id": finding.vuln_id,
        "aliases": list(finding.aliases),
        "package": package.name,
        "ecosystem": package.ecosystem,
        "version": package.version,
        "file": package.package_file,
        "summary": finding.summary,
        "severity": finding.severity,
        "fixed_versions": list(finding.fixed_versions),
        "url": finding.url,
        "new": new,
    }


def sarif(run: Run, version: str) -> dict[str, Any]:
    """The findings of a run as SARIF 2.1.0, which GitHub and GitLab can show."""
    rules = {
        entry["id"]: {
            "id": entry["id"],
            "shortDescription": {"text": entry["summary"] or entry["id"]},
            **({"helpUri": entry["url"]} if entry["url"] else {}),
        }
        for entry in run.findings
    }
    results = []
    for entry in run.findings:
        text = f"{entry['package']} {entry['version']}: {entry['summary'] or entry['id']}"
        if entry["fixed_versions"]:
            text += f" Fixed in {', '.join(entry['fixed_versions'])}."
        results.append(
            {
                "ruleId": entry["id"],
                "level": "error" if entry["new"] else "warning",
                "baselineState": "new" if entry["new"] else "unchanged",
                "message": {"text": text},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": entry["file"] or "."},
                            "region": {"startLine": 1},
                        }
                    }
                ],
                "partialFingerprints": {
                    "package/v1": f"{entry['id']}:{entry['ecosystem']}:{entry['package']}"
                },
            }
        )
    driver = {
        "name": "repo-guard",
        "version": version,
        "informationUri": "https://github.com/grethel-labs/repo-guard",
        "rules": list(rules.values()),
    }
    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": results}],
    }
