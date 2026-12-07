"""Both model APIs carry the same conversation, each in its own form."""

from __future__ import annotations

import json
from typing import Any

import httpx
import httpx2
import pytest

from repo_guard.ai.anthropic import AnthropicChat
from repo_guard.ai.chat import (
    ChatReply,
    ChatRequest,
    Message,
    ModelError,
    Problem,
    Role,
    Stop,
    ToolResult,
    ToolSpec,
    tool_results,
    user,
)
from repo_guard.ai.factory import build_model
from repo_guard.ai.openai import OpenAIChat

READ = ToolSpec(
    name="read_file",
    description="Reads a file.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    },
)


class Recorder:
    def __init__(self, *answers: tuple[int, dict[str, Any]]) -> None:
        self._answers = list(answers)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.paths: list[str] = []

    def _next(self, method_path: str, headers: Any, content: bytes) -> tuple[int, dict[str, Any]]:
        self.paths.append(method_path)
        self.headers.append({key.lower(): value for key, value in headers.items()})
        self.requests.append(json.loads(content))
        return self._answers.pop(0)

    def httpx(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, body = self._next(request.url.path, request.headers, request.content)
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)

    def httpx2(self) -> httpx2.MockTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            status, body = self._next(request.url.path, request.headers, request.content)
            return httpx2.Response(status, json=body)

        return httpx2.MockTransport(handle)


def openai_answer(message: dict[str, Any], finish: str = "stop") -> tuple[int, dict[str, Any]]:
    return 200, {
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5},
    }


def claude_answer(content: list[dict[str, Any]], stop: str) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 20, "output_tokens": 7},
    }


async def test_openai_sends_tools_and_reads_a_tool_call() -> None:
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
    }
    recorder = Recorder(
        openai_answer(
            {"role": "assistant", "content": None, "tool_calls": [call], "reasoning_content": "hm"},
            "tool_calls",
        ),
        openai_answer({"role": "assistant", "content": "done"}),
    )
    model = OpenAIChat("https://gw.example/v1", "qwen-4", key="k", transport=recorder.httpx())

    first = await model.complete(
        ChatRequest(system="be brief", messages=(user("look"),), tools=(READ,))
    )

    assert first.stop is Stop.TOOL_CALLS
    assert first.message.tool_calls[0].arguments == {"path": "a.py"}
    assert (first.input_tokens, first.output_tokens) == (12, 5)
    assert recorder.paths == ["/v1/chat/completions"]
    assert recorder.headers[0]["authorization"] == "Bearer k"
    sent = recorder.requests[0]
    assert sent["model"] == "qwen-4"
    assert sent["messages"][0] == {"role": "system", "content": "be brief"}
    assert sent["tools"][0]["function"]["parameters"] == READ.parameters

    result = tool_results([ToolResult(call_id="call_1", content="x = 1")])
    second = await model.complete(
        ChatRequest(
            system="be brief", messages=(user("look"), first.message, result), tools=(READ,)
        )
    )

    assert second.stop is Stop.END
    assert second.message.text == "done"
    replayed = recorder.requests[1]["messages"]
    # The assistant turn goes back as the endpoint sent it, with its extra field.
    assert replayed[2]["reasoning_content"] == "hm"
    assert replayed[2]["tool_calls"] == [call]
    assert replayed[3] == {"role": "tool", "tool_call_id": "call_1", "content": "x = 1"}
    await model.aclose()


async def test_openai_marks_arguments_it_cannot_read() -> None:
    call = {"id": "c", "type": "function", "function": {"name": "read_file", "arguments": "{pa"}}
    recorder = Recorder(openai_answer({"role": "assistant", "tool_calls": [call]}, "tool_calls"))
    model = OpenAIChat("https://gw.example/v1/", "m", transport=recorder.httpx())

    reply = await model.complete(ChatRequest(system="s", messages=(user("u"),), tools=(READ,)))

    assert reply.message.tool_calls[0].error == "the arguments are not JSON"
    assert "authorization" not in recorder.headers[0]
    await model.aclose()


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, {"error": {"message": "bad key"}}, "401: bad key"),
        (200, {"choices": []}, "unreadable answer"),
        (
            200,
            {"choices": [{"message": {"content": "x"}, "finish_reason": "odd"}]},
            "unknown reason",
        ),
    ],
)
async def test_openai_errors_are_model_errors(
    status: int, body: dict[str, Any], expected: str
) -> None:
    model = OpenAIChat("https://gw.example/v1", "m", transport=Recorder((status, body)).httpx())

    with pytest.raises(ModelError, match=expected):
        await model.complete(ChatRequest(system="s", messages=(user("u"),)))
    await model.aclose()


async def test_openai_length_and_filter_are_reported() -> None:
    recorder = Recorder(
        openai_answer({"role": "assistant", "content": "part"}, "length"),
        openai_answer({"role": "assistant", "content": ""}, "content_filter"),
    )
    model = OpenAIChat("https://gw.example/v1", "m", transport=recorder.httpx())
    request = ChatRequest(system="s", messages=(user("u"),))

    assert (await model.complete(request)).stop is Stop.LENGTH
    assert (await model.complete(request)).stop is Stop.REFUSAL
    await model.aclose()


async def test_claude_sends_tools_and_returns_reasoning_blocks_unchanged() -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    tool_use = {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}}
    recorder = Recorder(
        claude_answer([thinking, {"type": "text", "text": "Reading."}, tool_use], "tool_use"),
        claude_answer([{"type": "text", "text": "done"}], "end_turn"),
    )
    model = AnthropicChat("", "claude-opus-5-5", key="sk-test", transport=recorder.httpx2())

    first = await model.complete(
        ChatRequest(system="be brief", messages=(user("look"),), tools=(READ,))
    )

    assert first.stop is Stop.TOOL_CALLS
    assert first.message.text == "Reading."
    assert first.message.tool_calls[0].id == "toolu_1"
    assert first.message.tool_calls[0].arguments == {"path": "a.py"}
    assert recorder.paths == ["/v1/messages"]
    credentials = (recorder.headers[0].get("x-api-key"), recorder.headers[0].get("authorization"))
    assert "sk-test" in credentials or "Bearer sk-test" in credentials
    sent = recorder.requests[0]
    assert sent["model"] == "claude-opus-5-5"
    assert sent["system"] == "be brief"
    assert sent["tools"] == [
        {"name": "read_file", "description": "Reads a file.", "input_schema": READ.parameters}
    ]
    assert "thinking" not in sent
    assert "temperature" not in sent
    assert "tool_choice" not in sent

    result = tool_results([ToolResult(call_id="toolu_1", content="no such file", is_error=True)])
    # The turn crosses a JSON boundary on its way from a runner to the server.
    carried = Message.model_validate_json(first.message.model_dump_json())
    second = await model.complete(
        ChatRequest(system="be brief", messages=(user("look"), carried, result), tools=(READ,))
    )

    assert second.stop is Stop.END
    replayed = recorder.requests[1]["messages"]
    assert replayed[1]["role"] == "assistant"
    assert replayed[1]["content"][0] == thinking
    assert replayed[1]["content"][2] == tool_use
    assert replayed[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "no such file",
                "is_error": True,
            }
        ],
    }
    await model.aclose()


async def test_claude_refusal_and_length_are_reported() -> None:
    recorder = Recorder(
        claude_answer([], "refusal"),
        claude_answer([{"type": "text", "text": "par"}], "max_tokens"),
    )
    model = AnthropicChat("", "claude-opus-5-5", key="k", transport=recorder.httpx2())
    request = ChatRequest(system="s", messages=(user("u"),))

    assert (await model.complete(request)).stop is Stop.REFUSAL
    assert (await model.complete(request)).stop is Stop.LENGTH
    await model.aclose()


async def test_claude_errors_are_model_errors() -> None:
    error = {"type": "error", "error": {"type": "authentication_error", "message": "invalid"}}
    missing = {"type": "error", "error": {"type": "not_found_error", "message": "model: x"}}
    recorder = Recorder((401, error), (404, missing))
    model = AnthropicChat("", "x", key="k", transport=recorder.httpx2())
    request = ChatRequest(system="s", messages=(user("u"),))

    with pytest.raises(ModelError, match="did not accept the key"):
        await model.complete(request)
    with pytest.raises(ModelError, match="does not know model 'x'"):
        await model.complete(request)
    await model.aclose()


def test_a_reply_survives_json() -> None:
    reply = ChatReply(
        message=Message(role=Role.ASSISTANT, text="t", replay=[{"type": "text", "text": "t"}]),
        stop=Stop.END,
    )

    assert ChatReply.model_validate_json(reply.model_dump_json()) == reply


@pytest.mark.parametrize(
    ("api", "base_url", "model", "key", "expected"),
    [
        ("openai", "https://gw/v1", "", "k", "never picks a model"),
        ("openai", "", "m", "k", "needs its address"),
        ("anthropic", "", "claude-opus-5-5", "", "needs a key"),
        ("other", "https://x", "m", "k", "unknown model API"),
    ],
)
def test_factory_refuses_incomplete_endpoints(
    api: str, base_url: str, model: str, key: str, expected: str
) -> None:
    with pytest.raises(ModelError, match=expected):
        build_model(api, base_url, model, key=key)


@pytest.mark.parametrize(
    ("status", "problem"),
    [
        (401, Problem.KEY_REFUSED),
        (403, Problem.KEY_REFUSED),
        (404, Problem.UNKNOWN_MODEL),
        (429, Problem.RATE_LIMITED),
        (500, Problem.ENDPOINT_ERROR),
    ],
)
async def test_the_problem_of_a_refused_request_follows_its_status(
    status: int, problem: Problem
) -> None:
    model = OpenAIChat(
        "https://gw.example/v1", "m", transport=Recorder((status, {"error": "x"})).httpx()
    )

    with pytest.raises(ModelError) as raised:
        await model.complete(ChatRequest(system="s", messages=(user("u"),)))
    await model.aclose()

    assert raised.value.problem is problem
