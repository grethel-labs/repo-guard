"""A stand-in for a language model, for end-to-end runs without a real one.

It speaks the Chat Completions API and plays fixed parts: as a reviewer it approves,
as a tester it writes one small test and runs the checks. It shows that requests,
tools, commits and verdicts travel the whole way; it says nothing about how well a
real model does the work.

usage: stand_in_model.py [port [address]]
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TEST_PATH = "test/stand-in.test.js"
TEST_FILE = """const test = require("node:test");
const assert = require("node:assert");
const _ = require("lodash");

test("pick keeps only the named keys", () => {
  assert.deepStrictEqual(_.pick({ a: 1, b: 2 }, ["a"]), { a: 1 });
});
"""


def answer(body: dict[str, Any]) -> dict[str, Any]:
    """The next assistant message for a request."""
    tools = {tool["function"]["name"] for tool in body.get("tools") or []}
    done = sum(1 for message in body.get("messages", []) if message.get("role") == "tool")
    if "verdict" in tools:
        return _call(
            "verdict",
            {
                "decision": "approve",
                "summary": "Stand-in reviewer: approves every change it is shown.",
                "findings": [],
            },
        )
    if "write_file" in tools:
        if done == 0:
            return _call("write_file", {"path": TEST_PATH, "content": TEST_FILE})
        if done == 1 and "run_checks" in tools:
            return _call("run_checks", {})
        return {"role": "assistant", "content": f"Added {TEST_PATH}."}
    return {"role": "assistant", "content": "The stand-in model answers."}


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return {"role": "assistant", "content": None, "tool_calls": [call]}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            self.send_error(400)
            return
        if not self.path.endswith("/chat/completions") or not isinstance(body, dict):
            self.send_error(404)
            return
        message = answer(body)
        reply = {
            "id": "stand-in",
            "object": "chat.completion",
            "model": body.get("model", ""),
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        sys.stderr.write(f"stand-in model: {self.requestline} {code}\n")


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8090
    host = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
