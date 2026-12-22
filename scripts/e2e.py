"""Drives a running repo-guard through one whole cycle and waits for the merge.

It makes the first account, a connection, a model for every agent and one repository,
starts a scan and follows the changes until one is merged. It ends with 0 only then.

usage: e2e.py --server URL [--ca FILE] --platform KIND --platform-url URL
              --platform-token-file FILE --repository OWNER/NAME
              [--setup-code CODE] [--model-url URL --model-id ID] [--image IMAGE] [--minutes N]
"""

from __future__ import annotations

import argparse
import secrets
import sys
import time
from pathlib import Path
from typing import Any

import httpx

HEADERS = {"X-Requested-With": "repo-guard"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", required=True)
    parser.add_argument("--ca", default="")
    parser.add_argument("--setup-code", default="", help="from the server's data directory")
    parser.add_argument("--platform", default="forgejo")
    parser.add_argument("--platform-url", required=True)
    parser.add_argument("--platform-token-file", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--model-url", default="")
    parser.add_argument("--model-id", default="stand-in")
    parser.add_argument("--image", default="", help="container image for the own tests")
    parser.add_argument("--minutes", type=int, default=40)
    options = parser.parse_args()

    api = httpx.Client(
        base_url=f"{options.server.rstrip('/')}/api/v1/",
        verify=options.ca or True,
        headers=HEADERS,
        timeout=60,
    )

    def call(method: str, path: str, body: Any = None) -> Any:
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise SystemExit(f"{method} {path}: {response.status_code} {response.text}")
        return response.json() if response.content else None

    if not call("GET", "session")["setup_needed"]:
        raise SystemExit("this server has an account already; the run needs a fresh one")
    account = {"name": "e2e", "password": secrets.token_urlsafe(24), "code": options.setup_code}
    call("POST", "setup", account)

    token = Path(options.platform_token_file).read_text().strip()
    connection = call(
        "POST",
        "connections",
        {
            "name": "e2e",
            "kind": options.platform,
            "base_url": options.platform_url,
            "secret": token,
        },
    )
    settings = call("GET", "settings")
    settings.pop("secrets")
    if options.model_url:
        model = call(
            "POST",
            "models",
            {
                "name": "e2e",
                "api": "openai",
                "base_url": options.model_url,
                "model": options.model_id,
                "key": "",
            },
        )
        test = call("POST", f"models/{model['id']}/test")
        print(f"model test: {test}")
        if not test["ok"]:
            return 1
        settings["roles"] = dict.fromkeys(("fixer", "tester", "reviewer"), model["id"])
    else:
        # Without a model no agent can work: own tests and the policy decide alone.
        settings["default_policy"] = {"review": "none", "write_tests": False}
    call("PUT", "settings", settings)

    repository = call(
        "POST",
        "repositories",
        {"connection_id": connection["id"], "full_name": options.repository},
    )["id"]
    if options.image:
        guessed = {"image": options.image, "install": ["npm ci"], "test": ["npm test"]}
        call("PATCH", f"repositories/{repository}", {"checks": guessed})
    before = _check(call, options.repository, {"ref": "main"})
    if before["conclusion"] != "pass":  # a commit brings nothing in compared with itself
        return 1
    print(f"scan queued: {call('POST', f'repositories/{repository}/scan')}")

    seen = 0
    deadline = time.monotonic() + options.minutes * 60
    while time.monotonic() < deadline:
        detail = call("GET", f"repositories/{repository}")
        for event in sorted(detail["events"], key=lambda item: item["id"]):
            if event["id"] > seen:
                seen = event["id"]
                print(f"  {event['at']}  {event['kind']:<10} {event['text']}")
        if detail["last_error"]:
            print(f"repository error: {detail['last_error']}")
        for change in detail["changes"]:
            if change["state"] == "merged":
                merged = _report(call, change["id"], merged=True)
                # Seen from the merged state, the first commit brings the old problems back.
                after = _check(call, options.repository, {"sha": before["sha"], "base": "main"})
                return merged if after["conclusion"] == "fail" else 1
            if change["state"] == "needs_human":
                return _report(call, change["id"], merged=False)
        time.sleep(5)
    print("no change was merged in time")
    for job in call("GET", f"repositories/{repository}")["jobs"]:
        print(job)
        print(call("GET", f"jobs/{job['id']}")["log"][-3000:])
    return 1


def _check(call: Any, repository: str, question: dict[str, str]) -> Any:
    """What a pipeline does: ask about a commit and wait for the answer."""
    run = call("POST", "runs", {"repo": repository, "status": True, **question})
    while run["state"] == "queued":
        time.sleep(2)
        run = call("GET", f"runs/{run['id']}")
    print(
        f"check of {run['sha'][:10]} against {run['base']}: {run['conclusion'] or run['error']}"
        f" - {run['summary']}"
    )
    return run


def _report(call: Any, change_id: int, *, merged: bool) -> int:
    change = call("GET", f"changes/{change_id}")
    print(f"\n{change['title']} ({change['url']})")
    print(f"state: {change['state']}  reason: {change['reason']}")
    print(f"commit: {change['head_sha']}  agent commits: {change['agent_commits']}")
    for kind, fact in change["facts"].items():
        print(f"  {kind}: {fact['status']}  {fact['detail'].get('summary', '')}")
    for job in change["jobs"]:
        print(f"  job {job['id']} {job['kind']} {job['role']} {job['state']} {job['error']}")
        if job["state"] == "failed" or not merged:
            print(call("GET", f"jobs/{job['id']}")["log"][-3000:])
    return 0 if merged else 1


if __name__ == "__main__":
    sys.exit(main())
