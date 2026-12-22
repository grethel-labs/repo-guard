"""What a server and a runner side by side tell each other, and what OpsTend tells them."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from repo_guard.cli import main
from repo_guard.domain import AgentRole
from repo_guard.runner import start
from repo_guard.runner.client import ProofError, ServerError, fetch_authority
from repo_guard.secretbox import SecretBox, token_hash
from repo_guard.server.app import create_app
from repo_guard.server.local_runner import LOCAL_RUNNER, register_local_runner
from repo_guard.server.setup_code import SetupCode
from repo_guard.server.state import AppState, Settings
from repo_guard.server.surroundings import Service, Surroundings, read_surroundings
from repo_guard.server.tls import ensure_certificate
from repo_guard.store import Store
from repo_guard.vulns.osv import PUBLIC_OSV
from repo_guard.wire import Authority, authority_proof

TOKEN = "t" * 32


@pytest.fixture
def ca_pem(tmp_path: Path) -> str:
    _, _, authority = ensure_certificate(tmp_path / "tls", ("server",))
    return authority.read_text()


def answering(body: Any, status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda _request: httpx.Response(status, json=body))


def test_a_runner_trusts_the_authority_whose_proof_fits_its_token(ca_pem: str) -> None:
    good = {"ca_pem": ca_pem, "proof": authority_proof(TOKEN, ca_pem)}
    assert fetch_authority("https://server:8443", TOKEN, transport=answering(good)) == ca_pem
    with pytest.raises(ProofError):
        fetch_authority("https://server:8443", "x" * 32, transport=answering(good))
    with pytest.raises(ProofError):
        fetch_authority("https://s", TOKEN, transport=answering({**good, "ca_pem": ca_pem + " "}))
    with pytest.raises(ServerError):
        fetch_authority("https://server:8443", TOKEN, transport=answering({}, 404))


def test_a_certificate_that_is_no_authority_is_refused(tmp_path: Path) -> None:
    leaf, _, _ = ensure_certificate(tmp_path / "tls", ("server",))
    pem = leaf.read_text().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    body = {"ca_pem": pem, "proof": authority_proof(TOKEN, pem)}
    with pytest.raises(ProofError, match="not an authority"):
        fetch_authority("https://server:8443", TOKEN, transport=answering(body))


def test_the_local_runner_keeps_its_token_until_it_changes() -> None:
    store = Store(":memory:")
    register_local_runner(store, TOKEN)
    [first] = store.runners()
    register_local_runner(store, TOKEN)
    assert [runner.id for runner in store.runners()] == [first.id]
    register_local_runner(store, "n" * 32)
    assert [runner.name for runner in store.runners()] == [LOCAL_RUNNER]
    assert store.runner_by_token(token_hash(TOKEN)) is None
    with pytest.raises(ValueError, match="at least 24"):
        register_local_runner(store, "short")
    store.close()


async def test_the_server_hands_out_its_authority_only_when_it_has_one(
    tmp_path: Path, ca_pem: str
) -> None:
    state = AppState(Store(":memory:"), SecretBox.from_file(tmp_path / "key"))
    handed = Authority(ca_pem=ca_pem, proof=authority_proof(TOKEN, ca_pem))
    for authority, status in ((None, 404), (handed, 200)):
        app = create_app(state, tick_seconds=0, authority=authority)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://rg.test") as client:
            answer = await client.get("/runner/v1/authority")
        assert answer.status_code == status
    state.store.close()


async def test_the_first_account_needs_the_code_from_the_data_directory(tmp_path: Path) -> None:
    state = AppState(Store(":memory:"), SecretBox.from_file(tmp_path / "key"))
    code = SetupCode(tmp_path)
    code.ensure()
    written = code.path.read_text().strip()
    assert code.path.stat().st_mode & 0o777 == 0o600
    code.ensure()
    assert code.path.read_text().strip() == written
    transport = httpx.ASGITransport(app=create_app(state, tick_seconds=0, setup_code=code))
    account = {"name": "ada", "password": "long enough"}
    async with httpx.AsyncClient(transport=transport, base_url="http://rg.test") as client:
        assert (await client.get("/api/v1/session")).json()["setup_code_needed"] is True
        for wrong in ({}, {"code": "x"}, {"code": ""}):
            assert (await client.post("/api/v1/setup", json=account | wrong)).status_code == 403
        assert state.store.user_count() == 0
        good = await client.post("/api/v1/setup", json=account | {"code": written})
        assert good.status_code == 204
        again = await client.post("/api/v1/setup", json=account | {"code": written})
        assert again.status_code == 409
    assert not code.path.exists()
    state.store.close()


def test_the_services_opstend_provides_are_read_from_the_environment(tmp_path: Path) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("PEM")
    found = read_surroundings(
        {
            "OPSTEND_VULNERABILITY_DATA_URL": "https://10.0.0.5:8444/",
            "OPSTEND_VULNERABILITY_DATA_TOKEN": "k1",
            "OPSTEND_VULNERABILITY_DATA_CA_FILE": str(ca),
            "OPSTEND_AI_MODEL_URL": "https://10.0.0.6:9443",
            "OPSTEND_AI_MODEL_TOKEN": "k2",
            "REPO_GUARD_MODEL": "local:small",
        }
    )
    assert found.vulnerabilities == Service("https://10.0.0.5:8444", "k1", "PEM")
    assert found.model == Service("https://10.0.0.6:9443/v1", "k2", "")
    assert found.model_id == "local:small"
    assert read_surroundings({}) == Surroundings()


class Recorder:
    """Stands in for the clients: remembers with what they were made."""

    def __init__(self) -> None:
        self.made: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.made.append((args, kwargs))
        return self


def test_what_an_operator_sets_wins_over_the_surroundings(tmp_path: Path) -> None:
    models, osv = Recorder(), Recorder()
    state = AppState(
        Store(":memory:"),
        SecretBox.from_file(tmp_path / "key"),
        models=models,
        osv=osv,
        surroundings=Surroundings(
            Service("https://adv", "k1", "PEM"), Service("https://gw/v1", "k2")
        ),
    )
    assert state.roles_with_models() == frozenset()  # a model is never picked unasked
    state.save_settings(Settings(provided_model="local:small"))
    assert state.roles_with_models() == frozenset(AgentRole)
    state.model(AgentRole.FIXER)
    assert models.made[-1] == (
        ("openai", "https://gw/v1", "local:small"),
        {"key": "k2", "ca_pem": ""},
    )
    state.osv_client()
    assert osv.made[-1][0] == ("https://adv", "k1", "PEM")

    own = state.store.create_model("own", "anthropic", "", "claude-x")
    state.set_model_secret(own, "k3")
    state.save_settings(
        Settings(provided_model="local:small", roles={AgentRole.FIXER: own}, osv_url="https://osv")
    )
    state.model(AgentRole.FIXER)
    assert models.made[-1] == (("anthropic", "", "claude-x"), {"key": "k3", "ca_pem": ""})
    state.osv_client()
    assert osv.made[-1][0] == ("https://osv", "", "")
    assert PUBLIC_OSV != "https://osv"
    state.store.close()


def _options(tmp_path: Path, **changes: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "server": "https://server:8443",
        "ca_file": "",
        "token_file": "",
        "handover": "",
    }
    return argparse.Namespace(**{**values, **changes})


def test_a_runner_takes_its_token_out_of_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPO_GUARD_RUNNER_TOKEN", TOKEN)
    monkeypatch.setattr(start, "fetch_authority", lambda server, token: f"{server} {token}")
    assert start._identity(_options(tmp_path)) == (TOKEN, f"https://server:8443 {TOKEN}")
    assert "REPO_GUARD_RUNNER_TOKEN" not in os.environ


def test_a_runner_reads_the_shared_folder(tmp_path: Path) -> None:
    (tmp_path / "runner.token").write_text(TOKEN + "\n")
    (tmp_path / "ca.pem").write_text("PEM")
    assert start._identity(_options(tmp_path, handover=str(tmp_path))) == (TOKEN, "PEM")


def test_a_runner_without_a_token_says_so(caplog: pytest.LogCaptureFixture) -> None:
    assert main(["runner", "--server", "https://server:8443"]) == 2
    assert "needs its token" in caplog.text
