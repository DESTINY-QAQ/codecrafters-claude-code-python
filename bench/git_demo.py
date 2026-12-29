"""End-to-end demonstration using a disposable Git repo, real CLI and real tests."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from app.triage.probe import capture
from bench.challenge import CHALLENGE, distractors
from bench.faults import ROOT


def demonstrate(root, two_faults):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, timeout=10
        ).stdout

    for name, data in capture(ROOT).items():
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    git("init", "--quiet")
    git("add", "app")
    git(
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example@localhost",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Known working baseline",
    )
    case = CHALLENGE[0]
    _, module, before, after, suite = case
    path = root / f"app/{module}.py"
    original = path.read_text(encoding="utf-8")
    text = original
    if two_faults:
        # Two independent accounting mistakes fail different assertions in the SAME test.
        before = "self.stats.prompt_tokens += counts[0]"
        after = "self.stats.prompt_tokens += counts[1]"
        text = text.replace(
            "except openai.APIStatusError as exc:\n                self.stats.usage_complete = False",
            "except openai.APIStatusError as exc:\n                self.stats.usage_complete = True",
        )
    for old, new in distractors(case):
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")
    git("add", "app")
    path.write_text(text.replace(before, after), encoding="utf-8")
    snapshot = path.read_bytes(), git("write-tree"), git("rev-parse", "HEAD")
    cmd = ["-m", "app.triage", "--pattern", f"test_{suite}.py", "--probe-base", "HEAD"]
    print(
        "两个故障命中同一条测试，观察断言位置的变化。"
        if two_faults
        else "临时仓库已准备好，两处暂存改动和一处未暂存改动。",
        flush=True,
    )
    print("python", " ".join(cmd), flush=True)
    process = subprocess.run(
        [sys.executable, *cmd],
        cwd=root,
        check=False,
        timeout=120,
        capture_output=True,
        env={
            k: v
            for k, v in os.environ.items()
            if k in {"PATH", "SYSTEMROOT", "LANG", "WINDIR", "TEMP", "TMP"}
        },
    )
    if process.returncode != 1 or not (root / "triage.json").exists():
        raise RuntimeError("Expected a failing test report")
    data = json.loads((root / "triage.json").read_bytes())
    triage = data["probe"]
    for i, site in enumerate(triage.get("changes", []), 1):
        print(f"  #{i} {site['path']}:{site['line']}")
    for t in triage.get("trials", []):
        print(f"  {t['phase']:<17} {t.get('edit', '')}  failures={t['failures']}/{t['active']}")
    if snapshot != (path.read_bytes(), git("write-tree"), git("rev-parse", "HEAD")):
        raise RuntimeError("Workspace changed")
    if two_faults:
        if triage["outcome"] != "different_failure" or triage["location"] is not None:
            raise RuntimeError("Expected an inconclusive diagnosis")
        print("different_failure · 仍有一条测试失败，但失败断言已改变，拒绝给出单一位置。")
        return
    target = original[: original.index(before)].count("\n") + 1
    if triage["outcome"] != "isolated" or triage["location"]["line"] != target:
        raise RuntimeError("Isolation failed: " + triage["outcome"])
    print(
        f"锁定 app/{module}.py 第 {target} 行。失败退出码仍为 1，工作文件、暂存区和 HEAD 均未改变。"
    )
    print("原写法", before, "  改动后", after)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--two-faults", action="store_true")
    with tempfile.TemporaryDirectory() as folder:
        demonstrate(Path(folder), parser.parse_args().two_faults)
