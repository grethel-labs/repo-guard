"""Encryption of stored secrets and hashing of tokens."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_BYTES = 12
_KEY_BYTES = 32


class SecretError(Exception):
    """A stored secret could not be opened with this key."""


def write_private(path: Path, text: str, *, replace: bool = True) -> None:
    """Writes a file only its owner can read, whole or not at all.

    A full disk or a crash in between leaves the file as it was, never half a key.
    """
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # mode 0600
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            temporary.replace(path)
        else:
            os.link(temporary, path)  # refuses when somebody else was faster
    finally:
        temporary.unlink(missing_ok=True)


class SecretBox:
    """Seals short secrets with AES-256-GCM. The context binds a secret to its place."""

    def __init__(self, key: bytes) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError("the key must be 32 bytes")
        self._aead = AESGCM(key)

    @classmethod
    def from_file(cls, path: Path) -> SecretBox:
        """Reads the key file, creating it (mode 0600) at the first start."""
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            key_text = base64.b64encode(secrets.token_bytes(_KEY_BYTES)).decode() + "\n"
            write_private(path, key_text, replace=False)
        try:
            key = base64.b64decode(path.read_bytes().strip(), validate=True)
        except ValueError as error:
            raise SecretError(f"{path} does not hold a base64 key") from error
        if len(key) != _KEY_BYTES:
            raise SecretError(f"{path} does not hold a 32-byte key")
        return cls(key)

    def seal(self, plaintext: str, context: str) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._aead.encrypt(nonce, plaintext.encode(), context.encode())

    def open(self, sealed: bytes, context: str) -> str:
        nonce, ciphertext = sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:]
        try:
            return self._aead.decrypt(nonce, ciphertext, context.encode()).decode()
        except InvalidTag as error:
            raise SecretError("the secret does not open with this key and context") from error


def new_token(prefix: str) -> str:
    """A random token with a prefix that says what it is for, such as ``rgr_``."""
    return prefix + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    """Tokens are random and long, so one SHA-256 is enough to store them safely."""
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26)
    return f"scrypt$15$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, log_n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        computed = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt),
            n=2 ** int(log_n),
            r=int(r),
            p=int(p),
            maxmem=2**26,
        )
    except ValueError:
        return False
    return secrets.compare_digest(computed.hex(), digest)
