"""The release tests its commit once and waits for both read-only jobs."""

import contextlib
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def workflow(name: str) -> dict[str, Any]:
    result: dict[str, Any] = yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)
    return result


def test_main_runs_ci_once_before_the_image_is_published() -> None:
    ci = workflow("ci.yml")
    assert set(ci["on"]) == {"pull_request", "merge_group", "workflow_call"}
    jobs = workflow("release.yml")["jobs"]
    assert jobs["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["plan"]["uses"] == "./.github/workflows/release-plan.yml"
    assert "needs" not in jobs["plan"]
    assert set(jobs["image"]["needs"]) == {"checks", "plan"}
    assert "image" in jobs["publish"]["needs"]


def test_reusable_checks_have_no_write_access() -> None:
    for name in ("checks.yml", "playwright.yml", "release-plan.yml"):
        shared = workflow(name)
        assert set(shared["on"]) == {"workflow_call"}
        assert set(shared["permissions"].values()) == {"read"}
        for job in shared["jobs"].values():
            assert "permissions" not in job
            assert job["steps"][0]["with"]["persist-credentials"] == "false"


# As GitHub's ubuntu-24.04 image has it: the archive through a list of mirrors.
UBUNTU = """Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse

Types: deb
URIs: http://security.ubuntu.com/ubuntu
Suites: noble-security
Components: main universe restricted multiverse
"""


def sources_step() -> dict[str, Any]:
    steps = workflow("playwright.yml")["jobs"]["test"]["steps"]
    names = [s.get("name", "") for s in steps]
    turned_off = names.index("Read only Ubuntu's package sources")
    assert turned_off < names.index("Install browser while building the app and syncing Python")
    step: dict[str, Any] = steps[turned_off]
    return step


def turn_off(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    etc = tmp_path / "apt"
    (etc / "sources.list.d").mkdir(parents=True)
    for name, text in files.items():
        (etc / name).write_text(text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (bin_dir / "sudo").chmod(0o755)
    step_env = {**sources_step()["env"], "SOURCES": str(etc)}
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", **step_env}
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", sources_step()["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_browser_install_reads_only_ubuntus_package_sources(tmp_path: Path) -> None:
    """`playwright install --with-deps` runs apt-get update; a source the runner image adds
    for other tools (packages.microsoft.com answered 403) must not fail it."""
    assert sources_step()["env"] == {"SOURCES": "/etc/apt", "LC_ALL": "C"}
    done = turn_off(
        tmp_path,
        {
            "sources.list": "# Ubuntu sources have moved to sources.list.d/ubuntu.sources\n",
            "sources.list.d/ubuntu.sources": UBUNTU,
            "apt-mirrors.txt": (
                "http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
                "https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
            ),
            "sources.list.d/microsoft-prod.list": (
                "deb [arch=amd64,armhf,arm64] https://packages.microsoft.com/ubuntu/24.04/prod"
                " noble main\n"
            ),
            "sources.list.d/azure-cli.sources": (
                "Types: deb\nURIs: https://packages.microsoft.com/repos/azure-cli/\n"
            ),
        },
    )
    assert done.returncode == 0, done.stderr
    left = sorted(p.name for p in (tmp_path / "apt/sources.list.d").iterdir())
    assert left == ["ubuntu.sources"]
    assert (tmp_path / "apt/sources.list").exists(), "comments only: it stays"
    # The log says what was turned off and what apt still reads.
    etc = tmp_path / "apt/sources.list.d"
    assert done.stdout.splitlines() == [
        f"Turned off for this job: {etc}/azure-cli.sources (https://packages.microsoft.com )",
        f"Turned off for this job: {etc}/microsoft-prod.list (https://packages.microsoft.com )",
        "apt reads: http://azure.archive.ubuntu.com http://security.ubuntu.com"
        " https://archive.ubuntu.com ",
    ]


def test_a_mirror_list_outside_ubuntu_is_turned_off_too(tmp_path: Path) -> None:
    done = turn_off(
        tmp_path,
        {
            "sources.list.d/ubuntu.sources": UBUNTU,
            "apt-mirrors.txt": "http://azure.archive.ubuntu.com/ubuntu/\n",
            "other-mirrors.txt": "https://mirror.example.org/x/\n",
            "sources.list.d/other.sources": (
                "Types: deb\nURIs: mirror+file:/etc/apt/other-mirrors.txt\n"
            ),
        },
    )
    assert done.returncode == 0, done.stderr
    left = sorted(p.name for p in (tmp_path / "apt/sources.list.d").iterdir())
    assert left == ["ubuntu.sources"]


def test_without_an_ubuntu_source_the_step_fails_and_says_why(tmp_path: Path) -> None:
    done = turn_off(
        tmp_path,
        {"sources.list.d/other.list": "deb https://example.org/apt stable main\n"},
    )
    assert done.returncode != 0
    assert "no Ubuntu package source" in done.stdout + done.stderr


def retry_function(tmp_path: Path) -> Path:
    """The `retry` function of the browser step, written to a file that can be sourced."""
    steps = workflow("playwright.yml")["jobs"]["test"]["steps"]
    run = next(s["run"] for s in steps if s.get("name", "").startswith("Install browser"))
    start = run.index("downloaded() {")
    end = run.index("\n}\n", run.index("retry() {")) + len("\n}\n")
    path = tmp_path / "retry.sh"
    path.write_text(run[start:end])
    return path


def run_retry(
    tmp_path: Path,
    script: str,
    *,
    before: str = "sudo() { :; };",
    ci: str = "true",
    call: str = "retry 2 3",
    args: str = "",
    budget: int = 900,
) -> tuple[subprocess.CompletedProcess[str], int]:
    snippet = (
        f"n=$(($(cat {tmp_path}/n 2>/dev/null || echo 0) + 1)); echo $n > {tmp_path}/n; {script}"
    )
    script = (
        f"{before} . {retry_function(tmp_path)}; RETRY_PAUSE=0; {call} sh -c '{snippet}' {args}"
    )
    env = {
        **os.environ,
        "GITHUB_ACTIONS": ci,
        "LOCK_WAIT": "5",
        "HOME": str(tmp_path),
        "ARCHIVES": str(tmp_path / "archives"),
        "MIRRORS": str(tmp_path / "mirrors.txt"),
        "BUDGET": str(budget),
    }
    done = subprocess.run(
        ["bash", "-c", script], env=env,
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    return done, int((tmp_path / "n").read_text())


def test_a_hanging_browser_download_is_stopped_and_tried_again(tmp_path: Path) -> None:
    done, runs = run_retry(tmp_path, '[ "$n" -ge 2 ] && exit 0; sleep 30')
    assert done.returncode == 0, done.stdout + done.stderr
    assert runs == 2
    assert "Attempt 1 of 3" in done.stdout


def test_a_browser_download_that_keeps_failing_fails_the_step(tmp_path: Path) -> None:
    done, runs = run_retry(tmp_path, "exit 7")
    assert done.returncode == 7
    assert runs == 3
    assert "failed in 3 attempts" in done.stdout


def left_over_installation(tmp_path: Path, ci: str) -> tuple[int, int, bool]:
    """A first attempt that hangs and leaves behind a process `timeout` cannot reach (a new
    session, as root's apt-get is out of reach on the runner), which holds a lock the next
    attempt needs. Returns the exit code, the attempts and whether `apt-get` was stopped."""
    lock, pid, stopped = (tmp_path / name for name in ("lock", "holder.pid", "stopped"))
    holder = f"exec 9>{lock}; flock 9; echo \\$\\$ > {pid}; exec sleep 30"
    attempt = (
        f'if [ "$n" -eq 1 ]; then setsid sh -c "{holder}" >/dev/null 2>&1 & sleep 30; fi; '
        f"flock -n {lock} true || exit 100"
    )
    stubs = (
        'sudo() { "$@"; }; dpkg() { :; }; '
        f'pkill() {{ echo "$@" > {stopped}; kill $(cat {pid}); }}; '
        f"fuser() {{ ! flock -n {lock} true; }};"
    )
    try:
        done, runs = run_retry(tmp_path, attempt, before=stubs, ci=ci, args="--with-deps")
    finally:
        if pid.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid.read_text()), signal.SIGKILL)
    if stopped.exists():
        assert stopped.read_text().split() == ["-x", "apt-get"]
    return done.returncode, runs, stopped.exists()


def test_a_left_over_package_installation_is_stopped_before_the_next_attempt(
    tmp_path: Path,
) -> None:
    assert left_over_installation(tmp_path, ci="true") == (0, 2, True)


def test_outside_ci_no_process_is_stopped(tmp_path: Path) -> None:
    assert left_over_installation(tmp_path, ci="") == (100, 3, False)


REAL_SUDO = 'sudo() { "$@"; }; dpkg() { :; }; pkill() { :; }; fuser() { return 1; };'
MIRRORS = """http://azure.archive.ubuntu.com/ubuntu/	priority:1
https://archive.ubuntu.com/ubuntu/	priority:2
https://security.ubuntu.com/ubuntu/	priority:3
"""
GROWS = "mkdir -p $ARCHIVES; head -c 2000000 /dev/zero >> $ARCHIVES/part; exit 100"


def browser(tmp_path: Path, script: str, **options: Any) -> tuple[str, int, int]:
    (tmp_path / "mirrors.txt").write_text(MIRRORS)
    done, runs = run_retry(
        tmp_path, script, before=REAL_SUDO, call="retry 2 6", args="--with-deps", **options
    )
    return done.stdout, done.returncode, runs


def test_a_download_that_moves_on_is_tried_up_to_six_times(tmp_path: Path) -> None:
    out, code, runs = browser(tmp_path, GROWS)
    assert (code, runs) == (100, 6), out


def test_a_download_that_stands_still_stops_after_three_attempts(tmp_path: Path) -> None:
    out, code, runs = browser(tmp_path, "exit 100")
    assert (code, runs) == (100, 3), out


def test_the_attempts_stop_when_their_time_is_used_up(tmp_path: Path) -> None:
    out, code, runs = browser(tmp_path, "sleep 30", budget=1)
    assert runs == 1, out
    assert code != 0, out


def test_from_the_second_attempt_the_slow_mirror_is_left_out_and_each_one_reports(
    tmp_path: Path,
) -> None:
    out, _, _ = browser(tmp_path, GROWS)
    assert "Attempt 1 of 6: mirrors azure.archive.ubuntu.com archive.ubuntu.com" in out
    assert "Attempt 2 of 6: mirrors archive.ubuntu.com security.ubuntu.com, +2 MB" in out
    assert "azure" not in (tmp_path / "mirrors.txt").read_text()


def test_the_only_mirror_is_never_taken_away(tmp_path: Path) -> None:
    only = "http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
    (tmp_path / "mirrors.txt").write_text(only)
    run_retry(tmp_path, "exit 100", before=REAL_SUDO, args="--with-deps")
    assert (tmp_path / "mirrors.txt").read_text() == only


def test_a_failed_sync_leaves_the_package_installation_beside_it_alone(tmp_path: Path) -> None:
    stubs = f'sudo() {{ echo "$@" >> {tmp_path}/asked; }};'
    run_retry(tmp_path, "exit 7", before=stubs)
    assert not (tmp_path / "asked").exists()


def test_apt_keeps_checking_signatures_and_uses_no_other_mirror() -> None:
    steps = workflow("playwright.yml")["jobs"]["test"]["steps"]
    text = "".join(s.get("run", "") for s in steps)
    assert "allow-unauthenticated" not in text.lower()
    assert "trusted=yes" not in text.lower()


def test_the_browser_job_has_time_for_the_attempts_and_the_tests() -> None:
    assert workflow("playwright.yml")["jobs"]["test"]["timeout-minutes"] == "25"


def test_only_preparation_is_tried_again_not_the_tests() -> None:
    steps = workflow("playwright.yml")["jobs"]["test"]["steps"]
    for step in steps:
        run = step.get("run", "")
        if "test:e2e" in run:
            assert "retry" not in run
        if "playwright install" in run:
            assert "retry 240 6 npx playwright install" in run
