"""Render a small Actions summary without forwarding test failure text or model output."""

import json
import os
import re
from pathlib import Path


def render_summary(report):
    rows = [
        "## Test evidence",
        "",
        f"Ran {int(report['tests_run'])} tests · {int(report['failures'])} failed or errored.",
    ]
    probe = report.get("probe")
    if not probe:
        return "\n".join(rows)
    status = probe["outcome"]
    if not re.fullmatch("[a-z_]+", status):
        raise ValueError("Invalid status")
    rows.extend(["", f"Change isolation · `{status}`"])
    if site := probe.get("location"):
        path = site["path"]
        if re.fullmatch(r"app/[a-zA-Z0-9_./-]+\.py", path):
            rows.append(
                f"\nReview `{path}:{int(site['line'])}`. The original test failure still blocks CI."
            )
    if probe.get("trials"):
        rows.extend(["", "| Trial | Edit | Failures | Active tests |", "|---|---:|---:|---:|"])
        for trial in probe["trials"]:
            phase = trial["phase"]
            if not re.fullmatch("[a-z_]+", phase):
                raise ValueError("Invalid phase")
            edit = int(trial["edit"]) if "edit" in trial else "—"
            rows.append(f"| {phase} | {edit} | {int(trial['failures'])} | {int(trial['active'])} |")
    return "\n".join(rows)


if __name__ == "__main__":
    data = json.loads(Path("triage.json").read_text(encoding="utf-8"))
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as dest:
        print(render_summary(data), file=dest)
