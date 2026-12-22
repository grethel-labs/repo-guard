"""The cage without bubblewrap, for tests of what goes in and comes out."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from repo_guard.runner.cage import Cage


class OpenCage(Cage):
    def check(self) -> None:
        return None

    def command(self, argv: Sequence[str], work: Path, socket: Path | None) -> list[str]:
        return list(argv)
