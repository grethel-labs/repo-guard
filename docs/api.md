# API

The web app uses a JSON API under `/api/v1`. Its description is
[`openapi.json`](openapi.json) (OpenAPI 3.1; a test checks that it is current), and a
running server serves it at `/api/openapi.json` with a browsable page at `/api/docs`.

## Signing in

- **Browser:** `POST /api/v1/login` with `{"name", "password"}` sets the session cookie
  `rg_session` (HttpOnly, SameSite=Strict, Secure on HTTPS). Calls that change something
  must carry the header `X-Requested-With: repo-guard`.
- **Programs:** an API token (**Settings → API tokens**) sent as
  `Authorization: Bearer rgt_...` (RFC 6750). No CSRF header is needed.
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

## For runners

`/runner/v1/claim`, `/jobs/{id}/log`, `/jobs/{id}/model`, `/jobs/{id}/complete` with a
runner token (`rgr_...`). These are internal; they change with the programs.
