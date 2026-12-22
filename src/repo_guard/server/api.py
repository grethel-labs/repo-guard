"""The API the web app and scripts use. Secrets go in and never come back out."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from repo_guard import __version__
from repo_guard.ai.chat import PROBLEM_TEXT, ChatRequest, ModelError, user
from repo_guard.ai.factory import APIS
from repo_guard.ai.openai import list_models
from repo_guard.clock import to_text
from repo_guard.domain import ChangeState, PlatformKind
from repo_guard.platforms.base import PlatformError
from repo_guard.platforms.factory import DEFAULT_BASE_URLS
from repo_guard.policy import Policy
from repo_guard.secretbox import (
    SecretError,
    hash_password,
    new_token,
    token_hash,
    verify_password,
)
from repo_guard.server.auth import (
    MIN_PASSWORD_LENGTH,
    SESSION_COOKIE,
    SESSION_LIFETIME,
    LoginGuard,
    require_caller,
)
from repo_guard.server.pipeline import OPEN_STATES, Pipeline
from repo_guard.server.setup_code import SetupCode
from repo_guard.server.state import PROVIDED, SECRET_SETTINGS, AppState, Settings, StateError
from repo_guard.store import Change, Event, Job, Repository
from repo_guard.wire import ChecksSpec

public = APIRouter(prefix="/api/v1")
log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_caller)])

NO_CONTENT = status.HTTP_204_NO_CONTENT
UNPROCESSABLE = 422


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _state(request: Request) -> AppState:
    state: AppState = request.app.state.app
    return state


async def _pipeline(request: Request) -> Pipeline:
    pipeline: Pipeline = request.app.state.pipeline
    return pipeline


State = Annotated[AppState, Depends(_state)]
Flow = Annotated[Pipeline, Depends(_pipeline)]


def _missing(what: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"there is no such {what}")


def _refused(reason: str) -> HTTPException:
    return HTTPException(UNPROCESSABLE, reason)


# --- signing in ---------------------------------------------------------------------


class Credentials(_Body):
    name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class FirstAccount(Credentials):
    code: str = Field(default="", max_length=100, description="From the server's log")


def _start_session(request: Request, response: Response, state: AppState, user_id: int) -> None:
    token = new_token("rgs")
    state.store.create_session(token_hash(token), user_id, SESSION_LIFETIME)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )


@public.get("/session")
async def session(request: Request, state: State) -> dict[str, Any]:
    """Who is signed in, and whether the first account still has to be made."""
    cookie = request.cookies.get(SESSION_COOKIE, "")
    found = state.store.session_user(token_hash(cookie)) if cookie else None
    return {
        "user": found.name if found else None,
        "setup_needed": state.store.user_count() == 0,
        "setup_code_needed": request.app.state.setup_code is not None,
        "version": __version__,
    }


@public.post("/setup", status_code=NO_CONTENT)
async def setup(request: Request, response: Response, state: State, body: FirstAccount) -> None:
    """Makes the first account. Works only while there is none, and with the setup code."""
    if state.store.user_count() > 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "an account exists already")
    code: SetupCode | None = request.app.state.setup_code
    if code is not None and not code.matches(body.code):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the setup code is wrong")
    if len(body.password) < MIN_PASSWORD_LENGTH:
        raise _refused(f"the password needs at least {MIN_PASSWORD_LENGTH} characters")
    hashed = await asyncio.to_thread(hash_password, body.password)
    if state.store.user_count() > 0:  # somebody else was faster while the hash was made
        raise HTTPException(status.HTTP_409_CONFLICT, "an account exists already")
    user_id = state.store.create_user(body.name, hashed)
    if code is not None:
        code.forget()
    _start_session(request, response, state, user_id)


@public.post("/login", status_code=NO_CONTENT)
async def login(request: Request, response: Response, state: State, body: Credentials) -> None:
    guard: LoginGuard = request.app.state.login_guard
    if guard.blocked(body.name):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many tries; wait a minute")
    found = state.store.user(body.name)
    # The hash is checked even for an unknown name, so both cases take the same time. It
    # is slow on purpose: it runs beside the event loop, and only a few at a time.
    if not guard.enter():
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many tries; wait a minute")
    try:
        stored = found.password_hash if found else guard.nobody
        matches = await asyncio.to_thread(verify_password, body.password, stored)
    finally:
        guard.leave()
    if not matches or found is None:
        guard.failed(body.name)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "name or password is wrong")
    guard.succeeded(body.name)
    _start_session(request, response, state, found.id)


@public.post("/logout", status_code=NO_CONTENT)
async def logout(request: Request, response: Response, state: State) -> None:
    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie:
        state.store.delete_session(token_hash(cookie))
    response.delete_cookie(SESSION_COOKIE, path="/")


# --- overview -----------------------------------------------------------------------


def _event(event: Event) -> dict[str, Any]:
    return {
        "id": event.id,
        "at": to_text(event.at),
        "kind": event.kind,
        "text": event.text,
        "repository_id": event.repository_id,
        "change_id": event.change_id,
    }


def _change(change: Change, names: dict[int, str]) -> dict[str, Any]:
    return {
        "id": change.id,
        "repository_id": change.repository_id,
        "repository": names.get(change.repository_id, ""),
        "number": change.number,
        "title": change.title,
        "url": change.url,
        "branch": change.branch,
        "base": change.base,
        "state": change.state.value,
        "reason": change.reason,
        "head_sha": change.head_sha,
        "kinds": list(change.kinds),
        "upgrades": list(change.upgrades),
        "security": change.security,
        "rounds": change.rounds,
        "agent_commits": change.agent_commits,
        "ci_state": change.ci_state,
        "post_merge": change.post_merge,
        "updated_at": to_text(change.updated_at),
    }


def _job(job: Job, *, with_log: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": job.id,
        "kind": job.kind.value,
        "role": job.payload.get("role", ""),
        "state": job.state.value,
        "attempts": job.attempts,
        "model_calls": job.model_calls,
        "created_at": to_text(job.created_at),
        "finished_at": to_text(job.finished_at) if job.finished_at else None,
        "error": job.result.get("error", ""),
    }
    if with_log:
        data["log"] = job.log
    return data


def _names(state: AppState) -> dict[int, str]:
    return {repository.id: repository.full_name for repository in state.store.repositories()}


@router.get("/overview")
async def overview(state: State) -> dict[str, Any]:
    store = state.store
    changes = store.changes()
    by_state = {item.value: 0 for item in ChangeState}
    for change in changes:
        by_state[change.state.value] += 1
    now = state.clock()
    runners = store.runners()
    online = [
        runner
        for runner in runners
        if runner.last_seen_at and (now - runner.last_seen_at).total_seconds() < 120
    ]
    names = _names(state)
    return {
        "repositories": len(names),
        "findings": sum(store.finding_counts().values()),
        "changes": by_state,
        "attention": [
            _change(change, names)
            for change in changes
            if change.state in (ChangeState.READY, ChangeState.NEEDS_HUMAN)
        ],
        "runners": {"known": len(runners), "online": len(online)},
        "roles": sorted(role.value for role in state.roles_with_models()),
        "events": [_event(event) for event in store.events(limit=30)][::-1],
    }


@router.get("/meta")
async def meta() -> dict[str, Any]:
    """What the forms of the web app offer."""
    return {
        "version": __version__,
        "platforms": [kind.value for kind in PlatformKind],
        "default_base_urls": {kind.value: url for kind, url in DEFAULT_BASE_URLS.items()},
        "model_apis": list(APIS),
        "policy": Policy().model_dump(mode="json"),
        "policy_schema": Policy.model_json_schema(),
    }


# --- connections --------------------------------------------------------------------


class NewConnection(_Body):
    name: str = Field(min_length=1, max_length=64)
    kind: PlatformKind
    base_url: str = Field(default="", max_length=300)
    auth: Literal["token", "github_app"] = "token"
    secret: str = Field(min_length=1, max_length=20_000)
    ca_pem: str = Field(default="", max_length=100_000)


@router.get("/connections")
async def connections(state: State) -> list[dict[str, Any]]:
    return [
        {
            "id": item.id,
            "name": item.name,
            "kind": item.kind.value,
            "base_url": item.base_url,
            "auth": item.auth,
            "has_ca": bool(item.ca_pem),
        }
        for item in state.store.connections()
    ]


@router.post("/connections", status_code=status.HTTP_201_CREATED)
async def create_connection(state: State, body: NewConnection) -> dict[str, int]:
    base_url = body.base_url.strip() or DEFAULT_BASE_URLS.get(body.kind, "")
    if not base_url.startswith(("https://", "http://")):
        raise _refused("the address must start with https:// or http://")
    if body.auth == "github_app" and body.kind is not PlatformKind.GITHUB:
        raise _refused("only GitHub connections can use a GitHub App")
    try:
        connection_id = state.store.create_connection(
            body.name, body.kind, base_url.rstrip("/"), body.auth, body.ca_pem
        )
    except sqlite3.IntegrityError as error:
        raise _refused("a connection with this name exists already") from error
    state.set_connection_secret(connection_id, body.secret)
    return {"id": connection_id}


@router.delete("/connections/{connection_id}", status_code=NO_CONTENT)
async def delete_connection(state: State, connection_id: int) -> None:
    try:
        state.store.delete_connection(connection_id)
    except sqlite3.IntegrityError as error:
        raise _refused("repositories still use this connection") from error


# --- models -------------------------------------------------------------------------


class NewModel(_Body):
    name: str = Field(min_length=1, max_length=64)
    api: Literal["openai", "anthropic"]
    base_url: str = Field(default="", max_length=300)
    model: str = Field(min_length=1, max_length=200)
    key: str = Field(default="", max_length=2000)
    ca_pem: str = Field(default="", max_length=100_000)


@router.get("/models")
async def models(state: State) -> list[dict[str, Any]]:
    return [
        {
            "id": item.id,
            "name": item.name,
            "api": item.api,
            "base_url": item.base_url,
            "model": item.model,
            "has_key": bool(item.secret),
        }
        for item in state.store.models()
    ]


@router.get("/models/provided")
async def provided_model(state: State) -> dict[str, Any]:
    """The model service the surroundings (OpsTend) provide, and what it offers."""
    service = state.surroundings.model
    if service is None:
        return {"available": False, "url": "", "model": "", "models": [], "detail": ""}
    endpoint = state.provided_endpoint()
    found: list[str] = []
    detail = ""
    try:
        found = await list_models(service.url, service.key, service.ca_pem)
    except ModelError as error:
        log.warning("the provided model service was not listed: %s", error)
        detail = PROBLEM_TEXT[error.problem]
    return {
        "available": True,
        "url": service.url,
        "model": endpoint.model if endpoint else "",
        "models": found,
        "detail": detail,
    }


@router.post("/models", status_code=status.HTTP_201_CREATED)
async def create_model(state: State, body: NewModel) -> dict[str, int]:
    if body.api == "openai" and not body.base_url.startswith(("https://", "http://")):
        raise _refused("an OpenAI-compatible endpoint needs its address, ending in /v1")
    if body.api == "anthropic" and not body.key:
        raise _refused("the Claude API needs a key")
    try:
        model_id = state.store.create_model(
            body.name, body.api, body.base_url.strip().rstrip("/"), body.model.strip(), body.ca_pem
        )
    except sqlite3.IntegrityError as error:
        raise _refused("a model with this name exists already") from error
    if body.key:
        state.set_model_secret(model_id, body.key)
    return {"id": model_id}


@router.delete("/models/{model_id}", status_code=NO_CONTENT)
async def delete_model(state: State, model_id: int) -> None:
    settings = state.settings()
    roles = {role: used for role, used in settings.roles.items() if used != model_id}
    state.save_settings(settings.model_copy(update={"roles": roles}))
    state.store.delete_model(model_id)


@router.post("/models/{model_id}/test")
async def test_model(state: State, model_id: int) -> dict[str, Any]:
    """Sends one short question, to show that address, key and model id fit together."""
    provided = model_id == PROVIDED
    endpoint = state.provided_endpoint() if provided else state.store.model(model_id)
    if endpoint is None:
        raise _missing("model")
    try:
        model = state.client(endpoint)
    except ModelError as error:
        return _model_problem(endpoint.id, error)
    except SecretError:
        return {"ok": False, "detail": "the stored key could not be opened"}
    try:
        reply = await model.complete(
            ChatRequest(system="Answer in one word.", messages=(user("Say ok."),))
        )
    except ModelError as error:
        return _model_problem(endpoint.id, error)
    finally:
        await model.aclose()
    return {"ok": True, "detail": reply.message.text[:200]}


def _model_problem(model_id: int, error: ModelError) -> dict[str, Any]:
    """Tells the operator the kind of failure; the details go to the server log only."""
    log.warning("test of model %s failed: %s", model_id, error)
    return {"ok": False, "detail": PROBLEM_TEXT[error.problem]}


# --- repositories -------------------------------------------------------------------


class NewRepository(_Body):
    connection_id: int
    full_name: str = Field(min_length=3, max_length=200, pattern=r"^[^\s/]+(/[^\s/]+)+$")


BranchName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")]


class RepositoryChange(_Body):
    enabled: bool | None = None
    policy: dict[str, Any] | None = None
    checks: ChecksSpec | None = None
    clear_checks: bool = False
    branches: list[BranchName] | None = Field(
        default=None, max_length=20, description="watched besides the default branch"
    )


def _repository(
    state: AppState, repository: Repository, findings: int, open_: int
) -> dict[str, Any]:
    connection = state.store.connection(repository.connection_id)
    return {
        "id": repository.id,
        "full_name": repository.full_name,
        "connection_id": repository.connection_id,
        "connection": connection.name if connection else "",
        "kind": connection.kind.value if connection else "",
        "enabled": repository.enabled,
        "policy": repository.policy,
        "effective_policy": _effective_policy(state, repository),
        "checks": repository.checks,
        "default_branch": repository.default_branch,
        "branches": list(repository.branches),
        "has_ci": repository.has_ci,
        "last_scan_at": to_text(repository.last_scan_at) if repository.last_scan_at else None,
        "next_scan_at": to_text(repository.next_scan_at) if repository.next_scan_at else None,
        "last_error": repository.last_error,
        "findings": findings,
        "open_changes": open_,
    }


def _effective_policy(state: AppState, repository: Repository) -> dict[str, Any]:
    try:
        return state.policy(repository).model_dump(mode="json")
    except ValidationError:
        return Policy().model_dump(mode="json")


def _open_counts(state: AppState) -> dict[int, int]:
    counts: dict[int, int] = {}
    for change in state.store.changes(states=OPEN_STATES):
        counts[change.repository_id] = counts.get(change.repository_id, 0) + 1
    return counts


@router.get("/repositories")
async def repositories(state: State) -> list[dict[str, Any]]:
    findings = state.store.finding_counts()
    open_ = _open_counts(state)
    return [
        _repository(state, item, findings.get(item.id, 0), open_.get(item.id, 0))
        for item in state.store.repositories()
    ]


@router.post("/repositories", status_code=status.HTTP_201_CREATED)
async def create_repository(state: State, body: NewRepository) -> dict[str, int]:
    """Adds a repository after checking that the connection can reach it."""
    if state.store.connection(body.connection_id) is None:
        raise _missing("connection")
    try:
        repository_id = state.store.create_repository(body.connection_id, body.full_name)
    except sqlite3.IntegrityError as error:
        raise _refused("this repository is on the list already") from error
    repository = state.store.repository(repository_id)
    assert repository is not None
    try:
        platform = state.platform(repository)
        try:
            info = await platform.repository()
        finally:
            await platform.aclose()
    except (PlatformError, StateError, SecretError, OSError, ValueError) as error:
        state.store.delete_repository(repository_id)
        raise _refused(f"the repository cannot be reached with this connection: {error}") from error
    if info.archived:
        state.store.delete_repository(repository_id)
        raise _refused("the repository is archived")
    state.store.update_repository(repository_id, default_branch=info.default_branch)
    return {"id": repository_id}


@router.get("/repositories/{repository_id}")
async def repository_detail(state: State, repository_id: int) -> dict[str, Any]:
    repository = state.store.repository(repository_id)
    if repository is None:
        raise _missing("repository")
    findings = state.store.findings(repository_id)
    names = {repository.id: repository.full_name}
    return {
        **_repository(state, repository, len(findings), _open_counts(state).get(repository_id, 0)),
        "packages": len(state.store.packages(repository_id)),
        "vulnerabilities": [
            {
                "id": finding.vuln_id,
                "package": finding.package.name,
                "version": finding.package.version,
                "ecosystem": finding.package.ecosystem,
                "file": finding.package.package_file,
                "branch": finding.branch or repository.default_branch,
                "summary": finding.summary,
                "severity": finding.severity,
                "fixed_versions": list(finding.fixed_versions),
                "url": finding.url,
                "first_seen_at": to_text(first_seen),
            }
            for finding, first_seen in findings
        ],
        "changes": [_change(item, names) for item in state.store.changes(repository_id)[:50]],
        "events": [_event(event) for event in state.store.events(repository_id=repository_id)][
            ::-1
        ][:50],
        "jobs": [_job(job) for job in state.store.jobs(repository_id=repository_id, limit=20)],
    }


@router.patch("/repositories/{repository_id}", status_code=NO_CONTENT)
async def change_repository(state: State, repository_id: int, body: RepositoryChange) -> None:
    repository = state.store.repository(repository_id)
    if repository is None:
        raise _missing("repository")
    fields: dict[str, Any] = {}
    if body.enabled is not None:
        fields["enabled"] = body.enabled
    if body.policy is not None:
        try:
            Policy().merged(state.settings().default_policy).merged(body.policy)
        except ValidationError as error:
            raise _refused(f"the policy is not valid: {_first_error(error)}") from error
        fields["policy"] = body.policy
    if body.checks is not None:
        fields["checks"] = body.checks.model_dump()
    elif body.clear_checks:
        fields["checks"] = None
    if body.branches is not None:
        fields["branches"] = sorted(set(body.branches) - {repository.default_branch})
    state.store.update_repository(repository_id, **fields)


@router.delete("/repositories/{repository_id}", status_code=NO_CONTENT)
async def delete_repository(state: State, repository_id: int) -> None:
    state.store.delete_repository(repository_id)


@router.post("/repositories/{repository_id}/scan")
async def scan_now(state: State, flow: Flow, repository_id: int) -> dict[str, bool]:
    repository = state.store.repository(repository_id)
    if repository is None:
        raise _missing("repository")
    return {"queued": flow.queue_scan(repository)}


# --- changes and jobs ---------------------------------------------------------------


@router.get("/changes")
async def changes(state: State, scope: Literal["open", "all"] = "open") -> list[dict[str, Any]]:
    names = _names(state)
    found = state.store.changes(states=OPEN_STATES if scope == "open" else None)
    return [_change(change, names) for change in found[:300]]


@router.get("/changes/{change_id}")
async def change_detail(state: State, change_id: int) -> dict[str, Any]:
    change = state.store.change(change_id)
    if change is None:
        raise _missing("change")
    facts = state.store.facts(change.id, change.head_sha)
    return {
        **_change(change, _names(state)),
        "facts": {
            kind: {"status": fact.status, "detail": fact.detail, "at": to_text(fact.created_at)}
            for kind, fact in facts.items()
            if kind != "comment"
        },
        "events": [_event(event) for event in state.store.events(change_id=change.id)],
        "jobs": [_job(job) for job in state.store.jobs(change_id=change.id)],
    }


@router.post("/changes/{change_id}/retry", status_code=NO_CONTENT)
async def retry_change(flow: Flow, change_id: int) -> None:
    if not flow.retry(change_id):
        raise _refused("only an open change can be started again")
    await flow.advance(change_id)


@router.post("/changes/{change_id}/merge", status_code=NO_CONTENT)
async def merge_change(flow: Flow, change_id: int) -> None:
    try:
        refusal = await flow.merge_by_person(change_id)
    except (PlatformError, StateError, SecretError, OSError) as error:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(error)) from error
    if refusal:
        raise _refused(refusal)


@router.get("/jobs/{job_id}")
async def job_detail(state: State, job_id: int) -> dict[str, Any]:
    job = state.store.job(job_id)
    if job is None:
        raise _missing("job")
    return _job(job, with_log=True)


# --- runners and tokens -------------------------------------------------------------


class Named(_Body):
    name: str = Field(min_length=1, max_length=64)


class NewToken(Named):
    """With ``repositories`` the token is a pipeline's: it can ask for checks of these."""

    repositories: list[str] | None = Field(default=None, min_length=1, max_length=500)


@router.get("/runners")
async def runners(state: State) -> list[dict[str, Any]]:
    return [
        {
            "id": runner.id,
            "name": runner.name,
            "version": runner.version,
            "last_seen_at": to_text(runner.last_seen_at) if runner.last_seen_at else None,
        }
        for runner in state.store.runners()
    ]


@router.post("/runners", status_code=status.HTTP_201_CREATED)
async def create_runner(state: State, body: Named) -> dict[str, Any]:
    """Registers a runner. Its token is shown this once and stored only as a hash."""
    token = new_token("rgr")
    try:
        runner_id = state.store.create_runner(body.name, token_hash(token))
    except sqlite3.IntegrityError as error:
        raise _refused("a runner with this name exists already") from error
    return {"id": runner_id, "token": token}


@router.delete("/runners/{runner_id}", status_code=NO_CONTENT)
async def delete_runner(state: State, runner_id: int) -> None:
    state.store.delete_runner(runner_id)


@router.get("/tokens")
async def tokens(state: State) -> list[dict[str, Any]]:
    return [
        {
            "id": token.id,
            "name": token.name,
            "repositories": None if token.repositories is None else sorted(token.repositories),
        }
        for token in state.store.api_tokens()
    ]


@router.post("/tokens", status_code=status.HTTP_201_CREATED)
async def create_token(state: State, body: NewToken) -> dict[str, Any]:
    token = new_token("rgt")
    try:
        token_id = state.store.create_api_token(body.name, token_hash(token), body.repositories)
    except sqlite3.IntegrityError as error:
        raise _refused("a token with this name exists already") from error
    return {"id": token_id, "token": token}


@router.delete("/tokens/{token_id}", status_code=NO_CONTENT)
async def delete_token(state: State, token_id: int) -> None:
    state.store.delete_api_token(token_id)


# --- settings -----------------------------------------------------------------------


class SecretValue(_Body):
    value: str = Field(max_length=2000)


@router.get("/settings")
async def read_settings(state: State) -> dict[str, Any]:
    return {
        **state.settings().model_dump(mode="json"),
        "secrets": {key: bool(state.store.setting(f"secret:{key}", "")) for key in SECRET_SETTINGS},
    }


@router.put("/settings", status_code=NO_CONTENT)
async def write_settings(state: State, body: Settings) -> None:
    known = {model.id for model in state.store.models()}
    if any(model_id not in known for model_id in body.roles.values()):
        raise _refused("a role points to a model that does not exist")
    try:
        state.save_settings(body)
    except ValidationError as error:
        raise _refused(f"the default policy is not valid: {_first_error(error)}") from error


@router.put("/settings/secrets/{key}", status_code=NO_CONTENT)
async def write_secret(state: State, key: str, body: SecretValue) -> None:
    if key not in SECRET_SETTINGS:
        raise _missing("setting")
    state.set_secret_setting(key, body.value)


def _first_error(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}"
