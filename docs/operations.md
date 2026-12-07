# Operations

## Running

```sh
podman compose -f examples/compose.yaml up -d
```

The image holds both programs: `repo-guard server` (the default command) and
`repo-guard runner`. Several runners can serve one server; each needs its own token
(**Settings → Runners**).

### Settings of the programs

| Environment | Flag | Default | |
| --- | --- | --- | --- |
| `REPO_GUARD_DATA` | `--data` | `/data` | data directory of the server |
| `REPO_GUARD_PORT` | `--port` | `8443` | |
| `REPO_GUARD_TLS` | `--tls` | `auto` | `auto`: own authority; `off`: behind a TLS proxy; `CERT:KEY`: your files |
| `REPO_GUARD_NAMES` | `--name` | | names and addresses for the certificate, comma separated |
| `REPO_GUARD_HANDOVER` | `--handover` | | directory shared with a local runner (token and `ca.pem`) |
| `REPO_GUARD_SERVER` | `--server` | | runner: address of the server |
| `REPO_GUARD_TOKEN_FILE`, `REPO_GUARD_CA_FILE` | | | runner: token and the authority's certificate |
| `REPO_GUARD_WORK` | `--work` | `/work` | runner: scratch directory |
| `REPO_GUARD_RENOVATE`, `_PODMAN`, `_RELAY`, `_SBOM` | | `renovate`, `podman`, `/usr/local/libexec/repo-guard/relay`, `syft` | runner: the tools; `_SBOM=none` leaves the SBOM step out |

Everything else is set in the web app.

### The first start

1. Open the server's address and make the first account (at least 10 characters). The
   form is only offered while there is no account.
2. **Settings → Connections**: platform, address and a token. GitHub also accepts a GitHub
   App (installation tokens are made per repository and last an hour). Give the token
   the rights to read and write code and pull requests and to read commit statuses.
3. **Settings → Models**: an OpenAI-compatible endpoint (base address ending in `/v1`) or
   the Anthropic API, with an explicit model id. **Test** sends one short request. Then
   **Agents**: which model serves the fixer, tester and reviewers.
4. **Repositories**: `owner/name`. The first scan starts at once.

For Renovate, an optional token for github.com avoids GitHub's limits on anonymous
requests (release notes). A token without any permission is enough.

### TLS

With `--tls auto` the server makes an authority and a certificate for the names you give
(plus `localhost`, `127.0.0.1`, `::1`) in `<data>/tls`. The authority's certificate is
`ca.pem`; clients and runners that should trust it get that file. The key of the authority
never leaves the data directory. Certificates last 397 days and are renewed at 30 days
before the end or when the names change.

## Policy

Set per repository and as a default (**Settings → Default policy**); a repository's own
values win.

| Setting | Default | Meaning |
| --- | --- | --- |
| `automerge` | patch, minor, pin, digest | kinds of update merged without a person; `major`, `lockfile`, `other` are possible |
| `review` | `agents` | `agents`: every reviewer must approve; `none`: tests and pipeline decide |
| `reviewers` | security, behaviour, scope | roles that review |
| `max_rounds` | 3 | fixer rounds before a person is asked |
| `own_tests` | `required` | `required`: own tests in the sandbox must pass; `off`: not run |
| `write_tests` | yes | run the tester once per change |
| `require_ci` | `when-present` | `always`, `when-present` or `never` |
| `ci_files` | `human` | a change touching CI definitions needs a person; `auto` follows the other settings |
| `merge_method` | `squash` | `merge`, `squash`, `rebase` |
| `minimum_release_age_days` | 3 | waiting time for new releases; updates that fix a known vulnerability skip it |
| `scan_interval_hours` | 6 | how often the repository is looked at |
| `max_open_changes` | 5 | open pull requests at one time |

Without a model for a role that a change needs, the change waits for a person, with the
reason in the web app and in the comment on the pull request.

### Own tests

repo-guard guesses install and test commands from the files in the repository root
(Node with npm, pnpm or yarn; Python with pip or uv; Go; Rust; Maven). The guess is shown
under **Own tests** on the repository page and can be replaced: an image, install
commands (network only to registries), test commands (no network) and extra hosts. A
repository that cannot be tested has a failed gate, not a passed one.

## Backups

Back up `/data`: the database and `secret.key` belong together. The database alone is
useless without the key, which is the point of keeping them apart in a backup: store them
in different places if the backup system is not as trusted as the host.

## The runner and Podman

The runner starts sandboxes with Podman inside its own container. In a rootless container
that needs the paths under `/proc` and `/sys` visible (`--security-opt unmask=ALL`) and
`/dev/fuse` for the overlay file system. The image sets up the rest (user namespace
ranges, storage under `/var/lib/repo-guard/sandboxes`, file capabilities on the two
id-mapping helpers). Keep that volume: it holds the images of the sandboxes.

On a host that runs the runner directly, rootless Podman is used as it is (version 4.9 was the one tried).

## Measured

On one development machine, with the stand-in model and a repository of one dependency:
from the end of the scan to the merge took 8 seconds, including the tester agent and the
tests in the sandbox. This says little about real repositories; installing dependencies
and a real model take most of the time there.

## Not tried

Docker as the engine, GitHub and GitLab against the real services, the SBOM step, a real
model, several runners at once, load.
