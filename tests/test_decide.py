from dataclasses import replace

from repo_guard.domain import (
    AgentRole,
    CheckState,
    CiState,
    PrState,
    ReviewerRole,
    ReviewFinding,
    UpdateKind,
    Verdict,
    VerdictKind,
)
from repo_guard.pipeline.decide import (
    AskHuman,
    Finished,
    Merge,
    RunFixer,
    RunReviews,
    RunTester,
    RunVerify,
    Snapshot,
    Wait,
    decide,
)
from repo_guard.policy import Policy

ALL_MODELS = frozenset(AgentRole)
R = ReviewerRole


def approve(role: ReviewerRole) -> Verdict:
    return Verdict(role, VerdictKind.APPROVE, "fine")


APPROVED = {role: approve(role) for role in R}

# A change with every gate green that the default policy merges.
GREEN = Snapshot(
    pr_state=PrState.OPEN,
    head_sha="abc",
    policy=Policy(),
    kinds=frozenset({UpdateKind.PATCH}),
    tester_done=True,
    own_tests=CheckState.PASSED,
    ci_required=True,
    ci=CiState.SUCCESS,
    verdicts=APPROVED,
    models=ALL_MODELS,
)


def test_all_green_merges_the_reviewed_commit() -> None:
    assert decide(GREEN) == Merge("abc")


def test_a_merged_or_closed_pull_request_is_finished() -> None:
    assert decide(replace(GREEN, pr_state=PrState.MERGED)) == Finished(PrState.MERGED)
    assert decide(replace(GREEN, pr_state=PrState.CLOSED)) == Finished(PrState.CLOSED)


def test_nothing_starts_while_a_job_runs() -> None:
    assert isinstance(decide(replace(GREEN, job_running=True, own_tests=CheckState.NONE)), Wait)


def test_the_tester_comes_first() -> None:
    fresh = replace(GREEN, tester_done=False, own_tests=CheckState.NONE, verdicts={})
    assert decide(fresh) == RunTester()


def test_without_write_tests_the_own_tests_come_first() -> None:
    fresh = replace(
        GREEN,
        policy=Policy(write_tests=False),
        tester_done=False,
        own_tests=CheckState.NONE,
        verdicts={},
    )
    assert decide(fresh) == RunVerify()


def test_the_tester_needs_a_model() -> None:
    action = decide(replace(GREEN, tester_done=False, models=frozenset()))
    assert isinstance(action, AskHuman)
    assert "tester" in action.reason


def test_own_tests_run_before_anything_is_reviewed() -> None:
    assert decide(replace(GREEN, own_tests=CheckState.NONE, verdicts={})) == RunVerify()


def test_failing_own_tests_go_to_the_fixer_with_the_log() -> None:
    action = decide(replace(GREEN, own_tests=CheckState.FAILED, own_tests_log="E assert 1 == 2"))
    assert action == RunFixer("own tests", "E assert 1 == 2")


def test_after_max_rounds_a_person_is_asked() -> None:
    action = decide(replace(GREEN, own_tests=CheckState.FAILED, rounds=3))
    assert isinstance(action, AskHuman)
    assert "3 rounds" in action.reason
    assert not action.ready


def test_max_rounds_zero_never_starts_the_fixer() -> None:
    action = decide(replace(GREEN, policy=Policy(max_rounds=0), own_tests=CheckState.FAILED))
    assert isinstance(action, AskHuman)


def test_the_fixer_needs_a_model() -> None:
    models = frozenset({AgentRole.TESTER, AgentRole.REVIEWER})
    action = decide(replace(GREEN, own_tests=CheckState.FAILED, models=models))
    assert isinstance(action, AskHuman)
    assert "fixer" in action.reason


def test_pending_ci_waits() -> None:
    assert isinstance(decide(replace(GREEN, ci=CiState.PENDING)), Wait)
    assert isinstance(decide(replace(GREEN, ci=CiState.NONE)), Wait)


def test_ci_that_never_answers_is_not_a_pass() -> None:
    action = decide(replace(GREEN, ci=CiState.PENDING, ci_waited_out=True))
    assert isinstance(action, AskHuman)


def test_failing_ci_goes_to_the_fixer() -> None:
    action = decide(replace(GREEN, ci=CiState.FAILURE, ci_summary="lint: failure"))
    assert action == RunFixer("CI", "lint: failure")


def test_ci_is_ignored_when_not_required() -> None:
    assert decide(replace(GREEN, ci_required=False, ci=CiState.FAILURE)) == Merge("abc")


def test_reviews_wait_for_ci() -> None:
    assert isinstance(decide(replace(GREEN, ci=CiState.PENDING, verdicts={})), Wait)


def test_missing_reviews_are_asked_for() -> None:
    action = decide(replace(GREEN, verdicts={R.SECURITY: approve(R.SECURITY)}))
    assert action == RunReviews((R.BEHAVIOUR, R.SCOPE))


def test_a_request_for_changes_goes_to_the_fixer_with_the_findings() -> None:
    objection = Verdict(
        R.BEHAVIOUR,
        VerdictKind.REQUEST_CHANGES,
        "the retry default changed",
        (ReviewFinding("blocker", "pass retries=3 as before", "src/http.py", 12),),
    )
    action = decide(replace(GREEN, verdicts={**APPROVED, R.BEHAVIOUR: objection}))
    assert isinstance(action, RunFixer)
    assert action.cause == "review"
    assert "src/http.py:12" in action.feedback
    assert "retries=3" in action.feedback


def test_an_invalid_verdict_is_retried_once_and_never_counts_as_approval() -> None:
    broken = Verdict(R.SCOPE, VerdictKind.ERROR, "no verdict")
    verdicts = {**APPROVED, R.SCOPE: broken}
    assert decide(replace(GREEN, verdicts=verdicts)) == RunReviews((R.SCOPE,))
    action = decide(replace(GREEN, verdicts=verdicts, review_retried=True))
    assert isinstance(action, AskHuman)
    assert "scope" in action.reason


def test_reviewers_need_a_model() -> None:
    models = frozenset({AgentRole.FIXER, AgentRole.TESTER})
    action = decide(replace(GREEN, verdicts={}, models=models))
    assert isinstance(action, AskHuman)
    assert "reviewers" in action.reason


def test_review_none_lets_tests_and_ci_decide() -> None:
    snapshot = replace(GREEN, policy=Policy(review="none"), verdicts={}, models=frozenset())
    assert decide(snapshot) == Merge("abc")


def test_a_major_update_is_ready_but_left_to_a_person() -> None:
    action = decide(replace(GREEN, kinds=frozenset({UpdateKind.MAJOR})))
    assert isinstance(action, AskHuman)
    assert action.ready
    assert "major" in action.reason


def test_a_conflict_waits_for_renovate_unless_agents_pushed() -> None:
    assert isinstance(decide(replace(GREEN, conflicted=True)), Wait)
    assert isinstance(decide(replace(GREEN, conflicted=True, agent_commits=True)), AskHuman)


def test_a_refused_merge_is_not_tried_again() -> None:
    action = decide(replace(GREEN, merge_refused="required reviews are missing"))
    assert isinstance(action, AskHuman)
    assert "required reviews" in action.reason


def test_own_tests_that_could_not_run_are_never_a_pass() -> None:
    broken = replace(GREEN, own_tests=CheckState.ERROR, own_tests_log="no test command is set")

    assert decide(broken) == AskHuman("own tests could not run: no test command is set")


def test_with_own_tests_off_neither_tester_nor_checks_run() -> None:
    off = replace(
        GREEN,
        policy=Policy(own_tests="off"),
        tester_done=False,
        own_tests=CheckState.NONE,
    )

    assert decide(off) == Merge("abc")


def test_a_fixer_that_changed_nothing_hands_over_to_a_person() -> None:
    stuck = replace(GREEN, own_tests=CheckState.FAILED, fixer_stuck="The API was removed.")

    action = decide(stuck)

    assert isinstance(action, AskHuman)
    assert "the fixer could not repair it: The API was removed." in action.reason


def test_a_failed_agent_job_hands_over_to_a_person() -> None:
    failed = replace(GREEN, tester_done=False, agent_failed="the tester failed: no answer")

    assert decide(failed) == AskHuman("the tester failed: no answer")


def test_an_objection_the_fixer_finds_nothing_for_is_looked_at_once_more() -> None:
    objects = Verdict(R.SCOPE, VerdictKind.REQUEST_CHANGES, "package.json does not exist")
    disputed = replace(
        GREEN, verdicts={**APPROVED, R.SCOPE: objects}, fixer_stuck="It does exist.", rounds=1
    )
    assert decide(disputed) == RunReviews((R.SCOPE,))
    # Only the reviewer can withdraw it. Asked twice and still against it: a person decides.
    again = decide(replace(disputed, review_retried=True))
    assert isinstance(again, AskHuman)
    assert "It does exist." in again.reason
    assert decide(replace(disputed, verdicts=APPROVED, review_retried=True)) == Merge("abc")
