"""A stand-in for an HTTP API: canned answers by method and path."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


@dataclass
class FakeHttp:
    routes: dict[tuple[str, str], Answer] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def on(
        self, method: str, path: str, body: Any = None, status: int = 200, **kwargs: Any
    ) -> None:
        """Answers ``method path`` with JSON, or with text when the body is a string.

        A path with a query matches only that query; one without matches any.
        """
        if isinstance(body, str):
            self.routes[(method, path)] = httpx.Response(status, text=body, **kwargs)
        else:
            self.routes[(method, path)] = httpx.Response(status, json=body, **kwargs)

    def on_list(self, path: str, items: list[Any], page_size: int = 50) -> None:
        """A list in pages by ``?page=``, empty past its end, as Forgejo answers."""

        def answer(request: httpx.Request) -> httpx.Response:
            start = (int(request.url.params.get("page", "1")) - 1) * page_size
            return httpx.Response(200, json=items[start : start + page_size])

        self.on_call("GET", path, answer)

    def on_call(
        self, method: str, path: str, answer: Callable[[httpx.Request], httpx.Response]
    ) -> None:
        self.routes[(method, path)] = answer

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            with_query = request.url.raw_path.decode()
            for key in ((request.method, with_query), (request.method, _raw_path(request))):
                if key in self.routes:
                    answer = self.routes[key]
                    return answer(request) if callable(answer) else answer
            return httpx.Response(404, json={"message": f"no route {request.method} {with_query}"})

        return httpx.MockTransport(handle)

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and _raw_path(r) == path]

    def sent_json(self, method: str, path: str) -> Any:
        """The JSON body of the last request to this path."""
        return json.loads(self.sent(method, path)[-1].content)


def _raw_path(request: httpx.Request) -> str:
    """The path as sent, so that an encoded slash stays encoded."""
    return request.url.raw_path.decode().split("?", 1)[0]
