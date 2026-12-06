"""The real sandbox. Needs rootless Podman, the built relay and network to pull an image."""

import shutil
import subprocess
from pathlib import Path

import pytest

from repo_guard.domain import Checks, CheckState
from repo_guard.runner.checks import CheckSettings, run_checks
from repo_guard.runner.sandbox import Limits, PodmanSandbox

pytestmark = pytest.mark.podman
IMAGE = "docker.io/library/alpine:3.22"
PYTHON_IMAGE = "docker.io/library/python:3.13-alpine"
ROOT = Path(__file__).parent.parent
# An HTTPS client that uses the proxy from its environment, as package managers do.
FETCH = "python -c 'import sys, urllib.request as u; u.urlopen(sys.argv[1], timeout=15)'"


@pytest.fixture(scope="session")
def relay(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("podman") is None or shutil.which("cc") is None:
        pytest.skip("needs podman and a C compiler")
    target = tmp_path_factory.mktemp("relay") / "relay"
    subprocess.run(
        ["cc", "-static", "-O2", "-Wall", "-Wextra", "-o", str(target), "sandbox/relay.c"],
        cwd=ROOT,
        check=True,
    )
    return target


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "hello.txt").write_text("hello\n")
    return path


async def test_install_reaches_a_listed_host_only_and_tests_reach_nothing(
    relay: Path, workspace: Path, tmp_path: Path
) -> None:
    checks = Checks(
        PYTHON_IMAGE,
        install=(
            f"{FETCH} https://registry.npmjs.org/-/ping && echo LISTED-OK",
            f"{FETCH} https://example.com/ || echo OTHER-REFUSED",
            "id -u && cat hello.txt && echo installed > made-by-install",
        ),
        test=(
            "test -f made-by-install",
            f"https_proxy=http://127.0.0.1:3128 {FETCH} https://registry.npmjs.org/-/ping"
            " && exit 1 || echo NO-PROXY",
            f"{FETCH} https://1.1.1.1/ && exit 1 || echo NO-NETWORK",
        ),
    )
    lines: list[str] = []
    result = await run_checks(
        checks,
        workspace,
        tmp_path / "scratch",
        PodmanSandbox(relay),
        settings=CheckSettings(install_seconds=120, test_seconds=120),
        on_output=lines.append,
    )
    output = "".join(lines)
    assert result.state is CheckState.PASSED, result.feedback() + output
    for marker in ("LISTED-OK", "OTHER-REFUSED", "NO-PROXY", "NO-NETWORK"):
        assert marker in output
    assert result.refused_hosts == ("example.com:443",)
    assert not (workspace / "made-by-install").exists()


async def test_a_command_that_hangs_is_stopped(
    relay: Path, workspace: Path, tmp_path: Path
) -> None:
    result = await run_checks(
        Checks(IMAGE, test=("sleep 300",)),
        workspace,
        tmp_path / "scratch",
        PodmanSandbox(relay),
        settings=CheckSettings(test_seconds=3),
    )
    assert result.state is CheckState.FAILED
    assert "did not end within 3 seconds" in result.reason


async def test_an_image_that_does_not_exist_is_an_error(
    relay: Path, workspace: Path, tmp_path: Path
) -> None:
    result = await run_checks(
        Checks("docker.io/library/alpine:no-such-tag-repo-guard", test=("true",)),
        workspace,
        tmp_path / "scratch",
        PodmanSandbox(relay, Limits(pull_seconds=60)),
    )
    assert result.state is CheckState.ERROR
    assert "could not be pulled" in result.reason


async def test_the_sandbox_has_no_capabilities(
    relay: Path, workspace: Path, tmp_path: Path
) -> None:
    lines: list[str] = []
    result = await run_checks(
        Checks(
            IMAGE, test=("grep CapEff /proc/self/status", "chown 1000 hello.txt && exit 1 || true")
        ),
        workspace,
        tmp_path / "scratch",
        PodmanSandbox(relay),
        on_output=lines.append,
    )
    assert result.state is CheckState.PASSED, result.feedback()
    assert "CapEff:\t0000000000000000" in "".join(lines)
