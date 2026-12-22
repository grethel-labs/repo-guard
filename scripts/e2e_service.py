"""One whole cycle with the image as OpsTend runs it: scan, update, tests, reviews, merge.

It starts Forgejo with a small repository, a stand-in for a model, the server and the
runner, each as OpsTend starts an application's containers and as the adapter in
integration/opstend describes them, and then lets scripts/e2e.py follow the change to its
merge. Needs rootless Podman and the internet (registries, the image of the tests).

With --gguf a real model answers instead of the stand-in: llama.cpp's server from the
image of grethel-labs/inference, on the CPU.

With --module opstend-nested.conf, as root on a host that OpsTend prepared
(`opstend prepare-containers`), the runner also gets OpsTend's AppArmor profile. Rootless
Podman applies no profile, so only this shows whether the profile lets the runner work.

usage: e2e_service.py --image IMAGE [--gguf FILE] [--module NAME] [--minutes N] [--keep]
"""

from __future__ import annotations

import argparse
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
FORGEJO = (
    "codeberg.org/forgejo/forgejo:17.0.2-rootless"
    "@sha256:020d7e5ed6228f147c9681a9c4a3bff485a07c59108e4731a2e94672f0f2202a"
)
# How OpsTend starts an application's containers (opstend: workloads/plan.py).
FLOOR = (
    "--cap-drop=ALL",
    "--cap-add=CHOWN,SETUID,SETGID,FOWNER,DAC_OVERRIDE",
    "--security-opt=no-new-privileges",
    "--userns=auto",
    "--pids-limit=1024",
)
NESTED = "--security-opt=unmask=/proc/*"
NETWORK = "rg-e2e"
SUBNET = "10.89.78"
ADDRESSES = {"forge": f"{SUBNET}.10", "model": f"{SUBNET}.11", "server": f"{SUBNET}.12"}
RUNNER_ADDRESS = f"{SUBNET}.13"
FORGE_PORT, SERVER_PORT, MODEL_PORT = 13078, 18446, 8090
USER = "e2e"
PODMAN = shutil.which("podman") or "podman"


def podman(*arguments: str, check: bool = True) -> str:
    done = subprocess.run([PODMAN, *arguments], check=False, capture_output=True, text=True)
    if check and done.returncode != 0:
        raise SystemExit(f"podman {' '.join(arguments[:3])}: {done.stderr.strip()[-2000:]}")
    return done.stdout.strip()


def wait_for(what: str, probe: Callable[[], bool], seconds: float = 180) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except (httpx.HTTPError, OSError):
            pass
        time.sleep(1)
    raise SystemExit(f"{what} did not come up")


def start(
    name: str,
    address: str,
    image: str,
    options: Sequence[str],
    command: Sequence[str],
    *,
    module: str = "",
) -> None:
    hosts = [f"--add-host={host}:{ip}" for host, ip in ADDRESSES.items()]
    podman(
        *(("--module", module) if module else ()),
        *("run", "--detach", f"--name={NETWORK}-{name}", f"--network={NETWORK}", f"--ip={address}"),
        *hosts,
        *options,
        image,
        *command,
    )


def forge(work: Path) -> Path:
    """Forgejo with the demo repository. Returns the file with a token for it."""
    settings = {
        "FORGEJO__security__INSTALL_LOCK": "true",
        "FORGEJO__server__ROOT_URL": f"http://forge:{FORGE_PORT}/",
        "FORGEJO__server__HTTP_PORT": str(FORGE_PORT),
        "FORGEJO__database__DB_TYPE": "sqlite3",
    }
    options = [f"--env={key}={value}" for key, value in settings.items()]
    start(
        "forge",
        ADDRESSES["forge"],
        FORGEJO,
        [*options, f"--publish=127.0.0.1:{FORGE_PORT}:{FORGE_PORT}"],
        [],
    )
    base = f"http://127.0.0.1:{FORGE_PORT}"
    wait_for("Forgejo", lambda: httpx.get(f"{base}/api/healthz", timeout=5).is_success)
    container = f"{NETWORK}-forge"
    account = (
        "--username",
        USER,
        "--password",
        secrets.token_urlsafe(16),
        "--email",
        "e2e@example.invalid",
    )
    podman(
        "exec",
        container,
        "forgejo",
        "admin",
        "user",
        "create",
        "--admin",
        "--must-change-password=false",
        *account,
    )
    token = podman(
        "exec",
        container,
        "forgejo",
        "admin",
        "user",
        "generate-access-token",
        "--username",
        USER,
        "--raw",
        "--scopes",
        "all",
    ).splitlines()[-1]
    api = httpx.Client(
        base_url=f"{base}/api/v1/", headers={"Authorization": f"token {token}"}, timeout=30
    )
    api.post("user/repos", json={"name": "demo", "default_branch": "main"}).raise_for_status()
    tree = work / "demo"
    shutil.copytree(ROOT / "tests" / "fixtures" / "demo-npm", tree)
    remote = f"http://{USER}:{token}@127.0.0.1:{FORGE_PORT}/{USER}/demo.git"
    identity = ("-c", "user.name=e2e", "-c", "user.email=e2e@example.invalid")
    git = shutil.which("git") or "git"
    for arguments in (
        ("init", "--quiet", "--initial-branch=main"),
        ("add", "--all"),
        (*identity, "commit", "--quiet", "-m", "feat: demo"),
        ("push", "--quiet", remote, "main"),
    ):
        subprocess.run([git, *arguments], cwd=tree, check=True)
    file = work / "forge-token"
    file.write_text(token)
    return file


def real_model(options: argparse.Namespace) -> None:
    command = [
        *("--model", "/model.gguf", "--host", ADDRESSES["model"], "--port", str(MODEL_PORT)),
        *("--ctx-size", "32768", "--parallel", "1", "--threads", "16", "--alias", "e2e"),
        *("--jinja", "--chat-template-file", options.llama_template, "--reasoning", "off"),
    ]
    limits = ["--memory=8g", "--cap-drop=ALL", f"--volume={options.gguf}:/model.gguf:ro"]
    program = f"--entrypoint={options.llama_server}"
    start("model", ADDRESSES["model"], options.llama_image, [*limits, program], command)

    def loaded() -> bool:
        probe = f"import urllib.request as u; u.urlopen('http://{ADDRESSES['model']}:{MODEL_PORT}/health')"
        python = "--entrypoint=/opt/repo-guard/venv/bin/python"
        inside = (f"--network={NETWORK}", python, options.image, "-c", probe)
        done = subprocess.run([PODMAN, "run", "--rm", *inside], check=False, capture_output=True)
        return done.returncode == 0

    wait_for("the model", loaded, 300)


def service(name: str) -> dict[str, Any]:
    adapter = yaml.safe_load((ROOT / "integration" / "opstend" / "adapter.yaml").read_text())
    found: dict[str, Any] = next(item for item in adapter["services"] if item["name"] == name)
    return found


def part(
    name: str, address: str, image: str, key: str, more: Sequence[str], *, module: str = ""
) -> None:
    """One service of the adapter, started with the flags OpsTend gives it."""
    spec = service(name)
    options = [*FLOOR, f"--user={spec['user']}", f"--env=REPO_GUARD_RUNNER_TOKEN={key}", *more]
    options += [f"--env={item['name']}={item['value']}" for item in spec.get("env", [])]
    options += [f"--volume={NETWORK}-{v['name']}:{v['path']}:Z" for v in spec["volumes"]]
    if spec["read_only"]:
        options += ["--read-only", "--tmpfs=/tmp:rw,size=64m"]
    nested = bool(spec.get("nested_containers"))
    if nested:
        options.append(NESTED)
    start(name, address, image, options, spec["command"], module=module if nested else "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--gguf", default="", help="a model file, instead of the stand-in")
    parser.add_argument("--llama-image", default="ghcr.io/grethel-labs/inference:1.7.0")
    parser.add_argument("--llama-server", default="/opt/inference/b13146-cpu-x64/llama-server")
    parser.add_argument("--llama-template", default="/app/templates/qwen3.5.jinja")
    parser.add_argument("--module", default="", help="Podman module for the runner")
    parser.add_argument("--minutes", type=int, default=40)
    parser.add_argument("--keep", action="store_true", help="leave everything running")
    options = parser.parse_args()
    clean()
    work = Path(tempfile.mkdtemp(prefix="rg-e2e-"))
    podman("network", "create", "--disable-dns", f"--subnet={SUBNET}.0/24", NETWORK)
    try:
        token_file = forge(work)
        if options.gguf:
            real_model(options)
        else:
            script = f"--volume={ROOT / 'scripts' / 'stand_in_model.py'}:/model.py:ro,Z"
            python = "--entrypoint=/opt/repo-guard/venv/bin/python"
            command = ["/model.py", str(MODEL_PORT), ADDRESSES["model"]]
            start("model", ADDRESSES["model"], options.image, [script, python], command)
        key = secrets.token_urlsafe(32)
        publish = [f"--publish=127.0.0.1:{SERVER_PORT}:8446"]
        part("server", ADDRESSES["server"], options.image, key, publish)
        base = f"https://127.0.0.1:{SERVER_PORT}"
        ca = work / "ca.pem"
        container = f"{NETWORK}-server"

        def ready() -> bool:
            ca.write_text(podman("exec", container, "cat", "/data/tls/ca.pem", check=False))
            return (
                "BEGIN" in ca.read_text()
                and httpx.get(f"{base}/healthz", verify=str(ca), timeout=5).is_success
            )

        wait_for("the server", ready)
        code = podman("exec", container, "cat", "/data/setup-code")
        dns = ["--dns=9.9.9.9"]
        part("runner", RUNNER_ADDRESS, options.image, key, dns, module=options.module)
        done = subprocess.run(
            [
                *(sys.executable, "-u", str(ROOT / "scripts" / "e2e.py")),
                *("--server", base, "--ca", str(ca), "--setup-code", code),
                *("--platform-url", f"http://forge:{FORGE_PORT}"),
                *("--platform-token-file", str(token_file), "--repository", f"{USER}/demo"),
                *("--model-url", f"http://model:{MODEL_PORT}/v1", "--model-id", "e2e"),
                *("--minutes", str(options.minutes)),
            ],
            check=False,
        )
        for name in ("server", "runner"):
            print(f"--- {name}\n{podman('logs', '--tail=40', f'{NETWORK}-{name}', check=False)}")
        return done.returncode
    finally:
        if not options.keep:
            clean()
            shutil.rmtree(work, ignore_errors=True)


def clean() -> None:
    names = ("runner", "server", "model", "forge")
    podman("rm", "--force", "--time=2", *(f"{NETWORK}-{name}" for name in names), check=False)
    volumes = (
        f"{NETWORK}-{v['name']}" for n in ("server", "runner") for v in service(n)["volumes"]
    )
    podman("volume", "rm", "--force", *volumes, check=False)
    podman("network", "rm", "--force", NETWORK, check=False)


if __name__ == "__main__":
    sys.exit(main())
