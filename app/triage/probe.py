"""Try reversible source changes against the same tests, in fresh, trusted snapshots."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

LIMIT = 512 * 1024
TOTAL = 8 * 1024 * 1024


class Uncertain(Exception):
    """A public stop reason. Never include test output, paths supplied by git or model data."""


def capture(root):
    """No .git, local config, bytecode, credential files or arbitrary untracked assets."""
    files = {}
    remaining = TOTAL
    for folder, suffix in (
        ("app", ".py"),
        ("tests", ".py"),
        ("bench", ".py"),
        ("docs/measurements", ".json"),
    ):
        base = root / folder
        for parent in (base, base.parent):
            if parent.is_symlink() or parent.is_junction():
                raise Uncertain("unsafe_entry")
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or path.is_junction():
                raise Uncertain("unsafe_entry")
            if path.suffix != suffix or not path.is_file():
                continue
            if path.stat().st_size > LIMIT or len(files) >= 256:
                raise Uncertain("snapshot_limit")
            data = path.read_bytes()
            remaining -= len(data)
            if remaining < 0:
                raise Uncertain("snapshot_limit")
            files[path.relative_to(root).as_posix()] = data
    project = root / "pyproject.toml"
    if project.is_file() and not project.is_symlink() and project.stat().st_size <= LIMIT:
        files["pyproject.toml"] = project.read_bytes()
    return files


def application(path):
    return (
        path.startswith("app/")
        and path.endswith(".py")
        and not path.startswith("app/triage/")
        and path not in ("app/demo.py", "app/restart_demo.py")
    )


def git_sources(root, revision, files):
    """Read blobs by object ID. No checkout, stash, hooks or modification of the index."""

    def git(*args):
        p = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=5,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
        if p.returncode:
            raise Uncertain("base_unavailable")
        return p.stdout

    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./~^-]{0,127}", revision):
        raise Uncertain("invalid_revision")
    sha = git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    source = {}
    remaining = TOTAL
    for record in git("ls-tree", "-rzl", sha, "--", "app").split(b"\0"):
        if not record:
            continue
        header, raw = record.split(b"\t", 1)
        name = raw.decode("utf-8")
        if not application(name):
            continue
        mode, kind, oid, size = header.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise Uncertain("unsafe_entry")
        remaining -= int(size)
        if int(size) > LIMIT or remaining < 0 or len(source) >= 256:
            raise Uncertain("snapshot_limit")
        source[name] = git("cat-file", "blob", oid.decode())
    if not source or source.keys() != {p for p in files if application(p)}:
        raise Uncertain("source_set_changed")
    return sha, source


@dataclass(frozen=True)
class Edit:
    path: str
    start: int
    stop: int
    previous: tuple[bytes, ...]

    def location(self):
        return {
            "path": self.path,
            "line": self.start + 1,
            "new_lines": self.stop - self.start,
            "old_lines": len(self.previous),
        }


def diff(base, files):
    """Line offsets refer to the current tree. Normalize only platform newline conversion."""
    edits = []
    for path, original in sorted(base.items()):

        def lines(data):
            return data.replace(b"\r\n", b"\n").splitlines(keepends=True)

        old, new = lines(original), lines(files[path])
        if old == new:
            continue
        if max(len(old), len(new)) > 5000:
            raise Uncertain("diff_limit")
        for tag, i, j, k, l in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag != "equal":
                edits.append(Edit(path, k, l, tuple(old[i:j])))
    return edits


def revert(files, edits):
    variant = files.copy()
    for edit in sorted(edits, key=lambda e: e.start, reverse=True):
        lines = variant[edit.path].replace(b"\r\n", b"\n").splitlines(keepends=True)
        lines[edit.start : edit.stop] = edit.previous
        variant[edit.path] = b"".join(lines)
    return variant


_WORKER = """
import json,sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from app.triage.__main__ import collect
result = collect(sys.argv[1])
Path("out.json").write_text(json.dumps(result["observation"]),encoding="utf-8")
"""


def run_suite(files, pattern, timeout):
    """Isolate files, caches and environment. This is not a sandbox for untrusted tests."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for name, data in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "LANG", "LC_ALL", "WINDIR"}
        }
        env.update(HOME=temp, USERPROFILE=temp, TEMP=temp, TMP=temp, TMPDIR=temp, TRIAGE_CHILD="1")
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _WORKER, pattern],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        report = root / "out.json"
        if (
            proc.returncode
            or not report.is_file()
            or report.is_symlink()
            or report.stat().st_size > 8192
        ):
            raise Uncertain("worker_error")
        data = json.loads(report.read_text(encoding="utf-8"))
        if not data["active"]:
            raise Uncertain("empty_suite")
        return data


def probe(files, base, pattern, *, expected=None, max_runs=12, seconds=90, runner=run_suite):
    """Green base, reproducible red head, unique removal, inverse test and repeated controls."""
    started = time.monotonic()
    history = []
    evidence = {"trials": history, "outcome": "inconclusive", "location": None}

    def trial(label, variant, removed=None):
        left = seconds - (time.monotonic() - started)
        if left <= 0 or len(history) >= max_runs:
            raise Uncertain("budget_exhausted")
        observation = runner(variant, pattern, min(30, left))
        record = {
            "phase": label,
            "failures": observation["failures"],
            "active": observation["active"],
        }
        if removed is not None:
            record["edit"] = removed
        history.append(record)
        if time.monotonic() - started > seconds:
            raise Uncertain("budget_exhausted")
        if not observation["active"]:
            raise Uncertain("empty_suite")
        if reference and observation["inventory"] != reference["inventory"]:
            raise Uncertain("test_set_changed")
        return observation

    try:
        edits = diff(base, files)
        evidence["changes"] = [entry.location() for entry in edits[:32]]
        evidence["change_count"] = len(edits)
        if not edits:
            raise Uncertain("no_changes")
        if len(edits) + 5 > max_runs:
            raise Uncertain("budget_exhausted")
        reference = expected
        head = trial("current", files)
        if not head["failures"]:
            raise Uncertain("not_reproduced")
        if reference and head != reference:
            raise Uncertain("failure_changed")
        reference = head
        clean = trial("base", revert(files, edits))
        if clean["failures"]:
            raise Uncertain("base_failed")
        green = []
        for i, edit in enumerate(edits):
            outcome = trial("remove_one", revert(files, [edit]), i + 1)
            if outcome == clean:
                green.append(edit)
            elif outcome != head:
                raise Uncertain("different_failure")
        if len(green) != 1:
            raise Uncertain("multiple_candidates" if green else "no_single_change")
        suspect = green[0]
        if trial("only_suspect", revert(files, [e for e in edits if e != suspect])) != head:
            raise Uncertain("interaction")
        if (
            trial("repeat_removal", revert(files, [suspect])) != clean
            or trial("repeat_current", files) != head
        ):
            raise Uncertain("unstable")
        evidence.update(outcome="isolated", location=suspect.location())
    except Uncertain as exc:
        evidence["outcome"] = str(exc)
    except subprocess.TimeoutExpired:
        evidence["outcome"] = "timeout"
    except KeyError, ValueError, OSError, TypeError:
        evidence["outcome"] = "worker_error"
    evidence["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return evidence


def from_git(root, revision, pattern, observation, max_runs):
    if os.getenv("TRIAGE_CHILD"):
        return {"outcome": "nested_probe", "location": None}
    try:
        files = capture(root)
        sha, base = git_sources(root, revision, files)
        outcome = probe(files, base, pattern, expected=observation, max_runs=max_runs)
        if outcome["location"] and capture(root) != files:
            outcome.update(outcome="workspace_changed", location=None)
        outcome["base"] = sha
        return outcome
    except Uncertain as exc:
        reason = str(exc)
    except OSError, ValueError, subprocess.TimeoutExpired:
        reason = "base_unavailable"
    return {"outcome": reason, "location": None}
