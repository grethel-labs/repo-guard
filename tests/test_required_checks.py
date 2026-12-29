"""Checks a repository names in its policy: only a success of the expected app, on the head
that is merged, lets the merge happen."""

from __future__ import annotations

import pytest

from repo_guard.domain import ChangeState, CiState
from repo_guard.platforms.base import CiCheck, CiStatus
from repo_guard.policy import Policy
from test_pipeline import World, world

__all__ = ["world"]

SCAN = {"name": "scan", "app": "scanner"}


def check(state: CiState, outcome: str, *, app: str = "scanner") -> CiCheck:
    return CiCheck("scan", state, "https://ci/1", app=app, outcome=outcome)


CLEAN = check(CiState.SUCCESS, "success")
FINDING = check(CiState.FAILURE, "failure")
INCOMPLETE = check(CiState.PENDING, "")


def answers(world: World, *checks: CiCheck) -> None:
    for sha in ("sha-1", "sha-2"):
        world.platform.ci[sha] = CiStatus(checks)


async def run(world: World, *checks: CiCheck, **policy: object) -> None:
    settings = {"require_ci": "never", "review": "none", "own_tests": "off", **policy}
    world.policy(required_checks=[SCAN], **settings)
    answers(world, *checks)
    await world.scanned()


def test_nothing_is_required_by_default() -> None:
    assert Policy().required_checks == ()


@pytest.mark.parametrize("entry", [{"name": "scan"}, {"name": "", "app": "a"}, {"app": "a"}])
def test_a_required_check_names_the_check_and_its_app(entry: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="required_checks"):
        Policy().merged({"required_checks": [entry]})


async def test_a_clean_result_lets_the_merge_happen(world: World) -> None:
    await run(world, CLEAN)

    assert world.platform.merged == [(1, "sha-1", "squash")]


@pytest.mark.parametrize(
    "checks",
    [
        (),
        (INCOMPLETE,),
        (check(CiState.SUCCESS, "success", app="someone-else"),),
        (check(CiState.SUCCESS, "success", app=""),),
    ],
    ids=["missing", "incomplete", "other app", "no app"],
)
async def test_without_a_result_of_the_expected_app_nothing_is_merged(
    world: World, checks: tuple[CiCheck, ...]
) -> None:
    await run(world, *checks)

    assert world.platform.merged == []
    assert world.change().state is ChangeState.WAITING
    assert "scan (scanner)" in world.change().reason


async def test_a_result_that_never_comes_asks_a_person(world: World) -> None:
    await run(world)
    world.clock.advance(days=2)
    await world.pipeline.tick()

    assert world.platform.merged == []
    assert world.change().state is ChangeState.NEEDS_HUMAN


@pytest.mark.parametrize(
    "result",
    [FINDING, check(CiState.SUCCESS, "skipped"), check(CiState.SUCCESS, "neutral")],
    ids=["new finding", "skipped", "neutral"],
)
async def test_only_success_counts(world: World, result: CiCheck) -> None:
    await run(world, result)

    assert world.platform.merged == []
    assert world.change().state is ChangeState.NEEDS_HUMAN
    assert "scan (scanner)" in world.change().reason


async def test_one_failed_run_of_the_check_is_enough_to_stop(world: World) -> None:
    await run(world, CLEAN, FINDING)

    assert world.platform.merged == []


async def test_the_result_is_looked_at_again_right_before_the_merge(world: World) -> None:
    given = [CiStatus((CLEAN,))]

    async def ci_status(sha: str) -> CiStatus:
        return given.pop(0) if given else CiStatus((INCOMPLETE,))

    world.platform.ci_status = ci_status  # type: ignore[method-assign]
    await run(world)

    assert world.platform.merged == []
    assert world.change().state is ChangeState.WAITING


async def test_a_person_cannot_merge_past_a_required_check(world: World) -> None:
    await run(world, CLEAN, automerge=[])
    assert world.change().state is ChangeState.READY
    answers(world, FINDING)

    refused = await world.pipeline.merge_by_person(world.change().id)

    assert "scan (scanner)" in refused
    assert world.platform.merged == []
    answers(world, CLEAN)
    assert await world.pipeline.merge_by_person(world.change().id) == ""
