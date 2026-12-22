"""The address pipelines talk to: ask about a commit, wait, read the findings.

quality-guard answers under the same paths, so a pipeline can treat both alike.
"""

from __future__ import annotations

from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from repo_guard import __version__
from repo_guard.clock import to_text
from repo_guard.platforms.base import PlatformError
from repo_guard.secretbox import SecretError
from repo_guard.server.auth import PipelineCaller, require_pipeline
from repo_guard.server.commit_checks import CommitChecks, FailOn, Question, sarif
from repo_guard.server.state import AppState, StateError
from repo_guard.store import Repository, Run

router = APIRouter(prefix="/api/v1/runs", tags=["pipelines"])
Caller = Annotated[PipelineCaller, Depends(require_pipeline)]
UNPROCESSABLE = 422


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(max_length=200, description="owner/name, as on the list of repositories")
    sha: str = Field(default="", pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})?$")
    ref: str = Field(default="", max_length=250, description="a branch, a tag or a commit")
    base: str = Field(default="", max_length=250, description="default: the default branch")
    fail_on: FailOn = "new"
    status: bool = Field(default=False, description="also write a status on the commit")

    @model_validator(mode="after")
    def _one_commit(self) -> Self:
        if bool(self.sha) == bool(self.ref):
            raise ValueError("name the commit by sha or by ref")
        return self


def _repository(state: AppState, caller: PipelineCaller, full_name: str) -> Repository:
    # The same answer for a repository that is unknown and one the token is not for.
    missing = HTTPException(status.HTTP_404_NOT_FOUND, "there is no such repository")
    if not caller.may(full_name):
        raise missing
    found = [item for item in state.store.repositories() if item.full_name == full_name]
    if not found:
        raise missing
    if len(found) > 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "two connections have a repository of this name"
        )
    return found[0]


def _run(run: Run, full_name: str) -> dict[str, Any]:
    return {
        "id": run.id,
        "repo": full_name,
        "sha": run.sha,
        "base": run.base,
        "base_sha": run.base_sha,
        "fail_on": run.fail_on,
        "state": run.state,
        "conclusion": run.conclusion,
        "summary": run.summary,
        "error": run.error,
        "findings": {
            "total": len(run.findings),
            "new": sum(1 for finding in run.findings if finding["new"]),
        },
        "created_at": to_text(run.created_at),
        "finished_at": to_text(run.finished_at) if run.finished_at else None,
    }


def _found(request: Request, caller: PipelineCaller, run_id: int) -> tuple[Run, str]:
    state: AppState = request.app.state.app
    run = state.store.run(run_id)
    repository = state.store.repository(run.repository_id) if run else None
    if run is None or repository is None or not caller.may(repository.full_name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "there is no such run")
    return run, repository.full_name


@router.post("", status_code=status.HTTP_201_CREATED)
async def start_run(
    request: Request, response: Response, body: RunRequest, caller: Caller
) -> dict[str, Any]:
    """Asks which known vulnerabilities a commit brings in. 201 with the new run, or 200
    with the one on its way that answers the same question."""
    state: AppState = request.app.state.app
    repository = _repository(state, caller, body.repo)
    if not repository.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "the repository is switched off")
    question = Question(body.sha or body.ref, body.base, body.fail_on, body.status)
    try:
        run, made = await CommitChecks(state).start(repository, question)
    except (PlatformError, StateError, SecretError, OSError) as error:
        raise HTTPException(UNPROCESSABLE, f"the commit cannot be read: {error}") from error
    if not made:
        response.status_code = status.HTTP_200_OK
    return _run(run, repository.full_name)


@router.get("/{run_id}")
async def read_run(request: Request, run_id: int, caller: Caller) -> dict[str, Any]:
    """Where a run stands. ``conclusion`` is there once ``state`` is ``done``."""
    run, name = _found(request, caller, run_id)
    return _run(run, name)


@router.get("/{run_id}/findings")
async def read_findings(request: Request, run_id: int, caller: Caller) -> list[dict[str, Any]]:
    run, _ = _found(request, caller, run_id)
    return list(run.findings)


@router.get("/{run_id}/sarif")
async def read_sarif(request: Request, run_id: int, caller: Caller) -> dict[str, Any]:
    """The findings as SARIF 2.1.0, for the platforms' own views."""
    run, _ = _found(request, caller, run_id)
    if run.state != "done":
        raise HTTPException(status.HTTP_409_CONFLICT, "the run is not done")
    return sarif(run, __version__)
