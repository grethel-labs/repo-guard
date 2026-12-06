"""Splitting a unified diff of several files into one patch per file."""

from __future__ import annotations

import re

_HEADER = re.compile(r"^diff --git a/(?P<old>.+) b/(?P<new>.+)$")


def split_diff(text: str) -> dict[str, str]:
    """Patches by new path. The patch starts at the first hunk, as GitHub gives it."""
    patches: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_hunks = False
    for line in text.splitlines():
        header = _HEADER.match(line)
        if header:
            current = patches.setdefault(header["new"], [])
            in_hunks = False
            continue
        if current is None:
            continue
        if line.startswith("@@"):
            in_hunks = True
        if in_hunks:
            current.append(line)
    return {path: "\n".join(lines) for path, lines in patches.items()}


def count_lines(patch: str) -> tuple[int, int]:
    """Added and removed lines of one patch."""
    added = removed = 0
    for line in patch.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed
