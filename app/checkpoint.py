"""Opt-in local snapshots. Keep state outside the project and lock by task name."""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


class CheckpointError(Exception):
    pass


def binding(workspace, model, endpoint, max_requests):
    return {
        "version": 1,
        "project": str(workspace.root),
        "model": model,
        "endpoint_hash": hashlib.sha256(endpoint.encode()).hexdigest(),
        "write": workspace.write,
        "commands": sorted(workspace.commands),
        "max_requests": max_requests,
    }


class Checkpoint:
    def __init__(self, path, config):
        self.path = path
        self.config = config

    @staticmethod
    def checksum(state):
        raw = json.dumps(state, sort_keys=True, ensure_ascii=True).encode()
        return hashlib.sha256(raw).hexdigest()

    def read_snapshot(self):
        if not self.path.is_file():
            raise CheckpointError("session_missing")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.pop("checksum", None) != self.checksum(data):
                raise CheckpointError("invalid_session")
            return data
        except KeyError, ValueError, RecursionError:
            raise CheckpointError("invalid_session") from None

    def forget(self):
        data = self.read_snapshot()
        if data["config"]["project"] != self.config["project"]:
            raise CheckpointError("session_config_mismatch")
        self.path.unlink()

    def load(self):
        try:
            data = self.read_snapshot()
            if data.get("config") != self.config:
                raise CheckpointError("session_config_mismatch")
            if data["phase"] == "executing":
                raise CheckpointError(
                    "outcome_unknown: check local changes before starting a new task"
                )
            if data["phase"] not in ("ready", "request", "done"):
                raise CheckpointError("invalid_session")
            if not all(
                k in data
                for k in ("stats", "messages", "previous", "pending", "executed", "files", "answer")
            ):
                raise CheckpointError("invalid_session")
            return data
        except KeyError, ValueError, RecursionError:
            raise CheckpointError("invalid_session") from None

    def save(self, **state):
        data = {"config": self.config, **state}
        data["checksum"] = self.checksum(data)
        payload = json.dumps(data, ensure_ascii=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", delete=False, dir=self.path.parent
            ) as file:
                temp = Path(file.name)
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.path)
        except OSError:
            raise CheckpointError("session_write_failed") from None
        finally:
            if temp:
                temp.unlink(missing_ok=True)


@contextmanager
def session(name, config, *, create=False, folder=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", name):
        raise CheckpointError("invalid_session_name")
    folder = Path(folder or (Path.home() / ".coding-agent-state")).resolve()
    if folder.is_relative_to(Path(config["project"])):
        raise CheckpointError("state_inside_workspace")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # SQLite arbitrates ownership across OS processes. The lock holds no private data.
    # A process crash closes the connection and releases the lock automatically.
    with closing(sqlite3.connect(folder / f"task-{name}.lock", timeout=0)) as guard:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise CheckpointError("session_busy") from None
        path = folder / f"task-{name}.json"
        if path.is_symlink():
            raise CheckpointError("invalid_session")
        if create and path.exists():
            raise CheckpointError("session_exists")
        yield Checkpoint(path, config)
