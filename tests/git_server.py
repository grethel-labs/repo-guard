"""A real git server over HTTP for tests: ``git http-backend`` behind a small web server."""

from __future__ import annotations

import base64
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Dev",
    "GIT_AUTHOR_EMAIL": "dev@example.test",
    "GIT_COMMITTER_NAME": "Dev",
    "GIT_COMMITTER_EMAIL": "dev@example.test",
}
USERNAME = "repo-guard"
TOKEN = "tok-3f9a1c77d2"


def git(*arguments: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


class GitServer:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repositories = root / "repositories"
        self.repositories.mkdir(parents=True)
        self.unauthorized = 0
        expected = base64.b64encode(f"{USERNAME}:{TOKEN}".encode()).decode()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_arguments: object) -> None:
                return

            def _serve(self) -> None:
                if self.headers.get("Authorization") != f"Basic {expected}":
                    outer.unauthorized += 1
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="git"')
                    self.end_headers()
                    return
                path, _, query = self.path.partition("?")
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                environment = {
                    **GIT_ENV,
                    "GIT_PROJECT_ROOT": str(outer.repositories),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "REQUEST_METHOD": self.command,
                    "PATH_INFO": path,
                    "QUERY_STRING": query,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                    "REMOTE_USER": USERNAME,
                    "REMOTE_ADDR": "127.0.0.1",
                }
                done = subprocess.run(
                    ["git", "http-backend"],
                    input=body,
                    env=environment,
                    capture_output=True,
                    check=False,
                )
                head, _, payload = done.stdout.partition(b"\r\n\r\n")
                status = 200
                headers = []
                for line in head.decode().split("\r\n"):
                    name, _, value = line.partition(": ")
                    if name.lower() == "status":
                        status = int(value.split()[0])
                    elif name:
                        headers.append((name, value))
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                self._serve()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/{name}.git"

    def create(self, name: str, files: dict[str, str]) -> Path:
        """A repository with one commit on ``main``. Returns the bare repository."""
        bare = self.repositories / f"{name}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        git("init", "--quiet", "--bare", "--initial-branch", "main", str(bare), cwd=self.root)
        self.commit(name, "main", files, "initial", new=True)
        return bare

    def commit(
        self,
        name: str,
        branch: str,
        files: dict[str, str],
        message: str,
        *,
        new: bool = False,
        base: str = "main",
    ) -> str:
        """Adds a commit to a branch, as a developer would. Returns its id."""
        bare = self.repositories / f"{name}.git"
        clone = self.root / "clone"
        subprocess.run(["rm", "-rf", str(clone)], check=True)
        clone.mkdir()
        git("init", "--quiet", "--initial-branch", branch, ".", cwd=clone)
        if not new:
            source = branch if branch in self.branches(name) else base
            git("fetch", "--quiet", str(bare), source, cwd=clone)
            git("reset", "--quiet", "--hard", "FETCH_HEAD", cwd=clone)
        for path, content in files.items():
            target = clone / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        git("add", "--all", cwd=clone)
        git("commit", "--quiet", "-m", message, cwd=clone)
        git("push", "--quiet", str(bare), f"HEAD:refs/heads/{branch}", cwd=clone)
        return git("rev-parse", "HEAD", cwd=clone)

    def branches(self, name: str) -> list[str]:
        bare = self.repositories / f"{name}.git"
        return git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=bare).split()

    def head(self, name: str, branch: str) -> str:
        return git("rev-parse", f"refs/heads/{branch}", cwd=self.repositories / f"{name}.git")

    def show(self, name: str, ref: str, path: str) -> str:
        return git("show", f"{ref}:{path}", cwd=self.repositories / f"{name}.git")

    def log(self, name: str, ref: str, pattern: str = "%an <%ae>|%s") -> list[str]:
        bare = self.repositories / f"{name}.git"
        return git("log", f"--format={pattern}", ref, cwd=bare).splitlines()

    def changed(self, name: str, ref: str) -> list[str]:
        bare = self.repositories / f"{name}.git"
        return git("show", "--name-only", "--format=", ref, cwd=bare).split()
