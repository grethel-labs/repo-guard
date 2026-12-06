"""The loop every agent runs in: ask the model, run the tools it calls, repeat."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from repo_guard.ai.chat import (
    ChatModel,
    ChatRequest,
    Message,
    ModelError,
    Stop,
    ToolCall,
    ToolResult,
    ToolSpec,
    tool_results,
    user,
)

MAX_RESULT_CHARS = 60_000
_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


class ToolError(Exception):
    """A tool refused a call. The text goes back to the model."""


@dataclass(frozen=True)
class AgentTool:
    spec: ToolSpec
    run: Callable[[dict[str, Any]], Awaitable[str]]
    ends_run: bool = False  # the result of this tool is the result of the agent


@dataclass(frozen=True)
class AgentRun:
    summary: str  # the model's last words, or the result of the tool that ended the run
    steps: int
    finished: bool  # False: the step limit ended the run


OnEvent = Callable[[str], None]


async def run_agent(
    model: ChatModel,
    *,
    system: str,
    task: str,
    tools: Sequence[AgentTool],
    max_steps: int = 40,
    on_event: OnEvent | None = None,
) -> AgentRun:
    """Runs until the model answers without a tool call or a tool ends the run.

    Raises ``ModelError`` when the model refuses or its answer is cut off: a
    half-finished answer is never treated as a result.
    """
    by_name = {tool.spec.name: tool for tool in tools}
    specs = tuple(tool.spec for tool in tools)
    messages: list[Message] = [user(task)]
    for step in range(1, max_steps + 1):
        reply = await model.complete(
            ChatRequest(system=system, messages=tuple(messages), tools=specs)
        )
        if reply.stop is Stop.REFUSAL:
            raise ModelError("the model refused the request")
        if reply.stop is Stop.LENGTH:
            raise ModelError("the model's answer was cut off at the output limit")
        messages.append(reply.message)
        if not reply.message.tool_calls:
            return AgentRun(reply.message.text.strip(), step, finished=True)
        results: list[ToolResult] = []
        for call in reply.message.tool_calls:
            result = await _run(by_name.get(call.name), call)
            if on_event:
                on_event(f"{call.name}({_brief(call.arguments)}) -> {_first_line(result)}")
            tool = by_name.get(call.name)
            if tool and tool.ends_run and not result.is_error:
                return AgentRun(result.content, step, finished=True)
            results.append(result)
        messages.append(tool_results(results))
    return AgentRun("", max_steps, finished=False)


async def _run(tool: AgentTool | None, call: ToolCall) -> ToolResult:
    if tool is None:
        return ToolResult(call_id=call.id, content=f"There is no tool {call.name}.", is_error=True)
    problem = call.error or argument_problem(tool.spec.parameters, call.arguments)
    if problem:
        return ToolResult(call_id=call.id, content=f"Call refused: {problem}.", is_error=True)
    try:
        content = await tool.run(call.arguments)
    except ToolError as error:
        return ToolResult(call_id=call.id, content=str(error), is_error=True)
    if len(content) > MAX_RESULT_CHARS:
        content = content[:MAX_RESULT_CHARS] + "\n[cut: the result is longer than this]"
    return ToolResult(call_id=call.id, content=content)


def argument_problem(schema: dict[str, Any], arguments: dict[str, Any]) -> str:
    """Checks names, required arguments and plain types; returns the first problem."""
    properties: dict[str, Any] = schema.get("properties", {})
    for name in schema.get("required", ()):
        if name not in arguments:
            return f"argument {name} is missing"
    for name, value in arguments.items():
        if name not in properties:
            return f"argument {name} is not known"
        expected = _JSON_TYPES.get(properties[name].get("type", ""))
        wrong_bool = isinstance(value, bool) and properties[name].get("type") == "integer"
        if expected and (not isinstance(value, expected) or wrong_bool):
            return f"argument {name} must be of type {properties[name]['type']}"
        allowed = properties[name].get("enum")
        if allowed and value not in allowed:
            return f"argument {name} must be one of {', '.join(map(str, allowed))}"
    return ""


def _brief(arguments: dict[str, Any]) -> str:
    parts = []
    for name, value in arguments.items():
        text = str(value).replace("\n", " ")
        parts.append(f"{name}={text[:60]}{'...' if len(text) > 60 else ''}")
    return ", ".join(parts)


def _first_line(result: ToolResult) -> str:
    line = result.content.strip().splitlines()[0] if result.content.strip() else ""
    return ("refused: " if result.is_error else "") + line[:120]
