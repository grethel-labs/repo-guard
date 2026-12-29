"""A list the platform cannot give in full is never worked with: a person decides."""

from __future__ import annotations

from repo_guard.domain import ChangeState
from repo_guard.platforms.base import ChangedFile, CiStatus, IncompleteListError
from test_pipeline import World, world

__all__ = ["world"]

SETTINGS = {"review": "none", "own_tests": "off", "ci_files": "auto"}


async def cut(number: int) -> list[ChangedFile]:
    raise IncompleteListError(0, "the pull request has more files than are read")


async def test_a_change_with_too_many_files_is_left_to_a_person(world: World) -> None:
    world.platform.changed_files = cut  # type: ignore[method-assign]
    world.policy(require_ci="never", **SETTINGS)

    await world.scanned()

    assert world.platform.merged == []
    assert world.change().state is ChangeState.NEEDS_HUMAN
    assert "more files" in world.change().reason


async def test_a_person_is_told_when_the_checks_cannot_be_read(world: World) -> None:
    world.policy(
        require_ci="never",
        automerge=[],
        required_checks=[{"name": "test", "app": "ci"}],
        **SETTINGS,
    )
    world.platform.ci["sha-1"] = CiStatus()

    await world.scanned()

    async def unreadable(sha: str) -> CiStatus:
        raise IncompleteListError(0, "the commit has more than are read")

    world.store.update_change(world.change().id, state=ChangeState.READY.value)
    world.platform.ci_status = unreadable  # type: ignore[method-assign]

    refused = await world.pipeline.merge_by_person(world.change().id)

    assert "more than are read" in refused
    assert world.platform.merged == []
