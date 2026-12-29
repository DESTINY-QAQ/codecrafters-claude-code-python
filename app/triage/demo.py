"""Reproduce one regression, reveal its location, then verify the known reversal offline."""

import argparse
import json
import shutil
import subprocess
import sys

from bench.faults import CASES, ROOT, failure

from .__main__ import render


def demo(case):
    print(f"1 / 3   在临时副本运行故障用例 · {case[0]}", flush=True)
    with failure(case) as (root, output, path, line):
        issue = output["incidents"][0]
        print(render(output))
        rank = next(
            (
                i
                for i, row in enumerate(issue["candidates"], 1)
                if row["path"] == path and row["start"] <= line <= row["end"]
            ),
            None,
        )
        print(f"\n2 / 3   揭示注入位置 · {path}:{line} · 对应函数排名 {rank or '未入前五'}")
        print(f"错误写法    {case[3]}\n原始写法    {case[2]}")
        # Clear bytecode: the two versions may share a timestamp and file length.
        shutil.copyfile(ROOT / path, root / path)
        shutil.rmtree(root / "app/__pycache__", ignore_errors=True)
        print("\n3 / 3   还原已知改动，重跑相同测试模块", flush=True)
        cmd = [sys.executable, "-m", "app.triage", "--pattern", f"test_{case[4]}.py"]
        dest = root / "triage.json"
        dest.unlink()
        check = subprocess.run(cmd, cwd=root, capture_output=True, timeout=60, check=False)
        if check.returncode or not dest.exists():
            raise RuntimeError("Original suite failed. Run the clean tests independently.")
        clean = json.loads(dest.read_text(encoding="utf-8"))
        if not clean["successful"] or clean["tests_run"] != output["tests_run"]:
            raise RuntimeError("Different baseline suite")
        print(render(clean))
        return rank


def main():
    cases = {case[0]: case for case in CASES}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", nargs="?", default="usage_meter", choices=cases)
    demo(cases[parser.parse_args().case])


if __name__ == "__main__":
    main()
