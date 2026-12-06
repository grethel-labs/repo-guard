import json
from pathlib import Path

import pytest

from repo_guard.domain import Finding, Package, PlatformKind, UpdateKind
from repo_guard.engine.config import renovate_config, renovate_endpoint
from repo_guard.engine.report import ReportError, parse_report
from repo_guard.policy import Policy

FIXTURE = Path(__file__).parent / "fixtures/renovate/update-report.json"
LODASH = Package("npm", "lodash", "4.17.20")


def config(**over: object) -> dict[str, object]:
    arguments: dict[str, object] = {
        "kind": PlatformKind.FORGEJO,
        "base_url": "https://git.example",
        "full_name": "acme/app",
        "policy": Policy(),
        "mode": "update",
        "report_path": "/tmp/report.json",
        **over,
    }
    return renovate_config(**arguments)  # type: ignore[arg-type]


def test_a_repository_cannot_turn_on_automerge_or_move_the_branches() -> None:
    forced = config()["force"]
    assert forced == {
        "branchPrefix": "repo-guard/",
        "automerge": False,
        "platformAutomerge": False,
        "dependencyDashboard": {"enabled": False},
    }


def test_the_policy_sets_waiting_time_and_open_changes() -> None:
    made = config(policy=Policy(minimum_release_age_days=7, max_open_changes=2))
    assert made["minimumReleaseAge"] == "7 days"
    assert made["prConcurrentLimit"] == 2
    assert "minimumReleaseAge" not in config(policy=Policy(minimum_release_age_days=0))


def test_lookup_changes_nothing_in_the_repository() -> None:
    assert config(mode="lookup")["dryRun"] == "lookup"
    assert "dryRun" not in config()


def test_a_finding_in_a_direct_dependency_skips_the_waiting_time() -> None:
    made = config(findings=[Finding("GHSA-x", LODASH)], direct=[("npm", "lodash")])
    assert made["packageRules"] == [
        {
            "matchDatasources": ["npm"],
            "matchPackageNames": ["lodash"],
            "minimumReleaseAge": None,
            "addLabels": ["security"],
            "prPriority": 10,
            "schedule": ["at any time"],
        }
    ]
    assert "lockFileMaintenance" not in made


def test_a_finding_in_a_transitive_dependency_renews_the_lock_file() -> None:
    made = config(findings=[Finding("GHSA-x", LODASH)], direct=[("npm", "express")])
    assert made["packageRules"] == []
    assert made["lockFileMaintenance"] == {"enabled": True, "schedule": ["at any time"]}


@pytest.mark.parametrize(
    ("kind", "base", "endpoint"),
    [
        (PlatformKind.GITHUB, "https://api.github.com", "https://api.github.com/"),
        (PlatformKind.GITLAB, "https://gitlab.example/", "https://gitlab.example/api/v4/"),
        (PlatformKind.GITEA, "https://git.example", "https://git.example/api/v1/"),
    ],
)
def test_endpoints(kind: PlatformKind, base: str, endpoint: str) -> None:
    assert renovate_endpoint(kind, base) == endpoint


def test_the_report_of_a_real_run_is_read() -> None:
    report = parse_report(json.loads(FIXTURE.read_text()), "guard/demo")
    assert report.packages == (
        Package("npm", "lodash", "4.17.20", "npm", "package.json", "dependencies"),
    )
    [branch] = report.branches
    assert branch.name == "repo-guard/lodash-4.x"
    assert branch.pr_number == 1
    assert branch.kinds == frozenset({UpdateKind.MINOR})
    assert (branch.upgrades[0].current, branch.upgrades[0].new) == ("4.17.20", "4.18.1")
    assert report.problems == ()


def test_dependencies_without_an_exact_version_are_counted() -> None:
    data = {
        "repositories": {
            "a/b": {
                "packageFiles": {
                    "npm": [
                        {
                            "packageFile": "package.json",
                            "deps": [
                                {"depName": "react", "datasource": "npm", "currentValue": "^19"},
                                {"depName": "x", "datasource": "npm", "skipReason": "local"},
                            ],
                        }
                    ],
                    "dockerfile": [
                        {
                            "packageFile": "Dockerfile",
                            "deps": [
                                {"depName": "node", "datasource": "docker", "currentVersion": "22"}
                            ],
                        }
                    ],
                },
                "branches": [
                    {"branchName": "repo-guard/x", "upgrades": [{"updateType": "replacement"}]}
                ],
                "problems": [
                    {"level": 50, "msg": "config-validation"},
                    {"level": 40, "msg": "warn"},
                ],
            }
        }
    }
    report = parse_report(data, "a/b")
    assert report.packages == ()
    assert report.unversioned == 2
    assert report.branches[0].pr_number is None
    assert report.branches[0].kinds == frozenset({UpdateKind.OTHER})
    assert report.problems == ("config-validation",)


def test_a_report_for_another_repository_is_refused() -> None:
    with pytest.raises(ReportError):
        parse_report({"repositories": {}}, "a/b")
