"""Offline regression checks on named examples. Never gate a merge on stochastic output."""

import json
from pathlib import Path

from bench.faults import CASES


def regressions(rows):
    problems = []
    expected = {case[0] for case in CASES}
    if not expected or len(rows) != len(expected) or {r["case"] for r in rows} != expected:
        problems.append("Incomplete or duplicate benchmark cases")
    for row in rows:
        name = row["case"]
        rank = row["rank"]
        if type(rank) is not int or not 1 <= rank <= 5:
            problems.append(f"{name} dropped out of top 5")
        if row["slice"]["bytes"] >= row["full"]["bytes"]:
            problems.append(f"{name} no longer saves context bytes")
    if sum(r["rank"] == 1 for r in rows) < 4:
        problems.append("Fewer than four top-1 matches on regression fixtures")
    return problems


if __name__ == "__main__":
    data = json.loads(Path("benchmark.json").read_text(encoding="utf-8"))
    if problems := regressions(data["rows"]):
        raise SystemExit("\n".join(problems))
    print("Offline fault localization thresholds passed")
