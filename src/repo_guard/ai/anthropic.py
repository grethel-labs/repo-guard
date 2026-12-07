"""The Claude API (Messages), through Anthropic's SDK."""

from __future__ import annotations

import ssl
from typing import Any

import anthropic
import httpx2

from repo_guard.ai.chat import (
    MAX_OUTPUT_TOKENS,
    ChatReply,
    ChatRequest,
    Message,
    ModelError,
    Problem,
    Role,
    Stop,
    ToolCall,
    problem_for_status,
)

_STOPS = {
    "end_turn": Stop.END,
    "stop_sequence": Stop.END,
    "tool_use": Stop.TOOL_CALLS,
    "max_tokens": Stop.LENGTH,
    "refusal": Stop.REFUSAL,
}


class AnthropicChat:
    """``base_url`` may be empty for Anthropic's own API.

    No thinking setting is sent: current models then think as much as a request
    needs. Reasoning blocks of a reply are sent back unchanged with the next request.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        key: str,
        ca_pem: str = "",
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        verify: ssl.SSLContext | bool = True
        if ca_pem:
            verify = ssl.create_default_context(cadata=ca_pem)
        self._model = model
        self._client = anthropic.AsyncAnthropic(
            api_key=key,
            base_url=base_url or None,
            http_client=anthropic.DefaultAsyncHttpxClient(verify=verify, transport=transport),
        )

    async def aclose(self) -> None:
        await self._client.close()

    async def complete(self, request: ChatRequest) -> ChatReply:
        tools: list[Any] = [
            {"name": tool.name, "description": tool.description, "input_schema": tool.parameters}
            for tool in request.tools
        ]
        messages: list[Any] = [_message(message) for message in request.messages]
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=request.system,
                messages=messages,
                tools=tools,
            )
        except anthropic.AuthenticationError as error:
            raise ModelError(
                "the Claude API did not accept the key", Problem.KEY_REFUSED
            ) from error
        except anthropic.NotFoundError as error:
            raise ModelError(
                f"the Claude API does not know model {self._model!r}", Problem.UNKNOWN_MODEL
            ) from error
        except anthropic.RateLimitError as error:
            raise ModelError(
                "the Claude API still limits requests after retries", Problem.RATE_LIMITED
            ) from error
        except anthropic.APIStatusError as error:
            raise ModelError(
                f"the Claude API answered {error.status_code}: {error.message}",
                problem_for_status(error.status_code),
            ) from error
        except anthropic.APIConnectionError as error:
            raise ModelError(
                f"the Claude API did not answer: {error}", Problem.UNREACHABLE
            ) from error
        stop = _STOPS.get(response.stop_reason or "")
        if stop is None:
            raise ModelError(
                f"the model stopped for an unknown reason: {response.stop_reason}",
                Problem.BAD_ANSWER,
            )
        blocks = [block.to_dict() for block in response.content]
        return ChatReply(
            message=Message(
                role=Role.ASSISTANT,
                text="".join(block.text for block in response.content if block.type == "text"),
                tool_calls=tuple(
                    ToolCall(id=block.id, name=block.name, arguments=dict(block.input))
                    for block in response.content
                    if block.type == "tool_use"
                ),
                replay=blocks,
            ),
            stop=stop,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


def _message(message: Message) -> dict[str, Any]:
    if message.role is Role.USER:
        return {"role": "user", "content": message.text}
    if message.role is Role.TOOL:
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": result.call_id,
                    "content": result.content,
                    "is_error": result.is_error,
                }
                for result in message.results
            ],
        }
    if isinstance(message.replay, list):
        return {"role": "assistant", "content": message.replay}
    blocks: list[dict[str, Any]] = []
    if message.text:
        blocks.append({"type": "text", "text": message.text})
    blocks.extend(
        {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
        for call in message.tool_calls
    )
    return {"role": "assistant", "content": blocks}
