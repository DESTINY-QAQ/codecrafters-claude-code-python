"""Run trusted unittest suites, retain their exit code and add failure diagnostics."""

import argparse
import json
import sys
import unittest
from functools import partial
from pathlib import Path

from .localize import CoverageResult, report


def collect(pattern="test*.py"):
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    runner = unittest.TextTestRunner(resultclass=partial(CoverageResult, root=Path.cwd()))
    return report(runner.run(suite))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pattern", default="test*.py")
    parser.add_argument("--out", type=Path, default=Path("triage.json"))
    args = parser.parse_args()
    result = collect(args.pattern)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    for issue in result["incidents"]:
        print(issue["error"], *issue["tests"], file=sys.stderr)
        for item in issue["candidates"][:3]:
            print(
                f"  {item['path']}:{item['line']} {item['symbol']} score={item['score']:.3f}",
                file=sys.stderr,
            )
    if not result["tests_run"]:
        print("No tests ran", file=sys.stderr)
        return 2
    return 0 if result["successful"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
