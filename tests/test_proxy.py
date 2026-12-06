import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from repo_guard.runner.proxy import AllowlistProxy, Resolver, is_public


class Origin:
    """A local HTTP server that stands in for a registry."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = await reader.read(4096)
        self.requests.append(data)
        if data.startswith(b"GET"):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        else:
            writer.write(b"pong:" + data)
        await writer.drain()
        writer.close()


@pytest.fixture
async def origin() -> AsyncIterator[Origin]:
    server = Origin()
    await server.start()
    yield server
    await server.stop()


async def ask(socket_path: Path, request: bytes, then: bytes = b"") -> bytes:
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    writer.write(request)
    await writer.drain()
    if then:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(then)
        await writer.drain()
    answer = await asyncio.wait_for(reader.read(65536), 5)
    writer.close()
    await writer.wait_closed()
    return answer


def resolver_to(address: str) -> Resolver:
    async def resolve(host: str, port: int) -> list[str]:
        return [address]

    return resolve


@pytest.fixture
def socket_path(tmp_path: Path) -> Path:
    return tmp_path / "proxy.sock"


async def test_a_host_off_the_list_is_refused_and_recorded(socket_path: Path) -> None:
    proxy = AllowlistProxy(socket_path, hosts=["registry.npmjs.org"])
    await proxy.start()
    answer = await ask(
        socket_path, b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example\r\n\r\n"
    )
    await proxy.stop()
    assert answer.startswith(b"HTTP/1.1 403")
    assert b"evil.example:443 is not on the list" in answer
    assert proxy.refused == ["evil.example:443"]


async def test_a_listed_name_that_resolves_to_a_private_address_is_refused(
    socket_path: Path,
) -> None:
    proxy = AllowlistProxy(
        socket_path, hosts=["registry.npmjs.org"], resolver=resolver_to("192.168.1.10")
    )
    await proxy.start()
    answer = await ask(socket_path, b"CONNECT registry.npmjs.org:443 HTTP/1.1\r\n\r\n")
    await proxy.stop()
    assert answer.startswith(b"HTTP/1.1 403")
    assert proxy.refused == ["registry.npmjs.org:443"]


async def test_another_port_is_refused(socket_path: Path) -> None:
    proxy = AllowlistProxy(
        socket_path, hosts=["registry.npmjs.org"], resolver=resolver_to("1.1.1.1")
    )
    await proxy.start()
    answer = await ask(socket_path, b"CONNECT registry.npmjs.org:22 HTTP/1.1\r\n\r\n")
    await proxy.stop()
    assert answer.startswith(b"HTTP/1.1 403")


async def test_a_host_the_operator_added_may_be_local(
    socket_path: Path, origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo_guard.runner.proxy.ALLOWED_PORTS", {origin.port})
    proxy = AllowlistProxy(
        socket_path, hosts=[], local_hosts=["nexus.internal"], resolver=resolver_to("127.0.0.1")
    )
    await proxy.start()
    answer = await ask(
        socket_path, f"CONNECT nexus.internal:{origin.port} HTTP/1.1\r\n\r\n".encode(), then=b"ping"
    )
    await proxy.stop()
    assert answer == b"pong:ping"
    assert proxy.refused == []


async def test_plain_http_is_passed_on_without_proxy_headers(
    socket_path: Path, origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo_guard.runner.proxy.ALLOWED_PORTS", {origin.port})
    proxy = AllowlistProxy(
        socket_path, hosts=[], local_hosts=["mirror.internal"], resolver=resolver_to("127.0.0.1")
    )
    await proxy.start()
    request = (
        f"GET http://mirror.internal:{origin.port}/simple/x/ HTTP/1.1\r\n"
        f"Host: mirror.internal:{origin.port}\r\nProxy-Authorization: Basic eA==\r\n\r\n"
    )
    answer = await ask(socket_path, request.encode())
    await proxy.stop()
    assert answer.endswith(b"ok")
    [seen] = origin.requests
    assert seen.startswith(b"GET /simple/x/ HTTP/1.1\r\n")
    assert b"Proxy-Authorization" not in seen


async def test_after_stop_nothing_gets_out(socket_path: Path) -> None:
    proxy = AllowlistProxy(socket_path, hosts=["registry.npmjs.org"])
    await proxy.start()
    await proxy.stop()
    assert not socket_path.exists()
    with pytest.raises(FileNotFoundError):
        await asyncio.open_unix_connection(str(socket_path))


async def test_garbage_is_answered_with_an_error(socket_path: Path) -> None:
    proxy = AllowlistProxy(socket_path)
    await proxy.start()
    answer = await ask(socket_path, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    await proxy.stop()
    assert answer.startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("address", ["10.0.0.1", "127.0.0.1", "169.254.169.254", "::1", "fd00::1"])
def test_private_addresses(address: str) -> None:
    assert not is_public(address)


def test_public_address() -> None:
    assert is_public("104.16.0.35")
