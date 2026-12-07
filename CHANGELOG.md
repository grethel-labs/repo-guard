# Changelog

## 0.1.0 - unreleased

First version.

- Server with web app (English and German), runner, and one image for both.
- GitHub, GitLab and Forgejo/Gitea.
- Renovate as the engine, OSV API for vulnerabilities, own tests in a Podman sandbox.
- Tester, fixer and reviewer agents over OpenAI Chat Completions or the Anthropic API.
- Auto-merge by policy, after reviews of the reviewed commit; revert pull request when
  the default branch breaks after a merge.
