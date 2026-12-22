"""What the place repo-guard runs in provides: a vulnerability service and a model.

OpsTend gives an application that asks for them the address, a key of its own and the
authority to trust, as environment variables (``OPSTEND_<SLOT>_URL``, ``_TOKEN``,
``_CA_FILE``). They are read at every start, so a service that moved is followed. What an
operator sets in the web app wins over them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Service:
    url: str
    key: str = ""
    ca_pem: str = ""


@dataclass(frozen=True)
class Surroundings:
    vulnerabilities: Service | None = None
    model: Service | None = None
    model_id: str = ""  # empty: the first model the service lists


def read_surroundings(environment: Mapping[str, str]) -> Surroundings:
    return Surroundings(
        vulnerabilities=_service(environment, "VULNERABILITY_DATA"),
        model=_service(environment, "AI_MODEL", "/v1"),
        model_id=environment.get("REPO_GUARD_MODEL", "").strip(),
    )


def _service(environment: Mapping[str, str], slot: str, suffix: str = "") -> Service | None:
    url = environment.get(f"OPSTEND_{slot}_URL", "").strip().rstrip("/")
    if not url:
        return None
    ca_file = environment.get(f"OPSTEND_{slot}_CA_FILE", "").strip()
    return Service(
        url=url if url.endswith(suffix) else url + suffix,
        key=environment.get(f"OPSTEND_{slot}_TOKEN", "").strip(),
        ca_pem=Path(ca_file).read_text() if ca_file else "",
    )
