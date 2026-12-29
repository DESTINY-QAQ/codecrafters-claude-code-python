"""Re-run real project tests against single changes in throwaway source copies."""

import json
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# name, file, source anchor, replacement, test module
CASES = [
    (
        "skill_order",
        "main",
        'sorted(skills_dir.glob("*/SKILL.md"))',
        'sorted(skills_dir.glob("*/SKILL.md"), reverse=True)',
        "skills",
    ),
    (
        "skill_arguments",
        "main",
        'body.replace("$ARGUMENTS", parts[1])',
        'body.replace("$ARGUMENTS", parts[0])',
        "runtime",
    ),
    (
        "usage_meter",
        "runtime",
        "self.stats.prompt_tokens += counts[0]",
        "self.stats.prompt_tokens += counts[1]",
        "runtime",
    ),
    ("rate_limit", "runtime", "status not in {429, 503}", "status not in {503}", "runtime"),
    (
        "tool_counter",
        "runtime",
        "self.stats.tool_calls += 1",
        "self.stats.tool_calls += 2",
        "runtime",
    ),
    (
        "read_result",
        "tools",
        'text = content.decode("utf-8")',
        'text = content.decode("utf-8").upper()',
        "runtime",
    ),
]


@contextmanager
def failure(case, *, extras=()):
    name, module, anchor, mutant, suite = case
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for package in ("app", "tests"):
            shutil.copytree(
                ROOT / package,
                root / package,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        relative = f"app/{module}.py"
        path = root / relative
        source = path.read_text(encoding="utf-8")
        for before, after in extras:
            if source.count(before) != 1 or before.count("\n") != after.count("\n"):
                raise ValueError(f"Update distractor: {name}")
            source = source.replace(before, after)
        if source.count(anchor) != 1:
            raise ValueError(f"Update changed fixture: {name}")
        line = source[: source.index(anchor)].count("\n") + 1
        path.write_text(source.replace(anchor, mutant), encoding="utf-8")
        cmd = [sys.executable, "-m", "app.triage", "--pattern", f"test_{suite}.py"]
        proc = subprocess.run(cmd, cwd=root, capture_output=True, timeout=60, check=False)
        if proc.returncode != 1 or not (root / "triage.json").exists():
            raise RuntimeError(f"{name}: expected a failing suite, got exit {proc.returncode}")
        output = json.loads((root / "triage.json").read_text(encoding="utf-8"))
        if not output["incidents"] or output["passed"] < 1:
            raise RuntimeError(f"{name}: no usable evidence")
        yield root, output, relative, line


if __name__ == "__main__":
    for case in CASES:
        with failure(case) as (_, output, path, line):
            issue = output["incidents"][0]
            print(
                case[0],
                path,
                line,
                issue["tests"],
                [(c["path"], c["line"], c["symbol"]) for c in issue["candidates"]],
                flush=True,
            )
