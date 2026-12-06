"""A first guess at how to test a repository, from the files in its root."""

from __future__ import annotations

import json
from collections.abc import Callable

from repo_guard.domain import Checks

NODE_IMAGE = "docker.io/library/node:24"
PYTHON_IMAGE = "docker.io/library/python:3.13"
GO_IMAGE = "docker.io/library/golang:1"
RUST_IMAGE = "docker.io/library/rust:1"
MAVEN_IMAGE = "docker.io/library/maven:3-eclipse-temurin-21"


def detect_checks(files: set[str], read: Callable[[str], str]) -> Checks | None:
    """Checks for the first ecosystem that is recognised, or None.

    ``files`` are the names in the repository's root; ``read`` returns a file's text.
    The guess is shown in the web app, where it can be replaced.
    """
    if "package.json" in files:
        return _node(files, read)
    if files & {"pyproject.toml", "requirements.txt"}:
        return _python(files)
    if "go.mod" in files:
        return Checks(GO_IMAGE, ("go mod download",), ("go test ./...",))
    if "Cargo.toml" in files:
        fetch = "cargo fetch --locked" if "Cargo.lock" in files else "cargo fetch"
        return Checks(RUST_IMAGE, (fetch,), ("cargo test --offline",))
    if "pom.xml" in files:
        return Checks(
            MAVEN_IMAGE,
            ("mvn -B -q dependency:go-offline",),
            ("mvn -B -o test",),
        )
    return None


def _node(files: set[str], read: Callable[[str], str]) -> Checks | None:
    try:
        scripts = json.loads(read("package.json")).get("scripts") or {}
    except (ValueError, AttributeError):
        return None
    if "test" not in scripts:
        return None
    if "pnpm-lock.yaml" in files:
        return Checks(
            NODE_IMAGE, ("corepack enable", "pnpm install --frozen-lockfile"), ("pnpm test",)
        )
    if "yarn.lock" in files:
        return Checks(NODE_IMAGE, ("corepack enable", "yarn install --immutable"), ("yarn test",))
    install = "npm ci" if "package-lock.json" in files else "npm install"
    return Checks(NODE_IMAGE, (install,), ("npm test",))


def _python(files: set[str]) -> Checks:
    if "uv.lock" in files:
        return Checks(PYTHON_IMAGE, ("pip install uv", "uv sync --frozen"), ("uv run pytest",))
    if "poetry.lock" in files:
        return Checks(
            PYTHON_IMAGE, ("pip install poetry", "poetry install"), ("poetry run pytest",)
        )
    if "requirements.txt" in files:
        install = ["pip install -r requirements.txt"]
        if "requirements-dev.txt" in files:
            install.append("pip install -r requirements-dev.txt")
        install.append("pip install pytest")
        return Checks(PYTHON_IMAGE, tuple(install), ("python -m pytest",))
    return Checks(PYTHON_IMAGE, ("pip install -e . pytest",), ("python -m pytest",))
