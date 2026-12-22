# API

The web app uses a JSON API under `/api/v1`. Its description is
[`openapi.json`](openapi.json) (OpenAPI 3.1; a test checks that it is current), and a
running server serves it at `/api/openapi.json` with a browsable page at `/api/docs`.

## Signing in

- **Browser:** `POST /api/v1/login` with `{"name", "password"}` sets the session cookie
  `rg_session` (HttpOnly, SameSite=Strict, Secure on HTTPS). Calls that change something
  must carry the header `X-Requested-With: repo-guard`.
- **Programs:** an API token (**Settings → API tokens**) sent as
  `Authorization: Bearer rgt_...` (RFC 6750). No CSRF header is needed. A token may do
  everything, or only ask for checks of the repositories it names.
- Five failed logins for one name block it for a minute.

## What there is

| | |
| --- | --- |
| `GET /session`, `POST /setup`, `/login`, `/logout` | account and session |
| `GET /overview`, `GET /meta` | numbers for the start page; what the forms offer |
| `/connections`, `/models`, `/repositories`, `/changes`, `/jobs` | the objects of the app |
| `/runners`, `/tokens`, `/settings` | access and settings |
| `POST /repositories/{id}/scan` | queue a scan now |
| `POST /changes/{id}/retry`, `POST /changes/{id}/merge` | start a change again; merge by a person |

Errors are `{"detail": "..."}`; input that is refused has status 422. Stored keys are
never returned: lists say only whether a key is set.

## Checks for pipelines

A pipeline asks which known vulnerabilities a commit brings in. quality-guard answers
under the same paths. An API token made for some repositories can do this and nothing else.

```http
POST /api/v1/runs
{"repo": "acme/app", "sha": "<40 hex>", "base": "main", "fail_on": "new", "status": true}
```

- Name the commit by `sha` or by `ref` (a branch, a tag or a commit), not both.
- `base` is what it is compared with: a branch, a tag or a commit; the default branch when
  left out. A branch that is behind also lacks what its base fixed since, and that counts
  as new. To ask only about the branch's own commits, give the commit where it began
  (`git merge-base origin/main HEAD`).
- `fail_on`: `new` (default: only what the commit brings in), `any` or `never`.
- `status`: also write the commit status `repo-guard/vulnerabilities`.

The answer is `201` with the new run, or `200` with the one on its way that answers the
same question. `404`: no such repository, or not one of the token's. `409`: the repository
is paused. `422`: the platform does not know the commit.

`GET /api/v1/runs/{id}` tells where it stands:

```json
{"id": 7, "repo": "acme/app", "sha": "...", "base": "main", "state": "done",
 "conclusion": "fail", "summary": "2 new known vulnerabilities compared with main",
 "error": "", "findings": {"total": 5, "new": 2}}
```

`state` is `queued`, `done` or `error`; `conclusion` is `pass` or `fail` once it is `done`.
`GET /api/v1/runs/{id}/findings` lists the findings, `GET /api/v1/runs/{id}/sarif` gives
them as SARIF 2.1.0.

## For runners

`/runner/v1/claim`, `/jobs/{id}/log`, `/jobs/{id}/model`, `/jobs/{id}/complete` with a
runner token (`rgr_...`). These are internal; they change with the programs.
