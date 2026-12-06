"""Reading the report Renovate writes with ``reportType: file``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from repo_guard.domain import Package, UpdateKind, Upgrade
from repo_guard.vulns.ecosystems import ecosystem_for


@dataclass(frozen=True)
class Branch:
    name: str
    pr_number: int | None
    title: str
    result: str
    upgrades: tuple[Upgrade, ...]

    @property
    def kinds(self) -> frozenset[UpdateKind]:
        return frozenset(upgrade.kind for upgrade in self.upgrades)


@dataclass(frozen=True)
class Report:
    packages: tuple[Package, ...]  # dependencies with an exact version that OSV knows
    unversioned: int  # dependencies without an exact version or outside OSV's ecosystems
    branches: tuple[Branch, ...]
    problems: tuple[str, ...]


class ReportError(Exception):
    """The file is not a Renovate report for this repository."""


def parse_report(data: Any, full_name: str) -> Report:
    try:
        repository = data["repositories"][full_name]
    except (KeyError, TypeError) as error:
        raise ReportError(f"the report has no repository {full_name}") from error
    packages: dict[tuple[str, str, str, str], Package] = {}
    unversioned = 0
    for manager, files in (repository.get("packageFiles") or {}).items():
        for package_file in files:
            for dep in package_file.get("deps") or []:
                if dep.get("skipReason"):
                    continue
                package = _package(dep, manager, package_file.get("packageFile") or "")
                if package is None:
                    unversioned += 1
                    continue
                key = (package.ecosystem, package.name, package.version, package.package_file)
                packages.setdefault(key, package)
    branches = tuple(_branch(item) for item in repository.get("branches") or [])
    problems = [*(data.get("problems") or []), *(repository.get("problems") or [])]
    return Report(
        packages=tuple(packages.values()),
        unversioned=unversioned,
        branches=branches,
        problems=tuple(str(p.get("msg") or p) for p in problems if _is_error(p)),
    )


def _is_error(problem: Any) -> bool:
    """Renovate logs with bunyan levels; 40 is a warning, 50 an error."""
    return not isinstance(problem, dict) or int(problem.get("level") or 0) >= 50


def _package(dep: dict[str, Any], manager: str, package_file: str) -> Package | None:
    ecosystem = ecosystem_for(str(dep.get("datasource") or ""), manager)
    version = dep.get("lockedVersion") or dep.get("currentVersion")
    name = dep.get("packageName") or dep.get("depName")
    if ecosystem is None or not version or not name:
        return None
    return Package(
        ecosystem=ecosystem,
        name=str(name),
        version=str(version),
        manager=manager,
        package_file=package_file,
        dep_type=str(dep.get("depType") or ""),
    )


def _branch(item: dict[str, Any]) -> Branch:
    upgrades = tuple(
        Upgrade(
            name=str(upgrade.get("packageName") or upgrade.get("depName") or ""),
            datasource=str(upgrade.get("datasource") or ""),
            current=str(upgrade.get("currentVersion") or upgrade.get("currentValue") or ""),
            new=str(upgrade.get("newVersion") or upgrade.get("newValue") or ""),
            kind=UpdateKind.from_renovate(upgrade.get("updateType")),
            package_file=str(upgrade.get("packageFile") or ""),
        )
        for upgrade in item.get("upgrades") or []
    )
    number = item.get("prNo")
    return Branch(
        name=str(item["branchName"]),
        pr_number=int(number) if number else None,
        title=str(item.get("prTitle") or ""),
        result=str(item.get("result") or ""),
        upgrades=upgrades,
    )
