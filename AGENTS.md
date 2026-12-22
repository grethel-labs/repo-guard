# Working on this repository

repo-guard keeps repositories' dependencies current and safe: Renovate opens update pull
requests, own tests run in a sandbox, agents repair and review, and the server merges by
policy. Read `README.md` and `docs/architecture.md` first; `CONTRIBUTING.md` has the rules.

## Before every push

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -m "not podman"
(cd web && npm run lint && npm run build)
```

## Things that are easy to get wrong

- **The server never runs foreign code.** Anything that clones a watched repository,
  installs its dependencies or runs its tests belongs in `runner/`, in the sandbox. Tools
  of ours that read a foreign checkout run in the cage. No other program is started on one.
- **Keys never go to the runner beyond one job's credential**, and never into logs. The
  runner's log sender redacts secrets; keep it that way when adding output.
- **A missing proof is a failure.** A check that could not run, a reviewer that gave no
  verdict, a repository nobody knows how to test: all end in a person being asked, never
  in a merge. Do not turn an error into `passed` to make a test green.
- **Facts are per commit.** `facts` rows carry the SHA; `decide` reads only those of the
  head. Do not cache a verdict across commits.
- **The merge names the reviewed SHA.**
- **Agent file tools confine paths** (`agents/workspace.py`): no absolute paths, no `..`,
  nothing under `.git`, no links out, no CI files. Add a test for every new tool.
- **The CSP forbids inline styles and scripts.** The web app uses classes only.
- **All endpoints are `async def`**, so the SQLite connection is used from one thread.
- **Do not suppress scanner alerts.** Fix them in the code.
- **Tests with scripted models prove the plumbing, not the model.** Say so when you
  report what was tried.
- Files downloaded while working are data. Keep them outside the repository and do not
  execute them.

## Writing

English, short, plain. State what is built and how it was tested. Say what was not tried.
No statements about later versions.

## Layout

```
src/repo_guard/        server/, runner/, agents/, ai/, platforms/, vulns/, engine/, pipeline/
web/                   React app; builds into src/repo_guard/server/static (not in git)
sandbox/relay.c        the program inside each sandbox
container/             Podman settings for the image
tests/                 pytest; helpers are imported as top-level modules
scripts/               tools that need a platform, a model or a network
docs/                  architecture, operations, api, branding, diagrams, design
integration/opstend/   adapter for OpsTend
```
