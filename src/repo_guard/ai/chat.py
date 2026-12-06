"""One shape for a conversation with a model, whatever API serves it.

The shape is plain data that survives JSON, because a runner sends its agents'
requests through the server, which holds the keys.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

MAX_OUTPUT_TOKENS = 16000


class ModelError(Exception):
    """The model could not be asked, or its answer cannot be used."""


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
