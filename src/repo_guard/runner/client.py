"""A runner's line to the server."""

from __future__ import annotations

import ssl

import httpx

from repo_guard import __version__
from repo_guard.ai.chat import ChatReply, ChatRequest, ModelError
from repo_guard.wire import Completion, Order

MODEL_SECONDS = 900.0


class ServerError(Exception):
    """The server could not be reached or refused the runner."""


class ServerClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        verify: ssl.SSLContext | bool = True
        if ca_pem:
            verify = ssl.create_default_context(cadata=ca_pem)
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/runner/v1/",
            headers={"Authorization": f"Bearer {token}", "User-Agent": f"repo-guard/{__version__}"},
            verify=verify,
            transport=transport,
            timeout=httpx.Timeout(60.0, connect=10.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: object, *, seconds: float = 60.0) -> httpx.Response:
        try:
            response = await self._client.post(path, json=body, timeout=seconds)
        except httpx.HTTPError as error:
            raise ServerError(f"the server did not answer: {error}") from error
        if response.status_code == httpx.codes.UNAUTHORIZED:
            raise ServerError("the server does not accept this runner's token")
        return response

    async def claim(self) -> Order | None:
        response = await self._post("claim", {"version": __version__})
        if response.status_code == httpx.codes.NO_CONTENT:
            return None
        if response.status_code != httpx.codes.OK:
            raise ServerError(f"the server answered {response.status_code} to a claim")
        return Order.model_validate(response.json())

    async def log(self, job_id: int, text: str) -> None:
        """Sends log lines; an empty text only tells the server the job is alive."""
        await self._post(f"jobs/{job_id}/log", {"text": text})

    async def complete(self, job_id: int, completion: Completion) -> None:
        response = await self._post(f"jobs/{job_id}/complete", completion.model_dump(mode="json"))
        if response.status_code not in (httpx.codes.NO_CONTENT, httpx.codes.CONFLICT):
            raise ServerError(f"the server answered {response.status_code} to a result")

    def model(self, job_id: int) -> ProxyModel:
        return ProxyModel(self, job_id)


class ProxyModel:
    """The model of an agent job. The server asks it; the runner never sees a key."""

    def __init__(self, client: ServerClient, job_id: int) -> None:
        self._client = client
        self._job_id = job_id

    async def complete(self, request: ChatRequest) -> ChatReply:
        try:
            response = await self._client._post(
                f"jobs/{self._job_id}/model", request.model_dump(mode="json"), seconds=MODEL_SECONDS
            )
        except ServerError as error:
            raise ModelError(str(error)) from error
        if response.status_code != httpx.codes.OK:
            try:
                detail = str(response.json().get("detail", ""))
            except ValueError:
                detail = response.text[:300]
            raise ModelError(detail or f"the server answered {response.status_code}")
        return ChatReply.model_validate(response.json())

    async def aclose(self) -> None:
        return None
