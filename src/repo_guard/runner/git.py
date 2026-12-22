"""Git for a runner, set up so that a foreign repository cannot use it against us.

Git's own data lives outside the checkout that agents and tests see. The credential
is handed to git through the environment for the one command that needs it; it is
never written to a file or a command line. Hooks and the user's and the system's
configuration are switched off.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
from collections.abc import Iterable
from pathlib import Path

from repo_guard.wire import GitCredential

FETCH_DEPTH = 50
GIT_SECONDS = 600
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")
_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class GitError(Exception):
    """A git command failed; the text is git's own, with secrets removed."""


def check_branch(name: str) -> str:
    if not _BRANCH.match(name) or ".." in name or name.endswith(("/", ".lock")):
        raise GitError(f"not a branch name this runner accepts: {name!r}")
    return name


def check_sha(sha: str) -> str:
    if not _SHA.match(sha):
        raise GitError(f"not a commit id: {sha!r}")
    return sha


class Git:
    def __init__(
        self,
        git_dir: Path,
        tree: Path,
        url: str,
        credential: GitCredential,
        *,
        ca_file: Path | None = None,
        home: Path,
    ) -> None:
        if not url.startswith(("https://", "http://")):
            raise GitError("only repositories reached over HTTP(S) are supported")
        self._git_dir = git_dir
        self._tree = tree
        self._url = url
        self._credential = credential
        self._ca_file = ca_file
        self._home = home

    @property
    def tree(self) -> Path:
        return self._tree

    def _environment(self, *, remote: bool) -> dict[str, str]:
        settings = {
            "core.hooksPath": os.devnull,
            "core.fsmonitor": "false",
            "submodule.recurse": "false",
            "fetch.recurseSubmodules": "false",
            "protocol.file.allow": "never",
            "credential.helper": "",
            "advice.detachedHead": "false",
            "gc.auto": "0",
            "commit.gpgSign": "false",
        }
        if self._ca_file:
            settings["http.sslCAInfo"] = str(self._ca_file)
        if remote:
            pair = f"{self._credential.username}:{self._credential.token}".encode()
            settings["http.extraHeader"] = "Authorization: Basic " + base64.b64encode(pair).decode()
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self._home),
            "GIT_DIR": str(self._git_dir),
            "GIT_WORK_TREE": str(self._tree),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": str(len(settings)),
            "LC_ALL": "C",
        }
        for index, (key, value) in enumerate(settings.items()):
            environment[f"GIT_CONFIG_KEY_{index}"] = key
            environment[f"GIT_CONFIG_VALUE_{index}"] = value
        return environment

    async def _run(
        self,
        *arguments: str,
        remote: bool = False,
        check: bool = True,
        extra: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=self._tree,
            env={**self._environment(remote=remote), **(extra or {})},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), GIT_SECONDS)
        except TimeoutError as error:
            process.kill()
            await process.wait()
            raise GitError(f"git {arguments[0]} did not finish in {GIT_SECONDS} seconds") from error
        text = output.decode(errors="replace").replace(self._credential.token, "***")
        if check and process.returncode != 0:
            raise GitError(f"git {arguments[0]} failed: {text.strip()[-2000:]}")
        return process.returncode or 0, text

    async def checkout(self, branch: str) -> str:
        """Fetches a branch into an empty checkout. Returns the commit it points to."""
        check_branch(branch)
        self._tree.mkdir(parents=True, exist_ok=True)
        self._home.mkdir(parents=True, exist_ok=True)
        await self._run("init", "--quiet", "--initial-branch", "work")
        await self._run(
            "fetch",
            "--quiet",
            f"--depth={FETCH_DEPTH}",
            "--no-tags",
            "--no-recurse-submodules",
            self._url,
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            remote=True,
        )
        await self._run(
            "checkout", "--quiet", "--force", "-B", "work", f"refs/remotes/origin/{branch}"
        )
        return await self.head()

    async def checkout_commit(self, sha: str) -> str:
        """Fetches one commit, whatever branch it is on, into the checkout."""
        check_sha(sha)
        self._tree.mkdir(parents=True, exist_ok=True)
        self._home.mkdir(parents=True, exist_ok=True)
        if not self._git_dir.is_dir():
            await self._run("init", "--quiet", "--initial-branch", "work")
        await self._run(
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            self._url,
            sha,
            remote=True,
        )
        await self._run("checkout", "--quiet", "--force", "--detach", sha)
        await self._run("clean", "--quiet", "-ffdx")
        return await self.head()

    async def head(self) -> str:
        _, text = await self._run("rev-parse", "HEAD")
        return text.strip()

    async def files(self) -> list[str]:
        _, text = await self._run("ls-files", "-z")
        return [name for name in text.split("\x00") if name]

    async def commit(self, paths: Iterable[str], message: str, *, name: str, email: str) -> bool:
        """Commits exactly these paths, as this author. Returns False when nothing changed."""
        chosen = [f":(literal){path}" for path in sorted(set(paths))]
        if not chosen:
            return False
        await self._run("add", "--all", "--", *chosen)
        code, _ = await self._run("diff", "--cached", "--quiet", check=False)
        if code == 0:
            return False
        identity = {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }
        await self._run("commit", "--quiet", "--no-verify", "-m", message, extra=identity)
        return True

    async def push(self, branch: str) -> bool:
        """Pushes without force. Returns False when the branch moved in the meantime."""
        check_branch(branch)
        code, text = await self._run(
            "push", "--quiet", self._url, f"HEAD:refs/heads/{branch}", remote=True, check=False
        )
        if code == 0:
            return True
        if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
            return False
        raise GitError(f"git push failed: {text.strip()[-2000:]}")

    async def revert(self, sha: str, *, name: str, email: str) -> None:
        """Adds a commit that undoes ``sha``, which must be in the fetched history."""
        check_sha(sha)
        _, parents = await self._run("rev-list", "--parents", "-n", "1", sha)
        mainline = ["-m", "1"] if len(parents.split()) > 2 else []
        identity = {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }
        await self._run("revert", "--no-edit", *mainline, sha, extra=identity)
