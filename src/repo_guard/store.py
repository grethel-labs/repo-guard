"""Everything the server remembers, in one SQLite file."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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

SCHEMA_VERSION = 1  # also written by the first statement of _SCHEMA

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

    def create_api_token(self, name: str, token_hash: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO api_tokens (name, token_hash, created_at) VALUES (?, ?, ?)",
            (name, token_hash, self._now()),
        )
        return int(cursor.lastrowid or 0)

    def api_token_exists(self, token_hash: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM api_tokens WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        return row is not None

    def api_tokens(self) -> list[tuple[int, str]]:
        rows = self._db.execute("SELECT id, name FROM api_tokens ORDER BY name").fetchall()
        return [(row["id"], row["name"]) for row in rows]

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

    _REPOSITORY_FIELDS = frozenset(
        {"enabled", "policy", "checks", "secret", "default_branch", "has_ci", "last_scan_at"}
        | {"next_scan_at", "last_error"}
    )

    def update_repository(self, repository_id: int, **fields: Any) -> None:
        self._update("repositories", self._REPOSITORY_FIELDS, repository_id, fields)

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
        )

    def _update(
        self, table: str, allowed: frozenset[str], row_id: int, fields: dict[str, Any]
    ) -> None:
        unknown = set(fields) - allowed
        if unknown:
            raise KeyError(f"{table} has no field {sorted(unknown)}")
        if not fields:
            return
        # Column names come from the allow-lists in this file, never from input.
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [_column(value) for value in fields.values()]
        self._db.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", (*values, row_id))  # noqa: S608

    # --- inventory and findings -----------------------------------------------------

    def replace_inventory(
        self, repository_id: int, packages: Iterable[Package], findings: Iterable[Finding]
    ) -> None:
        """Stores what a scan found. A finding seen before keeps the day it was first seen."""
        now = self._now()
        with self._transaction():
            seen = {
                (r["vuln_id"], r["ecosystem"], r["name"], r["version"], r["package_file"]): r[
                    "first_seen_at"
                ]
                for r in self._db.execute(
                    "SELECT * FROM findings WHERE repository_id = ?", (repository_id,)
                )
            }
            self._db.execute("DELETE FROM packages WHERE repository_id = ?", (repository_id,))
            self._db.execute("DELETE FROM findings WHERE repository_id = ?", (repository_id,))
            self._db.executemany(
                "INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        repository_id,
                        p.ecosystem,
                        p.name,
                        p.version,
                        p.manager,
                        p.package_file,
                        p.dep_type,
                    )
                    for p in packages
                ],
            )
            for f in findings:
                p = f.package
                key = (f.vuln_id, p.ecosystem, p.name, p.version, p.package_file)
                self._db.execute(
                    "INSERT OR IGNORE INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        repository_id,
                        *key,
                        f.summary,
                        json.dumps(f.aliases),
                        f.severity,
                        json.dumps(f.fixed_versions),
                        f.url,
                        seen.get(key, now),
                    ),
                )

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
        rows = self._db.execute(
            "SELECT * FROM findings WHERE repository_id = ? ORDER BY name, vuln_id",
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

    # --- changes and facts ----------------------------------------------------------

    def upsert_change(
        self, repository_id: int, number: int, *, branch: str, title: str, url: str, head_sha: str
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
        clauses: list[str] = []
        values: list[int | str] = []
        if repository_id is not None:
            clauses.append("repository_id = ?")
            values.append(repository_id)
        if states is not None:
            wanted = [state.value for state in states]
            clauses.append(f"state IN ({', '.join('?' for _ in wanted)})")
            values.extend(wanted)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.execute(
            f"SELECT * FROM changes {where} ORDER BY updated_at DESC, id DESC",  # noqa: S608
            values,
        ).fetchall()
        return [self._change(row) for row in rows]

    def changes_watching_merge(self) -> list[Change]:
        rows = self._db.execute("SELECT * FROM changes WHERE post_merge = 'watching'").fetchall()
        return [self._change(row) for row in rows]

    _CHANGE_FIELDS = frozenset(
        {"state", "reason", "kinds", "upgrades", "security", "rounds", "tester_done"}
        | {"agent_commits", "review_retried", "merge_refused", "ci_state", "ci_summary"}
        | {"merge_sha", "merged_at", "post_merge", "title"}
    )

    def update_change(self, change_id: int, **fields: Any) -> None:
        self._update("changes", self._CHANGE_FIELDS, change_id, {**fields})
        self._db.execute("UPDATE changes SET updated_at = ? WHERE id = ?", (self._now(), change_id))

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
        if change_id is not None:
            clause, value = "change_id = ?", change_id
        elif repository_id is not None:
            clause, value = "repository_id = ?", repository_id
        else:
            clause, value = "1 = ?", 1
        rows = self._db.execute(
            f"SELECT * FROM events WHERE {clause} ORDER BY id DESC LIMIT ?",  # noqa: S608
            (value, limit),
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

    def claim(self, runner_id: int) -> Job | None:
        """Hands the oldest waiting job to a runner. No two runners get the same job."""
        now = self._now()
        row = self._db.execute(
            "UPDATE jobs SET state = 'running', runner_id = ?, claimed_at = ?, heartbeat_at = ?, "
            "attempts = attempts + 1 WHERE id = (SELECT id FROM jobs WHERE state = 'queued' "
            "ORDER BY id LIMIT 1) AND state = 'queued' RETURNING *",
            (runner_id, now, now),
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
        column = "repository_id" if change_id is None else "change_id"
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE {column} = ? AND state IN ('queued', 'running') "  # noqa: S608
            "ORDER BY id",
            (repository_id if change_id is None else change_id,),
        ).fetchall()
        return [self._job(row) for row in rows]

    def jobs(
        self, *, repository_id: int | None = None, change_id: int | None = None, limit: int = 50
    ) -> list[Job]:
        if change_id is not None:
            clause, value = "change_id = ?", change_id
        elif repository_id is not None:
            clause, value = "repository_id = ?", repository_id
        else:
            clause, value = "1 = ?", 1
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE {clause} ORDER BY id DESC LIMIT ?",  # noqa: S608
            (value, limit),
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


def _column(value: Any) -> Any:
    """A Python value as SQLite stores it."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        return to_text(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value)
    return value
