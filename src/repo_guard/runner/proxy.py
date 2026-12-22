"""The proxy behind the sandbox's Unix socket: registries pass, everything else is refused."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

# The hosts each package manager downloads from. None of them takes uploads, with one
# exception: npm publishes at the address it installs from. That is why install scripts
# of npm packages run after the way out is closed (see ``detect``).
REGISTRIES: dict[str, tuple[str, ...]] = {
    "npm": ("registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com"),
    "pypi": ("pypi.org", "files.pythonhosted.org"),
    "go": ("proxy.golang.org", "sum.golang.org"),
    "crates": ("index.crates.io", "static.crates.io"),
    "maven": ("repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org"),
    "rubygems": ("rubygems.org", "index.rubygems.org"),
    "nuget": ("api.nuget.org",),
    "packagist": ("repo.packagist.org", "packagist.org"),
}


def registry_hosts(names: Iterable[str]) -> tuple[str, ...]:
    """The hosts of these registries; of every registry when none is named."""
    chosen = tuple(names) or tuple(REGISTRIES)
    return tuple(host for name in chosen for host in REGISTRIES[name])


DEFAULT_REGISTRY_HOSTS = registry_hosts(())

MAX_HEAD_BYTES = 16 * 1024
MAX_HELLO_BYTES = 64 * 1024
CONNECT_TIMEOUT = 20.0
HELLO_TIMEOUT = 20.0
ALLOWED_PORTS = {80, 443}
_TLS_HANDSHAKE = 22
_CLIENT_HELLO = 1
_SERVER_NAME = 0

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
    so that a name on the list cannot be pointed at the local network. What travels must
    be meant for the host that was checked: the ``Host`` header is set to it, and the
    name in the TLS greeting has to be it. Otherwise a registry's content network would
    carry a request on to any other of its customers.

    ``local_hosts`` are names, with or without a port, that an operator chose. They may
    be anywhere, and what is sent to them is not looked at.

    ``any_public`` lets every public host through, under the same rules. It keeps the
    local network closed for a program that has to reach hosts nobody can list.
    """

    def __init__(
        self,
        socket_path: Path,
        hosts: Iterable[str] = DEFAULT_REGISTRY_HOSTS,
        local_hosts: Iterable[str] = (),
        resolver: Resolver = system_resolver,
        *,
        any_public: bool = False,
    ) -> None:
        self._path = socket_path
        self._hosts = {host.lower() for host in hosts}
        self._local_hosts = {host.lower() for host in local_hosts}
        self._resolve = resolver
        self._any_public = any_public
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.refused: list[str] = []  # "host:port" of every refused request, in order

    async def start(self) -> None:
        # A socket's path may have about a hundred characters, a runner's work folder more.
        # Named through its open folder, the path is always short.
        folder = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(f"/proc/self/fd/{folder}/{self._path.name}")
        finally:
            os.close(folder)
        self._server = await asyncio.start_unix_server(self._accept, sock=listener)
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
            # A connection that breaks ends; whoever opened it notices.
            with contextlib.suppress(
                OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError
            ):
                await self._serve(reader, writer)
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
        trusted = self._is_local(host, port)
        tunnel = method.upper() == "CONNECT"
        first = b""
        if tunnel:
            # Answered before the way out is opened, to see what the client wants there.
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            if not trusted:
                first = await asyncio.wait_for(_read_hello(reader), HELLO_TIMEOUT)
                if server_name(first) != host.lower().rstrip("."):
                    self.refused.append(f"{host}:{port}")
                    return
        else:
            body = _body_length(header_block)
            if body is None and not trusted:
                return await _answer(writer, 411, "repo-guard: the request needs a length")
            first = _origin_request(method, path, host, port, header_block)
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(address, port), CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError):
            if tunnel:
                return
            return await _answer(writer, 502, f"repo-guard: {host}:{port} did not answer")
        try:
            upstream_writer.write(first)
            await upstream_writer.drain()
            if tunnel or trusted:
                await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
            else:
                # One request per connection: a second one could name another host.
                await _copy(reader, upstream_writer, body or 0)
                await _pipe(upstream_reader, writer)
        finally:
            upstream_writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await upstream_writer.wait_closed()

    def _is_local(self, host: str, port: int) -> bool:
        name = host.lower().rstrip(".")
        return f"{name}:{port}" in self._local_hosts or (
            name in self._local_hosts and port in ALLOWED_PORTS
        )

    async def _permitted_address(self, host: str, port: int) -> str | None:
        """The address to connect to, or None when the request is refused."""
        name = host.lower().rstrip(".")
        local = self._is_local(host, port)
        listed = port in ALLOWED_PORTS and (self._any_public or name in self._hosts)
        if not (local or listed):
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


def _origin_request(method: str, path: str, host: str, port: int, header_block: bytes) -> bytes:
    """The request as the origin server gets it: no proxy headers, the checked host, and
    no further request on the same connection."""
    dropped = (b"proxy-", b"connection:", b"host:")
    kept = [
        line
        for line in header_block.split(b"\r\n")
        if line and not line.lower().startswith(dropped)
    ]
    authority = host if port == 80 else f"{host}:{port}"
    lines = [
        f"{method} {path} HTTP/1.1".encode("latin-1"),
        f"Host: {authority}".encode("latin-1"),
        *kept,
        b"Connection: close",
    ]
    return b"\r\n".join(lines) + b"\r\n\r\n"


def _body_length(header_block: bytes) -> int | None:
    """How long the request's body is; None when the headers do not say it plainly."""
    lengths: list[bytes] = []
    for line in header_block.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"transfer-encoding":
            return None
        if name.strip().lower() == b"content-length":
            lengths.append(value.strip())
    if not lengths:
        return 0
    return int(lengths[0]) if len(lengths) == 1 and lengths[0].isdigit() else None


async def _read_hello(reader: asyncio.StreamReader) -> bytes:
    """The bytes up to the end of the client's TLS greeting, which may span records."""
    data = b""
    message = b""
    while len(data) < MAX_HELLO_BYTES:
        header = await reader.readexactly(5)
        record = await reader.readexactly(int.from_bytes(header[3:5]))
        data += header + record
        if header[0] != _TLS_HANDSHAKE:
            return data
        message += record
        if len(message) >= 4 and len(message) >= 4 + int.from_bytes(message[1:4]):
            return data
    return data


def server_name(hello: bytes) -> str:
    """The host a TLS greeting asks for (RFC 6066), or "" when it names none."""
    message = b""
    position = 0
    while position + 5 <= len(hello) and hello[position] == _TLS_HANDSHAKE:
        length = int.from_bytes(hello[position + 3 : position + 5])
        message += hello[position + 5 : position + 5 + length]
        position += 5 + length
    if len(message) < 39 or message[0] != _CLIENT_HELLO:
        return ""
    position = 38  # type, length, version and random
    try:
        position += 1 + message[position]  # session
        position += 2 + int.from_bytes(message[position : position + 2])  # cipher suites
        position += 1 + message[position]  # compression
        position += 2  # length of all extensions
        while position + 4 <= len(message):
            kind = int.from_bytes(message[position : position + 2])
            length = int.from_bytes(message[position + 2 : position + 4])
            body = message[position + 4 : position + 4 + length]
            if kind == _SERVER_NAME and len(body) > 5 and body[2] == 0:
                size = int.from_bytes(body[3:5])
                if len(body) != length or 5 + size > length:
                    return ""
                return body[5 : 5 + size].decode("ascii", errors="replace").lower().rstrip(".")
            position += 4 + length
    except IndexError:
        return ""
    return ""


async def _answer(writer: asyncio.StreamWriter, status: int, text: str) -> None:
    body = (text + "\n").encode()
    writer.write(
        f"HTTP/1.1 {status} {text}\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1")
        + body
    )
    await writer.drain()


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, length: int) -> None:
    while length > 0:
        data = await reader.read(min(length, 65536))
        if not data:
            return
        length -= len(data)
        writer.write(data)
        await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    # Either side may hang up at any time; that ends the copy, not the proxy.
    with contextlib.suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    with contextlib.suppress(OSError):
        if writer.can_write_eof():
            writer.write_eof()
