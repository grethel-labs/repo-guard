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
| `scripts/stand_in_model.py` | a stand-in for a model, for `e2e.py` without a real one | no |
| `scripts/export_openapi.py` | write `docs/openapi.json` | no |
| `scripts/render-diagrams.sh` | render `docs/diagrams/*.puml` | Node 20+, npm |
| `scripts/release_notes.py` | cut one version out of `CHANGELOG.md` | no |

## Releases

Versions follow [Semantic Versioning](https://semver.org/). To release:

1. Set `__version__` in `src/repo_guard/__init__.py` and add a section
   `## X.Y.Z - YYYY-MM-DD` to `CHANGELOG.md`. Merge to `main` and wait for CI.
2. Tag that commit `vX.Y.Z` and push the tag.

The release workflow refuses a tag that does not equal `__version__`, runs the checks
again, pushes the image for linux/amd64 and linux/arm64 to
`ghcr.io/grethel-labs/repo-guard:X.Y.Z`, signs it with cosign (keyless), attaches a
CycloneDX SBOM and a provenance attestation, and creates the GitHub release with the
changelog section as notes. Versions below 1.0 are marked as pre-releases. There is no
`latest` tag.
