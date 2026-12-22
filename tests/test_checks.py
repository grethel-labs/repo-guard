from collections.abc import Callable
from pathlib import Path

import pytest

from repo_guard.domain import Checks, CheckState
from repo_guard.runner.checks import run_checks
from repo_guard.runner.detect import detect_checks
from repo_guard.runner.sandbox import CommandResult, OnOutput, SandboxError


class FakeSandbox:
    """Answers commands from a table and records what it was asked."""

    def __init__(self, results: dict[str, CommandResult] | None = None) -> None:
        self.results = results or {}
        self.commands: list[tuple[str, dict[str, str]]] = []
        self.socket_present: list[bool] = []
        self.workspace: Path | None = None
        self.stopped = False
        self.fail_start = ""

    async def start(self, image: str, workspace: Path, socket_dir: Path) -> None:
        if self.fail_start:
            raise SandboxError(self.fail_start)
        self.workspace = workspace
        self._socket = socket_dir / "proxy.sock"

    async def exec(
        self,
        command: str,
        timeout_seconds: int,
        environment: dict[str, str],
        on_output: OnOutput | None = None,
    ) -> CommandResult:
        self.commands.append((command, environment))
        self.socket_present.append(self._socket.exists())
        assert self.workspace is not None
        (self.workspace / "written-by-tests").write_text("x")
        return self.results.get(command, CommandResult(0, "fine"))

    async def stop(self) -> None:
        self.stopped = True


CHECKS = Checks("img", ("npm ci",), ("npm test",), prepare=("npm rebuild",))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "index.js").write_text("x")
    return path


async def test_install_has_the_proxy_and_tests_have_no_way_out(
    workspace: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox()
    result = await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert result.state is CheckState.PASSED
    assert [command for command, _ in sandbox.commands] == [
        "npm ci",
        "npm rebuild",
        "npm test",
    ]
    assert sandbox.socket_present == [True, False, False]
    assert "HTTPS_PROXY" in sandbox.commands[0][1]
    assert "HTTPS_PROXY" not in sandbox.commands[1][1]
    assert sandbox.stopped


async def test_the_commands_run_on_a_copy_that_is_removed(workspace: Path, tmp_path: Path) -> None:
    sandbox = FakeSandbox()
    await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert sandbox.workspace != workspace
    assert not (workspace / "written-by-tests").exists()
    assert not (tmp_path / "scratch").exists()


async def test_a_failing_test_is_a_failed_check_with_its_output(
    workspace: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox({"npm test": CommandResult(1, "AssertionError: 1 !== 2")})
    result = await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert result.state is CheckState.FAILED
    assert result.reason == "test: `npm test` ended with status 1"
    assert "AssertionError" in result.feedback()


async def test_a_failing_install_stops_before_the_tests(workspace: Path, tmp_path: Path) -> None:
    sandbox = FakeSandbox({"npm ci": CommandResult(1, "E404")})
    result = await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert result.state is CheckState.FAILED
    assert result.reason.startswith("install:")
    assert len(sandbox.commands) == 1


async def test_a_time_out_is_a_failure_never_a_pass(workspace: Path, tmp_path: Path) -> None:
    sandbox = FakeSandbox({"npm test": CommandResult(None, "…", timed_out=True)})
    result = await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert result.state is CheckState.FAILED
    assert "did not end within" in result.reason


async def test_a_sandbox_that_cannot_start_is_an_error_not_a_verdict_on_the_code(
    workspace: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox()
    sandbox.fail_start = "the image img could not be pulled: manifest unknown"
    result = await run_checks(CHECKS, workspace, tmp_path / "scratch", sandbox)
    assert result.state is CheckState.ERROR
    assert "manifest unknown" in result.reason
    assert sandbox.stopped


async def test_without_a_test_command_nothing_is_claimed(workspace: Path, tmp_path: Path) -> None:
    result = await run_checks(Checks("img", ("npm ci",)), workspace, tmp_path / "s", FakeSandbox())
    assert result.state is CheckState.ERROR
    assert "no test command" in result.reason


def read_from(files: dict[str, str]) -> Callable[[str], str]:
    return lambda name: files[name]


def test_detect_npm_with_a_lock_file() -> None:
    files = {"package.json": '{"scripts": {"test": "node --test"}}', "package-lock.json": "{}"}
    checks = detect_checks(set(files), read_from(files))
    # npm's registry takes uploads where it serves downloads: no script runs while it is open.
    assert checks == Checks(
        "docker.io/library/node:24",
        ("npm ci --ignore-scripts",),
        ("npm test",),
        prepare=("npm rebuild",),
        registries=("npm",),
    )


@pytest.mark.parametrize(
    ("lock", "text", "install", "prepare"),
    [
        ("pnpm-lock.yaml", "", "pnpm install --frozen-lockfile --ignore-scripts", "pnpm rebuild"),
        (
            "yarn.lock",
            "# THIS IS AN AUTOGENERATED FILE. DO NOT EDIT THIS FILE DIRECTLY.\n# yarn lockfile v1",
            "yarn install --frozen-lockfile --ignore-scripts",
            "npm rebuild",
        ),
        (
            "yarn.lock",
            "__metadata:\n  version: 8",
            "YARN_ENABLE_SCRIPTS=0 yarn install --immutable",
            "yarn rebuild",
        ),
    ],
)
def test_detect_the_other_package_managers_of_node(
    lock: str, text: str, install: str, prepare: str
) -> None:
    files = {"package.json": '{"scripts": {"test": "x"}}', lock: text}
    checks = detect_checks(set(files), read_from(files))
    assert checks is not None
    assert checks.install == ("corepack enable", install)
    assert checks.prepare == (prepare,)


def test_detect_node_without_a_test_script_guesses_nothing() -> None:
    files = {"package.json": '{"scripts": {"build": "tsc"}}'}
    assert detect_checks(set(files), read_from(files)) is None


def test_detect_python_with_uv() -> None:
    checks = detect_checks({"pyproject.toml", "uv.lock"}, read_from({}))
    assert checks is not None
    assert checks.test == ("uv run --offline pytest",)
    assert checks.registries == ("pypi",)


def test_detect_go_and_rust() -> None:
    go = detect_checks({"go.mod"}, read_from({}))
    rust = detect_checks({"Cargo.toml", "Cargo.lock"}, read_from({}))
    assert go is not None
    assert go.test == ("go test ./...",)
    assert rust is not None
    assert rust.install == ("cargo fetch --locked",)


def test_detect_nothing_known() -> None:
    assert detect_checks({"README.md", "Makefile"}, read_from({})) is None
