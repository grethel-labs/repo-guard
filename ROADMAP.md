# Roadmap

What is open, in the order it is likely to matter. Nothing here is promised for a date.

## Before 1.0

- A run with a real model for the fixer, tester and reviewers, and the findings of that
  run (prompts, step limits, cost per change).
- GitHub and GitLab against the real services, including the GitHub App.
- The SBOM step with syft in the published image.
- Docker as the engine for the runner's container.
- Several runners at once.

## After 1.0

- Renovate runs twice per cycle (lookup, then update); one run could do both.
- Tests in the sandbox run without Git metadata; a repository whose tests read it fails.
- Post-quantum key exchange for the connections between the parts.
