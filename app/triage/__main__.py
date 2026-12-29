"""Diagnose a trusted unittest suite without changing which tests pass or fail."""

import argparse
import json
import os
import re
import sys
import unittest
from functools import partial
from pathlib import Path

from openai import OpenAI, OpenAIError

from .advisor import advise, verify_order
from .localize import CoverageResult, report


def collect(pattern="test*.py"):
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    runner = unittest.TextTestRunner(resultclass=partial(CoverageResult, root=Path.cwd()))
    return report(runner.run(suite))


def review(result, client, model, budget, *, check_order=False):
    """One run-wide ceiling on all attempts, including retries across unrelated failures."""
    for incident in result["incidents"]:
        if not incident["candidates"]:
            continue
        if not budget:
            incident["advice"] = {"outcome": "budget_exhausted", "candidate": None}
            continue
        if check_order:
            advice = verify_order(client, Path.cwd(), incident, model, budget)
        else:
            advice = advise(client, Path.cwd(), incident, model, max_requests=min(2, budget))
        incident["advice"] = advice
        budget -= advice["requests"]
        if advice["outcome"] in {
            "http_401",
            "http_403",
            "http_429",
            "http_503",
            "timeout",
            "connection_error",
            "request_limit",
            "deadline",
        }:
            break


def render(result):
    text = [
        f"Tests: {result['tests_run']} | Passed: {result['passed']} | Failed/error: {result['failures']}"
    ]
    for incident in result["incidents"][:15]:
        first = incident["tests"][0]
        text.append(f"\n{incident['error']} ({len(incident['tests'])} test(s)) {first}")
        if re.fullmatch(r"[\w.]+", first):
            text.append(f"  Recheck: python -m unittest discover -s tests -k {first}")
        for i, item in enumerate(incident["candidates"][:3], 1):
            text.append(
                f"  {i}. {item['path']}:{item['line']} {item['symbol']} "
                f"failed={item['failed_hits']}, passed={item['passed_hits']}, "
                f"Ochiai={item['score']:.3f}, frame={item['trace']}, fields={item['matched']}"
            )
        if not incident["candidates"]:
            text.append("  No app coverage. Inspect the original traceback.")
        if advice := incident.get("advice"):
            if index := advice["candidate"]:
                item = incident["candidates"][index - 1]
                detail = (
                    "order agreement"
                    if advice["outcome"] == "order_agreement"
                    else "reason in JSON"
                )
                text.append(f"  Model hypothesis: {item['path']} {item['symbol']} ({detail})")
            else:
                text.append("  Static results retained: " + advice["outcome"])
    if len(result["incidents"]) > 15:
        text.append("  Additional groups in JSON.")
    return "\n".join(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pattern", default="test*.py")
    parser.add_argument("--out", type=Path, default=Path("triage.json"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--verify-order",
        action="store_true",
        help="Send excerpts twice and retain only order-consistent choices",
    )
    mode.add_argument(
        "--ask", action="store_true", help="Send selected Python excerpts to the configured model"
    )
    parser.add_argument("--model", default="anthropic/claude-haiku-4.5")
    parser.add_argument("--max-requests", type=int, choices=range(1, 11), default=3)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.is_symlink():
        parser.error("Expected a JSON report path")
    result = collect(args.pattern)
    result["review"] = "disabled"
    # Always retain the deterministic report, even on interruption or provider error.
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    if (args.ask or args.verify_order) and result["incidents"]:
        key = os.getenv("OPENROUTER_API_KEY")
        if not key:
            result["review"] = "missing_key"
            print("Missing API key. Static results retained.", file=sys.stderr)
        else:
            result["review"] = "verify_order" if args.verify_order else "requested"
            endpoint = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
            try:
                with OpenAI(api_key=key, base_url=endpoint, max_retries=0) as client:
                    review(
                        result, client, args.model, args.max_requests, check_order=args.verify_order
                    )
            except OpenAIError, ValueError, OSError:
                result["review"] = "provider_error"
                print("Provider error. Static results retained.", file=sys.stderr)
        args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(render(result), file=sys.stderr)
    if not result["successful"]:
        return 1
    if not result["tests_run"]:
        print("No tests ran", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
