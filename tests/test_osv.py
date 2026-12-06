import json
from collections.abc import AsyncIterator

import httpx
import pytest

from fake_http import FakeHttp
from repo_guard.domain import Package
from repo_guard.vulns.ecosystems import ecosystem_for, package_from_purl
from repo_guard.vulns.osv import OsvClient, OsvError
from repo_guard.vulns.sbom import packages_from_cyclonedx

LODASH = Package("npm", "lodash", "4.17.20", "npm", "package.json", "dependencies")
RECORD = {
    "id": "GHSA-35jh-r3h4-6jhm",
    "summary": "Command Injection in lodash",
    "aliases": ["CVE-2021-23337"],
    "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H"}],
    "affected": [
        {
            "package": {"ecosystem": "npm", "name": "lodash"},
            "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}],
        },
        {
            "package": {"ecosystem": "npm", "name": "lodash-es"},
            "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "9.9.9"}]}],
        },
    ],
    "references": [
        {"type": "WEB", "url": "https://example.org/x"},
        {"type": "ADVISORY", "url": "https://github.com/advisories/GHSA-35jh-r3h4-6jhm"},
    ],
}


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp()


@pytest.fixture
async def osv(http: FakeHttp) -> AsyncIterator[OsvClient]:
    client = OsvClient("https://advisories.example", key="k3y", transport=http.transport())
    yield client
    await client.aclose()


async def test_findings_carry_what_the_record_says(http: FakeHttp, osv: OsvClient) -> None:
    http.on("POST", "/v1/querybatch", {"results": [{"vulns": [{"id": RECORD["id"]}]}, {}]})
    http.on("GET", f"/v1/vulns/{RECORD['id']}", RECORD)
    clean = Package("npm", "left-pad", "1.3.0")
    [finding] = await osv.findings([LODASH, clean])
    assert finding.vuln_id == "GHSA-35jh-r3h4-6jhm"
    assert finding.package == LODASH
    assert finding.aliases == ("CVE-2021-23337",)
    assert finding.severity.startswith("CVSS:3.1/")
    assert finding.fixed_versions == ("4.17.21",)
    assert finding.url == "https://github.com/advisories/GHSA-35jh-r3h4-6jhm"
    sent = http.sent_json("POST", "/v1/querybatch")
    assert sent["queries"][0] == {
        "package": {"ecosystem": "npm", "name": "lodash"},
        "version": "4.17.20",
    }
    assert http.requests[0].headers["authorization"] == "Bearer k3y"


async def test_page_tokens_are_followed_per_query(http: FakeHttp, osv: OsvClient) -> None:
    calls: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200, json={"results": [{"vulns": [{"id": "A"}], "next_page_token": "t1"}, {}]}
            )
        assert body["queries"] == [
            {
                "package": {"ecosystem": "npm", "name": "lodash"},
                "version": "4.17.20",
                "page_token": "t1",
            }
        ]
        return httpx.Response(200, json={"results": [{"vulns": [{"id": "B"}]}]})

    http.on_call("POST", "/v1/querybatch", answer)
    http.on("GET", "/v1/vulns/A", {"id": "A"})
    http.on("GET", "/v1/vulns/B", {"id": "B"})
    findings = await osv.findings([LODASH, Package("npm", "left-pad", "1.3.0")])
    assert [f.vuln_id for f in findings] == ["A", "B"]
    assert findings[0].url == "https://osv.dev/vulnerability/A"


async def test_the_same_package_in_two_files_is_asked_once_and_found_twice(
    http: FakeHttp, osv: OsvClient
) -> None:
    http.on("POST", "/v1/querybatch", {"results": [{"vulns": [{"id": "A"}]}]})
    http.on("GET", "/v1/vulns/A", {"id": "A"})
    other = Package("npm", "lodash", "4.17.20", package_file="web/package-lock.json")
    findings = await osv.findings([LODASH, other])
    assert len(http.sent_json("POST", "/v1/querybatch")["queries"]) == 1
    assert [f.package.package_file for f in findings] == ["package.json", "web/package-lock.json"]


async def test_an_error_of_the_source_is_not_an_empty_answer(
    http: FakeHttp, osv: OsvClient
) -> None:
    http.on("POST", "/v1/querybatch", {"error": {"code": "not_loaded"}}, status=503)
    with pytest.raises(OsvError, match="503"):
        await osv.findings([LODASH])


async def test_an_answer_of_another_length_is_refused(http: FakeHttp, osv: OsvClient) -> None:
    http.on("POST", "/v1/querybatch", {"results": []})
    with pytest.raises(OsvError, match="does not match"):
        await osv.findings([LODASH])


async def test_no_packages_no_request(http: FakeHttp, osv: OsvClient) -> None:
    assert await osv.findings([]) == []
    assert http.requests == []


def test_ecosystems() -> None:
    assert ecosystem_for("pypi") == "PyPI"
    assert ecosystem_for("github-tags", "github-actions") == "GitHub Actions"
    assert ecosystem_for("docker") is None


@pytest.mark.parametrize(
    ("purl", "ecosystem", "name", "version"),
    [
        ("pkg:npm/lodash@4.17.20", "npm", "lodash", "4.17.20"),
        ("pkg:npm/%40types/node@22.1.0", "npm", "@types/node", "22.1.0"),
        ("pkg:pypi/Flask_Login@0.6.3", "PyPI", "flask-login", "0.6.3"),
        ("pkg:golang/github.com/gin-gonic/gin@v1.9.1", "Go", "github.com/gin-gonic/gin", "v1.9.1"),
        (
            "pkg:maven/org.apache.logging.log4j/log4j-core@2.14.1?type=jar",
            "Maven",
            "org.apache.logging.log4j:log4j-core",
            "2.14.1",
        ),
        ("pkg:cargo/serde@1.0.0", "crates.io", "serde", "1.0.0"),
    ],
)
def test_package_urls(purl: str, ecosystem: str, name: str, version: str) -> None:
    package = package_from_purl(purl)
    assert package is not None
    assert (package.ecosystem, package.name, package.version) == (ecosystem, name, version)


@pytest.mark.parametrize("purl", ["", "lodash", "pkg:deb/debian/curl@8.0", "pkg:npm/lodash"])
def test_package_urls_osv_cannot_answer(purl: str) -> None:
    assert package_from_purl(purl) is None


def test_cyclonedx_components_become_packages() -> None:
    document = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [
            {
                "type": "library",
                "name": "lodash",
                "version": "4.17.20",
                "purl": "pkg:npm/lodash@4.17.20",
                "properties": [{"name": "syft:location:0:path", "value": "/package-lock.json"}],
            },
            {
                "type": "library",
                "name": "lodash",
                "version": "4.17.20",
                "purl": "pkg:npm/lodash@4.17.20",
                "properties": [{"name": "syft:location:0:path", "value": "/package-lock.json"}],
            },
            {"type": "file", "name": "/package-lock.json"},
            {"type": "library", "name": "curl", "purl": "pkg:deb/debian/curl@8.0"},
            {
                "type": "application",
                "name": "demo",
                "components": [{"type": "library", "purl": "pkg:pypi/requests@2.31.0"}],
            },
        ],
    }
    packages, skipped = packages_from_cyclonedx(document)
    assert [(p.name, p.package_file) for p in packages] == [
        ("lodash", "package-lock.json"),
        ("requests", ""),
    ]
    assert skipped == 2  # the Debian package and the application without a package URL
