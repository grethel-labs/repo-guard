"""The files an agent may see and change, and the rules for both.

An agent works on a checkout that came from someone else's repository. Every
path it names is checked here: it must stay inside the checkout, may never touch
Git's own data, and may not write what the role is not allowed to write.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import Any

from repo_guard.agents.loop import AgentTool, ToolError
from repo_guard.ai.chat import ToolSpec
from repo_guard.policy import is_ci_file

MAX_FILE_BYTES = 400_000
MAX_LISTED = 500
MAX_MATCHES = 100
SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "target", "dist", "build"})
_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testing", "e2e"})
_TEST_MARKS = (".test.", ".spec.", "_test.", "-test.")
_TEST_ENDS = ("Test.java", "Tests.java", "Test.kt", "Tests.cs", "_test.go", "_spec.rb")

WriteRule = Callable[[str], str]  # returns the reason a path may not be written, or ""


def is_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    if _TEST_DIRS.intersection(pure.parts[:-1]):
        return True
    name = pure.name
    return (
        name.startswith("test_")
        or any(mark in name for mark in _TEST_MARKS)
        or name.endswith(_TEST_ENDS)
    )


def only_tests(path: str) -> str:
    return "" if is_test_path(path) else "the tester may only write test files"


def anything(_path: str) -> str:
    return ""


class Workspace:
    def __init__(self, root: Path, write_rule: WriteRule = anything) -> None:
        self._root = Path(os.path.realpath(root))
        self._write_rule = write_rule
        self.written: set[str] = set()
        self.deleted: set[str] = set()

    @property
    def root(self) -> Path:
        return self._root

    def changed(self) -> bool:
        return bool(self.written or self.deleted)

    def locate(self, name: str, *, write: bool = False) -> tuple[Path, str]:
        """Returns the real path and its place inside the checkout, or refuses.

        The rules are applied to where the path really leads, so a link inside
        the checkout cannot be used to reach what its name would be refused for.
        """
        if not name or "\x00" in name:
            raise ToolError("A path is needed.")
        pure = PurePosixPath(name)
        if pure.is_absolute() or ".." in pure.parts:
            raise ToolError(f"{name}: only paths inside the repository are allowed.")
        target = self._root / pure.as_posix()
        if write and target.is_symlink():
            raise ToolError(f"{name}: links are not written through.")
        real = Path(os.path.realpath(target))
        if real != self._root and self._root not in real.parents:
            raise ToolError(f"{name}: the path leaves the repository through a link.")
        relative = real.relative_to(self._root).as_posix()
        if ".git" in pure.parts or ".git" in PurePosixPath(relative).parts:
            raise ToolError(f"{name}: Git's own data is off limits.")
        if not write:
            return real, relative
        if relative == ".":
            raise ToolError("A file path is needed.")
        if is_ci_file(relative):
            raise ToolError(f"{name}: pipeline files are changed by people only.")
        reason = self._write_rule(relative)
        if reason:
            raise ToolError(f"{name}: {reason}.")
        return real, relative

    def read(self, name: str) -> str:
        path, _ = self.locate(name)
        if not path.is_file():
            raise ToolError(f"{name}: there is no such file.")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ToolError(f"{name}: the file is larger than {MAX_FILE_BYTES} bytes.")
        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ToolError(f"{name}: the file is not text.") from error

    def write(self, name: str, content: str) -> str:
        path, relative = self.locate(name, write=True)
        if len(content.encode()) > MAX_FILE_BYTES:
            raise ToolError(f"{name}: the content is larger than {MAX_FILE_BYTES} bytes.")
        if path.is_dir():
            raise ToolError(f"{name}: this is a directory.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self.written.add(relative)
        self.deleted.discard(relative)
        return relative

    def delete(self, name: str) -> str:
        path, relative = self.locate(name, write=True)
        if not path.is_file():
            raise ToolError(f"{name}: there is no such file.")
        path.unlink()
        self.deleted.add(relative)
        self.written.discard(relative)
        return relative

    def listing(self, name: str) -> list[str]:
        path, relative = self.locate(name or ".")
        if not path.is_dir():
            raise ToolError(f"{name}: there is no such directory.")
        prefix = "" if relative == "." else relative + "/"
        entries = []
        for entry in sorted(path.iterdir(), key=lambda item: item.name):
            if entry.name == ".git":
                continue
            entries.append(prefix + entry.name + ("/" if entry.is_dir() else ""))
        return entries

    def search(self, text: str, name: str) -> list[str]:
        start, _ = self.locate(name or ".")
        if not start.exists():
            raise ToolError(f"{name}: there is no such path.")
        matches: list[str] = []
        for path in self._files(start):
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(lines, 1):
                if text in line:
                    where = path.relative_to(self._root).as_posix()
                    matches.append(f"{where}:{number}: {line.strip()[:200]}")
                    if len(matches) >= MAX_MATCHES:
                        return matches
        return matches

    def _files(self, start: Path) -> list[Path]:
        if start.is_file():
            return [start]
        found: list[Path] = []
        for directory, names, files in os.walk(start):
            names[:] = sorted(name for name in names if name not in SKIPPED_DIRS)
            found.extend(
                Path(directory) / file
                for file in sorted(files)
                if not (Path(directory) / file).is_symlink()
            )
        return found


def _schema(required: tuple[str, ...] = (), **properties: tuple[str, str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            name: {"type": kind, "description": description}
            for name, (kind, description) in properties.items()
        },
        "required": list(required),
        "additionalProperties": False,
    }


def workspace_tools(
    workspace: Workspace, run_checks: Callable[[], Awaitable[str]] | None = None
) -> list[AgentTool]:
    """The tools of a file-changing agent. Without ``run_checks`` it cannot run tests."""

    async def list_files(arguments: dict[str, Any]) -> str:
        entries = workspace.listing(arguments.get("path", "."))
        cut = "\n[cut: more entries]" if len(entries) > MAX_LISTED else ""
        return "\n".join(entries[:MAX_LISTED]) + cut or "(empty)"

    async def read_file(arguments: dict[str, Any]) -> str:
        lines = workspace.read(arguments["path"]).splitlines()
        first = max(arguments.get("first_line", 1), 1)
        last = min(arguments.get("last_line", len(lines)), len(lines))
        body = "\n".join(lines[first - 1 : last])
        return f"[lines {first}-{last} of {len(lines)}]\n{body}"

    async def search(arguments: dict[str, Any]) -> str:
        matches = workspace.search(arguments["text"], arguments.get("path", "."))
        cut = "\n[cut: more matches]" if len(matches) >= MAX_MATCHES else ""
        return "\n".join(matches) + cut if matches else "No match."

    async def write_file(arguments: dict[str, Any]) -> str:
        return f"Wrote {workspace.write(arguments['path'], arguments['content'])}."

    async def replace_in_file(arguments: dict[str, Any]) -> str:
        content = workspace.read(arguments["path"])
        count = content.count(arguments["old"])
        if count != 1:
            raise ToolError(f"The old text occurs {count} times; it must occur exactly once.")
        changed = content.replace(arguments["old"], arguments["new"])
        return f"Changed {workspace.write(arguments['path'], changed)}."

    async def delete_file(arguments: dict[str, Any]) -> str:
        return f"Deleted {workspace.delete(arguments['path'])}."

    path = ("string", "Path inside the repository, with forward slashes.")
    tools = [
        AgentTool(
            ToolSpec(
                name="list_files",
                description="Lists one directory of the repository. Directories end in a slash.",
                parameters=_schema(path=("string", "Directory; leave out for the top.")),
            ),
            list_files,
        ),
        AgentTool(
            ToolSpec(
                name="read_file",
                description="Reads a text file, or a range of its lines.",
                parameters=_schema(
                    ("path",),
                    path=path,
                    first_line=("integer", "First line to read, from 1."),
                    last_line=("integer", "Last line to read."),
                ),
            ),
            read_file,
        ),
        AgentTool(
            ToolSpec(
                name="search",
                description=(
                    "Finds lines that contain a text, exactly as given (no pattern "
                    "language). Returns path, line number and line."
                ),
                parameters=_schema(
                    ("text",),
                    text=("string", "The text to find."),
                    path=("string", "File or directory to search; leave out for all."),
                ),
            ),
            search,
        ),
        AgentTool(
            ToolSpec(
                name="write_file",
                description="Creates a file or replaces its whole content.",
                parameters=_schema(
                    ("path", "content"), path=path, content=("string", "The full new content.")
                ),
            ),
            write_file,
        ),
        AgentTool(
            ToolSpec(
                name="replace_in_file",
                description=(
                    "Replaces one piece of text in a file. The old text must occur exactly "
                    "once, so include enough of its surroundings."
                ),
                parameters=_schema(
                    ("path", "old", "new"),
                    path=path,
                    old=("string", "The text to replace."),
                    new=("string", "The text to put there."),
                ),
            ),
            replace_in_file,
        ),
        AgentTool(
            ToolSpec(
                name="delete_file",
                description="Deletes a file.",
                parameters=_schema(("path",), path=path),
            ),
            delete_file,
        ),
    ]
    if run_checks:

        async def checks(_arguments: dict[str, Any]) -> str:
            return await run_checks()

        tools.append(
            AgentTool(
                ToolSpec(
                    name="run_checks",
                    description=(
                        "Installs the dependencies and runs the repository's tests on the "
                        "current files, in a sandbox without network. Takes minutes. "
                        "Returns the result and the end of the output."
                    ),
                    parameters=_schema(),
                ),
                checks,
            )
        )
    return tools
