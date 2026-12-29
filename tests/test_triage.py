import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.demo import completion, offline_client
from app.triage.__main__ import main, render, review
from app.triage.advisor import advise, prompt
from app.triage.localize import index_functions, rank, report


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "app").mkdir()
        self.path = self.root / "app/example.py"
        self.path.write_text(
            "def multiply(a,b):\n    return a + b\n\ndef other():\n    return 0\n", encoding="utf-8"
        )
        self.row = ("app/example.py", 2)
        self.result = SimpleNamespace(
            root=self.root,
            testsRun=3,
            passed={"ok"},
            failed={"t.a": "AssertionError", "t.b": "AssertionError"},
            hints={},
            hits={"t.a": {self.row}, "t.b": {self.row}, "ok": {("app/example.py", 5)}},
            wasSuccessful=lambda: False,
        )
        self.report = report(self.result)
        self.issue = self.report["incidents"][0]
        self.sent = []

    def client(self, *responses):
        queue = iter(responses)

        def handle(request):
            self.sent.append(json.loads(request.content))
            return next(queue)

        return self.enterContext(offline_client(handle))

    def test_ochiai_distinguishes_common_lines(self):
        other = ("app/example.py", 5)
        hits = {"failed": {self.row, other}, "passed": {other}}
        ranked = rank(hits, {"failed"}, {"passed"})
        self.assertEqual(ranked[0]["score"], 1)
        self.assertAlmostEqual(ranked[1]["score"], 2**-0.5, places=6)
        self.assertEqual(rank(hits, set(), {"passed"}), [])

    def test_duplicate_signatures_are_grouped(self):
        self.assertEqual(len(self.report["incidents"]), 1)
        self.assertEqual(self.issue["tests"], ["t.a", "t.b"])
        self.assertEqual(self.issue["candidates"][0]["symbol"], "multiply")
        self.assertNotIn("return a + b", json.dumps(self.report))
        self.assertIn("discover -s tests -k t.a", render(self.report))

    def test_trace_and_fields_can_separate_incidents(self):
        self.result.hints["t.a"] = ({"counter"}, self.row)
        self.assertEqual(len(report(self.result)["incidents"]), 2)

    def test_nested_async_function(self):
        found = index_functions(
            "class A:\n    async def run(self):\n        def inner():\n            pass\n        return inner()"
        )
        self.assertEqual(found[4][0], "inner")
        self.assertEqual(found[5][0], "run")

    def test_slice_omits_unrelated_code(self):
        self.assertNotIn("def other", prompt(self.root, self.issue)[1]["content"])
        self.assertIn("def other", prompt(self.root, self.issue, True)[1]["content"])

    def test_rejects_stale_files_before_request(self):
        self.path.write_text("changed", encoding="utf-8")
        result = advise(self.client(), self.root, self.issue, "model")
        self.assertEqual(result["outcome"], "source_changed")
        self.assertEqual(self.sent, [])

    def test_blocks_suspect_literal_before_request(self):
        self.path.write_text("def f():\n    api_key='example-only'\n", encoding="utf-8")
        self.issue["candidates"][0]["sha256"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(
            advise(self.client(), self.root, self.issue, "model")["outcome"], "sensitive_source"
        )
        self.assertEqual(self.sent, [])

    def test_no_code_if_no_evidence(self):
        self.issue["candidates"] = []
        self.assertEqual(
            advise(self.client(), self.root, self.issue, "model")["outcome"], "no_evidence"
        )
        self.assertEqual(self.sent, [])

    def test_model_is_tool_free_and_can_only_nominate_evidence(self):
        c = self.client(completion(text='{"candidate":1,"why":"wrong operator"}'))
        res = advise(c, self.root, self.issue, "model")
        self.assertEqual(res["candidate"], 1)
        self.assertNotIn("tools", self.sent[0])
        self.assertEqual(self.sent[0]["response_format"], {"type": "json_object"})

    def test_invalid_model_advice_and_abstention(self):
        for response in (
            '{"candidate":99,"why":"no"}',
            '{"candidate":true,"why":"no"}',
            "not JSON",
            '{"candidate":0}',
        ):
            with self.subTest(response=response):
                result = advise(
                    self.client(completion(text=response)), self.root, self.issue, "model"
                )
                self.assertIsNone(result["candidate"])
                self.assertEqual(len(self.issue["candidates"]), 1)

    def test_retry_budget_shared_across_groups(self):
        self.result.hints["t.a"] = (set(), self.row)
        result = report(self.result)
        client = self.client(
            httpx.Response(429, json={}, headers={"Retry-After": "0"}),
            completion(text='{"candidate":1,"why":"operator"}'),
        )
        with contextlib.chdir(self.root):
            review(result, client, "model", 2)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(result["incidents"][1]["advice"]["outcome"], "budget_exhausted")

    def test_failure_exit_code_survives_api_outage(self):
        dest = self.root / "out.json"
        with (
            contextlib.chdir(self.root),
            patch("app.triage.__main__.collect", return_value=self.report),
            patch(
                "app.triage.__main__.OpenAI", return_value=self.client(httpx.Response(401, json={}))
            ),
            patch.dict("os.environ", OPENROUTER_API_KEY="not-a-real-key"),
            patch.object(sys, "argv", ["triage", "--out", str(dest), "--ask"]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 1)
        output = json.loads(dest.read_text())
        self.assertEqual(output["incidents"][0]["advice"]["outcome"], "http_401")
        self.assertFalse(output["successful"])

    def test_empty_suite_is_not_green(self):
        with (
            patch.object(
                sys,
                "argv",
                [
                    "triage",
                    "--out",
                    str(self.root / "empty.json"),
                    "--pattern",
                    "missing_test_*.py",
                ],
            ),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 2)

    def test_gate_rejects_missing_cases_and_rank_regressions(self):
        from app.triage.gate import CASES, regressions

        rows = [
            {"case": case[0], "rank": 1, "full": {"bytes": 7}, "slice": {"bytes": 3}}
            for case in CASES
        ]
        self.assertEqual(regressions(rows), [])
        self.assertTrue(regressions(rows[:-1]))
        rows[0]["rank"] = None
        self.assertTrue(regressions(rows))
        for row in rows:
            row["rank"] = 2
        self.assertTrue(regressions(rows))
        for row in rows:
            row["rank"] = 1
        rows[0]["slice"]["bytes"] = 7
        self.assertTrue(regressions(rows))

    def test_provider_setup_failure_preserves_report(self):
        dest = self.root / "result.json"
        with (
            patch("app.triage.__main__.collect", return_value=self.report),
            patch("app.triage.__main__.OpenAI", side_effect=ValueError("internal details")),
            patch.dict("os.environ", OPENROUTER_API_KEY="test-only"),
            patch.object(sys, "argv", ["triage", "--out", str(dest), "--ask"]),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(), 1)
        self.assertNotIn("internal details", stderr.getvalue())
        self.assertEqual(json.loads(dest.read_text())["review"], "provider_error")

    def test_order_probe_maps_visible_index_to_original_function(self):
        from bench.order import compare

        self.issue["candidates"].append(
            {**self.issue["candidates"][0], "line": 5, "start": 4, "end": 5, "symbol": "other"}
        )
        client = self.client(completion(text='{"candidate":1}'), completion(text='{"candidate":2}'))
        first = compare(client, self.root, self.issue, False)
        second = compare(client, self.root, self.issue, True)
        self.assertEqual(first["original_rank"], 1)
        self.assertEqual(second["original_rank"], 1)
        a, b = [json.loads(request["messages"][1]["content"]) for request in self.sent]
        self.assertNotEqual(a.pop("candidates"), b.pop("candidates"))
        self.assertEqual(a, b)

    def test_compact_response_cannot_add_rationale(self):
        client = self.client(completion(text='{"candidate":1,"why":"extra"}'))
        advice = advise(client, self.root, self.issue, "test", compact=True)
        self.assertEqual(advice["outcome"], "invalid_output")
        self.assertIsNone(advice["candidate"])

    def test_order_check_replays_cloud_predictions(self):
        from app.triage.advisor import verify_order

        snapshot = Path(__file__).resolve().parents[1] / "docs/measurements/order.json"
        data = json.loads(snapshot.read_text(encoding="utf-8"))
        for row in data["rows"]:
            with self.subTest(case=row["case"]):
                client = self.client(
                    *[
                        completion(text=json.dumps({"candidate": row[arm]["candidate"]}))
                        for arm in ("forward", "reverse")
                    ]
                )
                issue = {**self.issue, "candidates": self.issue["candidates"] * row["count"]}
                advice = verify_order(client, self.root, issue, "replay", 2)
                self.assertEqual(advice["requests"], 2)
                self.assertEqual(
                    advice["candidate"], row["forward"]["original_rank"] if row["agreed"] else None
                )
                self.assertEqual(
                    advice["outcome"], "order_agreement" if row["agreed"] else "order_disagreement"
                )

    def test_order_check_skips_unnecessary_calls_and_respects_budget(self):
        from app.triage.advisor import verify_order

        client = self.client(httpx.Response(401, json={}))
        self.assertEqual(
            verify_order(client, self.root, self.issue, "test", 2)["outcome"], "no_alternative"
        )
        self.issue["candidates"] *= 2
        self.assertEqual(
            verify_order(client, self.root, self.issue, "test", 1)["outcome"], "budget_exhausted"
        )
        self.assertEqual(len(self.sent), 0)
        with contextlib.chdir(self.root):
            review(self.report, client, "test", 2, check_order=True)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.issue["advice"]["outcome"], "http_401")
        self.assertIsNone(self.issue["advice"]["candidate"])
