"""Checks that pipelines ask for, and the branches watched besides the default one."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes import FakeClock, FakeOsv, FakePlatform
from repo_guard import store as store_module
from repo_guard.domain import Finding, JobKind, Package, PlatformKind
from repo_guard.engine.config import renovate_config
from repo_guard.policy import Policy
from repo_guard.secretbox import SecretBox, token_hash
from repo_guard.server.app import create_app
from repo_guard.server.state import AppState
from repo_guard.store import Job, Store
from repo_guard.vulns.sbom import packages_from_cyclonedx, slim
from repo_guard.wire import Completion

HEAD, BASE = "a" * 40, "b" * 40
REPORT: dict[str, Any] = {"repositories": {"guard/demo": {"packageFiles": {}, "branches": []}}}


def sbom(*packages: str) -> dict[str, Any]:
    return {
        "components": [
            {
                "type": "library",
                "purl": f"pkg:npm/{package}",
                "properties": [{"name": "syft:location:0:path", "value": "/web/package-lock.json"}],
            }
            for package in packages
        ]
    }


def finding(vuln_id: str, name: str, version: str) -> Finding:
    package = Package("npm", name, version, package_file="web/package-lock.json")
    return Finding(
        vuln_id, package, "Prototype pollution", fixed_versions=("9.9.9",), url="https://x"
    )


class Lab:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = FakeClock()
        self.store = Store(":memory:", self.clock)
        self.platform = FakePlatform()
        self.platform.heads |= {"topic": HEAD, HEAD: HEAD, "main": BASE, "release/1": "r-1"}
        self.osv = FakeOsv()
        self.osv.by_version = True
        self.state = AppState(
            self.store,
            SecretBox.from_file(tmp_path / "key"),
            self.clock,
            platforms=self.platform,
            osv=self.osv,
        )
        connection = self.store.create_connection(
            "forge", PlatformKind.FORGEJO, "https://git.example", "token"
        )
        self.state.set_connection_secret(connection, "pat")
        self.repo = self.store.create_repository(connection, "guard/demo")
        self.store.update_repository(self.repo, default_branch="main")
        self.store.create_api_token("ci", token_hash("pipeline"), ["guard/demo"])
        self.store.create_api_token("other", token_hash("elsewhere"), ["guard/other"])
        self.store.create_api_token("ops", token_hash("everything"))
        self.app = create_app(self.state, tick_seconds=0, static_dir=tmp_path / "none")
        self.pipeline = self.app.state.pipeline

    def client(self, token: str = "pipeline") -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://rg.test/api/v1/",
            headers={"Authorization": f"Bearer {token}"},
        )

    def claim(self, *, checks_only: bool = False) -> Job:
        job = self.store.claim(1, checks_only=checks_only)
        assert job is not None
        return job

    async def finish(self, job: Job, **result: Any) -> None:
        await self.pipeline.complete(job, Completion(ok=True, result=result))


@pytest.fixture
async def lab(tmp_path: Path) -> AsyncIterator[Lab]:
    made = Lab(tmp_path)
    yield made
    made.store.close()


async def test_a_pipeline_learns_what_a_commit_brings_in(lab: Lab) -> None:
    lab.osv.answers = [
        finding("GHSA-old", "minimist", "1.2.0"),
        finding("GHSA-old", "minimist", "1.2.1"),
        finding("GHSA-new", "lodash", "4.17.0"),
        finding("GHSA-same", "left-pad", "1.0.0"),
    ]
    async with lab.client() as client:
        made = await client.post(
            "runs", json={"repo": "guard/demo", "ref": "topic", "status": True}
        )
        assert made.status_code == 201, made.text
        run = made.json()
        assert (run["sha"], run["base"], run["base_sha"]) == (HEAD, "main", BASE)
        same = await client.post("runs", json={"repo": "guard/demo", "sha": HEAD})
        assert (same.status_code, same.json()["id"]) == (200, run["id"])
        assert (await client.get(f"runs/{run['id']}/sarif")).status_code == 409

        job = lab.claim(checks_only=True)
        assert job.kind is JobKind.CHECK
        order = await lab.pipeline.order(job)
        assert order.body == {"sha": HEAD, "base_sha": BASE}
        await lab.finish(
            job,
            sbom=sbom("minimist@1.2.1", "lodash@4.17.0", "left-pad@1.0.0"),
            base_sbom=sbom("minimist@1.2.0", "left-pad@1.0.0"),
        )
        done = (await client.get(f"runs/{run['id']}")).json()
        assert (done["state"], done["conclusion"]) == ("done", "fail")
        # minimist moved on but keeps its old problem; only lodash brings a new one.
        assert done["findings"] == {"total": 2, "new": 1}
        found = (await client.get(f"runs/{run['id']}/findings")).json()
        assert {item["id"]: item["new"] for item in found} == {"GHSA-old": False, "GHSA-new": True}

        report = (await client.get(f"runs/{run['id']}/sarif")).json()
    assert report["version"] == "2.1.0"
    results = {item["ruleId"]: item for item in report["runs"][0]["results"]}
    assert results["GHSA-new"]["level"] == "error"
    assert results["GHSA-old"]["baselineState"] == "unchanged"
    where = results["GHSA-new"]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert where == "web/package-lock.json"
    states = [(sha, state) for sha, _, state, _ in lab.platform.statuses]
    assert states == [(HEAD, "pending"), (HEAD, "failure")]


@pytest.mark.parametrize(
    ("fail_on", "conclusion"), [("new", "pass"), ("any", "fail"), ("never", "pass")]
)
async def test_what_fails_a_run_is_the_pipelines_choice(
    lab: Lab, fail_on: str, conclusion: str
) -> None:
    lab.osv.answers = [finding("GHSA-same", "left-pad", "1.0.0")]
    async with lab.client() as client:
        body = {"repo": "guard/demo", "ref": "topic", "fail_on": fail_on}
        run = (await client.post("runs", json=body)).json()
        await lab.finish(lab.claim(), sbom=sbom("left-pad@1.0.0"), base_sbom=sbom("left-pad@1.0.0"))
        done = (await client.get(f"runs/{run['id']}")).json()
    assert done["conclusion"] == conclusion


async def test_a_check_that_could_not_be_made_is_an_error_and_no_pass(lab: Lab) -> None:
    async with lab.client() as client:
        body = {"repo": "guard/demo", "ref": "topic", "status": True}
        for breaks in ("runner", "osv", "result"):
            run = (await client.post("runs", json=body)).json()
            job = lab.claim()
            lab.osv.fails = breaks == "osv"
            if breaks == "runner":
                await lab.pipeline.complete(job, Completion(ok=False, error="no SBOM tool"))
            elif breaks == "osv":
                await lab.finish(job, sbom=sbom("a@1"), base_sbom=sbom())
            else:
                await lab.finish(job, nonsense=True)
            done = (await client.get(f"runs/{run['id']}")).json()
            assert (done["state"], done["conclusion"]) == ("error", ""), breaks
            assert done["error"]
            assert lab.platform.statuses[-1][2] == "error"


async def test_a_pipelines_token_opens_its_repositories_and_nothing_else(lab: Lab) -> None:
    body = {"repo": "guard/demo", "ref": "topic"}
    async with lab.client() as client:
        run = (await client.post("runs", json=body)).json()
        for path in ("repositories", "settings", "tokens", "connections"):
            assert (await client.get(path)).status_code == 403
        assert (await client.post("tokens", json={"name": "x"})).status_code == 403
    async with lab.client("elsewhere") as client:
        assert (await client.post("runs", json=body)).status_code == 404
        assert (await client.get(f"runs/{run['id']}")).status_code == 404
    async with lab.client("everything") as client:
        assert (await client.get(f"runs/{run['id']}")).status_code == 200
        assert (await client.get("repositories")).status_code == 200
    async with lab.client("guessed") as client:
        assert (await client.post("runs", json=body)).status_code == 401


async def test_questions_without_an_answer_are_refused(lab: Lab) -> None:
    async with lab.client() as client:
        for body in (
            {"repo": "guard/demo"},
            {"repo": "guard/demo", "ref": "topic", "sha": HEAD},
            {"repo": "guard/demo", "ref": "no-such-branch"},
            {"repo": "guard/demo", "sha": "abc"},
        ):
            assert (await client.post("runs", json=body)).status_code == 422, body
        lab.store.update_repository(lab.repo, enabled=False)
        off = await client.post("runs", json={"repo": "guard/demo", "ref": "topic"})
        assert off.status_code == 409


async def test_a_question_does_not_wait_behind_a_scan(lab: Lab) -> None:
    await lab.pipeline.tick()
    async with lab.client() as client:
        await client.post("runs", json={"repo": "guard/demo", "ref": "topic"})
    assert lab.claim(checks_only=True).kind is JobKind.CHECK
    assert lab.store.claim(1, checks_only=True) is None
    assert lab.claim().kind is JobKind.SCAN


async def test_every_watched_branch_has_findings_of_its_own(lab: Lab) -> None:
    lab.osv.answers = [finding("GHSA-1", "lodash", "4.17.0")]
    lab.store.update_repository(lab.repo, branches=["release/1", "gone"])
    await lab.pipeline.tick()
    job = lab.claim()
    order = await lab.pipeline.order(job)
    assert order.body["branches"] == ["release/1", "gone"]
    assert order.body["config"]["force"]["baseBranchPatterns"] == ["$default", "gone", "release/1"]
    await lab.finish(
        job,
        report=REPORT,
        sbom=sbom("lodash@4.18.1"),
        branch_sboms={"release/1": sbom("lodash@4.17.0"), "not-asked-for": sbom("x@1")},
        missing_branches=["gone"],
    )
    assert [f.branch for f, _ in lab.store.findings(lab.repo)] == ["release/1"]
    repository = lab.store.repository(lab.repo)
    assert repository is not None
    assert repository.last_error == "not looked at: gone"

    lab.store.keep_branches(lab.repo, [])
    assert lab.store.findings(lab.repo) == []
    assert len(lab.store.packages(lab.repo)) == 1


async def test_a_push_to_a_watched_branch_brings_the_next_scan_forward(lab: Lab) -> None:
    lab.store.update_repository(lab.repo, branches=["release/1"])
    await lab.pipeline.tick()
    lab.claim()
    [scan] = lab.store.active_jobs(repository_id=lab.repo)
    await lab.finish(scan, report=REPORT, sbom=sbom())
    await lab.finish(lab.claim(), report=REPORT)

    async def later(minutes: int) -> list[Job]:
        lab.clock.advance(minutes=minutes)
        await lab.pipeline.tick()
        return lab.store.active_jobs(repository_id=lab.repo)

    lab.platform.heads["release/1"] = "r-2"
    assert await later(6) == []  # too soon after the last scan
    assert await later(30) == []  # the first look only remembers the commits
    lab.platform.heads["release/1"] = "r-3"
    assert [job.kind for job in await later(6)] == [JobKind.SCAN]


def test_renovate_is_told_about_other_branches_only_when_there_are_some() -> None:
    def config(**more: Any) -> dict[str, Any]:
        return renovate_config(
            kind=PlatformKind.GITHUB,
            base_url="https://api.github.com",
            full_name="a/b",
            policy=Policy(),
            mode="update",
            report_path="",
            **more,
        )

    assert "baseBranchPatterns" not in config()["force"]
    forced = config(branches=["v1"], default_branch="main")["force"]
    assert forced["baseBranchPatterns"] == ["$default", "v1"]
    assert forced["additionalBranchPrefix"] == (
        '{{#if (equals baseBranch "main")}}{{else}}{{{baseBranch}}}-{{/if}}'
    )


def test_a_slim_inventory_says_the_same() -> None:
    full = sbom("lodash@4.17.0", "@types/node@24.0.0")
    full["components"][0]["licenses"] = [{"license": {"id": "MIT"}}]
    full["components"].append({"type": "file", "name": "x"})
    small = slim(full)
    assert "licenses" not in str(small)
    assert packages_from_cyclonedx(small)[0] == packages_from_cyclonedx(full)[0]


def test_a_database_of_version_0_1_is_brought_up_to_date(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(store_module._SCHEMA)
    old.executescript(
        "INSERT INTO connections VALUES (1, 'c', 'github', 'u', 'token', x'', '', 't');"
        "INSERT INTO repositories (id, connection_id, full_name, created_at) "
        "VALUES (1, 1, 'a/b', 't');"
        "INSERT INTO api_tokens VALUES (1, 'old', 'hash', 't');"
        "INSERT INTO findings VALUES (1, 'GHSA-1', 'npm', 'x', '1', '', '', '[]', '', '[]', '',"
        " '2026-12-01T00:00:00Z');"
    )
    old.close()
    store = Store(path)
    [(kept, _)] = store.findings(1)
    assert (kept.vuln_id, kept.branch) == ("GHSA-1", "")
    token = store.api_token("hash")
    assert token is not None
    assert token.repositories is None  # it could do everything, and still can
    store.close()
    Store(path).close()
