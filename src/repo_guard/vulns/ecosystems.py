"""Names of package ecosystems: Renovate's datasources, package URLs and OSV."""

from __future__ import annotations

from urllib.parse import unquote

from repo_guard.domain import Package

# Renovate datasource -> OSV ecosystem
DATASOURCE_ECOSYSTEM = {
    "npm": "npm",
    "pypi": "PyPI",
    "go": "Go",
    "crate": "crates.io",
    "maven": "Maven",
    "rubygems": "RubyGems",
    "nuget": "NuGet",
    "packagist": "Packagist",
    "hex": "Hex",
    "pub": "Pub",
}
ECOSYSTEM_DATASOURCE = {ecosystem: source for source, ecosystem in DATASOURCE_ECOSYSTEM.items()}

# package URL type -> OSV ecosystem
_PURL_ECOSYSTEM = {
    "npm": "npm",
    "pypi": "PyPI",
    "golang": "Go",
    "cargo": "crates.io",
    "maven": "Maven",
    "gem": "RubyGems",
    "nuget": "NuGet",
    "composer": "Packagist",
    "hex": "Hex",
    "pub": "Pub",
}
_NAMESPACE_SEPARATOR = {"Maven": ":"}


def ecosystem_for(datasource: str, manager: str = "") -> str | None:
    """The OSV ecosystem of a Renovate dependency, or None when OSV has none for it."""
    if manager == "github-actions":
        return "GitHub Actions"
    return DATASOURCE_ECOSYSTEM.get(datasource)


def package_from_purl(purl: str, package_file: str = "") -> Package | None:
    """A package from a package URL with a version; None for types OSV does not know."""
    if not purl.startswith("pkg:"):
        return None
    rest = purl[4:].split("#", 1)[0].split("?", 1)[0]
    # The version follows the last "@"; a scope such as "%40types" is percent-encoded.
    path, _, version = rest.rpartition("@")
    kind, _, name_path = path.partition("/")
    ecosystem = _PURL_ECOSYSTEM.get(kind.lower())
    if ecosystem is None or not version or not name_path:
        return None
    parts = [unquote(part) for part in name_path.split("/") if part]
    separator = _NAMESPACE_SEPARATOR.get(ecosystem, "/")
    name = separator.join(parts)
    if ecosystem == "PyPI":
        name = name.lower().replace("_", "-")
    return Package(ecosystem, name, unquote(version), package_file=package_file)
