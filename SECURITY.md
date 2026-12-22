# Security

## Reporting a vulnerability

Use [private vulnerability reporting](https://github.com/grethel-labs/repo-guard/security/advisories/new)
on GitHub. Please do not open a public issue for a vulnerability.

## What to expect from repo-guard

- **Foreign code runs only in the sandbox.** The repository's install and test commands
  run in a Podman container without a network and without capabilities; while
  dependencies are installed, the only way out is a proxy that lets through the registries
  this project needs and refuses private address ranges and requests meant for another
  host. Install scripts of npm packages and the tests run with that way closed.
- **Renovate runs in a cage.** It sees the image read-only, its own folder and the
  credential of the connection it works for, not the runner's token, other jobs or the
  local network. It runs no scripts and no build wrappers of the repository.
- **Keys stay on the server.** Platform tokens, model keys and the OSV key are sealed with
  AES-GCM in the database; `secret.key` beside it is the key. The web API never returns a
  key. A runner gets the credential of one repository per job, and its agents reach the
  model only through the server, with a budget per job.
- **No self-approval.** The agent that writes code never reviews it. A reviewer's answer
  that is not a valid verdict is an error, and an error never approves. A check that could
  not run is a failure.
- **Merges name the reviewed commit.** If the branch moved, the platform refuses.
- **A new server cannot be taken over.** The first account needs a code from the data
  directory.
- **Web app.** Local accounts (scrypt), session cookie `HttpOnly` and `SameSite=Strict`,
  a CSRF header on every call that changes something, five failed logins block a name for
  a minute, a content security policy without inline code, a limit on body size.
- **TLS** by default, with an authority of its own that stays in the data directory.

## What it does not protect against

- **A package manager that Renovate starts.** What a repository's files make it do in the
  cage, it does with that connection's credential at hand and with the public internet
  reachable. A GitHub App or a token for few repositories keeps this small.
- **Python packages without a wheel.** Building them runs their code while PyPI (and only
  PyPI) is reachable.
- **Anyone who can read the data volume** has the database and `secret.key`: both are
  needed together, and both are in `/data`. Keep backups of the two apart if the backup
  store is less trusted than the host.
- **A token with too much power.** A personal access token gives the runner the
  operator's rights in the platform, not one repository's. A GitHub App gives it a token
  for one repository. Prefer the App, or a token that can reach only the repositories
  you list.
- **A malicious update that passes the tests and the reviewers.** The reviewers are
  language models and can be wrong. Keep `automerge` to the kinds of update you accept
  that risk for, and leave major updates and CI changes with a person (the defaults).
- **The runner's host.** Podman keeps tests away from it, but a container escape would
  reach it. Run runners on machines that hold nothing else of value.

## Checking a release

Images are signed with cosign (keyless), carry a CycloneDX SBOM and a build provenance
attestation. The release notes give the command.
