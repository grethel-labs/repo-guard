"""The OpsTend adapter is valid, and its settings are settings of the programs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from repo_guard.cli import _parser

OPSTEND = Path(__file__).parent.parent / "integration" / "opstend"


def adapter() -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load((OPSTEND / "adapter.yaml").read_text("utf-8"))
    return document


def test_adapter_matches_the_schema_of_opstend() -> None:
    schema = json.loads((OPSTEND / "adapter.schema.json").read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(adapter(), schema, cls=jsonschema.Draft202012Validator)


def test_the_adapter_uses_the_version_of_the_code() -> None:
    source = (Path(__file__).parent.parent / "src" / "repo_guard" / "__init__.py").read_text()
    match = re.search(r'__version__ = "([^"]+)"', source)
    assert match
    document = adapter()
    assert document["version"] == match[1]
    assert {service["image"].rsplit(":", 1)[1] for service in document["services"]} == {match[1]}


def test_its_commands_and_settings_are_accepted_by_the_programs() -> None:
    document = adapter()
    for service in document["services"]:
        _parser().parse_args([str(word) for word in service["command"]])
    source = (Path(__file__).parent.parent / "src" / "repo_guard" / "cli.py").read_text()
    known = {f"REPO_GUARD_{name}" for name in re.findall(r'_environment\("([A-Z_]+)"', source)}
    known |= {"REPO_GUARD_RUNNER_TOKEN", "REPO_GUARD_MODEL", "HOME"}
    names = [setting["env"] for setting in document["settings"]]
    names += [entry["name"] for service in document["services"] for entry in service.get("env", [])]
    assert names
    assert set(names) <= known
