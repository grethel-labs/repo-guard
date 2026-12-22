"""The code that makes the first account: whoever reaches a new server cannot take it."""

from __future__ import annotations

import hmac
import secrets
from pathlib import Path

from repo_guard.secretbox import write_private

SETUP_CODE_FILE = "setup-code"


class SetupCode:
    """A code in the data directory. It exists until the first account is made."""

    def __init__(self, data: Path) -> None:
        self.path = data / SETUP_CODE_FILE

    def ensure(self) -> None:
        if not self.path.is_file():
            write_private(self.path, "-".join(secrets.token_hex(3) for _ in range(4)) + "\n")

    def matches(self, given: str) -> bool:
        if not self.path.is_file():
            return False
        return hmac.compare_digest(self.path.read_text().strip().encode(), given.strip().encode())

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)
