<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-dark.svg">
    <img src="assets/brand/logo-light.svg" alt="repo-guard by Grethel Labs" width="306">
  </picture>
</p>

<p align="center"><b>Keeps the dependencies of your repositories current and safe.</b></p>

repo-guard watches a list of repositories on GitHub, GitLab or Forgejo/Gitea. On a
schedule it looks for known vulnerabilities and outdated dependencies, opens the update
pull requests (with [Renovate](https://github.com/renovatebot/renovate)), runs the
repository's tests itself, lets an agent write tests and repair code that an update
broke, has separate review agents give an explicit verdict, and merges by itself when
every gate is green and the policy allows it. It has its own web app and runs without
OpsTend; inside OpsTend it is an optional application.

**Status: 0.1.0, not released yet.** What was tried, and how:

- **Whole cycle on a real platform.** The image, with a server container and a runner
  container, against a local Forgejo 17: scan (1 package, 4 known vulnerabilities from
  the OSV data), Renovate opened the pull request and renewed the lock file, a tester
  agent added a test, the tests passed in a sandbox, three reviewers approved, repo-guard
  merged the reviewed commit. The model in that run was a **stand-in** that plays fixed
  parts; no real model has been used yet (`scripts/stand_in_model.py`, `scripts/e2e.py`).
- **Agents against scripted models only:** tool loop, path rules, verdict rules, model
  adapters for both APIs (against mock transports), 22 pipeline scenarios, the
  server-and-runner round trip over real HTTP and real git.
- **Sandbox:** rootless Podman, checked live: no network, one proxy as the only way out,
  nested inside the runner's container.
- **Web app:** driven in Chromium against a running server (first account, connection,
  model, policy, runner token, repository, language switch, sign-out).
- **Not tried:** GitHub and GitLab against the real services (only contract tests
  against recorded answers), the SBOM step with syft (the tool could not be run where
  this was built; the runner falls back to direct dependencies and says so), a real
  model, Docker as the container engine, OpsTend running it, several runners at once.

[Architecture](docs/architecture.md) · [Operations](docs/operations.md) · [API](docs/api.md) · [Branding](docs/branding.md) · [OpsTend adapter](integration/opstend/README.md) · [Security](SECURITY.md) · [Roadmap](ROADMAP.md) · [Changelog](CHANGELOG.md)

## What it is

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/parts-dark.svg">
  <img src="docs/diagrams/parts-light.svg" alt="The operator uses the server over HTTPS. The runner polls the server for jobs, runs Renovate and git against the platform and starts sandboxes through an allowlist proxy. The server talks to the platform, the OSV API and the model API.">
</picture>

- **Two parts.** The *server* holds every key, makes every decision and runs the
  reviewers; it never runs anything from a watched repository. The *runner* does the
  work that touches foreign code: Renovate, git, the repository's tests in a sandbox and
  the agents that change files. It gets the credential of one repository per job.
- **Several rounds with explicit feedback.** A change is merged only when its own tests
  passed, the repository's pipeline passed (as the policy asks), and every reviewer
  (security, behaviour, scope) approved *this commit*. An agent that wrote code never
  reviews it. A check that could not run is a failure, never a pass.
- **Standard interfaces.** OSV API v1 for vulnerabilities (api.osv.dev or
  [advisories](https://github.com/grethel-labs/advisories)); OpenAI Chat Completions
  (for example the [inference](https://github.com/grethel-labs/inference) gateway) or the
  Anthropic API for models; the REST APIs of the three platforms.
- **Sealed.** One image, non-root user, keys sealed with AES-GCM in the database,
  HTTPS by default with its own authority, CSRF-protected sessions.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/life-dark.svg">
  <img src="docs/diagrams/life-light.svg" alt="Scan, update, tester agent, then a loop of own tests, pipeline and reviewers with a fixer agent when a gate fails; merge when every gate is green, otherwise wait for a person; after the merge the pipeline of the default branch is watched and a revert pull request is opened if it fails." width="420">
</picture>

## Run it

```sh
podman compose -f examples/compose.yaml up -d     # Docker: see the comment in the file
```

Open <https://localhost:8443>, make the first account, then in **Settings** add a
connection (a token for GitHub, GitLab or Forgejo), a model, and give the model to the
agents. In **Repositories** add `owner/name`. Without a model nothing is lost: the steps
that need an agent wait for a person, and with `review: none` and `write_tests: false`
in the policy, own tests and the pipeline decide alone.

From a checkout, for development:

```sh
uv sync && (cd web && npm ci && npm run build)
uv run repo-guard server --data ./data --tls off --port 8443
```

## What it will and will not do

| | |
| --- | --- |
| Merges | only the commit the reviewers saw; the platform refuses if the head moved |
| Major updates | by a person, by default |
| Changes to CI definitions | by a person, by default |
| After a merge | watches the pipeline of the default branch and opens a revert pull request if it fails; the revert is never merged by itself |
| Deploy keys | not supported: they cannot open or merge pull requests |
| Secrets in watched repositories | never given to the tests: the sandbox has no network while tests run |

The policy per repository is in [docs/operations.md](docs/operations.md#policy).

## Licence

Apache-2.0. Renovate (AGPL-3.0) is started unchanged as a separate program; see
[NOTICE](NOTICE).
