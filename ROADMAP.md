# Roadmap

What is open, in the order it is likely to matter. Nothing here is promised for a date.

## Before 1.0

- GitHub and GitLab against the real services, including the GitHub App.
- Runs with larger models on real repositories: the judgement of the reviewers, prompts,
  step limits, cost per change.
- Several runners at once; Docker as the engine for the runner's container.

## After 1.0

- Renovate runs twice per cycle (lookup, then update); one run could do both.
- Tests in the sandbox run without Git metadata; a repository whose tests read it fails.
- Building Python packages without a wheel while no registry is reachable.
- The parts shared with quality-guard (proxy, relay, sandbox, pairing) in one package.
- Post-quantum key exchange for the connections between the parts.
