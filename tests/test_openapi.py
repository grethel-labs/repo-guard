"""docs/openapi.json is what the application serves."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_the_published_description_is_current() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import export_openapi
    finally:
        sys.path.remove(str(ROOT / "scripts"))

    published = json.loads((ROOT / "docs" / "openapi.json").read_text("utf-8"))

    assert published == json.loads(json.dumps(export_openapi.describe())), (
        "run: uv run python scripts/export_openapi.py"
    )
