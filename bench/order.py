"""Check order sensitivity while holding the actual source presentation constant."""

import json
import os
from pathlib import Path

from openai import OpenAI

from app.triage.advisor import advise, prompt
from bench.faults import CASES, failure

MODEL = "qwen2.5-coder-1.5b"


def compare(client, root, issue, reverse):
    candidates = issue["candidates"]
    variant = {**issue, "candidates": candidates[::-1] if reverse else candidates}
    # Reorder only the numbered list. Keep file/line order identical for both arms.
    result = advise(client, root, variant, MODEL, max_requests=1, compact=True)
    index = result["candidate"]
    result["original_rank"] = len(candidates) + 1 - index if reverse and index else index
    return result


def run(client):
    rows = []
    for i, case in enumerate(CASES):
        with failure(case) as (root, output, path, line):
            issue = output["incidents"][0]
            items = issue["candidates"]
            rank = next(
                (
                    j
                    for j, c in enumerate(items, 1)
                    if c["path"] == path and c["start"] <= line <= c["end"]
                ),
                None,
            )
            if len(items) < 2 or rank is None:
                raise ValueError("Need two or more candidates and a known target")
            first = json.loads(prompt(root, issue)[1]["content"])
            last = json.loads(prompt(root, {**issue, "candidates": items[::-1]})[1]["content"])
            if first["code"] != last["code"]:
                raise ValueError("Mismatched context")
            row = {"case": case[0], "rank": rank, "count": len(items)}
            for reverse in (False, True) if i % 2 == 0 else (True, False):
                key = "reverse" if reverse else "forward"
                row[key] = compare(client, root, issue, reverse)
                row[key]["hit"] = row[key]["original_rank"] == rank
            a, b = row["forward"]["original_rank"], row["reverse"]["original_rank"]
            row["agreed"] = a is not None and a == b
            row["agreed_hit"] = row["agreed"] and a == rank
            print(json.dumps(row), flush=True)
            rows.append(row)
    totals = {
        "cases": len(rows),
        "agreed": sum(r["agreed"] for r in rows),
        "agreed_hit": sum(r["agreed_hit"] for r in rows),
    }
    for key in ("forward", "reverse"):
        totals[key + "_accepted"] = sum(r[key]["outcome"] == "ok" for r in rows)
        totals[key + "_first"] = sum(r[key]["candidate"] == 1 for r in rows)
        for field in (
            "requests",
            "hit",
            "prompt_tokens",
            "completion_tokens",
            "usage_complete",
            "elapsed_ms",
        ):
            totals[key + "_" + field] = sum(r[key][field] for r in rows)
    return {"model": MODEL, "commit": os.getenv("GITHUB_SHA"), "rows": rows, "totals": totals}


if __name__ == "__main__":
    with OpenAI(base_url="http://127.0.0.1:8099/v1", api_key="loopback", max_retries=0) as client:
        result = run(client)
    Path("benchmark.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print("SUMMARY", json.dumps(result["totals"]), flush=True)
    if not all(result["totals"][k + "_accepted"] for k in ("forward", "reverse")):
        raise SystemExit("No usable predictions for one or both arms")
