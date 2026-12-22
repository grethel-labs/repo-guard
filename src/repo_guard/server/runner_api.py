"""The address runners talk to: take a job, send its log, ask a model, hand in the result."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from repo_guard.agents import prompts
from repo_guard.ai.chat import ChatReply, ChatRequest, ModelError
from repo_guard.domain import AgentRole, JobKind
from repo_guard.secretbox import SecretError
from repo_guard.server.auth import require_runner
from repo_guard.server.pipeline import OUTSIDE_ERRORS, Pipeline
from repo_guard.server.state import AppState, StateError
from repo_guard.store import Job, Runner
from repo_guard.wire import Completion, Hello, LogLines, Order

log = logging.getLogger(__name__)
router = APIRouter(prefix="/runner/v1")

MAX_MODEL_CALLS_PER_JOB = 200
_SYSTEM = {AgentRole.FIXER: prompts.FIXER, AgentRole.TESTER: prompts.TESTER}
CallingRunner = Annotated[Runner, Depends(require_runner)]


def _held(request: Request, runner: Runner, job_id: int) -> Job:
    state: AppState = request.app.state.app
    job = state.store.running_job(job_id, runner.id)
    if job is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this runner does not hold that job")
    return job


@router.post("/claim", response_model=None)
async def claim(request: Request, hello: Hello, runner: CallingRunner) -> Order | Response:
    """Hands out the oldest waiting job, or answers 204 when there is none."""
    state: AppState = request.app.state.app
    pipeline: Pipeline = request.app.state.pipeline
    state.store.runner_seen(runner.id, hello.version[:40])
    job = state.store.claim(runner.id, checks_only=hello.checks_only)
    if job is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    try:
        return await pipeline.order(job)
    except OUTSIDE_ERRORS as error:
        log.warning("job %s could not be handed out: %s", job.id, error)
        await pipeline.complete(job, Completion(ok=False, error=f"not handed out: {error}"))
        return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/jobs/{job_id}/log", status_code=status.HTTP_204_NO_CONTENT)
async def add_log(request: Request, job_id: int, lines: LogLines, runner: CallingRunner) -> None:
    job = _held(request, runner, job_id)
    request.app.state.app.store.append_log(job.id, lines.text[:200_000])


@router.post("/jobs/{job_id}/model")
async def ask_model(
    request: Request, job_id: int, chat: ChatRequest, runner: CallingRunner
) -> ChatReply:
    """Asks the model for an agent that runs on the runner. The key stays here.

    The instructions of the agent are the server's own, whatever the runner sent,
    and a job can ask only a limited number of times.
    """
    state: AppState = request.app.state.app
    job = _held(request, runner, job_id)
    if job.kind is not JobKind.AGENT:
        raise HTTPException(status.HTTP_409_CONFLICT, "this job has no agent")
    if job.model_calls >= MAX_MODEL_CALLS_PER_JOB:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "the job used up its model calls")
    state.store.count_model_call(job.id)
    role = AgentRole(job.payload["role"])
    try:
        model = state.model(role)
    except (StateError, ModelError, SecretError) as error:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(error)) from error
    try:
        return await model.complete(chat.model_copy(update={"system": _SYSTEM[role]}))
    except ModelError as error:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(error)) from error
    finally:
        await model.aclose()


@router.post("/jobs/{job_id}/complete", status_code=status.HTTP_204_NO_CONTENT)
async def complete(
    request: Request, job_id: int, completion: Completion, runner: CallingRunner
) -> None:
    job = _held(request, runner, job_id)
    pipeline: Pipeline = request.app.state.pipeline
    await pipeline.complete(job, completion)
