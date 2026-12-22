"""How the runner starts Renovate: what it passes on and what it holds back."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from open_cage import OpenCage
from repo_guard.runner.renovate import platform_hosts, run_renovate
from repo_guard.wire import GitCredential, RenovateBody

# A program that writes the environment it was started with, as Renovate's report.
DUMP = (
    "import json, os, pathlib\n"
    "config = json.loads(pathlib.Path(os.environ['RENOVATE_CONFIG_FILE']).read_text())\n"
    "pathlib.Path(config['reportPath']).write_text(json.dumps(dict(os.environ)))\n"
)


async def _environment(work: Path) -> dict[str, str]:
    body = RenovateBody(config={"platform": "forgejo"}, github_com_token="")
    report = await run_renovate(
        OpenCage(Path("relay")),
        [sys.executable, "-c", DUMP],
        body,
        GitCredential(username="repo-guard", token="tok-1234"),
        work,
    )
    return {str(key): str(value) for key, value in report.items()}


async def test_the_image_settings_of_renovate_reach_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Renovate's "full" image says in its environment that its tools are installed;
    # without that, Renovate looks them up on github.com, which limits anonymous use.
    monkeypatch.setenv("RENOVATE_BINARY_SOURCE", "global")
    monkeypatch.setenv("BASH_ENV", "/usr/local/etc/env")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")

    seen = await _environment(tmp_path)

    assert seen["RENOVATE_BINARY_SOURCE"] == "global"
    assert seen["BASH_ENV"] == "/usr/local/etc/env"
    assert seen["LC_ALL"] == "C.UTF-8"


async def test_nothing_else_of_the_runner_reaches_renovate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPO_GUARD_SECRET_THING", "do-not-pass")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-pass")
    monkeypatch.setenv("RENOVATE_TOKEN", "someone-elses-token")
    monkeypatch.setenv("GITHUB_COM_TOKEN", "someone-elses-token")

    seen = await _environment(tmp_path)

    assert "REPO_GUARD_SECRET_THING" not in seen
    assert "AWS_SECRET_ACCESS_KEY" not in seen
    assert seen["RENOVATE_TOKEN"] == "tok-1234"  # the order's own, not the runner's
    assert "GITHUB_COM_TOKEN" not in seen
    assert json.dumps(seen).count("do-not-pass") == 0


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://api.github.com/", ["api.github.com:443"]),
        ("http://192.168.1.5:3000/api/v1/", ["192.168.1.5:3000"]),
        ("http://git.lan/api/v4/", ["git.lan:80"]),
        ("", []),
    ],
)
def test_only_the_platform_may_be_in_the_local_network(endpoint: str, expected: list[str]) -> None:
    assert platform_hosts({"endpoint": endpoint}) == expected
