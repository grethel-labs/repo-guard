"""Everything the server remembers, in one SQLite file."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from repo_guard.clock import Clock, from_text, to_text, utc_now
from repo_guard.domain import (
    ChangeState,
    Finding,
    JobKind,
    JobState,
    Package,
    PlatformKind,
)

SCHEMA_VERSION = 2

_SCHEMA = """
BEGIN;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
INSERT INTO meta VALUES ('schema_version', '1');
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
CREATE TABLE users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL) STRICT;
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
    expires_at TEXT NOT NULL) STRICT;
CREATE TABLE api_tokens (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL) STRICT;
CREATE TABLE runners (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL, last_seen_at TEXT, version TEXT NOT NULL DEFAULT '') STRICT;
CREATE TABLE connections (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    base_url TEXT NOT NULL, auth TEXT NOT NULL, secret BLOB NOT NULL,
    ca_pem TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL) STRICT;
CREATE TABLE models (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, api TEXT NOT NULL,
    base_url TEXT NOT NULL, model TEXT NOT NULL, secret BLOB NOT NULL,
    ca_pem TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL) STRICT;
CREATE TABLE repositories (
    id INTEGER PRIMARY KEY, connection_id INTEGER NOT NULL REFERENCES connections,
    full_name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    policy TEXT NOT NULL DEFAULT '{}', checks TEXT NOT NULL DEFAULT '', secret BLOB,
    default_branch TEXT NOT NULL DEFAULT '', has_ci INTEGER NOT NULL DEFAULT 0,
    last_scan_at TEXT, next_scan_at TEXT, last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, UNIQUE (connection_id, full_name)) STRICT;
CREATE TABLE packages (
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    ecosystem TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
    manager TEXT NOT NULL, package_file TEXT NOT NULL, dep_type TEXT NOT NULL) STRICT;
CREATE INDEX packages_repository ON packages (repository_id);
CREATE TABLE findings (
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    vuln_id TEXT NOT NULL, ecosystem TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
    package_file TEXT NOT NULL, summary TEXT NOT NULL, aliases TEXT NOT NULL,
    severity TEXT NOT NULL, fixed_versions TEXT NOT NULL, url TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (repository_id, vuln_id, ecosystem, name, version, package_file)) STRICT;
CREATE TABLE changes (
    id INTEGER PRIMARY KEY,
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    number INTEGER NOT NULL, branch TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', head_sha TEXT NOT NULL,
    head_since TEXT NOT NULL, kinds TEXT NOT NULL DEFAULT '[]',
    upgrades TEXT NOT NULL DEFAULT '[]', security INTEGER NOT NULL DEFAULT 0,
    rounds INTEGER NOT NULL DEFAULT 0, tester_done INTEGER NOT NULL DEFAULT 0,
    agent_commits INTEGER NOT NULL DEFAULT 0, review_retried INTEGER NOT NULL DEFAULT 0,
    merge_refused TEXT NOT NULL DEFAULT '', ci_state TEXT NOT NULL DEFAULT 'none',
    ci_summary TEXT NOT NULL DEFAULT '', merge_sha TEXT NOT NULL DEFAULT '', merged_at TEXT,
    post_merge TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (repository_id, number)) STRICT;
CREATE TABLE facts (
    change_id INTEGER NOT NULL REFERENCES changes ON DELETE CASCADE, sha TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (change_id, sha, kind)) STRICT;
CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    change_id INTEGER REFERENCES changes ON DELETE CASCADE, at TEXT NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}') STRICT;
CREATE INDEX events_change ON events (change_id, id);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    change_id INTEGER REFERENCES changes ON DELETE CASCADE, payload TEXT NOT NULL,
    state TEXT NOT NULL, runner_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, claimed_at TEXT,
    heartbeat_at TEXT, finished_at TEXT, result TEXT NOT NULL DEFAULT '{}',
    log TEXT NOT NULL DEFAULT '') STRICT;
CREATE INDEX jobs_state ON jobs (state, id);
COMMIT;
"""

# One script per step from an older schema; _SCHEMA is the first one and stays as it is,
# so a new database takes the same way as an old one.
_MIGRATIONS = {
    1: """
BEGIN;
ALTER TABLE repositories ADD COLUMN branches TEXT NOT NULL DEFAULT '[]';
ALTER TABLE repositories ADD COLUMN heads TEXT NOT NULL DEFAULT '{}';
ALTER TABLE changes ADD COLUMN base TEXT NOT NULL DEFAULT '';
ALTER TABLE api_tokens ADD COLUMN repositories TEXT NOT NULL DEFAULT '';
ALTER TABLE packages ADD COLUMN branch TEXT NOT NULL DEFAULT '';
ALTER TABLE findings RENAME TO findings_1;
CREATE TABLE findings (
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    vuln_id TEXT NOT NULL, ecosystem TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
    package_file TEXT NOT NULL, summary TEXT NOT NULL, aliases TEXT NOT NULL,
    severity TEXT NOT NULL, fixed_versions TEXT NOT NULL, url TEXT NOT NULL,
    first_seen_at TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repository_id, branch, vuln_id, ecosystem, name, version, package_file)) STRICT;
INSERT INTO findings SELECT *, '' FROM findings_1;
DROP TABLE findings_1;
CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    repository_id INTEGER NOT NULL REFERENCES repositories ON DELETE CASCADE,
    sha TEXT NOT NULL, base TEXT NOT NULL, base_sha TEXT NOT NULL, fail_on TEXT NOT NULL,
    report_status INTEGER NOT NULL, state TEXT NOT NULL, conclusion TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
    findings TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, finished_at TEXT) STRICT;
UPDATE meta SET value = '2' WHERE key = 'schema_version';
COMMIT;
""",
}

# What can be changed of a row is what these statements write.
_UPDATE_REPOSITORY = (
    "UPDATE repositories SET enabled = :enabled, policy = :policy, checks = :checks, "
    "default_branch = :default_branch, has_ci = :has_ci, last_scan_at = :last_scan_at, "
    "next_scan_at = :next_scan_at, last_error = :last_error, branches = :branches, "
    "heads = :heads WHERE id = :id"
)
_UPDATE_CHANGE = (
    "UPDATE changes SET state = :state, reason = :reason, kinds = :kinds, "
    "upgrades = :upgrades, security = :security, rounds = :rounds, "
    "tester_done = :tester_done, agent_commits = :agent_commits, "
    "review_retried = :review_retried, merge_refused = :merge_refused, "
    "ci_state = :ci_state, ci_summary = :ci_summary, merge_sha = :merge_sha, "
    "merged_at = :merged_at, post_merge = :post_merge, updated_at = :updated_at "
    "WHERE id = :id"
)

MAX_JOB_LOG_CHARS = 2_000_000
MAX_JOB_ATTEMPTS = 2


@dataclass(frozen=True)
class Connection:
    id: int
    name: str
    kind: PlatformKind
    base_url: str
    auth: str  # "token" or "github_app"
    secret: bytes
    ca_pem: str


@dataclass(frozen=True)
class ApiToken:
    id: int
    name: str
    repositories: frozenset[str] | None  # None: everything; else a pipeline's token


@dataclass(frozen=True)
class Run:
    """One check a pipeline asked for: which known vulnerabilities a commit brings in."""

    id: int
    repository_id: int
    sha: str
    base: str  # the branch it was compared with
    base_sha: str
    fail_on: str  # "new", "any" or "never"
    report_status: bool
    state: str  # "queued", "done" or "error"
    conclusion: str  # "pass" or "fail" once it is done
    summary: str
    error: str
    findings: tuple[dict[str, Any], ...]
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class ModelEndpoint:
    id: int
    name: str
    api: str  # "openai" or "anthropic"
    base_url: str
    model: str
    secret: bytes
    ca_pem: str


@dataclass(frozen=True)
class Repository:
    id: int
    connection_id: int
    full_name: str
    enabled: bool
    policy: dict[str, Any]
    checks: dict[str, Any] | None
    secret: bytes | None
    default_branch: str
    has_ci: bool
    last_scan_at: datetime | None
    next_scan_at: datetime | None
    last_error: str
    branches: tuple[str, ...] = ()  # watched besides the default branch
    heads: dict[str, str] = field(default_factory=dict)  # the commits seen at the last look


@dataclass(frozen=True)
class Change:
    id: int
    repository_id: int
    number: int
    branch: str
    title: str
    url: str
    state: ChangeState
    reason: str
    head_sha: str
    head_since: datetime
    kinds: tuple[str, ...]
    upgrades: tuple[dict[str, Any], ...]
    security: bool
    rounds: int
    tester_done: bool
    agent_commits: bool
    review_retried: bool
    merge_refused: str
    ci_state: str
    ci_summary: str
    merge_sha: str
    merged_at: datetime | None
    post_merge: str
    created_at: datetime
    updated_at: datetime
    base: str = ""  # the branch it goes into


@dataclass(frozen=True)
class Fact:
    kind: str
    status: str
    detail: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class Event:
    id: int
    repository_id: int
    change_id: int | None
    at: datetime
    kind: str
    text: str
    data: dict[str, Any]


@dataclass(frozen=True)
class Job:
    id: int
    kind: JobKind
    repository_id: int
    change_id: int | None
    payload: dict[str, Any]
    state: JobState
    runner_id: int | None
    attempts: int
    model_calls: int
    created_at: datetime
    finished_at: datetime | None
    result: dict[str, Any]
    log: str


@dataclass(frozen=True)
class Runner:
    id: int
    name: str
    last_seen_at: datetime | None
    version: str


@dataclass(frozen=True)
class User:
    id: int
    name: str
    password_hash: str


def _moment(text: str | None) -> datetime | None:
    return from_text(text) if text else None


class Store:
    """Typed access to the database. One instance per process; not for several threads."""

    def __init__(self, path: Path | str, clock: Clock = utc_now) -> None:
        self._clock = clock
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        try:
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        self._db.close()

    def _now(self) -> str:
        return to_text(self._clock())

    def _migrate(self) -> None:
        tables = self._db.execute("SELECT name FROM sqlite_master WHERE name = 'meta'").fetchone()
        if tables is None:
            # executescript manages its own transaction, so the script carries one.
            self._db.executescript(_SCHEMA)
        row = self._db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        found = int(row["value"])
        while found in _MIGRATIONS:
            self._db.executescript(_MIGRATIONS[found])
            found += 1
        if found != SCHEMA_VERSION:
            raise RuntimeError(
                f"the database has schema {found}; this version reads {SCHEMA_VERSION}"
            )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # --- settings -------------------------------------------------------------------

    def setting(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return default if row is None else json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        self._db.execute(
            "INSERT INTO settings VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # --- users, sessions, tokens ----------------------------------------------------

    def create_user(self, name: str, password_hash: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO users (name, password_hash, created_at) VALUES (?, ?, ?)",
            (name, password_hash, self._now()),
        )
        return int(cursor.lastrowid or 0)

    def user(self, name: str) -> User | None:
        row = self._db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        return None if row is None else User(row["id"], row["name"], row["password_hash"])

    def user_count(self) -> int:
        return int(self._db.execute("SELECT count(*) FROM users").fetchone()[0])

    def set_password(self, user_id: int, password_hash: str) -> None:
        self._db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id)
        )
        self._db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def create_session(self, token_hash: str, user_id: int, lifetime: timedelta) -> None:
        self._db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?)",
            (token_hash, user_id, to_text(self._clock() + lifetime)),
        )

    def session_user(self, token_hash: str) -> User | None:
        row = self._db.execute(
            "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE token_hash = ? AND expires_at > ?",
            (token_hash, self._now()),
        ).fetchone()
        return None if row is None else User(row["id"], row["name"], row["password_hash"])

    def delete_session(self, token_hash: str) -> None:
        self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def create_api_token(
        self, name: str, token_hash: str, repositories: Iterable[str] | None = None
    ) -> int:
        """``repositories`` makes it a pipeline's token: it can check these and no more."""
        scope = "" if repositories is None else json.dumps(sorted(repositories))
        cursor = self._db.execute(
            "INSERT INTO api_tokens (name, token_hash, created_at, repositories) "
            "VALUES (?, ?, ?, ?)",
            (name, token_hash, self._now(), scope),
        )
        return int(cursor.lastrowid or 0)

    def api_token(self, token_hash: str) -> ApiToken | None:
        row = self._db.execute(
            "SELECT * FROM api_tokens WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        return None if row is None else self._api_token(row)

    def api_tokens(self) -> list[ApiToken]:
        rows = self._db.execute("SELECT * FROM api_tokens ORDER BY name").fetchall()
        return [self._api_token(row) for row in rows]

    @staticmethod
    def _api_token(row: sqlite3.Row) -> ApiToken:
        scope = row["repositories"]
        return ApiToken(row["id"], row["name"], frozenset(json.loads(scope)) if scope else None)

    def delete_api_token(self, token_id: int) -> None:
        self._db.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))

    # --- runners --------------------------------------------------------------------

    def create_runner(self, name: str, token_hash: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO runners (name, token_hash, created_at) VALUES (?, ?, ?)",
            (name, token_hash, self._now()),
        )
        return int(cursor.lastrowid or 0)

    def runner_by_token(self, token_hash: str) -> Runner | None:
        row = self._db.execute(
            "SELECT * FROM runners WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        return None if row is None else self._runner(row)

    def runner_seen(self, runner_id: int, version: str) -> None:
        self._db.execute(
            "UPDATE runners SET last_seen_at = ?, version = ? WHERE id = ?",
            (self._now(), version, runner_id),
        )

    def runners(self) -> list[Runner]:
        rows = self._db.execute("SELECT * FROM runners ORDER BY name").fetchall()
        return [self._runner(row) for row in rows]

    def delete_runner(self, runner_id: int) -> None:
        self._db.execute("DELETE FROM runners WHERE id = ?", (runner_id,))

    @staticmethod
    def _runner(row: sqlite3.Row) -> Runner:
        return Runner(row["id"], row["name"], _moment(row["last_seen_at"]), row["version"])

    # --- connections and models -----------------------------------------------------

    def create_connection(
        self, name: str, kind: PlatformKind, base_url: str, auth: str, ca_pem: str = ""
    ) -> int:
        """Creates the row with an empty secret; the caller seals the secret with the new id."""
        cursor = self._db.execute(
            "INSERT INTO connections (name, kind, base_url, auth, secret, ca_pem, created_at) "
            "VALUES (?, ?, ?, ?, x'', ?, ?)",
            (name, kind.value, base_url, auth, ca_pem, self._now()),
        )
        return int(cursor.lastrowid or 0)

    def set_connection_secret(self, connection_id: int, secret: bytes) -> None:
        self._db.execute("UPDATE connections SET secret = ? WHERE id = ?", (secret, connection_id))

    def connection(self, connection_id: int) -> Connection | None:
        row = self._db.execute(
            "SELECT * FROM connections WHERE id = ?", (connection_id,)
        ).fetchone()
        return None if row is None else self._connection(row)

    def connections(self) -> list[Connection]:
        rows = self._db.execute("SELECT * FROM connections ORDER BY name").fetchall()
        return [self._connection(row) for row in rows]

    def delete_connection(self, connection_id: int) -> None:
        self._db.execute("DELETE FROM connections WHERE id = ?", (connection_id,))

    @staticmethod
    def _connection(row: sqlite3.Row) -> Connection:
        return Connection(
            row["id"],
            row["name"],
            PlatformKind(row["kind"]),
            row["base_url"],
            row["auth"],
            row["secret"],
            row["ca_pem"],
        )

    def create_model(self, name: str, api: str, base_url: str, model: str, ca_pem: str = "") -> int:
        cursor = self._db.execute(
            "INSERT INTO models (name, api, base_url, model, secret, ca_pem, created_at) "
            "VALUES (?, ?, ?, ?, x'', ?, ?)",
            (name, api, base_url, model, ca_pem, self._now()),
        )
        return int(cursor.lastrowid or 0)

    def set_model_secret(self, model_id: int, secret: bytes) -> None:
        self._db.execute("UPDATE models SET secret = ? WHERE id = ?", (secret, model_id))

    def model(self, model_id: int) -> ModelEndpoint | None:
        row = self._db.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()
        return None if row is None else self._model(row)

    def models(self) -> list[ModelEndpoint]:
        rows = self._db.execute("SELECT * FROM models ORDER BY name").fetchall()
        return [self._model(row) for row in rows]

    def delete_model(self, model_id: int) -> None:
        self._db.execute("DELETE FROM models WHERE id = ?", (model_id,))

    @staticmethod
    def _model(row: sqlite3.Row) -> ModelEndpoint:
        return ModelEndpoint(
            row["id"],
            row["name"],
            row["api"],
            row["base_url"],
            row["model"],
            row["secret"],
            row["ca_pem"],
        )

    # --- repositories ---------------------------------------------------------------

    def create_repository(self, connection_id: int, full_name: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO repositories (connection_id, full_name, next_scan_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (connection_id, full_name, self._now(), self._now()),
        )
        return int(cursor.lastrowid or 0)

    def repository(self, repository_id: int) -> Repository | None:
        row = self._db.execute(
            "SELECT * FROM repositories WHERE id = ?", (repository_id,)
        ).fetchone()
        return None if row is None else self._repository(row)

    def repositories(self) -> list[Repository]:
        rows = self._db.execute("SELECT * FROM repositories ORDER BY full_name").fetchall()
        return [self._repository(row) for row in rows]

    def repositories_due(self) -> list[Repository]:
        rows = self._db.execute(
            "SELECT * FROM repositories WHERE enabled = 1 AND next_scan_at <= ? "
            "ORDER BY next_scan_at",
            (self._now(),),
        ).fetchall()
        return [self._repository(row) for row in rows]

    def update_repository(self, repository_id: int, **fields: Any) -> None:
        """Changes the named columns and leaves the others as they are."""
        row = self._db.execute(
            "SELECT * FROM repositories WHERE id = ?", (repository_id,)
        ).fetchone()
        if row is None:
            return
        self._db.execute(
            _UPDATE_REPOSITORY,
            _changed(row, fields, _UPDATE_REPOSITORY),
        )

    def delete_repository(self, repository_id: int) -> None:
        self._db.execute("DELETE FROM repositories WHERE id = ?", (repository_id,))

    @staticmethod
    def _repository(row: sqlite3.Row) -> Repository:
        return Repository(
            id=row["id"],
            connection_id=row["connection_id"],
            full_name=row["full_name"],
            enabled=bool(row["enabled"]),
            policy=json.loads(row["policy"]),
            checks=json.loads(row["checks"]) if row["checks"] else None,
            secret=row["secret"],
            default_branch=row["default_branch"],
            has_ci=bool(row["has_ci"]),
            last_scan_at=_moment(row["last_scan_at"]),
            next_scan_at=_moment(row["next_scan_at"]),
            last_error=row["last_error"],
            branches=tuple(json.loads(row["branches"])),
            heads=json.loads(row["heads"]),
        )

    # --- inventory and findings -----------------------------------------------------

    def replace_inventory(
        self,
        repository_id: int,
        packages: Iterable[Package],
        findings: Iterable[Finding],
        branch: str = "",
    ) -> None:
        """Stores what a scan found on one branch ("": the default branch). A finding seen
        before keeps the day it was first seen."""
        now = self._now()
        with self._transaction():
            seen = {
                (r["vuln_id"], r["ecosystem"], r["name"], r["version"], r["package_file"]): r[
                    "first_seen_at"
                ]
                for r in self._db.execute(
                    "SELECT * FROM findings WHERE repository_id = ? AND branch = ?",
                    (repository_id, branch),
                )
            }
            self._forget_branch(repository_id, branch)
            self._db.executemany(
                "INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        repository_id,
                        p.ecosystem,
                        p.name,
                        p.version,
                        p.manager,
                        p.package_file,
                        p.dep_type,
                        branch,
                    )
                    for p in packages
                ],
            )
            for f in findings:
                p = f.package
                key = (f.vuln_id, p.ecosystem, p.name, p.version, p.package_file)
                self._db.execute(
                    "INSERT OR IGNORE INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        repository_id,
                        *key,
                        f.summary,
                        json.dumps(f.aliases),
                        f.severity,
                        json.dumps(f.fixed_versions),
                        f.url,
                        seen.get(key, now),
                        branch,
                    ),
                )

    def _forget_branch(self, repository_id: int, branch: str) -> None:
        values = (repository_id, branch)
        self._db.execute("DELETE FROM packages WHERE repository_id = ? AND branch = ?", values)
        self._db.execute("DELETE FROM findings WHERE repository_id = ? AND branch = ?", values)

    def keep_branches(self, repository_id: int, branches: Iterable[str]) -> None:
        """Forgets the inventory of branches that are no longer watched."""
        kept = {"", *branches}
        rows = self._db.execute(
            "SELECT DISTINCT branch FROM packages WHERE repository_id = ? "
            "UNION SELECT DISTINCT branch FROM findings WHERE repository_id = ?",
            (repository_id, repository_id),
        ).fetchall()
        for row in rows:
            if row["branch"] not in kept:
                self._forget_branch(repository_id, row["branch"])

    def packages(self, repository_id: int) -> list[Package]:
        rows = self._db.execute(
            "SELECT * FROM packages WHERE repository_id = ? ORDER BY ecosystem, name, version",
            (repository_id,),
        ).fetchall()
        return [
            Package(
                r["ecosystem"],
                r["name"],
                r["version"],
                r["manager"],
                r["package_file"],
                r["dep_type"],
            )
            for r in rows
        ]

    def findings(self, repository_id: int) -> list[tuple[Finding, datetime]]:
        """The findings of every watched branch; ``Finding.branch`` says which."""
        rows = self._db.execute(
            "SELECT * FROM findings WHERE repository_id = ? ORDER BY branch, name, vuln_id",
            (repository_id,),
        ).fetchall()
        return [
            (
                Finding(
                    vuln_id=r["vuln_id"],
                    package=Package(
                        r["ecosystem"], r["name"], r["version"], package_file=r["package_file"]
                    ),
                    summary=r["summary"],
                    aliases=tuple(json.loads(r["aliases"])),
                    severity=r["severity"],
                    fixed_versions=tuple(json.loads(r["fixed_versions"])),
                    url=r["url"],
                    branch=r["branch"],
                ),
                from_text(r["first_seen_at"]),
            )
            for r in rows
        ]

    def finding_counts(self) -> dict[int, int]:
        rows = self._db.execute(
            "SELECT repository_id, count(*) AS n FROM findings GROUP BY repository_id"
        ).fetchall()
        return {row["repository_id"]: row["n"] for row in rows}

    # --- checks for pipelines -------------------------------------------------------

    def create_run(
        self,
        repository_id: int,
        *,
        sha: str,
        base: str,
        base_sha: str,
        fail_on: str,
        report_status: bool,
    ) -> int:
        cursor = self._db.execute(
            "INSERT INTO runs (repository_id, sha, base, base_sha, fail_on, report_status, state, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
            (repository_id, sha, base, base_sha, fail_on, int(report_status), self._now()),
        )
        return int(cursor.lastrowid or 0)

    def run(self, run_id: int) -> Run | None:
        row = self._db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return None if row is None else self._run(row)

    def open_run(self, repository_id: int, sha: str, base_sha: str, fail_on: str) -> Run | None:
        """The run that already answers the same question, if one is on its way."""
        row = self._db.execute(
            "SELECT * FROM runs WHERE repository_id = ? AND sha = ? AND base_sha = ? "
            "AND fail_on = ? AND state = 'queued'",
            (repository_id, sha, base_sha, fail_on),
        ).fetchone()
        return None if row is None else self._run(row)

    def finish_run(
        self,
        run_id: int,
        *,
        conclusion: str = "",
        summary: str = "",
        error: str = "",
        findings: Iterable[dict[str, Any]] = (),
    ) -> None:
        self._db.execute(
            "UPDATE runs SET state = ?, conclusion = ?, summary = ?, error = ?, findings = ?, "
            "finished_at = ? WHERE id = ?",
            (
                "error" if error else "done",
                conclusion,
                summary,
                error,
                json.dumps(list(findings)),
                self._now(),
                run_id,
            ),
        )

    @staticmethod
    def _run(row: sqlite3.Row) -> Run:
        return Run(
            id=row["id"],
            repository_id=row["repository_id"],
            sha=row["sha"],
            base=row["base"],
            base_sha=row["base_sha"],
            fail_on=row["fail_on"],
            report_status=bool(row["report_status"]),
            state=row["state"],
            conclusion=row["conclusion"],
            summary=row["summary"],
            error=row["error"],
            findings=tuple(json.loads(row["findings"])),
            created_at=from_text(row["created_at"]),
            finished_at=_moment(row["finished_at"]),
        )

    # --- changes and facts ----------------------------------------------------------

    def upsert_change(
        self,
        repository_id: int,
        number: int,
        *,
        branch: str,
        title: str,
        url: str,
        head_sha: str,
        base: str = "",
    ) -> Change:
        """Records a pull request. A new head resets everything that belonged to the old one."""
        now = self._now()
        with self._transaction():
            row = self._db.execute(
                "SELECT * FROM changes WHERE repository_id = ? AND number = ?",
                (repository_id, number),
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO changes (repository_id, number, branch, title, url, state, "
                    "head_sha, head_since, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        repository_id,
                        number,
                        branch,
                        title,
                        url,
                        ChangeState.WORKING.value,
                        head_sha,
                        now,
                        now,
                        now,
                    ),
                )
            elif row["head_sha"] != head_sha:
                self._db.execute(
                    "UPDATE changes SET title = ?, head_sha = ?, head_since = ?, "
                    "merge_refused = '', "
                    "review_retried = 0, ci_state = 'none', ci_summary = '', updated_at = ? "
                    "WHERE id = ?",
                    (title, head_sha, now, now, row["id"]),
                )
            elif row["title"] != title:
                self._db.execute("UPDATE changes SET title = ? WHERE id = ?", (title, row["id"]))
            if base:
                self._db.execute(
                    "UPDATE changes SET base = ? WHERE repository_id = ? AND number = ?",
                    (base, repository_id, number),
                )
        found = self.change_by_number(repository_id, number)
        assert found is not None
        return found

    def change(self, change_id: int) -> Change | None:
        row = self._db.execute("SELECT * FROM changes WHERE id = ?", (change_id,)).fetchone()
        return None if row is None else self._change(row)

    def change_by_number(self, repository_id: int, number: int) -> Change | None:
        row = self._db.execute(
            "SELECT * FROM changes WHERE repository_id = ? AND number = ?", (repository_id, number)
        ).fetchone()
        return None if row is None else self._change(row)

    def changes(
        self, repository_id: int | None = None, states: Iterable[ChangeState] | None = None
    ) -> list[Change]:
        wanted = None if states is None else json.dumps([state.value for state in states])
        rows = self._db.execute(
            "SELECT * FROM changes WHERE (:repository IS NULL OR repository_id = :repository) "
            "AND (:states IS NULL OR state IN (SELECT value FROM json_each(:states))) "
            "ORDER BY updated_at DESC, id DESC",
            {"repository": repository_id, "states": wanted},
        ).fetchall()
        return [self._change(row) for row in rows]

    def changes_watching_merge(self) -> list[Change]:
        rows = self._db.execute("SELECT * FROM changes WHERE post_merge = 'watching'").fetchall()
        return [self._change(row) for row in rows]

    def update_change(self, change_id: int, **fields: Any) -> None:
        """Changes the named columns and leaves the others as they are."""
        row = self._db.execute("SELECT * FROM changes WHERE id = ?", (change_id,)).fetchone()
        if row is None:
            return
        self._db.execute(
            _UPDATE_CHANGE,
            _changed(row, {**fields, "updated_at": self._now()}, _UPDATE_CHANGE),
        )

    @staticmethod
    def _change(row: sqlite3.Row) -> Change:
        return Change(
            id=row["id"],
            repository_id=row["repository_id"],
            number=row["number"],
            branch=row["branch"],
            title=row["title"],
            url=row["url"],
            state=ChangeState(row["state"]),
            reason=row["reason"],
            head_sha=row["head_sha"],
            head_since=from_text(row["head_since"]),
            kinds=tuple(json.loads(row["kinds"])),
            upgrades=tuple(json.loads(row["upgrades"])),
            security=bool(row["security"]),
            rounds=row["rounds"],
            tester_done=bool(row["tester_done"]),
            agent_commits=bool(row["agent_commits"]),
            review_retried=bool(row["review_retried"]),
            merge_refused=row["merge_refused"],
            ci_state=row["ci_state"],
            ci_summary=row["ci_summary"],
            merge_sha=row["merge_sha"],
            merged_at=_moment(row["merged_at"]),
            post_merge=row["post_merge"],
            created_at=from_text(row["created_at"]),
            updated_at=from_text(row["updated_at"]),
            base=row["base"],
        )

    def set_fact(
        self, change_id: int, sha: str, kind: str, status: str, detail: dict[str, Any]
    ) -> None:
        self._db.execute(
            "INSERT INTO facts VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (change_id, sha, kind) "
            "DO UPDATE SET status = excluded.status, detail = excluded.detail, "
            "created_at = excluded.created_at",
            (change_id, sha, kind, status, json.dumps(detail), self._now()),
        )

    def clear_facts(self, change_id: int, sha: str) -> None:
        """Forgets what is known about one commit, so that it is established again."""
        self._db.execute("DELETE FROM facts WHERE change_id = ? AND sha = ?", (change_id, sha))

    def facts(self, change_id: int, sha: str) -> dict[str, Fact]:
        """The facts of one commit of a change, by kind."""
        rows = self._db.execute(
            "SELECT * FROM facts WHERE change_id = ? AND sha = ?", (change_id, sha)
        ).fetchall()
        return {
            row["kind"]: Fact(
                row["kind"], row["status"], json.loads(row["detail"]), from_text(row["created_at"])
            )
            for row in rows
        }

    # --- events ---------------------------------------------------------------------

    def add_event(
        self,
        repository_id: int,
        kind: str,
        text: str,
        change_id: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        self._db.execute(
            "INSERT INTO events (repository_id, change_id, at, kind, text, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (repository_id, change_id, self._now(), kind, text, json.dumps(data or {})),
        )

    def events(
        self, *, change_id: int | None = None, repository_id: int | None = None, limit: int = 200
    ) -> list[Event]:
        rows = self._db.execute(
            "SELECT * FROM events WHERE (:change IS NULL OR change_id = :change) "
            "AND (:repository IS NULL OR repository_id = :repository) "
            "ORDER BY id DESC LIMIT :limit",
            {"change": change_id, "repository": repository_id, "limit": limit},
        ).fetchall()
        return [
            Event(
                r["id"],
                r["repository_id"],
                r["change_id"],
                from_text(r["at"]),
                r["kind"],
                r["text"],
                json.loads(r["data"]),
            )
            for r in reversed(rows)
        ]

    # --- jobs -----------------------------------------------------------------------

    def enqueue(
        self,
        kind: JobKind,
        repository_id: int,
        payload: dict[str, Any],
        change_id: int | None = None,
    ) -> int:
        cursor = self._db.execute(
            "INSERT INTO jobs (kind, repository_id, change_id, payload, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                kind.value,
                repository_id,
                change_id,
                json.dumps(payload),
                JobState.QUEUED.value,
                self._now(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def claim(self, runner_id: int, *, checks_only: bool = False) -> Job | None:
        """Hands the oldest waiting job to a runner, a revert before all others: a broken
        branch is urgent. No two runners get the same job."""
        now = self._now()
        row = self._db.execute(
            "UPDATE jobs SET state = 'running', runner_id = ?, claimed_at = ?, heartbeat_at = ?, "
            "attempts = attempts + 1 WHERE id = (SELECT id FROM jobs WHERE state = 'queued' "
            "AND (? = 0 OR kind = ?) ORDER BY kind = 'revert' DESC, id LIMIT 1) "
            "AND state = 'queued' RETURNING *",
            (runner_id, now, now, int(checks_only), JobKind.CHECK.value),
        ).fetchone()
        return None if row is None else self._job(row)

    def job(self, job_id: int) -> Job | None:
        row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else self._job(row)

    def running_job(self, job_id: int, runner_id: int) -> Job | None:
        """The job, if this runner holds it and it still runs."""
        row = self._db.execute(
            "SELECT * FROM jobs WHERE id = ? AND runner_id = ? AND state = 'running'",
            (job_id, runner_id),
        ).fetchone()
        return None if row is None else self._job(row)

    def heartbeat(self, job_id: int) -> None:
        self._db.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", (self._now(), job_id))

    def append_log(self, job_id: int, text: str) -> None:
        self._db.execute(
            "UPDATE jobs SET log = substr(log || ?, -?), heartbeat_at = ? WHERE id = ?",
            (text, MAX_JOB_LOG_CHARS, self._now(), job_id),
        )

    def count_model_call(self, job_id: int) -> int:
        row = self._db.execute(
            "UPDATE jobs SET model_calls = model_calls + 1, heartbeat_at = ? WHERE id = ? "
            "RETURNING model_calls",
            (self._now(), job_id),
        ).fetchone()
        return int(row["model_calls"])

    def finish_job(self, job_id: int, state: JobState, result: dict[str, Any]) -> None:
        self._db.execute(
            "UPDATE jobs SET state = ?, result = ?, finished_at = ? WHERE id = ?",
            (state.value, json.dumps(result), self._now(), job_id),
        )

    def requeue_stale_jobs(self, silent_for: timedelta) -> list[Job]:
        """Returns jobs whose runner went silent to the queue; after two tries they fail.

        The failed ones are returned so that the caller can tell their changes.
        """
        limit = to_text(self._clock() - silent_for)
        failed: list[Job] = []
        with self._transaction():
            rows = self._db.execute(
                "SELECT * FROM jobs WHERE state = 'running' AND heartbeat_at < ?", (limit,)
            ).fetchall()
            for row in rows:
                if row["attempts"] >= MAX_JOB_ATTEMPTS:
                    self._db.execute(
                        "UPDATE jobs SET state = 'failed', finished_at = ?, result = ? "
                        "WHERE id = ?",
                        (
                            self._now(),
                            json.dumps({"error": "the runner stopped answering"}),
                            row["id"],
                        ),
                    )
                    failed.append(
                        self._job(
                            self._db.execute(
                                "SELECT * FROM jobs WHERE id = ?", (row["id"],)
                            ).fetchone()
                        )
                    )
                else:
                    self._db.execute(
                        "UPDATE jobs SET state = 'queued', runner_id = NULL WHERE id = ?",
                        (row["id"],),
                    )
        return failed

    def active_jobs(
        self, *, repository_id: int | None = None, change_id: int | None = None
    ) -> list[Job]:
        rows = self._db.execute(
            "SELECT * FROM jobs WHERE state IN ('queued', 'running') "
            "AND (:change IS NULL OR change_id = :change) "
            "AND (:repository IS NULL OR repository_id = :repository) ORDER BY id",
            {"change": change_id, "repository": repository_id},
        ).fetchall()
        return [self._job(row) for row in rows]

    def jobs(
        self, *, repository_id: int | None = None, change_id: int | None = None, limit: int = 50
    ) -> list[Job]:
        rows = self._db.execute(
            "SELECT * FROM jobs WHERE (:change IS NULL OR change_id = :change) "
            "AND (:repository IS NULL OR repository_id = :repository) "
            "ORDER BY id DESC LIMIT :limit",
            {"change": change_id, "repository": repository_id, "limit": limit},
        ).fetchall()
        return [self._job(row) for row in rows]

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            kind=JobKind(row["kind"]),
            repository_id=row["repository_id"],
            change_id=row["change_id"],
            payload=json.loads(row["payload"]),
            state=JobState(row["state"]),
            runner_id=row["runner_id"],
            attempts=row["attempts"],
            model_calls=row["model_calls"],
            created_at=from_text(row["created_at"]),
            finished_at=_moment(row["finished_at"]),
            result=json.loads(row["result"]),
            log=row["log"],
        )


def _changed(row: sqlite3.Row, fields: dict[str, Any], statement: str) -> dict[str, Any]:
    """A row with some columns replaced; a name the statement does not write is a mistake."""
    unknown = [name for name in fields if f"{name} = :{name}" not in statement]
    if unknown or "id" in fields:
        raise KeyError(f"these columns cannot be changed: {unknown or ['id']}")
    return dict(row) | {name: _column(value) for name, value in fields.items()}


def _column(value: Any) -> Any:
    """A Python value as SQLite stores it."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        return to_text(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value)
    return value
