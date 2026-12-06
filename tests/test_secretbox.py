import stat
from pathlib import Path

import pytest

from repo_guard.secretbox import (
    SecretBox,
    SecretError,
    hash_password,
    new_token,
    token_hash,
    verify_password,
)


def test_round_trip(tmp_path: Path) -> None:
    box = SecretBox.from_file(tmp_path / "key")
    sealed = box.seal("ghp_secret", "connection:1")
    assert b"ghp_secret" not in sealed
    assert box.open(sealed, "connection:1") == "ghp_secret"


def test_the_key_file_is_private_and_reused(tmp_path: Path) -> None:
    path = tmp_path / "data" / "key"
    sealed = SecretBox.from_file(path).seal("x", "c")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert SecretBox.from_file(path).open(sealed, "c") == "x"


def test_another_key_or_context_does_not_open(tmp_path: Path) -> None:
    sealed = SecretBox.from_file(tmp_path / "a").seal("x", "connection:1")
    with pytest.raises(SecretError):
        SecretBox.from_file(tmp_path / "b").open(sealed, "connection:1")
    with pytest.raises(SecretError):
        SecretBox.from_file(tmp_path / "a").open(sealed, "connection:2")


def test_a_damaged_key_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("not a key")
    with pytest.raises(SecretError):
        SecretBox.from_file(tmp_path / "key")


def test_passwords() -> None:
    stored = hash_password("correct horse")
    assert "correct horse" not in stored
    assert verify_password("correct horse", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("correct horse", "garbage")


def test_tokens() -> None:
    token = new_token("rgr_")
    assert token.startswith("rgr_")
    assert token != new_token("rgr_")
    assert len(token_hash(token)) == 64
