"""Compare two evidence policies against the same real test failures and the same model."""

import argparse
import json
import os
from pathlib import Path

from openai import OpenAI

from app.triage.advisor import advise, prompt
from bench.faults import CASES, failure


def run(client=None, model="local"):
    rows = []
    for i, case in enumerate(CASES):
        with failure(case) as (root, output, path, line):
            issue = output["incidents"][0]
            labels = [
                j
                for j, c in enumerate(issue["candidates"], 1)
                if c["path"] == path and c["start"] <= line <= c["end"]
            ]
            row = {
                "case": case[0],
                "file": path,
                "line": line,
                "test": issue["tests"][0],
                "rank": labels[0] if labels else None,
                "failed": output["failures"],
            }
            # Alternate order to reduce simple warmup bias. The target never enters the request.
            for full in (True, False) if i % 2 == 0 else (False, True):
                key = "full" if full else "slice"
                messages = prompt(root, issue, full)
                trial = {"bytes": len(messages[1]["content"].encode())}
                if client:
                    advice = advise(client, root, issue, model, full=full, max_requests=1)
                    advice.pop("why", None)
                    trial.update(advice)
                    trial["hit"] = advice["candidate"] in labels
                row[key] = trial
            print(json.dumps(row), flush=True)
            rows.append(row)
    totals = {
        "cases": len(rows),
        "static_top1": sum(r["rank"] == 1 for r in rows),
        "static_top5": sum(bool(r["rank"]) for r in rows),
    }
    for key in ("full", "slice"):
        totals[key + "_bytes"] = sum(row[key]["bytes"] for row in rows)
        if client:
            for field in (
                "hit",
                "prompt_tokens",
                "completion_tokens",
                "elapsed_ms",
                "requests",
                "usage_complete",
            ):
                totals[key + "_" + field] = sum(row[key][field] for row in rows)
            totals[key + "_accepted"] = sum(row[key]["outcome"] == "ok" for row in rows)
    if (
        client
        and all(totals[k + "_usage_complete"] == len(rows) for k in ("full", "slice"))
        and totals["full_prompt_tokens"]
    ):
        totals["input_reduction_pct"] = round(
            100 * (1 - totals["slice_prompt_tokens"] / totals["full_prompt_tokens"]), 2
        )
    return {"model": model if client else None, "totals": totals, "rows": rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--local-api", action="store_true", help="Use the loopback llama.cpp server"
    )
    args = parser.parse_args()
    if args.local_api:
        with OpenAI(
            base_url="http://127.0.0.1:8099/v1", api_key="loopback", max_retries=0
        ) as client:
            result = run(client, "qwen2.5-coder-1.5b")
    else:
        result = run()
    result["commit"] = os.getenv("GITHUB_SHA")
    Path("benchmark.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    totals = result["totals"]
    print("SUMMARY", json.dumps(totals), flush=True)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            print("## Fault localization experiment\n", file=f)
            print("| Metric | Value |\n|---|---:|", file=f)
            for k, v in totals.items():
                print(f"| {k} | {v} |", file=f)
    if args.local_api and any(totals[k + "_accepted"] == 0 for k in ("full", "slice")):
        raise SystemExit("No usable live predictions for one or both modes")


if __name__ == "__main__":
    main()
