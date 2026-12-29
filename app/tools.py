"""Explicit workspace permissions for a local, trusted project."""

import hashlib
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

MAX_BYTES = 16 * 1024
DENIED = {".git", ".ssh", ".aws", ".gnupg", ".venv", ".claude", ".netrc", ".npmrc", ".pypirc"}


class ToolError(Exception):
    pass


def schema(name, description, *fields):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {field: {"type": "string"} for field in fields},
                "required": list(fields),
                "additionalProperties": False,
            },
        },
    }


class Workspace:
    def __init__(self, root, *, write=False, commands=()):
        self.root = Path(root).resolve()
        self.write = write
        self.commands = tuple(commands)
        self.executed = set()
        self.files = {}

    def unchanged(self, files):
        """Reject stale context before resuming, including missing or replaced files."""
        for name, digest in files.items():
            try:
                with self.path(name).open("rb") as stream:
                    data = stream.read(MAX_BYTES + 1)
                if hashlib.sha256(data).hexdigest() != digest:
                    return False
            except ToolError, OSError, ValueError:
                return False
        return True

    def schemas(self):
        result = [schema("Read", "Read a UTF-8 project file using its relative path.", "file_path")]
        if self.write:
            result.append(
                schema("Write", "Atomically write a UTF-8 project file.", "file_path", "content")
            )
        if self.commands:
            result.append(
                schema(
                    "Bash",
                    "Run one approved command exactly as listed: " + ", ".join(self.commands),
                    "command",
                )
            )
        return result

    def path(self, value):
        path = Path(value)
        if not path.parts or path.anchor or "\x00" in value or ":" in value or "\\" in value:
            raise ToolError("path_denied")
        current = self.root
        for part in path.parts:
            key = part.casefold().rstrip(" .")
            current = current / part
            if (
                not key
                or key in DENIED
                or key.startswith(".env")
                or key.endswith((".pem", ".key", ".p12"))
                or current.is_symlink()
                or current.is_junction()
            ):
                raise ToolError("path_denied")
        target = current.resolve()
        if not target.is_relative_to(self.root) or target == self.root:
            raise ToolError("path_denied")
        if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
            raise ToolError("path_denied")
        return target

    def execute(self, name, args, remaining):
        fields = {
            s["function"]["name"]: s["function"]["parameters"]["required"] for s in self.schemas()
        }
        if name not in fields:
            raise ToolError("tool_denied")
        if (
            not isinstance(args, dict)
            or set(args) != set(fields[name])
            or not all(isinstance(v, str) for v in args.values())
        ):
            raise ToolError("invalid_arguments")
        try:
            if name == "Bash":
                return self.run_command(args["command"], remaining)
            path = self.path(args["file_path"])
            if name == "Read":
                with path.open("rb") as file:
                    content = file.read(MAX_BYTES + 1)
                if len(content) > MAX_BYTES:
                    raise ToolError("file_too_large")
                text = content.decode("utf-8")
                self.files[args["file_path"]] = hashlib.sha256(content).hexdigest()
                return text
            content = args["content"].encode("utf-8")
            if len(content) > MAX_BYTES:
                raise ToolError("file_too_large")
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                temporary = Path(tmp.name)
                try:
                    tmp.write(content)
                    tmp.close()
                    if path.exists():
                        temporary.chmod(path.stat().st_mode & 0o777)
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            self.files[args["file_path"]] = hashlib.sha256(content).hexdigest()
            return "File written successfully"
        except FileNotFoundError:
            raise ToolError("file_not_found") from None
        except OSError, ValueError, RuntimeError:
            raise ToolError("tool_failed") from None

    def run_command(self, command, remaining):
        if command not in self.commands or not command.strip():
            raise ToolError("command_denied")
        if command in self.executed:
            raise ToolError("already_executed")
        self.executed.add(command)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG", "VIRTUAL_ENV"}
        }
        with tempfile.TemporaryFile() as output:
            try:
                proc = subprocess.run(
                    shlex.split(command),
                    shell=False,
                    check=False,
                    cwd=self.root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=min(remaining, 15),
                )
            except subprocess.TimeoutExpired:
                raise ToolError("command_timeout") from None
            output.seek(0)
            data = output.read(MAX_BYTES + 1)
        text = data[:MAX_BYTES].decode("utf-8", errors="replace")
        if len(data) > MAX_BYTES:
            text += "\n[output truncated]"
        return f"exit={proc.returncode}\n{text}"
