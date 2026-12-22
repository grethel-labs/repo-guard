"""The cage for real: needs bubblewrap and user namespaces, so it runs with the Podman tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from repo_guard.runner.cage import Cage, CageError

pytestmark = pytest.mark.podman
SOURCE = Path(__file__).parents[1] / "sandbox" / "relay.c"


@pytest.fixture(scope="session")
def relay(tmp_path_factory: pytest.TempPathFactory) -> Path:
    built = tmp_path_factory.mktemp("relay") / "relay"
    subprocess.run(["cc", "-static", "-O2", "-o", str(built), str(SOURCE)], check=True)
    return built


@pytest.fixture
def work(tmp_path: Path) -> Path:
    folder = tmp_path / "jobs" / "job-1"
    folder.mkdir(parents=True)
    return folder


ENVIRONMENT = {"PATH": os.environ["PATH"]}


async def test_other_files_processes_and_the_network_are_out_of_reach(
    relay: Path, work: Path, tmp_path: Path
) -> None:
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "runner.token").write_text("secret")
    (work.parent / "job-2").mkdir()
    script = (
        f"ls {keys} {work.parent}; ls /proc | grep -c '^[0-9]'; "
        "ls /sys | wc -l; grep -c : /proc/net/dev; "
        "touch /etc/x 2>&1 | grep -o 'Read-only' ; touch here && echo written"
    )
    outcome = await Cage(relay, hidden=[work.parent, keys]).run(
        ["sh", "-c", script], work, ENVIRONMENT, seconds=20
    )
    assert "runner.token" not in outcome.tail
    assert "job-2" not in outcome.tail
    assert "job-1" in outcome.tail
    assert "Read-only" in outcome.tail
    assert "written" in outcome.tail
    assert (work / "here").is_file()


async def test_the_proxy_is_the_only_way_out(relay: Path, work: Path) -> None:
    script = (
        "import urllib.request, urllib.error\n"
        "for url in ('http://127.0.0.2/', 'http://192.168.0.1/'):\n"
        "    try:\n        urllib.request.urlopen(url, timeout=5)\n"
        "    except urllib.error.HTTPError as error:\n        print(error.code)\n"
    )
    lines: list[str] = []
    outcome = await Cage(relay).run(
        ["python3", "-c", script],
        work,
        ENVIRONMENT,
        seconds=30,
        network_hosts=[],
        on_output=lines.append,
    )
    assert outcome.tail.count("403") == 2
    assert "refused connections: 127.0.0.2:80, 192.168.0.1:80" in "".join(lines)


async def test_a_program_that_does_not_end_is_ended(relay: Path, work: Path) -> None:
    with pytest.raises(CageError, match="did not finish"):
        await Cage(relay).run(["sleep", "60"], work, ENVIRONMENT, seconds=0.5)


@pytest.mark.parametrize(("command", "code"), [("exit 7", 7), ("kill -9 $$", 137), ("true", 0)])
async def test_the_programs_end_is_passed_on(
    relay: Path, work: Path, command: str, code: int
) -> None:
    outcome = await Cage(relay).run(
        ["sh", "-c", command], work, ENVIRONMENT, seconds=20, network_hosts=[]
    )
    assert outcome.exit_code == code


async def test_a_runner_finds_out_at_the_start_whether_it_can_make_cages(
    relay: Path, tmp_path: Path
) -> None:
    await Cage(relay).check(tmp_path)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(CageError, match="is not installed"):
        await Cage(relay, bubblewrap="no-such-bwrap").check(tmp_path)
    with pytest.raises(CageError, match="no cage can be made here"):
        await Cage(relay, bubblewrap="false").check(tmp_path)
