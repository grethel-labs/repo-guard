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
| `REPO_GUARD_RUNNER_TOKEN` | | | server and runner side by side: the same key for both, at least 24 characters. The runner then fetches the server's authority itself and checks it with the key; no shared folder is needed |
| `REPO_GUARD_MODEL` | | | server in OpsTend: id of a model at the AI service OpsTend provides |
| `REPO_GUARD_NESTED` | `--nested` | | `yes`: the runner is in an unprivileged container (see below) |
| `REPO_GUARD_WORK` | `--work` | `/work` | runner: scratch directory |
| `REPO_GUARD_RENOVATE`, `_PODMAN`, `_RELAY`, `_SBOM` | | `renovate`, `podman`, `/usr/local/libexec/repo-guard/relay`, `syft` | runner: the tools; `_SBOM=none` leaves the SBOM step out |

Everything else is set in the web app.

### The first start

1. Open the server's address and make the first account (a password of at least 10
   characters). It needs the **setup code** from the file `setup-code` in the data
   directory, so that nobody else on the network can take a new server:
   `podman exec SERVER cat /data/setup-code`. The file is gone afterwards.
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
| `required_checks` | none | checks that have to succeed, each as `name` and `app`, see below |
| `ci_files` | `human` | a change touching CI definitions needs a person; `auto` follows the other settings |
| `merge_method` | `squash` | `merge`, `squash`, `rebase` |
| `minimum_release_age_days` | 3 | waiting time for new releases; updates that fix a known vulnerability skip it |
| `scan_interval_hours` | 6 | how often the repository is looked at |
| `scan_on_push` | yes | look again soon after a watched branch moved (at most every 30 minutes) |
| `build_wrappers` | no | Renovate may run the repository's Gradle wrapper |
| `max_open_changes` | 5 | open pull requests at one time |

### Changes too large to read

A list of changed files or of check results that the platform does not give in full is
not used. The change is left to a person, whatever the policy says.

### Required checks

A required check is met only when the named app's check of that name succeeded on the
commit that is merged. No result, a result still running, `skipped` and `neutral` do not
count, and it is looked at once more right before the merge, also when a person merges.
It applies whatever `require_ci` says. A check that did not succeed, or that gives no
result within the CI waiting time, is left to a person.

`app` is the app's slug on GitHub (`github-actions` for workflows); a commit status
there names no app and does not count. Forgejo and GitLab know no apps: give the account
that sets the status. Anyone who may change a workflow of the repository may also change
what a workflow's check does, so keep `ci_files` on `human`.

Without a model for a role that a change needs, the change waits for a person, with the
reason in the web app and in the comment on the pull request.

### Own tests

repo-guard guesses install and test commands from the files in the repository root
(Node with npm, pnpm or yarn; Python with pip or uv; Go; Rust; Maven). The guess is shown
under **Own tests** on the repository page and can be replaced: an image, install
commands (network only to the registries you choose), prepare commands and test commands
(both without network) and extra hosts. If a package downloads something in its install
script, put that command under install and add the host. A
repository that cannot be tested has a failed gate, not a passed one.

### Watched branches

The default branch is always watched. Name others on the repository page, for example a
release branch: they are checked for known vulnerabilities and get update pull requests of
their own.

### Asking from a pipeline

Make a token under **Settings → API tokens** that may only ask for checks of one
repository, and store it as a secret of the pipeline:

```sh
run=$(curl -sS --fail-with-body --cacert ca.pem "$REPO_GUARD/api/v1/runs" \
  -H "Authorization: Bearer $REPO_GUARD_TOKEN" -H "Content-Type: application/json" \
  -d "{\"repo\": \"acme/app\", \"sha\": \"$COMMIT\", \"base\": \"main\", \"status\": true}" | jq .id)
```

Then ask `GET /api/v1/runs/$run` until `state` is not `queued`. With `status` the commit
also gets the result as a commit status, so the pipeline need not wait. See
[API](api.md#checks-for-pipelines).

## Backups

Back up `/data`: the database and `secret.key` belong together. The database alone is
useless without the key, which is the point of keeping them apart in a backup: store them
in different places if the backup system is not as trusted as the host.

## The runner and Podman

**In OpsTend** use the [adapter](../integration/opstend/README.md). **In another
unprivileged container** start the runner as user 12022 with `--nested`; the container
needs `--security-opt unmask=/proc/*` and nothing else. Images for tests take several
times their size there.

**In a container of your own rootless Podman**, as in `examples/compose.yaml`, the runner starts sandboxes with Podman inside its own container. That
needs the paths under `/proc` and `/sys` visible (`--security-opt unmask=ALL`) and
`/dev/fuse` for the overlay file system. The image sets up the rest (user namespace
ranges, storage under `/var/lib/repo-guard/sandboxes`, file capabilities on the two
id-mapping helpers). Keep that volume: it holds the images of the sandboxes.

On a host that runs the runner directly, rootless Podman is used as it is, and
`bubblewrap` has to be installed. Ubuntu 24.04 forbids user namespaces to programs without
an AppArmor profile; bubblewrap needs one there.

## Measured

On one development machine with a repository of one dependency:

- with the stand-in model, from the end of the scan to the last review: 31 seconds, most
  of it the download of the image for the tests;
- with a 4B model on 16 CPU threads: about 3 minutes from scan to merge.

In OpsTend's nested mode the image `node:24` takes 5.9 GB in the runner's store. This says
little about large repositories.

## Not tried

Docker as the engine, GitHub and GitLab against the real services, several runners at
once, load.
