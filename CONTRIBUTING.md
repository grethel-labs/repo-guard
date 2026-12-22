# Contributing

## Set-up

Python 3.13, [uv](https://docs.astral.sh/uv/), Node 24 for the web app, and Podman for
the sandbox tests.

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest -m "not podman"        # needs no network and no containers
uv run pytest -m podman              # needs rootless Podman and a C compiler

cd web && npm ci && npm run lint && npm run build   # writes src/repo_guard/server/static
```

CI runs these, builds the image, and CodeQL (`security-extended`) looks at Python,
TypeScript, C and the workflows. All of it has to pass, and code scanning has to show no
open alert; an alert is fixed in the code, not dismissed.

## Rules

- **Tests need no network.** The platform clients are tested against recorded answers
  (`tests/fixtures/`), git against a real `git http-backend` on localhost, the runner
  against a real server over HTTP. Anything that needs a real host or a real model belongs
  in `scripts/`.
- **Scripted models are marked.** A test that uses `ScriptedModel` shows that requests,
  tools and verdicts travel the whole way; it says nothing about how a real model does.
- **`decide` stays pure.** `pipeline/decide.py` has no side effects; its tests are the
  specification of the policy. A new gate is a new case there first.
- **Facts belong to a commit.** Anything the pipeline learns about a change is stored with
  the SHA it holds for.
- **No inline styles or scripts** in the web app: the content security policy forbids them.
- **`docs/openapi.json` is generated:** `uv run python scripts/export_openapi.py`.
- **Commits** follow [Conventional Commits](https://www.conventionalcommits.org/); pull
  request titles too, because squash merges use them.
- Keys, data directories and databases are never committed.

## Scripts

| Script | Purpose | Needs |
| --- | --- | --- |
| `scripts/e2e.py` | drive a running server through scan, pull request and merge | a platform with a repository, a runner |
| `scripts/e2e_service.py` | the same with everything it needs, started as OpsTend starts it; `--gguf` for a real model | rootless Podman, the internet |
| `scripts/stand_in_model.py` | a stand-in for a model, for `e2e.py` without a real one | no |
| `scripts/export_openapi.py` | write `docs/openapi.json` | no |
| `scripts/render-diagrams.sh` | render `docs/diagrams/*.puml` | Node 20+, npm |

## Releases

Versions follow [Semantic Versioning](https://semver.org/) and come from the commits:
every merge to `main` runs `.github/workflows/release.yml` with the shared
[grethel-labs release actions](https://github.com/grethel-labs/.github/blob/main/actions/README.md).
A `feat:` title releases a new minor version, `fix:`, `perf:`, `security:` and
`refactor:` a patch version, a breaking change (`feat!:` or a `BREAKING CHANGE:` footer)
a major one (before 1.0: a minor one); other titles release nothing. The label
`release:none` holds a merge back, `release:patch`, `release:minor` and `release:major`
ask for at least that bump; `release:major` also takes 0.x to 1.0.0.

The workflow runs CI, writes the version into `src/repo_guard/__init__.py` of the build,
pushes the image for linux/amd64 and linux/arm64 to
`ghcr.io/grethel-labs/repo-guard:X.Y.Z`, signs it with cosign (keyless, identity
`.github/workflows/release.yml@refs/heads/main`), attaches a CycloneDX SBOM and a
provenance attestation, and creates the GitHub release with the notes from the commits
(hand-written notes in `docs/releases/X.Y.Z.md` come first) and the signed SBOM. The Git
tag `v0`/`v1` moves to the newest release of that major version. Versions below 1.0 are
marked as pre-releases. There is no `latest` image tag.

## Shared GitHub workflows

These workflows run on GitHub runners in the calling repository. They need no
repo-guard server or secrets. Use a reviewed full commit SHA for external calls.
The local calls in ci.yml and release.yml exercise the same definitions.

| Workflow under .github/workflows | Contract |
| --- | --- |
| checks.yml | Python with uv.lock, Ruff and mypy, plus npm ci, lint and build in web/. Inputs are python-version, uv-version, ruff-paths and node-version. |
| playwright.yml | One browser and a space-separated list of projects per matrix job. Run web's test:e2e against the locked Python app. The config gets E2E_BROWSER and E2E_PROJECTS. Use distinct browser and project combinations for the failure reports. |
| release-plan.yml | Full git history and the organisation's pinned release action. Grant contents and pull-requests read access. Outputs are release, version, tag, major-tag, prerelease and notes. |

Run planning alongside CI within the caller's release concurrency group. Require
both results before signing or publishing. Keep the signing job in the caller's
release.yml so installed clients can check its existing certificate identity.
