"""Predeclared regression cases for a frozen ranker. Include misses and invalid replies."""

import json
import os
from pathlib import Path

from openai import OpenAI

from app.triage.advisor import advise, prompt
from bench.faults import failure
from bench.order import MODEL

# No examples from the six development fixtures. Do not drop hard or out-of-list cases.
CHALLENGE = (
    ("retry_units", "runtime", "float(int(header))", "float(int(header)) / 1000", "runtime"),
    (
        "tool_errors",
        "runtime",
        "self.stats.tool_errors += 1",
        "self.stats.tool_errors = 1",
        "runtime",
    ),
    (
        "resume_plan",
        "runtime",
        'self.previous = data["previous"]',
        "self.previous = None",
        "checkpoint",
    ),
    (
        "resume_usage",
        "runtime",
        'if data["phase"] == "request":',
        'if data["phase"] == "ready":',
        "checkpoint",
    ),
    (
        "catalog_name",
        "main",
        'metadata.get("name", skill_file.parent.name)',
        'metadata.get("name", skill_file.stem)',
        "skills",
    ),
    (
        "catalog_whitespace",
        "main",
        '" ".join(description.split())',
        "description.strip()",
        "skills",
    ),
    (
        "command_receipt",
        "tools",
        'raise ToolError("already_executed")',
        'raise ToolError("command_denied")',
        "runtime",
    ),
    (
        "result_replay",
        "runtime",
        'return data["answer"]',
        'return str(data["messages"][-1]["role"])',
        "checkpoint",
    ),
)

# Two additional, line-preserving edits in the same source file. No file-only shortcuts.
NEUTRAL = {
    "runtime": (("plan = []", "plan = list()"), ("if remaining <= 0:", "if remaining <= 0.0:")),
    "main": (("skills = []", "skills = list()"), ("if not skills:", "if len(skills) == 0:")),
    "tools": (
        ("if self.commands:", "if len(self.commands) > 0:"),
        ("if self.write:", "if bool(self.write):"),
    ),
}


def distractors(case):
    return NEUTRAL[case[1]]


def experiment(client):
    rows = []
    for i, case in enumerate(CHALLENGE):
        with failure(case, extras=distractors(case)) as (root, output, path, line):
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
            size = len(items)
            row = {
                "case": case[0],
                "file": path,
                "line": line,
                "test": issue["tests"][0],
                "count": size,
                "rank": rank,
                "trials": [],
            }
            if client and size > 1:
                # Vary the first presentation. Restore results by source identity, not displayed ID.
                reference = None
                for j in range(size):
                    shift = (j + i) % size
                    variant = {**issue, "candidates": items[shift:] + items[:shift]}
                    context = json.loads(prompt(root, variant)[1]["content"])
                    context.pop("candidates")
                    if reference is not None and reference != context:
                        raise ValueError("Unexpected evidence drift")
                    reference = context
                    result = advise(client, root, variant, MODEL, max_requests=1, compact=True)
                    position = result["candidate"]
                    result["shift"] = shift
                    result["original_rank"] = (
                        (position - 1 + shift) % size + 1 if position else None
                    )
                    row["trials"].append(result)
            rows.append(row)
            print(json.dumps(row), flush=True)
    return rows


def summary(rows):
    totals = {
        "cases": len(rows),
        "static_top1": sum(r["rank"] == 1 for r in rows),
        "static_top5": sum(bool(r["rank"]) for r in rows),
    }
    attempts = [t for r in rows for t in r["trials"]]
    if not attempts:
        return totals
    for key in ("requests", "prompt_tokens", "completion_tokens", "elapsed_ms", "usage_complete"):
        totals[key] = sum(t[key] for t in attempts)
    totals["valid"] = sum(bool(t["candidate"]) for t in attempts)
    totals["first_position"] = sum(t["candidate"] == 1 for t in attempts)
    totals["rotated_hits"] = sum(
        bool(r["rank"]) and t["original_rank"] == r["rank"] for r in rows for t in r["trials"]
    )
    totals.update(
        stable=0, stable_hit=0, gains=0, losses=0, pair_accepted=0, pair_gains=0, pair_losses=0
    )
    for r in rows:
        answers = {t["shift"]: t["original_rank"] for t in r["trials"]}
        if not answers:
            continue
        if len(answers) != r["count"]:
            raise ValueError("Missing rotation")
        baseline = r["rank"] == 1
        picked = answers[0]
        hit = picked is not None and picked == r["rank"]
        if picked and picked == answers[r["count"] // 2]:
            totals["pair_accepted"] += 1
            totals["pair_gains"] += int(hit and not baseline)
            totals["pair_losses"] += int(baseline and not hit)
        if picked and len(set(answers.values())) == 1:
            totals["stable"] += 1
            totals["stable_hit"] += int(hit)
            totals["gains"] += int(hit and not baseline)
            totals["losses"] += int(baseline and not hit)
    return totals


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--local-api", action="store_true")
    live = parser.parse_args().local_api
    if live:
        with OpenAI(
            base_url="http://127.0.0.1:8099/v1", api_key="loopback", max_retries=0
        ) as client:
            rows = experiment(client)
    else:
        rows = experiment(None)
    totals = summary(rows)
    result = {
        "model": MODEL if "requests" in totals else None,
        "commit": os.getenv("GITHUB_SHA"),
        "rows": rows,
        "totals": totals,
    }
    Path("benchmark.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print("SUMMARY", json.dumps(totals), flush=True)
    if live and not totals.get("valid"):
        raise SystemExit("No usable model outputs")
