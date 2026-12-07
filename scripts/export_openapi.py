"""Write the OpenAPI description to docs/openapi.json.

Run after changing the HTTP interface: ``uv run python scripts/export_openapi.py``.
A test compares the file with what the application serves.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from repo_guard.secretbox import SecretBox
from repo_guard.server.app import create_app
from repo_guard.server.state import AppState
from repo_guard.store import Store

TARGET = Path(__file__).parent.parent / "docs" / "openapi.json"


def describe() -> dict[str, Any]:
    """The description of the interface, from an application with an empty store."""
    with tempfile.TemporaryDirectory() as directory:
        store = Store(":memory:")
        try:
            state = AppState(store, SecretBox.from_file(Path(directory) / "key"))
            return create_app(state, tick_seconds=0, static_dir=Path(directory) / "none").openapi()
        finally:
            store.close()


def main() -> None:
    TARGET.write_text(json.dumps(describe(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {TARGET}")


if __name__ == "__main__":
    main()
