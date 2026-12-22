"""Reading a CycloneDX bill of materials into packages."""

from __future__ import annotations

from typing import Any

from repo_guard.domain import Package
from repo_guard.vulns.ecosystems import package_from_purl


def packages_from_cyclonedx(document: dict[str, Any]) -> tuple[list[Package], int]:
    """The packages OSV can be asked about, and how many components were left out."""
    packages: dict[tuple[str, str, str, str], Package] = {}
    skipped = 0
    for component in _components(document.get("components") or []):
        if component.get("type") not in {"library", "framework", "application"}:
            continue
        package = package_from_purl(str(component.get("purl") or ""), _location(component))
        if package is None:
            skipped += 1
            continue
        key = (package.ecosystem, package.name, package.version, package.package_file)
        packages.setdefault(key, package)
    return list(packages.values()), skipped


def _components(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for component in components:
        flat.append(component)
        flat.extend(_components(component.get("components") or []))
    return flat


def _location(component: dict[str, Any]) -> str:
    """The file a component was found in, as syft records it."""
    for item in component.get("properties") or []:
        name = str(item.get("name", ""))
        if name.startswith("syft:location:") and name.endswith(":path"):
            return str(item.get("value", "")).lstrip("/")
    return ""


def slim(document: dict[str, Any]) -> dict[str, Any]:
    """The parts of a bill of materials that ``packages_from_cyclonedx`` reads.

    A large repository's document has tens of megabytes, most of it licences and hashes.
    """
    kept = []
    for component in _components(document.get("components") or []):
        if not component.get("purl"):
            continue
        location = _location(component)
        entry: dict[str, Any] = {"type": component.get("type"), "purl": component["purl"]}
        if location:
            entry["properties"] = [{"name": "syft:location:0:path", "value": location}]
        kept.append(entry)
    return {"bomFormat": "CycloneDX", "components": kept}
