"""The proxy behind the sandbox's Unix socket: registries pass, everything else is refused."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

# Hosts a sandbox may reach while dependencies are installed. A repository can add more.
DEFAULT_REGISTRY_HOSTS = (
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "pypi.org",
    "files.pythonhosted.org",
    "proxy.golang.org",
    "sum.golang.org",
    "crates.io",
    "index.crates.io",
    "static.crates.io",
    "repo.maven.apache.org",
    "repo1.maven.org",
    "plugins.gradle.org",
    "rubygems.org",
    "index.rubygems.org",
    "api.nuget.org",
    "repo.packagist.org",
    "packagist.org",
)

MAX_HEAD_BYTES = 16 * 1024
CONNECT_TIMEOUT = 20.0
ALLOWED_PORTS = {80, 443}

Resolver = Callable[[str, int], Awaitable[list[str]]]


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def is_public(address: str) -> bool:
    return ipaddress.ip_address(address).is_global


class AllowlistProxy:
    """An HTTP proxy (CONNECT and plain HTTP) on a Unix socket.

    ``hosts`` are the default registries: their names must resolve to public addresses,
    so that a name on the list cannot be pointed at the local network. ``local_hosts``
    are names an operator added for a repository; they may be anywhere.
    """

    def __init__(
        self,
        socket_path: Path,
        hosts: Iterable[str] = DEFAULT_REGISTRY_HOSTS,
        local_hosts: Iterable[str] = (),
        resolver: Resolver = system_resolver,
    ) -> None:
        self._path = socket_path
        self._hosts = {host.lower() for host in hosts}
        self._local_hosts = {host.lower() for host in local_hosts}
        self._resolve = resolver
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.refused: list[str] = []  # "host:port" of every refused request, in order

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._accept, path=str(self._path))
        self._path.chmod(0o666)  # the sandbox's user is not the runner's

    async def stop(self) -> None:
        """Closes the way out: no new connections, and the open ones end."""
        if self._server is None:
            return
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()
        self._server = None
        self._path.unlink(missing_ok=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        if len(head) > MAX_HEAD_BYTES:
            return await _answer(writer, 431, "the request head is too large")
        request_line, _, header_block = head.partition(b"\r\n")
        parts = request_line.decode("latin-1").split(" ")
        if len(parts) != 3:
            return await _answer(writer, 400, "not an HTTP request")
        method, target, _version = parts
        if method.upper() == "CONNECT":
            host, port = _split_host_port(target, 443)
            path = ""
        elif target.lower().startswith("http://"):
            authority, _, rest = target[7:].partition("/")
            host, port = _split_host_port(authority, 80)
            path = "/" + rest
        else:
            return await _answer(writer, 400, "this proxy takes CONNECT and http:// requests")

        address = await self._permitted_address(host, port)
        if address is None:
            self.refused.append(f"{host}:{port}")
            return await _answer(writer, 403, f"repo-guard: {host}:{port} is not on the list")
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(address, port), CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError):
            return await _answer(writer, 502, f"repo-guard: {host}:{port} did not answer")
        try:
            if method.upper() == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                upstream_writer.write(_origin_request(method, path, header_block))
                await upstream_writer.drain()
            await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
        finally:
            upstream_writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await upstream_writer.wait_closed()

    async def _permitted_address(self, host: str, port: int) -> str | None:
        """The address to connect to, or None when the request is refused."""
        name = host.lower().rstrip(".")
        local = name in self._local_hosts
        if port not in ALLOWED_PORTS or not (local or name in self._hosts):
            return None
        try:
            addresses = await self._resolve(name, port)
        except OSError:
            return None
        if not addresses:
            return None
        if not local and not all(is_public(address) for address in addresses):
            return None
        return addresses[0]


def _split_host_port(authority: str, default_port: int) -> tuple[str, int]:
    host, _, port = authority.rpartition(":")
    if not host or not port.isdigit():
        return authority.strip("[]"), default_port
    return host.strip("[]"), int(port)


def _origin_request(method: str, path: str, header_block: bytes) -> bytes:
    """The request as the origin server gets it: no proxy headers, one request only."""
    kept = [
        line
        for line in header_block.split(b"\r\n")
        if line and not line.lower().startswith((b"proxy-", b"connection:"))
    ]
    lines = [f"{method} {path} HTTP/1.1".encode("latin-1"), *kept, b"Connection: close"]
    return b"\r\n".join(lines) + b"\r\n\r\n"


async def _answer(writer: asyncio.StreamWriter, status: int, text: str) -> None:
    body = (text + "\n").encode()
    writer.write(
        f"HTTP/1.1 {status} {text}\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1")
        + body
    )
    await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(ConnectionError, OSError):
            if writer.can_write_eof():
                writer.write_eof()
