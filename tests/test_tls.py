"""The server's own certificate, checked the way a runner checks it."""

from __future__ import annotations

import socket
import ssl
import threading
from pathlib import Path

from cryptography import x509

from fakes import FakeClock
from repo_guard.server.tls import ensure_certificate


def _handshake(certificate: Path, key: Path, ca: Path, name: str) -> str:
    """Opens one TLS connection to a local server and returns the protocol version."""
    served = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    served.minimum_version = ssl.TLSVersion.TLSv1_2
    served.load_cert_chain(certificate, key)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve() -> None:
        connection, _ = listener.accept()
        try:
            with served.wrap_socket(connection, server_side=True) as secure:
                secure.recv(1)
        except OSError:
            pass  # the client's refusal is what the test reports

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    # The default context is the strict one that httpx uses in the runner.
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=5) as plain,
            context.wrap_socket(plain, server_hostname=name) as secure,
        ):
            version = secure.version() or ""
            secure.send(b"x")
    finally:
        thread.join(timeout=5)
        listener.close()
    return version


def test_a_strict_client_accepts_the_certificate(tmp_path: Path) -> None:
    certificate, key, ca = ensure_certificate(tmp_path, ("guard.example",))

    assert _handshake(certificate, key, ca, "localhost").startswith("TLSv1.")
    assert _handshake(certificate, key, ca, "guard.example").startswith("TLSv1.")


def test_the_keys_are_private_and_a_second_start_keeps_everything(tmp_path: Path) -> None:
    certificate, key, ca = ensure_certificate(tmp_path, ())
    before = (certificate.read_bytes(), ca.read_bytes())

    ensure_certificate(tmp_path, ())

    assert (certificate.read_bytes(), ca.read_bytes()) == before
    assert key.stat().st_mode & 0o077 == 0
    assert (tmp_path / "ca.key").stat().st_mode & 0o077 == 0


def test_new_names_and_a_near_end_make_a_new_certificate(tmp_path: Path) -> None:
    clock = FakeClock()
    certificate, _, ca = ensure_certificate(tmp_path, (), clock)
    first = x509.load_pem_x509_certificate(certificate.read_bytes()).serial_number
    authority = ca.read_bytes()

    ensure_certificate(tmp_path, ("guard.example",), clock)
    second = x509.load_pem_x509_certificate(certificate.read_bytes()).serial_number
    clock.advance(days=380)
    ensure_certificate(tmp_path, ("guard.example",), clock)
    third = x509.load_pem_x509_certificate(certificate.read_bytes()).serial_number

    assert len({first, second, third}) == 3
    assert ca.read_bytes() == authority
