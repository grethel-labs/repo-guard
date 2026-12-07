"""Print the section of CHANGELOG.md for one version (used by the release workflow).

python scripts/release_notes.py 0.1.0
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).parent.parent / "CHANGELOG.md"


def section(text: str, version: str) -> str | None:
    """The lines below ``## <version>`` up to the next ``## `` heading."""
    found: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            if found is not None:
                break
            if re.match(rf"## \[?{re.escape(version)}\]?(\s|$)", line):
                found = []
        elif found is not None:
            found.append(line)
    return None if found is None else "\n".join(found).strip() + "\n"


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    notes = section(CHANGELOG.read_text("utf-8"), sys.argv[1])
    if not notes or not notes.strip():
        raise SystemExit(f"CHANGELOG.md has no section for {sys.argv[1]}")
    sys.stdout.write(notes)


if __name__ == "__main__":
    main()
