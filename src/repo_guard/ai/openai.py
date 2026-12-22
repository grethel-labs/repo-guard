"""Chat Completions, the API that OpenAI and most gateways and local servers speak."""

from __future__ import annotations

import json
import ssl
from typing import Any

import httpx

from repo_guard.ai.chat import (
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

REQUEST_SECONDS = 600.0
_STOPS = {
    "stop": Stop.END,
    "tool_calls": Stop.TOOL_CALLS,
    "function_call": Stop.TOOL_CALLS,
    "length": Stop.LENGTH,
    "content_filter": Stop.REFUSAL,
}


class OpenAIChat:
    """``base_url`` is the API root that ends in ``/v1``."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        key: str = "",
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        verify: ssl.SSLContext | bool = True
        if ca_pem:
            verify = ssl.create_default_context(cadata=ca_pem)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._model = model
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            verify=verify,
            transport=transport,
            timeout=httpx.Timeout(REQUEST_SECONDS, connect=10.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(self, request: ChatRequest) -> ChatReply:
        body: dict[str, Any] = {"model": self._model, "messages": _messages(request)}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        try:
            response = await self._client.post("chat/completions", json=body)
        except httpx.HTTPError as error:
            raise ModelError(
                f"the model endpoint did not answer: {error}", Problem.UNREACHABLE
            ) from error
        if response.status_code != httpx.codes.OK:
            raise ModelError(
                f"the model endpoint answered {response.status_code}: {_reason(response)}",
                problem_for_status(response.status_code),
            )
        try:
            return _reply(response.json())
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise ModelError(
                f"the model endpoint sent an unreadable answer: {error}", Problem.BAD_ANSWER
            ) from error


async def list_models(
    base_url: str, key: str, ca_pem: str = "", transport: httpx.AsyncBaseTransport | None = None
) -> list[str]:
    """The model ids an endpoint offers (``GET /models``)."""
    verify: ssl.SSLContext | bool = True
    if ca_pem:
        verify = ssl.create_default_context(cadata=ca_pem)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with httpx.AsyncClient(
            verify=verify, transport=transport, headers=headers, timeout=10.0
        ) as client:
            response = await client.get(base_url.rstrip("/") + "/models")
    except httpx.HTTPError as error:
        raise ModelError(
            f"the model endpoint did not answer: {error}", Problem.UNREACHABLE
        ) from error
    if response.status_code != httpx.codes.OK:
        raise ModelError(
            f"the model endpoint answered {response.status_code}: {_reason(response)}",
            problem_for_status(response.status_code),
        )
    try:
        return sorted(str(item["id"]) for item in response.json()["data"])
    except (ValueError, KeyError, TypeError) as error:
        raise ModelError(
            f"the model endpoint sent an unreadable list: {error}", Problem.BAD_ANSWER
        ) from error


def _messages(request: ChatRequest) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = [{"role": "system", "content": request.system}]
    for message in request.messages:
        if message.role is Role.USER:
            sent.append({"role": "user", "content": message.text})
        elif message.role is Role.TOOL:
            sent.extend(
                {"role": "tool", "tool_call_id": result.call_id, "content": result.content}
                for result in message.results
            )
        elif isinstance(message.replay, dict):
            sent.append(message.replay)
        else:
            sent.append(_assistant(message))
    return sent


def _assistant(message: Message) -> dict[str, Any]:
    turn: dict[str, Any] = {"role": "assistant", "content": message.text}
    if message.tool_calls:
        turn["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
            }
            for call in message.tool_calls
        ]
    return turn


def _reply(data: dict[str, Any]) -> ChatReply:
    choice = data["choices"][0]
    raw = choice["message"]
    calls = tuple(_call(item) for item in raw.get("tool_calls") or ())
    stop = Stop.TOOL_CALLS if calls else _STOPS.get(choice.get("finish_reason") or "stop")
    if stop is None:
        raise ModelError(
            f"the model stopped for an unknown reason: {choice.get('finish_reason')}",
            Problem.BAD_ANSWER,
        )
    if raw.get("refusal"):
        stop = Stop.REFUSAL
    usage = data.get("usage") or {}
    return ChatReply(
        message=Message(
            role=Role.ASSISTANT,
            text=raw.get("content") or raw.get("refusal") or "",
            tool_calls=calls,
            replay={key: value for key, value in raw.items() if value is not None},
        ),
        stop=stop,
        input_tokens=int(usage.get("prompt_tokens") or 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
    )


def _call(item: dict[str, Any]) -> ToolCall:
    function = item["function"]
    text = function.get("arguments") or "{}"
    try:
        arguments = json.loads(text)
    except ValueError:
        return ToolCall(id=item["id"], name=function["name"], error="the arguments are not JSON")
    if not isinstance(arguments, dict):
        return ToolCall(
            id=item["id"], name=function["name"], error="the arguments are not a JSON object"
        )
    return ToolCall(id=item["id"], name=function["name"], arguments=arguments)


def _reason(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return response.text[:300]
    if isinstance(error, dict):
        return str(error.get("message") or error)[:300]
    return str(error or response.text)[:300]
