"""Replay the eight mixed-change fixtures without models or changes to the checkout."""

import argparse
import json
import os
from pathlib import Path

from app.triage.probe import capture, probe
from bench.challenge import CHALLENGE, distractors
from bench.faults import ROOT


def replay(case, files):
    name, module, before, after, suite = case
    path = f"app/{module}.py"
    original = files[path]
    changed = original
    for old, new in (*distractors(case), (before, after)):
        if changed.count(old.encode()) != 1:
            raise ValueError(f"fixture drift: {name}")
        changed = changed.replace(old.encode(), new.encode())
    # The target location and name are used only after the verifier returns.
    result = probe({**files, path: changed}, {path: original}, f"test_{suite}.py")
    location = result["location"]
    target = original[: original.index(before.encode())].count(b"\n") + 1
    correct = bool(
        location
        and location["path"] == path
        and location["line"] == target
        and location["new_lines"] == 1
    )
    return {"case": name, "hit": correct, "target": target, **result}


def main():
    cases = {c[0]: c for c in CHALLENGE}
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("case", nargs="?", default="retry_units", choices=[*cases, "all"])
    name = p.parse_args().case
    files = capture(ROOT)
    rows = []
    for case in CHALLENGE if name == "all" else [cases[name]]:
        print("Testing", case[0], flush=True)
        row = replay(case, files)
        rows.append(row)
        if name == "all":
            print(json.dumps(row), flush=True)
        else:
            for i, site in enumerate(row["changes"], 1):
                print(f"  #{i} {site['path']}:{site['line']}")
            for trial in row["trials"]:
                print(
                    f"  {trial['phase']:<17} {trial.get('edit', '')}  failures={trial['failures']}/{trial['active']}"
                )
            print(f"  {row['outcome']} · {row['location']} · expected line {row['target']}")
    totals = {
        "cases": len(rows),
        "hit": sum(r["hit"] for r in rows),
        "trials": sum(len(r["trials"]) for r in rows),
        "elapsed_ms": sum(r["elapsed_ms"] for r in rows),
    }
    print("SUMMARY", json.dumps(totals), flush=True)
    if name == "all":
        Path("isolation.json").write_text(
            json.dumps(
                {"commit": os.getenv("GITHUB_SHA"), "rows": rows, "totals": totals}, indent=2
            ),
            encoding="utf-8",
        )
    if totals["hit"] != len(rows):
        raise SystemExit("Not all target edits isolated")


if __name__ == "__main__":
    main()
