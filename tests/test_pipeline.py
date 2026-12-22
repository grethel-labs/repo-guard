"""A change from Renovate's pull request to its end, with the outside world faked."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeClock, FakeOsv, FakePlatform
from repo_guard.ai.chat import ChatReply
from repo_guard.domain import (
    AgentRole,
    ChangeState,
    Finding,
    JobKind,
    JobState,
    Package,
    PlatformKind,
)
from repo_guard.platforms.base import ChangedFile, MergeResult
from repo_guard.secretbox import SecretBox
from repo_guard.server.pipeline import Pipeline
from repo_guard.server.state import AppState, Settings
from repo_guard.store import Change, Job, Store
from repo_guard.wire import Completion, Order
from scripted_model import ScriptedModel, calls, says

REPORT = json.loads(
    (Path(__file__).parent / "fixtures" / "renovate" / "update-report.json").read_text()
)
BRANCH = "repo-guard/lodash-4.x"
PASSED = {"state": "passed"}
NO_COMMAND = {"state": "error", "reason": "no test command is set for this repository"}
FAILED = {"state": "failed", "reason": "the tests failed (exit 1)", "log": "TypeError: boom"}


def approve() -> ChatReply:
    return calls(("verdict", {"decision": "approve", "summary": "Fine.", "findings": []}))


def object_(text: str) -> ChatReply:
    finding = {"severity": "blocker", "text": text, "path": "index.js", "line": 3}
    return calls(
        ("verdict", {"decision": "request_changes", "summary": "No.", "findings": [finding]})
    )


class Models:
    """Hands out one scripted model; every reviewer call takes the next reply."""

    def __init__(self) -> None:
        self.model = ScriptedModel()

    def __call__(self, *_args: Any, **_kwargs: Any) -> ScriptedModel:
        return self.model

    def script(self, *replies: ChatReply) -> None:
        self.model._replies.extend(replies)


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = FakeClock()
        self.store = Store(":memory:", self.clock)
        self.platform = FakePlatform()
        self.osv = FakeOsv()
        self.models = Models()
        self.state = AppState(
            self.store,
            SecretBox.from_file(tmp_path / "key"),
            self.clock,
            platforms=self.platform,
            models=self.models,
            osv=self.osv,
        )
        self.pipeline = Pipeline(self.state)
        connection = self.store.create_connection(
            "forge", PlatformKind.FORGEJO, "https://git.example", "token"
        )
        self.state.set_connection_secret(connection, "pat")
        self.repo = self.store.create_repository(connection, "guard/demo")
        model = self.store.create_model("gateway", "openai", "https://gw/v1", "qwen-4")
        self.state.set_model_secret(model, "key")
        self.state.save_settings(Settings(roles=dict.fromkeys(AgentRole, model)))

    def policy(self, **settings: Any) -> None:
        self.store.update_repository(self.repo, policy=settings)

    async def claim(self, kind: JobKind) -> tuple[Job, Order]:
        job = self.store.claim(1)
        assert job is not None, "no job is queued"
        assert job.kind is kind
        return job, await self.pipeline.order(job)

    async def done(self, job: Job, **result: Any) -> None:
        await self.pipeline.complete(job, Completion(ok=True, result=result))

    async def scanned(self) -> Change:
        """Scan and update have run and Renovate has opened its pull request."""
        await self.pipeline.tick()
        job, _ = await self.claim(JobKind.SCAN)
        await self.done(job, report=REPORT, has_ci=True)
        job, _ = await self.claim(JobKind.UPDATE)
        self.platform.open_pull(1, BRANCH, "sha-1", "Update dependency lodash to v4.18.1")
        await self.done(job, report=REPORT)
        return self.change()

    def change(self) -> Change:
        change = self.store.change_by_number(self.repo, 1)
        assert change is not None
        return change

    async def tested(self, sha: str = "sha-1", new_sha: str = "sha-2") -> None:
        """The tester has run, pushed its tests as ``new_sha``, and they passed."""
        job, _ = await self.claim(JobKind.AGENT)
        self.platform.push(1, new_sha)
        await self.done(
            job,
            sha=sha,
            new_sha=new_sha,
            summary="Added a test.",
            written=["test/a.test.js"],
            check=PASSED,
        )

    def events(self, kind: str) -> list[str]:
        return [
            event.text
            for event in self.store.events(change_id=self.change().id)
            if event.kind == kind
        ]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = World(tmp_path)
    yield made
    made.store.close()


async def test_a_minor_update_goes_from_scan_to_merge(world: World) -> None:
    world.osv.answers = [
        Finding("GHSA-35jh-r3h4-6jhm", Package("npm", "lodash", "4.17.20"), "Command injection")
    ]
    await world.pipeline.tick()

    job, order = await world.claim(JobKind.SCAN)
    assert order.body["config"]["dryRun"] == "lookup"
    assert order.repository.clone_url == "https://git.example/guard/demo.git"
    assert order.credential.token == "one-repository-token"
    assert "pat" not in json.dumps(job.payload)
    await world.done(job, report=REPORT, has_ci=True)
    assert [package.name for package in world.osv.asked] == ["lodash"]
    assert world.store.finding_counts() == {world.repo: 1}

    job, order = await world.claim(JobKind.UPDATE)
    assert "dryRun" not in order.body["config"]
    assert order.body["config"]["packageRules"][0]["matchPackageNames"] == ["lodash"]
    world.platform.open_pull(1, BRANCH, "sha-1", "Update dependency lodash to v4.18.1")
    await world.done(job, report=REPORT)

    change = world.change()
    assert (change.kinds, change.security) == (("minor",), True)
    assert change.state is ChangeState.WORKING
    job, order = await world.claim(JobKind.AGENT)
    assert (order.body["role"], order.body["sha"]) == ("tester", "sha-1")
    assert order.body["upgrades"][0]["new"] == "4.18.1"
    assert order.body["changed_files"] == ["package.json"]

    world.platform.push(1, "sha-2")
    world.platform.set_ci("sha-2", "pending")
    world.models.script(approve(), approve(), approve())
    await world.done(
        job,
        sha="sha-1",
        new_sha="sha-2",
        summary="Added a test.",
        written=["test/a.test.js"],
        check=PASSED,
    )

    change = world.change()
    assert (change.head_sha, change.tester_done, change.agent_commits) == ("sha-2", True, True)
    assert (change.state, change.reason) == (ChangeState.WAITING, "CI has not finished")
    assert world.platform.merged == []

    world.platform.set_ci("sha-2", "success")
    world.clock.advance(minutes=6)
    await world.pipeline.tick()

    assert world.platform.merged == [(1, "sha-2", "squash")]
    change = world.change()
    assert (change.state, change.merge_sha) == (ChangeState.MERGED, "merge-of-sha-2")
    assert len(world.models.model.requests) == 3
    assert "GHSA-35jh-r3h4-6jhm" in world.models.model.requests[0].messages[0].text
    comment = world.platform.comments[1][-1]
    assert "| Review: security | approve - Fine. |" in comment
    assert "| Own tests | passed |" in comment
    assert "Commit `sha-2`" in comment


async def test_failing_own_tests_start_a_repair_round(world: World) -> None:
    world.policy(require_ci="never")
    await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)
    await world.done(job, sha="sha-1", summary="Nothing to test.", check=FAILED)

    job, order = await world.claim(JobKind.AGENT)
    assert order.body["role"] == "fixer"
    assert order.body["cause"] == "own tests"
    assert "TypeError: boom" in order.body["feedback"]
    assert world.change().reason == "an agent repairs after own tests, round 1 of 3"

    world.platform.push(1, "sha-2")
    world.models.script(approve(), approve(), approve())
    await world.done(
        job,
        sha="sha-1",
        new_sha="sha-2",
        summary="Adapted the call.",
        written=["index.js"],
        check=PASSED,
    )

    assert world.platform.merged == [(1, "sha-2", "squash")]
    assert world.change().rounds == 1
    notes = world.models.model.requests[0].messages[0].text
    assert "fixer (1 files): Adapted the call." in notes


async def test_a_reviewer_objection_goes_back_to_the_fixer_and_is_reviewed_again(
    world: World,
) -> None:
    world.policy(require_ci="never")
    await world.scanned()
    world.models.script(approve(), object_("The call ignores the new return type."), approve())
    await world.tested()

    job, order = await world.claim(JobKind.AGENT)
    assert (order.body["role"], order.body["cause"], order.body["sha"]) == (
        "fixer",
        "review",
        "sha-2",
    )
    assert "[blocker] (index.js:3) The call ignores the new return type." in order.body["feedback"]
    assert world.platform.merged == []

    world.platform.push(1, "sha-3")
    world.models.script(approve(), approve(), approve())
    await world.done(
        job, sha="sha-2", new_sha="sha-3", summary="Fixed.", written=["index.js"], check=PASSED
    )

    # Every reviewer judged the new commit; the approvals of the old one do not count.
    assert len(world.models.model.requests) == 6
    assert world.platform.merged == [(1, "sha-3", "squash")]


async def test_a_reviewer_without_a_valid_verdict_is_asked_once_more_then_a_person(
    world: World,
) -> None:
    world.policy(require_ci="never")
    await world.scanned()
    world.models.script(approve(), says("LGTM, approve."), approve(), says("Still fine."))
    await world.tested()

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert change.reason == "no valid verdict from the reviewer for behaviour"
    assert len(world.models.model.requests) == 4
    assert world.platform.merged == []


async def test_the_fixer_gives_up_after_the_rounds_the_policy_allows(world: World) -> None:
    world.policy(require_ci="never", max_rounds=2)
    await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)
    await world.done(job, sha="sha-1", summary="No tests added.", check=FAILED)
    for number in (2, 3):
        job, order = await world.claim(JobKind.AGENT)
        assert order.body["role"] == "fixer"
        world.platform.push(1, f"sha-{number}")
        await world.done(
            job,
            sha=f"sha-{number - 1}",
            new_sha=f"sha-{number}",
            summary="Tried.",
            written=["index.js"],
            check=FAILED,
        )

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert change.reason == "own tests still not green after 2 rounds"
    assert world.store.claim(1) is None


async def test_a_fixer_that_changes_nothing_hands_over(world: World) -> None:
    world.policy(require_ci="never", write_tests=False)
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    await world.done(job, sha="sha-1", check=FAILED)
    job, _ = await world.claim(JobKind.AGENT)
    await world.done(
        job, sha="sha-1", summary="The API is gone; this needs a redesign.", check=FAILED
    )

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert "the fixer could not repair it: The API is gone" in change.reason


async def test_a_major_update_is_checked_but_left_to_a_person(world: World) -> None:
    world.policy(require_ci="never", automerge=["patch"])
    await world.scanned()
    world.models.script(approve(), approve(), approve())
    await world.tested()

    change = world.change()
    assert change.state is ChangeState.READY
    assert change.reason == "the policy leaves minor updates to a person"
    assert world.platform.merged == []
    assert "ready for a person to merge" in world.platform.comments[1][-1]

    assert await world.pipeline.merge_by_person(change.id) == ""
    assert world.platform.merged == [(1, "sha-2", "squash")]
    assert world.change().state is ChangeState.MERGED


async def test_a_change_that_touches_pipeline_files_is_left_to_a_person(world: World) -> None:
    world.policy(require_ci="never", review="none", own_tests="off")
    await world.pipeline.tick()
    job, _ = await world.claim(JobKind.SCAN)
    await world.done(job, report=REPORT)
    job, _ = await world.claim(JobKind.UPDATE)
    world.platform.open_pull(1, BRANCH, "sha-1")
    world.platform.files[1] = [ChangedFile(".github/workflows/ci.yml", "modified", "+x", 1, 1)]
    await world.done(job, report=REPORT)

    change = world.change()
    assert (change.state, change.reason) == (ChangeState.READY, "the change touches CI definitions")


async def test_results_for_a_commit_that_is_no_longer_the_head_are_not_used(world: World) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    world.platform.push(1, "sha-renovate")
    await world.done(job, sha="sha-1", check=PASSED)

    assert world.platform.merged == []
    assert world.change().head_sha == "sha-renovate"
    job, order = await world.claim(JobKind.VERIFY)
    assert order.body["sha"] == "sha-renovate"

    world.platform.merge_answers.append(MergeResult(False, message="moved", head_moved=True))
    await world.done(job, sha="sha-renovate", check=PASSED)

    # The platform said the head moved; the second look merged the commit that was tested.
    assert world.platform.merged == [(1, "sha-renovate", "squash")]


async def test_a_refused_merge_is_reported_with_the_platforms_reason(world: World) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    world.platform.merge_answers.append(MergeResult(False, message="branch protection"))
    await world.done(job, sha="sha-1", check=PASSED)

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert change.reason == "the platform refused the merge: branch protection"

    assert world.pipeline.retry(change.id)
    await world.pipeline.advance(change.id)
    job, _ = await world.claim(JobKind.VERIFY)
    await world.done(job, sha="sha-1", check=PASSED)
    assert world.platform.merged == [(1, "sha-1", "squash")]


@pytest.mark.parametrize(
    ("completion", "expected"),
    [
        (Completion(ok=False, error="podman is not installed"), "podman is not installed"),
        (
            Completion(ok=True, result={"sha": "sha-1", "check": {"state": "green"}}),
            "cannot be read",
        ),
        (
            Completion(
                ok=True,
                result={
                    "sha": "sha-1",
                    "check": {
                        "state": "error",
                        "reason": "no test command is set for this repository",
                    },
                },
            ),
            "no test command is set",
        ),
    ],
)
async def test_own_tests_that_did_not_run_are_never_a_pass(
    world: World, completion: Completion, expected: str
) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)

    await world.pipeline.complete(job, completion)

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert expected in change.reason
    assert world.platform.merged == []


async def test_a_failed_agent_job_hands_over_instead_of_looping(world: World) -> None:
    world.policy(require_ci="never")
    await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)

    await world.pipeline.complete(
        job, Completion(ok=False, error="the model endpoint answered 500")
    )

    change = world.change()
    assert change.state is ChangeState.NEEDS_HUMAN
    assert change.reason == "the tester failed: the model endpoint answered 500"
    assert world.store.claim(1) is None


async def test_a_failing_pipeline_after_the_merge_proposes_a_revert(world: World) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    await world.done(job, sha="sha-1", check=PASSED)
    assert world.change().post_merge == "watching"

    world.platform.set_ci("merge-of-sha-1", "failure")
    world.clock.advance(minutes=6)
    await world.pipeline.tick()

    job, order = await world.claim(JobKind.REVERT)
    assert order.body["merge_sha"] == "merge-of-sha-1"
    assert order.body["branch"] == "repo-guard/revert-1"
    await world.done(job, pushed=True)

    change = world.change()
    assert change.state is ChangeState.REVERT_PROPOSED
    assert world.platform.created == [
        ("repo-guard/revert-1", "main", 'Revert "Update dependency lodash to v4.18.1"')
    ]
    assert "https://git.example/pulls/901" in change.reason


async def test_a_green_pipeline_after_the_merge_ends_the_watch(world: World) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    await world.done(job, sha="sha-1", check=PASSED)
    world.platform.set_ci("merge-of-sha-1", "success")
    world.clock.advance(minutes=6)

    await world.pipeline.tick()

    assert world.change().post_merge == "ok"
    # No revert; only the scan that shows what the merge fixed.
    [scan] = world.store.active_jobs(repository_id=world.repo)
    assert scan.kind is JobKind.SCAN


async def test_a_failed_vulnerability_lookup_keeps_earlier_findings(world: World) -> None:
    world.osv.answers = [Finding("GHSA-1", Package("npm", "lodash", "4.17.20"))]
    await world.pipeline.tick()
    job, _ = await world.claim(JobKind.SCAN)
    await world.done(job, report=REPORT)
    job, _ = await world.claim(JobKind.UPDATE)
    await world.done(job, report=REPORT)

    world.osv.fails = True
    world.clock.advance(hours=7)
    await world.pipeline.tick()
    job, _ = await world.claim(JobKind.SCAN)
    await world.done(job, report=REPORT)

    repository = world.store.repository(world.repo)
    assert repository is not None
    assert "the vulnerability lookup failed, earlier findings are kept" in repository.last_error
    assert world.store.finding_counts() == {world.repo: 1}
    job, _ = await world.claim(JobKind.UPDATE)


async def test_a_failed_scan_is_shown_and_tried_again_at_the_next_interval(world: World) -> None:
    await world.pipeline.tick()
    job, _ = await world.claim(JobKind.SCAN)

    await world.pipeline.complete(job, Completion(ok=False, error="Renovate exited with 1"))
    await world.pipeline.tick()

    repository = world.store.repository(world.repo)
    assert repository is not None
    assert repository.last_error == "Renovate exited with 1"
    assert world.store.claim(1) is None
    finished = world.store.job(job.id)
    assert finished is not None
    assert finished.state is JobState.FAILED
    world.clock.advance(hours=7)
    await world.pipeline.tick()
    await world.claim(JobKind.SCAN)


async def test_a_platform_outage_does_not_lose_the_change(world: World) -> None:
    world.policy(require_ci="never", write_tests=False, review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.VERIFY)
    world.platform.down = True
    await world.done(job, sha="sha-1", check=PASSED)

    assert world.change().state is ChangeState.WAITING
    assert "will try again" in world.change().reason

    world.platform.down = False
    world.clock.advance(minutes=6)
    await world.pipeline.tick()
    assert world.platform.merged == [(1, "sha-1", "squash")]


async def test_a_pull_request_closed_by_a_person_ends_the_change(world: World) -> None:
    change = await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)
    world.platform.close(1)
    await world.done(job, sha="sha-1", summary="x", check=PASSED)

    assert world.change().state is ChangeState.CLOSED
    assert world.change().id == change.id


async def test_a_platform_that_is_slow_to_show_an_agents_push_does_not_restart_the_work(
    world: World,
) -> None:
    world.policy(require_ci="never", review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)

    # The agent pushed sha-2, but the platform still answers with sha-1.
    await world.done(
        job, sha="sha-1", new_sha="sha-2", summary="Added.", written=["test/a.js"], check=PASSED
    )

    change = world.change()
    assert (change.head_sha, change.tester_done) == ("sha-2", True)
    assert change.reason == "the platform has not shown the agent's push"
    assert world.store.claim(1) is None

    world.platform.push(1, "sha-2")
    world.clock.advance(minutes=6)
    await world.pipeline.tick()
    assert world.platform.merged == [(1, "sha-2", "squash")]


async def test_a_branch_moved_back_by_someone_is_noticed_after_the_grace_time(
    world: World,
) -> None:
    world.policy(require_ci="never", review="none")
    await world.scanned()
    job, _ = await world.claim(JobKind.AGENT)
    await world.done(
        job, sha="sha-1", new_sha="sha-2", summary="Added.", written=["test/a.js"], check=PASSED
    )

    world.clock.advance(minutes=6)
    await world.pipeline.tick()

    change = world.change()
    assert (change.head_sha, change.tester_done) == ("sha-1", False)
    job, order = await world.claim(JobKind.AGENT)
    assert (order.body["role"], order.body["sha"]) == ("tester", "sha-1")
