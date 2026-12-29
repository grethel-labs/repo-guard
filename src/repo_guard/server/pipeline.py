"""Carries a change from Renovate's pull request to a merge or to a person.

The pipeline gathers the facts of a change, lets ``decide`` name the next step and
carries it out: it queues jobs for runners, asks the reviewers, merges. It never
runs code from a repository.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from repo_guard.agents.reviewer import ReviewInput, review
from repo_guard.ai.chat import ModelError
from repo_guard.domain import (
    AgentRole,
    ChangeState,
    CheckState,
    CiState,
    JobKind,
    JobState,
    Package,
    PrState,
    ReviewerRole,
    ReviewFinding,
    UpdateKind,
    Upgrade,
    Verdict,
    VerdictKind,
)
from repo_guard.engine.config import BRANCH_PREFIX, renovate_config
from repo_guard.engine.report import ReportError, parse_report
from repo_guard.pipeline.decide import (
    AskHuman,
    Merge,
    RunFixer,
    RunReviews,
    RunTester,
    RunVerify,
    Snapshot,
    Wait,
    decide,
    required_state,
)
from repo_guard.platforms.base import (
    ChangedFile,
    CiStatus,
    IncompleteListError,
    Platform,
    PlatformError,
    PullRequest,
)
from repo_guard.policy import Policy, is_ci_file
from repo_guard.secretbox import SecretError
from repo_guard.server.comment import MARKER, render_comment
from repo_guard.server.commit_checks import CommitChecks
from repo_guard.server.state import AppState, StateError
from repo_guard.store import Change, Fact, Job, Repository
from repo_guard.vulns.ecosystems import ecosystem_for
from repo_guard.vulns.osv import OsvError
from repo_guard.vulns.sbom import packages_from_cyclonedx
from repo_guard.wire import (
    AgentBody,
    AgentResult,
    CheckBody,
    CheckOutcome,
    ChecksSpec,
    Completion,
    GitCredential,
    Order,
    RepositoryRef,
    RevertBody,
    RevertResult,
    ScanBody,
    ScanResult,
    UpdateResult,
    VerifyBody,
    VerifyResult,
)

log = logging.getLogger(__name__)

OWN_TESTS = "own_tests"
FIXER = "fixer"
AGENT_ERROR = "agent_error"
COMMENT = "comment"
PUSHED = "pushed"
REVIEW = "review:"
REVERT_PREFIX = BRANCH_PREFIX + "revert-"
CONFLICT_GRACE = timedelta(minutes=2)
PUSH_GRACE = timedelta(minutes=5)
LOOK_AGAIN = timedelta(seconds=20)
SCAN_AFTER_MERGE = timedelta(minutes=2)  # several merges in a row get one scan
PUSH_SCAN_GAP = timedelta(minutes=30)
NOT_FOUND = 404
MAX_FACT_LOG_CHARS = 20_000
MAX_STEPS_PER_ADVANCE = 8
OPEN_STATES = (
    ChangeState.WORKING,
    ChangeState.WAITING,
    ChangeState.READY,
    ChangeState.NEEDS_HUMAN,
)
# What outside systems can do wrong; none of it may stop the pipeline for other changes.
OUTSIDE_ERRORS = (PlatformError, StateError, SecretError, ModelError, OSError)


class Pipeline:
    def __init__(
        self,
        state: AppState,
        *,
        watch_every: timedelta = timedelta(minutes=5),
        stale_after: timedelta = timedelta(minutes=10),
    ) -> None:
        self._state = state
        self._store = state.store
        self._checks = CommitChecks(state)
        self._watch_every = watch_every
        self._stale_after = stale_after
        self._locks: dict[int, asyncio.Lock] = {}
        self._watched_at = state.clock() - watch_every
        self._soon: dict[int, datetime] = {}  # changes that only wait for the platform

    # --- the clock ------------------------------------------------------------------

    async def tick(self) -> None:
        """Called every few seconds: queues scans that are due and looks after changes."""
        for job in self._store.requeue_stale_jobs(self._stale_after):
            await self._dispatch(job, Completion(ok=False, error="the runner stopped answering"))
        self._queue_scans()
        now = self._state.clock()
        for change_id in [known for known, at in self._soon.items() if at <= now]:
            del self._soon[change_id]
            await self.advance(change_id)
        if now - self._watched_at < self._watch_every:
            return
        self._watched_at = now
        for change in self._store.changes(states=OPEN_STATES):
            await self.advance(change.id)
        await self._watch_merges()
        await self._watch_branches()

    async def _watch_branches(self) -> None:
        """Queues a scan soon after a watched branch moved, but not after every push."""
        now = self._state.clock()
        for repository in self._store.repositories():
            if not repository.enabled or not self._policy(repository).scan_on_push:
                continue
            if repository.last_scan_at is None or now - repository.last_scan_at < PUSH_SCAN_GAP:
                continue
            try:
                heads = await self._heads(repository)
            except OUTSIDE_ERRORS as error:
                log.warning("%s: its branches were not read: %s", repository.full_name, error)
                continue
            if heads == repository.heads:
                continue
            self._store.update_repository(repository.id, heads=heads)
            if repository.heads and self.queue_scan(repository):
                moved = sorted(b for b, sha in heads.items() if repository.heads.get(b) != sha)
                text = f"new commits on {', '.join(moved) or 'the watched branches'}"
                self._store.add_event(repository.id, "scan", text)

    async def _heads(self, repository: Repository) -> dict[str, str]:
        platform = self._state.platform(repository)
        heads: dict[str, str] = {}
        try:
            for branch in (repository.default_branch, *repository.branches):
                try:
                    heads[branch] = await platform.resolve(branch)
                except PlatformError as error:
                    if error.status != NOT_FOUND:
                        raise
        finally:
            await platform.aclose()
        return heads

    def _queue_scans(self) -> None:
        for repository in self._store.repositories_due():
            self.queue_scan(repository)

    def queue_scan(self, repository: Repository) -> bool:
        """Queues a scan unless one is on its way. Returns whether it queued one."""
        busy = any(
            job.kind in (JobKind.SCAN, JobKind.UPDATE)
            for job in self._store.active_jobs(repository_id=repository.id)
        )
        interval = timedelta(hours=self._policy(repository).scan_interval_hours)
        self._store.update_repository(repository.id, next_scan_at=self._state.clock() + interval)
        if busy:
            return False
        self._store.enqueue(JobKind.SCAN, repository.id, {})
        return True

    def _policy(self, repository: Repository) -> Policy:
        try:
            return self._state.policy(repository)
        except ValidationError:
            return Policy()

    # --- jobs: out ------------------------------------------------------------------

    async def order(self, job: Job) -> Order:
        """What a runner needs for a job. Built when the job is handed out, so the
        credential is fresh and nothing secret is stored with the job."""
        repository = self._repository(job.repository_id)
        connection = self._state.connection(repository)
        settings = self._state.settings()
        platform = self._state.platform(repository)
        try:
            info = await platform.repository()
            credential = await platform.credential()
            body = await self._body(job, repository, platform)
        finally:
            await platform.aclose()
        if info.default_branch != repository.default_branch:
            self._store.update_repository(repository.id, default_branch=info.default_branch)
        return Order(
            job_id=job.id,
            kind=job.kind,
            repository=RepositoryRef(
                kind=connection.kind,
                base_url=connection.base_url,
                full_name=repository.full_name,
                clone_url=info.clone_url,
                default_branch=info.default_branch,
                ca_pem=connection.ca_pem,
            ),
            credential=GitCredential(username=credential.username, token=credential.token),
            registry_hosts=settings.registry_hosts,
            body=body,
        )

    async def _body(self, job: Job, repository: Repository, platform: Platform) -> dict[str, Any]:
        checks = ChecksSpec.model_validate(repository.checks) if repository.checks else None
        if job.kind in (JobKind.SCAN, JobKind.UPDATE):
            connection = self._state.connection(repository)
            findings = [finding for finding, _ in self._store.findings(repository.id)]
            config = renovate_config(
                kind=connection.kind,
                base_url=connection.base_url,
                full_name=repository.full_name,
                policy=self._state.policy(repository),
                mode="lookup" if job.kind is JobKind.SCAN else "update",
                report_path="",  # the runner knows where its files are
                findings=findings if job.kind is JobKind.UPDATE else (),
                direct=[(pair[0], pair[1]) for pair in job.payload.get("direct", [])],
                branches=repository.branches,
                default_branch=repository.default_branch,
            )
            token = self._state.secret_setting("renovate_github_token")
            return ScanBody(
                config=config, github_com_token=token, branches=list(repository.branches)
            ).model_dump()
        if job.kind is JobKind.CHECK:
            return CheckBody(sha=job.payload["sha"], base_sha=job.payload["base_sha"]).model_dump()
        change = self._change(job)
        if job.kind is JobKind.VERIFY:
            return VerifyBody(
                branch=change.branch, sha=job.payload["sha"], checks=checks
            ).model_dump()
        if job.kind is JobKind.AGENT:
            files = await platform.changed_files(change.number)
            return AgentBody(
                role=AgentRole(job.payload["role"]),
                branch=change.branch,
                sha=job.payload["sha"],
                title=change.title,
                upgrades=list(change.upgrades),
                changed_files=[file.path for file in files],
                cause=job.payload.get("cause", ""),
                feedback=job.payload.get("feedback", ""),
                checks=checks,
            ).model_dump()
        return RevertBody(
            base=change.base,
            merge_sha=change.merge_sha,
            branch=f"{REVERT_PREFIX}{change.number}",
            title=f'Revert "{change.title}"',
        ).model_dump()

    # --- jobs: back -----------------------------------------------------------------

    async def complete(self, job: Job, completion: Completion) -> None:
        """Records the end of a job and acts on it."""
        state = JobState.SUCCEEDED if completion.ok else JobState.FAILED
        self._store.finish_job(
            job.id, state, {} if completion.ok else {"error": completion.error[:2000]}
        )
        await self._dispatch(job, completion)

    async def _dispatch(self, job: Job, completion: Completion) -> None:
        handlers = {
            JobKind.SCAN: self._scan_done,
            JobKind.UPDATE: self._update_done,
            JobKind.VERIFY: self._verify_done,
            JobKind.AGENT: self._agent_done,
            JobKind.REVERT: self._revert_done,
            JobKind.CHECK: self._checks.done,
        }
        try:
            await handlers[job.kind](job, completion)
        except ValidationError as error:
            unreadable = Completion(ok=False, error=f"the runner's result cannot be read: {error}")
            await handlers[job.kind](job, unreadable)
        except OUTSIDE_ERRORS as error:
            log.warning("job %s: %s", job.id, error)
            self._store.add_event(job.repository_id, "error", str(error), job.change_id)

    async def _scan_done(self, job: Job, completion: Completion) -> None:
        repository = self._repository(job.repository_id)
        if not completion.ok:
            self._scan_failed(repository, completion.error)
            return
        result = ScanResult.model_validate(completion.result)
        try:
            report = parse_report(result.report, repository.full_name)
        except ReportError as error:
            self._scan_failed(repository, str(error))
            return
        packages = _inventory(report.packages, result.sbom)
        problem = ""  # an error of this scan; a note about reduced depth is not one
        inventories = {"": packages}
        for branch, sbom in result.branch_sboms.items():
            if branch in repository.branches:
                inventories[branch] = _inventory((), sbom)
        client = self._state.osv_client()
        found = 0
        try:
            by_branch = {b: await client.findings(p) for b, p in inventories.items()}
        except OsvError as error:
            problem = f"the vulnerability lookup failed, earlier findings are kept: {error}"
        else:
            for branch, findings in by_branch.items():
                self._store.replace_inventory(repository.id, inventories[branch], findings, branch)
                found += len(findings)
            self._store.keep_branches(repository.id, repository.branches)
            text = f"{len(packages)} packages, {found} known vulnerabilities"
            if len(inventories) > 1:
                text += f" on {len(inventories)} branches"
            self._store.add_event(
                repository.id, "scan", f"{text} ({result.note})" if result.note else text
            )
        finally:
            await client.aclose()
        if result.missing_branches:
            names = ", ".join(result.missing_branches)
            problem = "; ".join(p for p in (problem, f"not looked at: {names}") if p)
        self._store.update_repository(repository.id, has_ci=result.has_ci, last_error=problem)
        direct = sorted({(package.ecosystem, package.name) for package in report.packages})
        self._store.enqueue(JobKind.UPDATE, repository.id, {"direct": [list(p) for p in direct]})

    def _scan_failed(self, repository: Repository, error: str) -> None:
        self._store.update_repository(repository.id, last_error=error[:2000])
        self._store.add_event(repository.id, "error", f"scan failed: {error[:500]}")

    async def _update_done(self, job: Job, completion: Completion) -> None:
        repository = self._repository(job.repository_id)
        if not completion.ok:
            self._scan_failed(repository, completion.error)
            return
        result = UpdateResult.model_validate(completion.result)
        try:
            report = parse_report(result.report, repository.full_name)
        except ReportError as error:
            self._scan_failed(repository, str(error))
            return
        branches = {branch.name: branch for branch in report.branches}
        vulnerable = {
            (finding.package.ecosystem, finding.package.name)
            for finding, _ in self._store.findings(repository.id)
        }
        platform = self._state.platform(repository)
        try:
            pull_requests = await platform.open_changes(BRANCH_PREFIX)
        finally:
            await platform.aclose()
        changes: list[Change] = []
        for pull_request in pull_requests:
            if pull_request.branch.startswith(REVERT_PREFIX):
                continue
            change = self._record(repository, pull_request)
            branch = branches.get(pull_request.branch)
            if branch:
                self._store.update_change(
                    change.id,
                    kinds=sorted(kind.value for kind in branch.kinds),
                    upgrades=[asdict(upgrade) for upgrade in branch.upgrades],
                    security=any(
                        (ecosystem_for(upgrade.datasource, ""), upgrade.name) in vulnerable
                        for upgrade in branch.upgrades
                    ),
                )
            changes.append(change)
        now = self._state.clock()
        problems = "; ".join(report.problems)[:2000]
        if problems:
            self._store.update_repository(repository.id, last_scan_at=now, last_error=problems)
        else:
            self._store.update_repository(repository.id, last_scan_at=now)
        self._store.add_event(
            repository.id, "update", f"Renovate ran; {len(changes)} open pull requests"
        )
        for change in changes:
            await self.advance(change.id)

    async def _verify_done(self, job: Job, completion: Completion) -> None:
        change = self._change(job)
        sha = job.payload["sha"]
        if not completion.ok:
            self._store.set_fact(
                change.id, sha, OWN_TESTS, CheckState.ERROR.value, {"reason": completion.error}
            )
        else:
            result = VerifyResult.model_validate(completion.result)
            if result.check is None or result.sha != sha:
                self._event(change, "head", "the branch moved while its tests ran")
            else:
                self._record_check(change, sha, result.check)
        await self.advance(change.id)

    async def _agent_done(self, job: Job, completion: Completion) -> None:
        change = self._change(job)
        role = AgentRole(job.payload["role"])
        sha = job.payload["sha"]
        if not completion.ok:
            self._agent_failed(change, sha, f"the {role.value} failed: {completion.error}")
            await self.advance(change.id)
            return
        result = AgentResult.model_validate(completion.result)
        if result.sha != sha:
            self._event(change, "head", f"the branch moved before the {role.value} started")
            await self.advance(change.id)
            return
        head = sha
        if result.new_sha and result.new_sha != sha:
            # The agent's own push: recorded here, so it is not mistaken for someone else's.
            head = result.new_sha
            self._store.upsert_change(
                change.repository_id,
                change.number,
                branch=change.branch,
                title=change.title,
                url=change.url,
                head_sha=head,
            )
            self._store.update_change(change.id, agent_commits=True)
            self._store.set_fact(change.id, head, PUSHED, "agent", {"previous": sha})
        if role is AgentRole.TESTER:
            self._store.update_change(change.id, tester_done=True)
        else:
            self._store.update_change(change.id, rounds=change.rounds + 1)
            if head == sha and result.finished:
                self._store.set_fact(change.id, sha, FIXER, "stuck", {"summary": result.summary})
        if not result.finished:
            self._agent_failed(
                change, head, f"the {role.value} did not finish within its step limit"
            )
        if result.check:
            self._record_check(change, head, result.check)
        wrote = f" ({len(result.written)} files)" if result.written else " (no changes)"
        self._event(
            change,
            "agent",
            f"{role.value}{wrote}: {result.summary[:1000]}",
            {"role": role.value, "written": result.written, "sha": head},
        )
        await self.advance(change.id)

    def _agent_failed(self, change: Change, sha: str, reason: str) -> None:
        self._store.set_fact(change.id, sha, AGENT_ERROR, "error", {"reason": reason[:2000]})

    def _record_check(self, change: Change, sha: str, check: CheckOutcome) -> None:
        self._store.set_fact(
            change.id,
            sha,
            OWN_TESTS,
            check.state.value,
            {
                "reason": check.reason,
                "log": check.log[-MAX_FACT_LOG_CHARS:],
                "refused_hosts": check.refused_hosts,
            },
        )

    async def _revert_done(self, job: Job, completion: Completion) -> None:
        change = self._change(job)
        repository = self._repository(change.repository_id)
        pushed = completion.ok and RevertResult.model_validate(completion.result).pushed
        if not pushed:
            reason = completion.error or "the revert could not be made"
            self._store.update_change(
                change.id,
                state=ChangeState.NEEDS_HUMAN.value,
                post_merge="revert_failed",
                reason=f"the pipeline failed after the merge and no revert was made: {reason}",
            )
            return
        platform = self._state.platform(repository)
        try:
            pull_request = await platform.create_pull_request(
                f"{REVERT_PREFIX}{change.number}",
                change.base or repository.default_branch,
                f'Revert "{change.title}"',
                f"The pipeline of the default branch failed after #{change.number} was merged "
                f"by repo-guard. This reverts commit {change.merge_sha}.\n\n"
                "A person decides about this pull request; repo-guard does not merge it.",
            )
        finally:
            await platform.aclose()
        self._store.update_change(
            change.id,
            state=ChangeState.REVERT_PROPOSED.value,
            post_merge="revert_proposed",
            reason=f"the pipeline failed after the merge; revert proposed in {pull_request.url}",
        )
        self._event(change, "revert", f"revert proposed: {pull_request.url}")

    # --- one change -----------------------------------------------------------------

    async def advance(self, change_id: int) -> None:
        """Takes steps for a change until it has to wait for something."""
        lock = self._locks.setdefault(change_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            for _ in range(MAX_STEPS_PER_ADVANCE):
                change = self._store.change(change_id)
                if change is None or change.state not in OPEN_STATES:
                    return
                if self._store.active_jobs(change_id=change_id):
                    return
                repository = self._repository(change.repository_id)
                try:
                    platform = self._state.platform(repository)
                    try:
                        again = await self._step(platform, repository, change)
                    finally:
                        await platform.aclose()
                except OUTSIDE_ERRORS as error:
                    log.warning("change %s: %s", change_id, error)
                    self._set(change, ChangeState.WAITING, f"will try again: {error}"[:500])
                    return
                if not again:
                    return

    async def _step(self, platform: Platform, repository: Repository, change: Change) -> bool:
        """One round of look, decide, act. Returns whether another round makes sense."""
        pull_request = await platform.pull_request(change.number)
        now = self._state.clock()
        if self._push_not_shown(change, pull_request):
            self._set(change, ChangeState.WAITING, "the platform has not shown the agent's push")
            self._soon[change.id] = now + LOOK_AGAIN
            return False
        change = self._record(repository, pull_request)
        if pull_request.state is not PrState.OPEN:
            self._finish(change, pull_request)
            return False
        if pull_request.conflicted and now - change.head_since < CONFLICT_GRACE:
            self._set(change, ChangeState.WAITING, "the platform is still checking the branch")
            self._soon[change.id] = now + LOOK_AGAIN
            return False
        policy = self._state.policy(repository)
        ci = CiStatus()
        try:
            files = await platform.changed_files(change.number)
            if policy.require_ci != "never" or policy.required_checks:
                ci = await platform.ci_status(change.head_sha)
        except IncompleteListError as error:
            self._set(change, ChangeState.NEEDS_HUMAN, f"not everything can be read: {error}"[:500])
            return False
        required, required_summary = required_state(policy.required_checks, ci)
        ci_required = policy.require_ci == "always" or (
            policy.require_ci == "when-present" and (repository.has_ci or bool(ci.checks))
        )
        if (ci.state.value, ci.summary()) != (change.ci_state, change.ci_summary):
            self._store.update_change(
                change.id, ci_state=ci.state.value, ci_summary=ci.summary()[:2000]
            )
        facts = self._store.facts(change.id, change.head_sha)
        waited = now - change.head_since
        snapshot = Snapshot(
            pr_state=pull_request.state,
            head_sha=change.head_sha,
            policy=policy,
            kinds=frozenset(UpdateKind(kind) for kind in change.kinds),
            touches_ci=any(is_ci_file(file.path) for file in files),
            conflicted=pull_request.conflicted,
            agent_commits=change.agent_commits,
            rounds=change.rounds,
            tester_done=change.tester_done,
            own_tests=_check_state(facts),
            own_tests_log=_check_text(facts),
            agent_failed=_detail(facts, AGENT_ERROR, "reason"),
            fixer_stuck=_detail(facts, FIXER, "summary"),
            ci_required=ci_required,
            ci=ci.state,
            ci_summary=ci.summary(),
            ci_waited_out=waited > timedelta(minutes=self._state.settings().ci_wait_minutes),
            required=required,
            required_summary=required_summary,
            verdicts=_verdicts(facts),
            review_retried=change.review_retried,
            models=self._state.roles_with_models(),
            merge_refused=change.merge_refused,
        )
        action = decide(snapshot)
        again = await self._act(platform, change, snapshot, files, action)
        await self._comment(platform, change.id, snapshot)
        return again

    async def _act(
        self,
        platform: Platform,
        change: Change,
        snapshot: Snapshot,
        files: list[ChangedFile],
        action: object,
    ) -> bool:
        sha = change.head_sha
        repository = self._repository(change.repository_id)
        match action:
            case Wait(reason):
                self._set(change, ChangeState.WAITING, reason)
            case AskHuman(reason, ready):
                state = ChangeState.READY if ready else ChangeState.NEEDS_HUMAN
                self._set(change, state, reason)
            case RunTester():
                self._queue_agent(change, AgentRole.TESTER)
                self._set(change, ChangeState.WORKING, "an agent writes tests for the update")
            case RunVerify():
                self._store.enqueue(JobKind.VERIFY, repository.id, {"sha": sha}, change.id)
                self._set(change, ChangeState.WORKING, "own tests are running")
            case RunFixer(cause, feedback):
                self._queue_agent(change, AgentRole.FIXER, cause=cause, feedback=feedback)
                rounds = f"round {change.rounds + 1} of {snapshot.policy.max_rounds}"
                self._set(change, ChangeState.WORKING, f"an agent repairs after {cause}, {rounds}")
            case RunReviews(roles):
                self._set(change, ChangeState.WORKING, "review agents read the change")
                if any(role in snapshot.verdicts for role in roles):
                    self._store.update_change(change.id, review_retried=True)
                await self._review(platform, repository, change, files, roles)
                return True
            case Merge(merge_sha):
                return await self._merge(platform, change, snapshot.policy, merge_sha)
            case _:
                raise AssertionError(f"decide returned an action nobody carries out: {action}")
        return False

    def _queue_agent(self, change: Change, role: AgentRole, **extra: str) -> None:
        payload = {"role": role.value, "sha": change.head_sha, **extra}
        self._store.enqueue(JobKind.AGENT, change.repository_id, payload, change.id)

    async def _review(
        self,
        platform: Platform,
        repository: Repository,
        change: Change,
        files: list[ChangedFile],
        roles: tuple[ReviewerRole, ...],
    ) -> None:
        sha = change.head_sha
        facts = self._store.facts(change.id, sha)
        upgrades = [_upgrade(item) for item in change.upgrades]
        names = {upgrade.name for upgrade in upgrades}
        fixes = sorted(
            {
                finding.vuln_id
                for finding, _ in self._store.findings(repository.id)
                if finding.package.name in names
            }
        )
        evidence = [f"Own tests of repo-guard: {_check_state(facts).value}"]
        if change.ci_state != CiState.NONE.value:
            evidence.append(f"Pipeline of the repository: {change.ci_state}")
        notes = [
            event.text for event in self._store.events(change_id=change.id) if event.kind == "agent"
        ]

        async def read_file(path: str) -> str | None:
            return await platform.file(path, sha)

        data = ReviewInput(
            full_name=repository.full_name,
            title=change.title,
            upgrades=upgrades,
            files=files,
            read_file=read_file,
            fixes=fixes,
            evidence="\n".join(evidence),
            agent_notes=notes[-6:],
        )
        try:
            model = self._state.model(AgentRole.REVIEWER)
        except (StateError, ModelError, SecretError) as error:
            verdicts = [
                Verdict(role, VerdictKind.ERROR, f"The reviewer could not be asked: {error}")
                for role in roles
            ]
        else:
            try:
                verdicts = list(
                    await asyncio.gather(*(review(model, role, data) for role in roles))
                )
            finally:
                await model.aclose()
        for verdict in verdicts:
            self._store.set_fact(
                change.id,
                sha,
                REVIEW + verdict.role.value,
                verdict.kind.value,
                {
                    "summary": verdict.summary,
                    "findings": [asdict(finding) for finding in verdict.findings],
                },
            )
            self._event(
                change,
                "review",
                f"{verdict.role.value}: {verdict.kind.value} - {verdict.summary[:500]}",
                {"role": verdict.role.value, "sha": sha},
            )

    async def _unmet(self, platform: Platform, policy: Policy, sha: str) -> str:
        """The required checks of ``sha`` that are not met right now; "" when all are."""
        if not policy.required_checks:
            return ""
        return required_state(policy.required_checks, await platform.ci_status(sha))[1]

    async def _merge(self, platform: Platform, change: Change, policy: Policy, sha: str) -> bool:
        # Looked at again: a check can be run anew after the step read it.
        if unmet := await self._unmet(platform, policy, sha):
            self._set(change, ChangeState.WAITING, f"a required check changed: {unmet}"[:500])
            return False
        result = await platform.merge(change.number, sha, policy.merge_method)
        if result.merged:
            self._merged(change, result.sha, "merged by repo-guard", watch=True)
            return False
        if result.head_moved:
            self._event(change, "head", "the branch moved before the merge; looking again")
            return True
        self._store.update_change(change.id, merge_refused=result.message[:500] or "no reason")
        return True

    async def merge_by_person(self, change_id: int) -> str:
        """Merges a change that is ready and only waited for a person. Returns "" or why not."""
        change = self._store.change(change_id)
        if change is None or change.state is not ChangeState.READY:
            return "the change is not ready"
        repository = self._repository(change.repository_id)
        platform = self._state.platform(repository)
        try:
            policy = self._state.policy(repository)
            try:
                unmet = await self._unmet(platform, policy, change.head_sha)
            except OUTSIDE_ERRORS as error:
                return f"the required checks could not be read: {error}"
            if unmet:
                return f"a required check is not met: {unmet}"
            result = await platform.merge(change.number, change.head_sha, policy.merge_method)
        finally:
            await platform.aclose()
        if not result.merged:
            return result.message or "the platform refused the merge"
        self._merged(change, result.sha, "merged on a person's word", watch=True)
        return ""

    def retry(self, change_id: int) -> bool:
        """Forgets what is known about the current commit, so every gate runs again."""
        change = self._store.change(change_id)
        if change is None or change.state not in OPEN_STATES:
            return False
        self._store.clear_facts(change.id, change.head_sha)
        self._store.update_change(
            change.id,
            rounds=0,
            review_retried=False,
            merge_refused="",
            state=ChangeState.WORKING.value,
            reason="started again by a person",
        )
        self._event(change, "state", "started again by a person")
        return True

    def _merged(self, change: Change, merge_sha: str, text: str, *, watch: bool) -> None:
        watching = watch and self._state.settings().post_merge_watch_minutes > 0
        self._store.update_change(
            change.id,
            state=ChangeState.MERGED.value,
            reason=text,
            merge_sha=merge_sha,
            merged_at=self._state.clock(),
            post_merge="watching" if watching and merge_sha else "",
        )
        self._event(change, "merge", f"{text} as {merge_sha[:10]}")
        # What the merge fixed should not be listed until the next scan by the clock.
        soon = self._state.clock() + SCAN_AFTER_MERGE
        repository = self._repository(change.repository_id)
        if repository.next_scan_at is None or repository.next_scan_at > soon:
            self._store.update_repository(repository.id, next_scan_at=soon)

    def _finish(self, change: Change, pull_request: PullRequest) -> None:
        if pull_request.state is PrState.MERGED:
            self._merged(change, pull_request.merge_sha, "merged outside repo-guard", watch=False)
            return
        self._store.update_change(
            change.id, state=ChangeState.CLOSED.value, reason="closed without a merge"
        )
        self._event(change, "state", "closed without a merge")

    async def _watch_merges(self) -> None:
        window = timedelta(minutes=self._state.settings().post_merge_watch_minutes)
        for change in self._store.changes_watching_merge():
            repository = self._repository(change.repository_id)
            try:
                platform = self._state.platform(repository)
                try:
                    status = await platform.ci_status(change.merge_sha)
                finally:
                    await platform.aclose()
            except OUTSIDE_ERRORS as error:
                log.warning("change %s after its merge: %s", change.id, error)
                continue
            waited_out = change.merged_at is None or self._state.clock() - change.merged_at > window
            if status.state is CiState.SUCCESS:
                self._store.update_change(change.id, post_merge="ok")
                self._event(change, "merge", "the pipeline passed after the merge")
            elif status.state is CiState.FAILURE:
                self._store.update_change(change.id, post_merge="reverting")
                self._store.enqueue(JobKind.REVERT, repository.id, {}, change.id)
                self._event(change, "revert", "the pipeline failed after the merge")
            elif waited_out:
                self._store.update_change(change.id, post_merge="unwatched")

    # --- helpers --------------------------------------------------------------------

    def _record(self, repository: Repository, pull_request: PullRequest) -> Change:
        """Stores a pull request as seen now. A head that moved without an agent's
        push starts the change over: tests are written and repairs counted anew."""
        known = self._store.change_by_number(repository.id, pull_request.number)
        change = self._store.upsert_change(
            repository.id,
            pull_request.number,
            branch=pull_request.branch,
            title=pull_request.title,
            url=pull_request.url,
            head_sha=pull_request.head_sha,
            base=pull_request.base,
        )
        if known and known.head_sha != pull_request.head_sha:
            self._store.update_change(change.id, tester_done=False, rounds=0)
            self._event(change, "head", f"the branch moved to {pull_request.head_sha[:10]}")
            moved = self._store.change(change.id)
            assert moved is not None
            return moved
        return change

    def _push_not_shown(self, change: Change, pull_request: PullRequest) -> bool:
        """Whether the platform still names the commit from before an agent's push.

        Platforms take a moment to show a push. Without this, the old head would
        look like a move back, and the work would start over.
        """
        if pull_request.head_sha == change.head_sha:
            return False
        pushed = self._store.facts(change.id, change.head_sha).get(PUSHED)
        if pushed is None or pushed.detail.get("previous") != pull_request.head_sha:
            return False
        return self._state.clock() - change.head_since < PUSH_GRACE

    def _set(self, change: Change, state: ChangeState, reason: str) -> None:
        if (change.state, change.reason) == (state, reason):
            return
        self._store.update_change(change.id, state=state.value, reason=reason)
        self._event(change, "state", f"{state.value}: {reason}")

    async def _comment(self, platform: Platform, change_id: int, snapshot: Snapshot) -> None:
        """Rewrites the comment on the pull request when what it says has changed."""
        change = self._store.change(change_id)
        if change is None or change.state in (ChangeState.MERGED, ChangeState.CLOSED):
            return
        facts = self._store.facts(change.id, change.head_sha)
        body = render_comment(
            state=change.state,
            reason=change.reason,
            head_sha=change.head_sha,
            policy=snapshot.policy,
            own_tests=_check_state(facts),
            own_tests_reason=_detail(facts, OWN_TESTS, "reason"),
            ci_required=snapshot.ci_required,
            ci=snapshot.ci,
            required=snapshot.required,
            verdicts=_verdicts(facts),
            rounds=change.rounds,
        )
        digest = hashlib.sha256(body.encode()).hexdigest()
        if COMMENT in facts and facts[COMMENT].status == digest:
            return
        try:
            await platform.upsert_comment(change.number, MARKER, body)
        except PlatformError as error:
            log.warning("change %s: the comment was not written: %s", change.id, error)
            return
        self._store.set_fact(change.id, change.head_sha, COMMENT, digest, {})

    def _event(
        self, change: Change, kind: str, text: str, data: dict[str, Any] | None = None
    ) -> None:
        self._store.add_event(change.repository_id, kind, text, change.id, data)

    def _repository(self, repository_id: int) -> Repository:
        repository = self._store.repository(repository_id)
        if repository is None:
            raise StateError(f"repository {repository_id} is gone")
        return repository

    def _change(self, job: Job) -> Change:
        change = self._store.change(job.change_id) if job.change_id else None
        if change is None:
            raise StateError(f"the change of job {job.id} is gone")
        return change


def _inventory(reported: tuple[Package, ...], sbom: dict[str, Any] | None) -> list[Package]:
    """Renovate's direct dependencies, plus what only the SBOM knows (the transitive ones)."""
    packages = {(p.ecosystem, p.name, p.version): p for p in reported}
    if sbom:
        found, _ = packages_from_cyclonedx(sbom)
        for package in found:
            packages.setdefault((package.ecosystem, package.name, package.version), package)
    return list(packages.values())


def _detail(facts: dict[str, Fact], kind: str, key: str) -> str:
    fact = facts.get(kind)
    return str(fact.detail.get(key, "")) if fact else ""


def _check_state(facts: dict[str, Fact]) -> CheckState:
    fact = facts.get(OWN_TESTS)
    return CheckState(fact.status) if fact else CheckState.NONE


def _check_text(facts: dict[str, Fact]) -> str:
    fact = facts.get(OWN_TESTS)
    if fact is None:
        return ""
    parts = [str(fact.detail.get("reason", "")), str(fact.detail.get("log", "")).strip()]
    hosts = fact.detail.get("refused_hosts") or []
    if hosts:
        parts.append("The sandbox refused connections to: " + ", ".join(dict.fromkeys(hosts)))
    return "\n\n".join(part for part in parts if part)


def _verdicts(facts: dict[str, Fact]) -> dict[ReviewerRole, Verdict]:
    verdicts: dict[ReviewerRole, Verdict] = {}
    for role in ReviewerRole:
        fact = facts.get(REVIEW + role.value)
        if fact is None:
            continue
        findings = tuple(ReviewFinding(**item) for item in fact.detail.get("findings", []))
        verdicts[role] = Verdict(
            role, VerdictKind(fact.status), str(fact.detail.get("summary", "")), findings
        )
    return verdicts


def _upgrade(item: dict[str, Any]) -> Upgrade:
    return Upgrade(
        name=str(item.get("name", "")),
        datasource=str(item.get("datasource", "")),
        current=str(item.get("current", "")),
        new=str(item.get("new", "")),
        kind=UpdateKind(item.get("kind", UpdateKind.OTHER.value)),
        package_file=str(item.get("package_file", "")),
    )
