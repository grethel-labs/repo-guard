"""Builds the platform client for one repository from what is stored."""

from __future__ import annotations

import json

import httpx

from repo_guard.domain import PlatformKind
from repo_guard.platforms.base import Platform
from repo_guard.platforms.forgejo import Forgejo
from repo_guard.platforms.github import AppAuth, GitHub
from repo_guard.platforms.gitlab import GitLab

DEFAULT_BASE_URLS = {
    PlatformKind.GITHUB: "https://api.github.com",
    PlatformKind.GITLAB: "https://gitlab.com",
    PlatformKind.FORGEJO: "https://codeberg.org",
}


def build_platform(
    kind: PlatformKind,
    base_url: str,
    full_name: str,
    *,
    auth: str,
    secret: str,
    ca_pem: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> Platform:
    """``secret`` is the token, or for ``auth == "github_app"`` JSON with app_id and private_key."""
    if kind is PlatformKind.GITHUB:
        if auth == "github_app":
            app = json.loads(secret)
            return GitHub(
                base_url,
                full_name,
                app=AppAuth(str(app["app_id"]), app["private_key"]),
                ca_pem=ca_pem,
                transport=transport,
            )
        return GitHub(base_url, full_name, token=secret, ca_pem=ca_pem, transport=transport)
    if auth != "token":
        raise ValueError(f"{kind.value} connections use a token")
    if kind is PlatformKind.GITLAB:
        return GitLab(base_url, full_name, token=secret, ca_pem=ca_pem, transport=transport)
    return Forgejo(base_url, full_name, token=secret, kind=kind, ca_pem=ca_pem, transport=transport)
