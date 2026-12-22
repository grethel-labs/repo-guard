# Architecture

repo-guard has two programs in one image: the **server** and the **runner**. The split is
the main safety decision: code from a watched repository (its package manager scripts and
its tests) runs only in the runner's sandbox, never where the stored keys are.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/parts-dark.svg">
  <img src="diagrams/parts-light.svg" alt="Operator, server, SQLite, runner, sandbox and the platform, OSV and model APIs">
</picture>

## Server

`repo-guard server`: FastAPI, SQLite, one process.

| Module | What it does |
| --- | --- |
| `server/app.py`, `api.py` | the web app's API under `/api/v1`, static files, security headers |
| `server/runner_api.py` | what runners may call: claim a job, send log lines, ask the model, complete |
| `server/pipeline.py` | the scheduler and the step logic for every change |
| `pipeline/decide.py` | a pure function: from the facts about one commit to the next action |
| `server/state.py`, `store.py`, `secretbox.py` | settings, SQLite, AES-GCM sealing of keys |
| `platforms/` | GitHub, GitLab, Forgejo/Gitea behind one interface |
| `vulns/` | OSV client, package URLs, CycloneDX reading |
| `ai/` | one message shape, an OpenAI-compatible and an Anthropic client |
| `agents/` | the tool loop, path rules, fixer, tester and reviewers |

The server calls the platform's API, the OSV API and the model API. It never clones a
repository.

**Facts belong to one commit.** Own tests, a reviewer's verdict, the pipeline's result:
each is stored with the SHA it was established for. A new commit makes the older facts
worthless. The merge call names the reviewed SHA, and the platform refuses if the head
moved since.

**`decide`** has no side effects. It reads a snapshot (state of the pull request, facts of
the head commit, policy) and returns one of: wait, run own tests, run the tester, ask the
reviewers, run the fixer, merge, ask a person (with the reason), or finished. The order of
its checks is the order of the gates; its tests are the specification of the policy.

## Runner

`repo-guard runner`: polls the server (`POST /runner/v1/claim`) and carries out one job at
a time. A job's order holds the credential of exactly one repository.

| Job | What the runner does |
| --- | --- |
| scan | clones the watched branches, lists what is installed on each with the SBOM tool, runs Renovate in lookup mode, returns both |
| update | runs Renovate so that it opens or refreshes pull requests under the prefix `repo-guard/` |
| verify | checks out a commit and runs the repository's install and test commands in the sandbox |
| agent | runs the tester or fixer on a checkout, commits as `repo-guard agent`, pushes without force, runs the checks on the result |
| revert | reverts a merge commit onto a new branch and pushes it |
| check | lists what is installed at a commit and at its base, for a pipeline; runs beside the other jobs |

Git runs with its directory outside the working tree, hooks off, no global or system
configuration, and the credential only in the environment of the remote commands.

The agents on the runner reach the model only through the server
(`/runner/v1/jobs/{id}/model`): the model key stays on the server, the system prompt is
set by the server per role, and every job has a budget of 200 model calls.

## Two enclosures for foreign code

**Sandbox** (`runner/sandbox.py`): for the repository's own commands. One Podman
container per check: no network, no capabilities, the workspace as the only writable
mount, limits for memory, processes and time. It has three phases:

1. *install*: one proxy socket is the only way out, and only to the registries this kind
   of project needs. npm packages are downloaded with their scripts off, because npm's
   registry takes uploads at the same address.
2. *prepare*: the socket is closed; now install scripts may run (`npm rebuild`).
3. *test*: still without a way out.

**Cage** (`runner/cage.py`): for tools of ours that work on a foreign checkout, Renovate
and the SBOM tool. Renovate starts package managers to renew lock files, and some of them
evaluate what they read (a Gemfile is Ruby). bubblewrap gives it the image's files
read-only, one writable folder, a process list of its own and no network but the proxy,
which refuses private addresses except the platform's. So it cannot see the runner's
token, other jobs or the local network. It does hold the credential of the connection it
works for; with a GitHub App that is one repository for one hour. Renovate's own switches
for running repository code (install scripts, plugins, build wrappers) are off; the
policy's `build_wrappers` turns on the Gradle wrapper.

**Proxy** (`runner/proxy.py`): names are resolved once and must be public. What travels
has to be meant for the host that was checked: the `Host` header is set to it, one
request per connection, and the name in the TLS greeting has to be it. Otherwise a
registry's content network would carry a request on to any other of its customers.

The relay inside both is a small static C program (`sandbox/relay.c`).

**Inside a container** (`--nested`, as in OpsTend) all of this works without privileges:
the runner needs user namespaces and an unmasked `/proc`, no device and no subordinate
IDs. Podman then maps one user and copies image layers (`vfs`).

## Agents

- **Tester**: writes tests for the code that uses the updated dependency; may only write
  test files.
- **Fixer**: repairs the code after a failed test, failed pipeline or requested change.
- **Reviewers** (security, behaviour, scope): read the diff and call a `verdict` tool
  once. Anything but a valid verdict counts as an error, and an error is never an
  approval. A reviewer that cannot be asked leaves the change waiting for a person.

All file tools confine paths to the checkout: no absolute paths, no `..`, nothing under
`.git`, no links that leave the tree, no writes through symlinks, no CI files. Search is
literal text, not a regular expression.

An agent that wrote code in a change never reviews it: reviewers are separate calls with
their own prompts, and they see the diff from the platform, not the agent's account of it.

When a reviewer objects and the fixer finds nothing to change, the same reviewer is asked
once more, with the fixer's words. Only the reviewer can withdraw an objection; if it
stands, a person decides.

## Checks for pipelines

`POST /api/v1/runs` asks which known vulnerabilities a commit brings in, compared with a
branch. The runner lists the installed packages of both commits and runs nothing of the
repository; the server asks the vulnerability service and compares
(`server/commit_checks.py`). A check that could not be made is an error, never a pass.

## Data

One directory (`/data` in the image): `repo-guard.db` (SQLite), `secret.key` (the key that
seals stored keys), `tls/` (the server's own authority and certificate).
