"""A model that answers from a script, for tests of agents."""

from __future__ import annotations

from typing import Any

from repo_guard.ai.chat import ChatReply, ChatRequest, Message, Role, Stop, ToolCall


def calls(*items: tuple[str, dict[str, Any]]) -> ChatReply:
    tool_calls = tuple(
        ToolCall(id=f"call_{index}", name=name, arguments=arguments)
        for index, (name, arguments) in enumerate(items)
    )
    return ChatReply(
        message=Message(role=Role.ASSISTANT, tool_calls=tool_calls), stop=Stop.TOOL_CALLS
    )


def says(text: str, stop: Stop = Stop.END) -> ChatReply:
    return ChatReply(message=Message(role=Role.ASSISTANT, text=text), stop=stop)


class ScriptedModel:
    def __init__(self, *replies: ChatReply) -> None:
        self._replies = list(replies)
        self.requests: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatReply:
        self.requests.append(request)
        return self._replies.pop(0)

    async def aclose(self) -> None:
        self.closed = True

    def results(self, turn: int) -> list[tuple[str, bool]]:
        """The tool results the model was sent before its request number ``turn``."""
        message = self.requests[turn].messages[-1]
        return [(result.content, result.is_error) for result in message.results]
