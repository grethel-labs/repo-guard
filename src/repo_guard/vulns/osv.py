"""Asking an OSV-compatible API which known vulnerabilities affect a list of packages."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import Iterable
from typing import Any, Protocol

import httpx

from repo_guard.domain import Finding, Package

BATCH_SIZE = 500
MAX_PAGES = 20
DETAIL_CONCURRENCY = 8
PUBLIC_OSV = "https://api.osv.dev"


class OsvError(Exception):
    """The vulnerability source did not answer as the OSV API does."""


class VulnerabilitySource(Protocol):
    async def findings(self, packages: Iterable[Package]) -> list[Finding]: ...

    async def aclose(self) -> None: ...


class OsvClient:
    def __init__(
        self,
        base_url: str = PUBLIC_OSV,
        key: str = "",
        ca_pem: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        verify: ssl.SSLContext | bool = True
        if ca_pem:
            verify = ssl.create_default_context(cadata=ca_pem)
        headers = {"User-Agent": "repo-guard"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(60.0),
            verify=verify,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def findings(self, packages: Iterable[Package]) -> list[Finding]:
        """One finding per vulnerability and package occurrence."""
        occurrences: dict[tuple[str, str, str], list[Package]] = {}
        for package in packages:
            key = (package.ecosystem, package.name, package.version)
            occurrences.setdefault(key, []).append(package)
        keys = list(occurrences)
        ids_by_key: dict[tuple[str, str, str], list[str]] = {}
        for start in range(0, len(keys), BATCH_SIZE):
            batch = keys[start : start + BATCH_SIZE]
            for key, ids in zip(batch, await self._query_batch(batch), strict=True):
                if ids:
                    ids_by_key[key] = ids
        records = await self._records({i for ids in ids_by_key.values() for i in ids})
        return [
            _finding(records[vuln_id], package)
            for key, ids in ids_by_key.items()
            for vuln_id in ids
            for package in occurrences[key]
        ]

    async def _query_batch(self, keys: list[tuple[str, str, str]]) -> list[list[str]]:
        """Vulnerability ids per query, following the page token of each query."""
        ids: list[list[str]] = [[] for _ in keys]
        pending: dict[int, str] = dict.fromkeys(range(len(keys)), "")
        for _ in range(MAX_PAGES):
            if not pending:
                return ids
            order = list(pending)
            queries = []
            for index in order:
                ecosystem, name, version = keys[index]
                query: dict[str, Any] = {
                    "package": {"ecosystem": ecosystem, "name": name},
                    "version": version,
                }
                if pending[index]:
                    query["page_token"] = pending[index]
                queries.append(query)
            answer = await self._post("/v1/querybatch", {"queries": queries})
            results = answer.get("results")
            if not isinstance(results, list) or len(results) != len(order):
                raise OsvError("the answer to /v1/querybatch does not match the queries")
            pending = {}
            for index, result in zip(order, results, strict=True):
                ids[index].extend(v["id"] for v in (result or {}).get("vulns") or [])
                token = (result or {}).get("next_page_token")
                if token:
                    pending[index] = token
        raise OsvError("/v1/querybatch kept returning page tokens")

    async def _records(self, ids: set[str]) -> dict[str, dict[str, Any]]:
        gate = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def fetch(vuln_id: str) -> tuple[str, dict[str, Any]]:
            async with gate:
                return vuln_id, await self._get(f"/v1/vulns/{vuln_id}")

        return dict(await asyncio.gather(*(fetch(vuln_id) for vuln_id in sorted(ids))))

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", path, json=body)

    async def _get(self, path: str) -> dict[str, Any]:
        return await self._send("GET", path)

    async def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise OsvError(f"{type(error).__name__}: {error}") from error
        if response.status_code != 200:
            raise OsvError(f"{method} {path}: {response.status_code} {response.text[:200]}")
        body = response.json()
        if not isinstance(body, dict):
            raise OsvError(f"{method} {path}: the answer is not an object")
        return body


def _finding(record: dict[str, Any], package: Package) -> Finding:
    return Finding(
        vuln_id=record["id"],
        package=package,
        summary=record.get("summary") or (record.get("details") or "")[:200],
        aliases=tuple(record.get("aliases") or ()),
        severity=_severity(record),
        fixed_versions=_fixed_versions(record, package),
        url=_url(record),
    )


def _severity(record: dict[str, Any]) -> str:
    """The newest CVSS vector given, else the database's own word (such as "HIGH")."""
    vectors = {item.get("type"): item.get("score") for item in record.get("severity") or []}
    for kind in ("CVSS_V4", "CVSS_V3", "CVSS_V2"):
        if vectors.get(kind):
            return str(vectors[kind])
    return str((record.get("database_specific") or {}).get("severity") or "")


def _fixed_versions(record: dict[str, Any], package: Package) -> tuple[str, ...]:
    fixed: list[str] = []
    for affected in record.get("affected") or []:
        described = affected.get("package") or {}
        if described.get("ecosystem") != package.ecosystem:
            continue
        if described.get("name") != package.name:
            continue
        for version_range in affected.get("ranges") or []:
            if version_range.get("type") == "GIT":
                continue
            fixed.extend(e["fixed"] for e in version_range.get("events") or [] if "fixed" in e)
    return tuple(dict.fromkeys(fixed))


def _url(record: dict[str, Any]) -> str:
    for reference in record.get("references") or []:
        if reference.get("type") == "ADVISORY" and reference.get("url"):
            return str(reference["url"])
    return f"https://osv.dev/vulnerability/{record['id']}"
