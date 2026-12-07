"""One shape for a conversation with a model, whatever API serves it.

The shape is plain data that survives JSON, because a runner sends its agents'
requests through the server, which holds the keys.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

MAX_OUTPUT_TOKENS = 16000


class Problem(StrEnum):
    """What went wrong, in terms that are safe to show to the operator."""

    NOT_SET_UP = "not_set_up"
    UNREACHABLE = "unreachable"
    KEY_REFUSED = "key_refused"
    UNKNOWN_MODEL = "unknown_model"
    RATE_LIMITED = "rate_limited"
    ENDPOINT_ERROR = "endpoint_error"
    BAD_ANSWER = "bad_answer"
    OTHER = "other"


PROBLEM_TEXT = {
    Problem.NOT_SET_UP: "the model is not set up completely: check API, address, key and model id",
    Problem.UNREACHABLE: "the model endpoint did not answer: check the address and the network",
    Problem.KEY_REFUSED: "the model endpoint did not accept the key",
    Problem.UNKNOWN_MODEL: "the model endpoint does not know this model id",
    Problem.RATE_LIMITED: "the model endpoint limits the requests",
    Problem.ENDPOINT_ERROR: "the model endpoint answered with an error",
    Problem.BAD_ANSWER: "the model endpoint sent an answer that cannot be used",
    Problem.OTHER: "the model could not be asked",
}


def problem_for_status(status: int) -> Problem:
    """The kind of problem an HTTP status of a model endpoint stands for."""
    if status in (401, 403):
        return Problem.KEY_REFUSED
    if status == 404:
        return Problem.UNKNOWN_MODEL
    if status == 429:
        return Problem.RATE_LIMITED
    return Problem.ENDPOINT_ERROR


class ModelError(Exception):
    """The model could not be asked, or its answer cannot be used.

    The message is for logs. ``problem`` is what may be shown in the web app: it names
    the kind of failure and never carries text that came from the endpoint.
    """

    def __init__(self, message: str, problem: Problem = Problem.OTHER) -> None:
        super().__init__(message)
        self.problem = problem


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Stop(StrEnum):
    END = "end"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    REFUSAL = "refusal"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ToolSpec(_Frozen):
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema of the arguments


class ToolCall(_Frozen):
    id: str
    name: str
    arguments: dict[str, Any] = {}
    error: str = ""  # set when the model's arguments could not be read


class ToolResult(_Frozen):
    call_id: str
    content: str
    is_error: bool = False


class Message(_Frozen):
    role: Role
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    results: tuple[ToolResult, ...] = ()
    # An assistant turn in its API's own form. It goes back unchanged, so that
    # parts this shape does not model (a model's reasoning blocks) are kept.
    replay: Any = None


class ChatRequest(_Frozen):
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()


class ChatReply(_Frozen):
    message: Message
    stop: Stop
    input_tokens: int = 0
    output_tokens: int = 0


class ChatModel(Protocol):
    async def complete(self, request: ChatRequest) -> ChatReply: ...

    async def aclose(self) -> None: ...


def user(text: str) -> Message:
    return Message(role=Role.USER, text=text)


def tool_results(results: list[ToolResult]) -> Message:
    return Message(role=Role.TOOL, results=tuple(results))
