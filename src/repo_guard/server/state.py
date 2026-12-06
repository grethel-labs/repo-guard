"""What the parts of the server share: the store, the keys, and how to reach the outside."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from repo_guard.ai.chat import ChatModel
from repo_guard.ai.factory import build_model
from repo_guard.clock import Clock, utc_now
from repo_guard.domain import AgentRole
from repo_guard.platforms.base import Platform
from repo_guard.platforms.factory import build_platform
from repo_guard.policy import Policy
from repo_guard.secretbox import SecretBox
from repo_guard.store import Connection, ModelEndpoint, Repository, Store
from repo_guard.vulns.osv import PUBLIC_OSV, OsvClient

SECRET_SETTINGS = ("osv_key", "renovate_github_token")


class StateError(Exception):
    """Something that is set up wrongly or not at all; the text is for the operator."""


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_policy: dict[str, Any] = {}
    roles: dict[AgentRole, int] = {}  # which stored model serves which kind of agent
    osv_url: str = PUBLIC_OSV
    osv_ca_pem: str = ""
    registry_hosts: list[str] = []  # extra hosts an install may reach, for every repository
    ci_wait_minutes: int = Field(default=60, ge=1, le=24 * 60)
    post_merge_watch_minutes: int = Field(default=60, ge=0, le=24 * 60)


@dataclass
class AppState:
    store: Store
    box: SecretBox
    clock: Clock = utc_now
    platforms: Callable[..., Platform] = build_platform
    models: Callable[..., ChatModel] = build_model
    osv: Callable[..., OsvClient] = OsvClient

    # --- settings ---------------------------------------------------------------

    def settings(self) -> Settings:
        return Settings.model_validate(self.store.setting("settings", {}))

    def save_settings(self, settings: Settings) -> None:
        Policy().merged(settings.default_policy)  # raises when the policy is not valid
        self.store.set_setting("settings", settings.model_dump(mode="json"))

    def secret_setting(self, key: str) -> str:
        sealed = self.store.setting(f"secret:{key}", "")
        return self.box.open(base64.b64decode(sealed), f"setting:{key}") if sealed else ""

    def set_secret_setting(self, key: str, value: str) -> None:
        if key not in SECRET_SETTINGS:
            raise KeyError(key)
        sealed = base64.b64encode(self.box.seal(value, f"setting:{key}")).decode() if value else ""
        self.store.set_setting(f"secret:{key}", sealed)

    # --- connections and platforms ------------------------------------------------

    def set_connection_secret(self, connection_id: int, secret: str) -> None:
        sealed = self.box.seal(secret, f"connection:{connection_id}")
        self.store.set_connection_secret(connection_id, sealed)

    def connection(self, repository: Repository) -> Connection:
        connection = self.store.connection(repository.connection_id)
        if connection is None:
            raise StateError(f"{repository.full_name} has no connection")
        return connection

    def platform(self, repository: Repository) -> Platform:
        connection = self.connection(repository)
        return self.platforms(
            connection.kind,
            connection.base_url,
            repository.full_name,
            auth=connection.auth,
            secret=self.box.open(connection.secret, f"connection:{connection.id}"),
            ca_pem=connection.ca_pem,
        )

    def policy(self, repository: Repository) -> Policy:
        return Policy().merged(self.settings().default_policy).merged(repository.policy)

    # --- models -------------------------------------------------------------------

    def set_model_secret(self, model_id: int, secret: str) -> None:
        self.store.set_model_secret(model_id, self.box.seal(secret, f"model:{model_id}"))

    def endpoint(self, role: AgentRole) -> ModelEndpoint | None:
        model_id = self.settings().roles.get(role)
        return None if model_id is None else self.store.model(model_id)

    def roles_with_models(self) -> frozenset[AgentRole]:
        return frozenset(role for role in AgentRole if self.endpoint(role) is not None)

    def model(self, role: AgentRole) -> ChatModel:
        endpoint = self.endpoint(role)
        if endpoint is None:
            raise StateError(f"no model is set for the {role.value}")
        key = self.box.open(endpoint.secret, f"model:{endpoint.id}") if endpoint.secret else ""
        return self.models(
            endpoint.api, endpoint.base_url, endpoint.model, key=key, ca_pem=endpoint.ca_pem
        )

    def osv_client(self) -> OsvClient:
        settings = self.settings()
        return self.osv(settings.osv_url, self.secret_setting("osv_key"), settings.osv_ca_pem)
