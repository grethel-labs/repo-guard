# OpsTend adapter

`adapter.yaml` describes repo-guard as an application for
[OpsTend](https://github.com/grethel-labs/opstend): a server and a runner as two
services of one application, HTTPS only.

**Status: draft.** What was checked: the file is valid against `adapter.schema.json`, a
copy of the adapter schema of OpsTend (a test in this repository checks that on every
change), and its settings are settings of the programs. What was not: OpsTend has not
installed it, and the image it names exists only after the first release.

## What is missing in the adapter format

- The runner starts Podman containers inside its own container. That needs
  `--security-opt unmask=ALL` and `--device /dev/fuse`. A service in the adapter format
  cannot ask for either. Until it can, the runner of this adapter starts, polls and runs
  Renovate, but cannot start a sandbox, so own tests fail with that reason.
- The format has no field that says "this application uses the vulnerability-data and
  ai-model services". The addresses and keys of [advisories](https://github.com/grethel-labs/advisories)
  and of the model service are entered in repo-guard's web app by hand.
