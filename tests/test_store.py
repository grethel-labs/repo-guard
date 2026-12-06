from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from repo_guard.domain import ChangeState, Finding, JobKind, JobState, Package, PlatformKind
from repo_guard.store import Store


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> Iterator[Store]:
    database = Store(":memory:", clock)
    yield database
    database.close()


@pytest.fixture
def repo(store: Store) -> int:
    connection = store.create_connection(
        "forge", PlatformKind.FORGEJO, "https://git.example", "token"
    )
    return store.create_repository(connection, "acme/app")


def test_settings_round_trip(store: Store) -> None:
    assert store.setting("roles", {}) == {}
    store.set_setting("roles", {"fixer": 1})
    store.set_setting("roles", {"fixer": 2})
    assert store.setting("roles") == {"fixer": 2}


def test_a_new_repository_is_due_at_once(store: Store, repo: int) -> None:
    assert [r.id for r in store.repositories_due()] == [repo]
    store.update_repository(repo, next_scan_at=datetime(2026, 12, 6, 18, 0, tzinfo=UTC))
    assert store.repositories_due() == []


def test_unknown_fields_are_refused(store: Store, repo: int) -> None:
    with pytest.raises(KeyError):
        store.update_repository(repo, full_name="x")


def test_sessions_expire(store: Store, clock: FakeClock) -> None:
    user = store.create_user("admin", "hash")
    store.create_session("t", user, timedelta(hours=1))
    assert store.session_user("t") is not None
    clock.advance(hours=2)
    assert store.session_user("t") is None


def test_facts_belong_to_one_commit(store: Store, repo: int) -> None:
    change = store.upsert_change(repo, 7, branch="repo-guard/x", title="t", url="u", head_sha="aaa")
    store.set_fact(change.id, "aaa", "own_tests", "passed", {"log": "ok"})
    assert store.facts(change.id, "aaa")["own_tests"].status == "passed"
    assert store.facts(change.id, "bbb") == {}


def test_a_new_head_resets_what_belonged_to_the_old_one(
    store: Store, repo: int, clock: FakeClock
) -> None:
    change = store.upsert_change(repo, 7, branch="b", title="t", url="u", head_sha="aaa")
    store.update_change(change.id, merge_refused="no", review_retried=True, rounds=2)
    clock.advance(minutes=5)
    moved = store.upsert_change(repo, 7, branch="b", title="t", url="u", head_sha="bbb")
    assert moved.id == change.id
    assert moved.head_sha == "bbb"
    assert moved.head_since == clock.now
    assert moved.merge_refused == ""
    assert not moved.review_retried
    assert moved.rounds == 2  # rounds are counted by the pipeline, not by the head


def test_changes_are_filtered_by_state(store: Store, repo: int) -> None:
    first = store.upsert_change(repo, 1, branch="a", title="t", url="u", head_sha="x")
    store.upsert_change(repo, 2, branch="b", title="t", url="u", head_sha="y")
    store.update_change(first.id, state=ChangeState.MERGED)
    assert [c.number for c in store.changes(states=[ChangeState.MERGED])] == [1]
    assert len(store.changes(repository_id=repo)) == 2


def test_a_job_goes_to_one_runner_only(store: Store, repo: int) -> None:
    one = store.create_runner("one", "h1")
    two = store.create_runner("two", "h2")
    job_id = store.enqueue(JobKind.SCAN, repo, {"x": 1})
    claimed = store.claim(one)
    assert claimed is not None
    assert claimed.id == job_id
    assert claimed.payload == {"x": 1}
    assert store.claim(two) is None
    assert store.running_job(job_id, one) is not None
    assert store.running_job(job_id, two) is None


def test_a_silent_runner_loses_its_job_and_the_second_time_it_fails(
    store: Store, repo: int, clock: FakeClock
) -> None:
    runner = store.create_runner("one", "h1")
    job_id = store.enqueue(JobKind.VERIFY, repo, {})
    store.claim(runner)
    clock.advance(minutes=20)
    assert store.requeue_stale_jobs(timedelta(minutes=10)) == []
    again = store.claim(runner)
    assert again is not None
    assert again.attempts == 2
    clock.advance(minutes=20)
    failed = store.requeue_stale_jobs(timedelta(minutes=10))
    assert [job.id for job in failed] == [job_id]
    assert failed[0].state is JobState.FAILED
    assert store.claim(runner) is None


def test_a_heartbeat_keeps_the_job(store: Store, repo: int, clock: FakeClock) -> None:
    runner = store.create_runner("one", "h1")
    job_id = store.enqueue(JobKind.VERIFY, repo, {})
    store.claim(runner)
    clock.advance(minutes=9)
    store.append_log(job_id, "still here\n")
    clock.advance(minutes=9)
    store.requeue_stale_jobs(timedelta(minutes=10))
    assert store.running_job(job_id, runner) is not None


def test_the_job_log_keeps_its_end(
    store: Store, repo: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo_guard.store.MAX_JOB_LOG_CHARS", 10)
    job_id = store.enqueue(JobKind.VERIFY, repo, {})
    store.append_log(job_id, "0123456789")
    store.append_log(job_id, "abc")
    job = store.job(job_id)
    assert job is not None
    assert job.log == "3456789abc"


def test_inventory_is_replaced_and_findings_keep_their_first_day(
    store: Store, repo: int, clock: FakeClock
) -> None:
    lodash = Package("npm", "lodash", "4.17.20", "npm", "package.json", "dependencies")
    finding = Finding("GHSA-35jh-r3h4-6jhm", lodash, "Command Injection", ("CVE-2021-23337",))
    store.replace_inventory(repo, [lodash], [finding])
    first_seen = clock.now
    clock.advance(days=2)
    store.replace_inventory(repo, [lodash], [finding])
    [(stored, seen)] = store.findings(repo)
    assert stored.vuln_id == "GHSA-35jh-r3h4-6jhm"
    assert stored.aliases == ("CVE-2021-23337",)
    assert seen == first_seen
    assert store.finding_counts() == {repo: 1}
    store.replace_inventory(repo, [], [])
    assert store.findings(repo) == []
    assert store.packages(repo) == []


def test_events_come_back_in_order(store: Store, repo: int) -> None:
    store.add_event(repo, "scan", "first")
    store.add_event(repo, "scan", "second", data={"n": 2})
    assert [e.text for e in store.events(repository_id=repo)] == ["first", "second"]


def test_another_schema_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    first = Store(path)
    first._db.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    first.close()
    with pytest.raises(RuntimeError, match="schema 99"):
        Store(path)
