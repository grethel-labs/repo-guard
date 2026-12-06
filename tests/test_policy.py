import pytest
from pydantic import ValidationError

from repo_guard.domain import UpdateKind
from repo_guard.policy import Policy, allows_automerge, is_ci_file

K = UpdateKind


def test_patch_and_minor_merge_by_default() -> None:
    assert allows_automerge(Policy(), frozenset({K.PATCH, K.MINOR}), False).allowed


def test_major_is_left_to_a_person_with_the_reason() -> None:
    decision = allows_automerge(Policy(), frozenset({K.PATCH, K.MAJOR}), False)
    assert not decision.allowed
    assert "major" in decision.reason


def test_a_change_to_ci_definitions_needs_a_person_by_default() -> None:
    decision = allows_automerge(Policy(), frozenset({K.DIGEST}), True)
    assert not decision.allowed
    assert "CI" in decision.reason
    assert allows_automerge(Policy(ci_files="auto"), frozenset({K.DIGEST}), True).allowed


def test_an_unknown_kind_never_merges_by_itself() -> None:
    assert not allows_automerge(Policy(), frozenset({K.OTHER}), False).allowed
    assert not allows_automerge(Policy(), frozenset(), False).allowed


def test_renovate_update_types_map_to_kinds() -> None:
    assert K.from_renovate("pinDigest") is K.PIN
    assert K.from_renovate("lockFileMaintenance") is K.LOCKFILE
    assert K.from_renovate("replacement") is K.OTHER
    assert K.from_renovate(None) is K.OTHER


def test_overrides_replace_defaults_and_are_validated() -> None:
    policy = Policy().merged({"max_rounds": 5, "automerge": ["patch"]})
    assert policy.max_rounds == 5
    assert policy.automerge == frozenset({K.PATCH})
    with pytest.raises(ValidationError):
        Policy().merged({"max_rounds": 99})
    with pytest.raises(ValidationError):
        Policy().merged({"no_such_setting": 1})


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".gitlab-ci.yml",
        ".forgejo/workflows/test.yaml",
        "renovate.json",
        ".github/actions/setup/action.yml",
    ],
)
def test_ci_files(path: str) -> None:
    assert is_ci_file(path)


@pytest.mark.parametrize("path", ["package.json", "src/github/workflows/x.py", "docs/ci.md"])
def test_other_files(path: str) -> None:
    assert not is_ci_file(path)
