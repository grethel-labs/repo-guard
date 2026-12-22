# OpsTend adapter

`adapter.yaml` describes repo-guard as an application for
[OpsTend](https://github.com/grethel-labs/opstend): a server and a runner as two services
of one application, HTTPS only.

- **Runner.** It has the field `nested_containers`, so its sandboxes and the cage around
  Renovate work inside OpsTend's sealed containers, without extra privileges or devices.
  On hosts with AppArmor this needs the first OpsTend release whose profile
  `opstend-nested` lets bubblewrap work (opstend#573); with an older one the runner stops
  at its start and says "no cage can be made here".
  Podman copies the layers of an image there instead of sharing them: count with up to
  6 GB for each image that own tests use.
- **Pairing.** Both parts get the same key from OpsTend. The runner fetches the server's
  certificate authority over the network and checks it with that key.
- **Services of the fleet.** With `uses`, OpsTend gives the server the address and a key of
  the vulnerability service ([advisories](https://github.com/grethel-labs/advisories)) and
  of the AI model service. What is set in the web app wins.

`adapter.schema.json` is a copy of OpsTend's adapter schema; a test checks the adapter
against it on every change. Each release has the file `opstend-adapter.yaml`: this adapter
with the version and the image of the release, pinned by digest. OpsTend reads that one.
