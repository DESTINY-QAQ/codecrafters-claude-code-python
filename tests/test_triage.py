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

    def test_historical_reverse_probe_replays_cloud_predictions(self):
        from bench.order import compare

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
                choices = [compare(client, self.root, issue, reverse) for reverse in (False, True)]
                self.assertEqual(
                    [item["original_rank"] for item in choices],
                    [row[k]["original_rank"] for k in ("forward", "reverse")],
                )
                self.assertEqual(
                    row["agreed"], choices[0]["original_rank"] == choices[1]["original_rank"]
                )

    def test_odd_middle_position_no_longer_agrees_with_itself(self):
        from app.triage.advisor import verify_order

        for n in range(2, 6):
            with self.subTest(size=n):
                issue = {
                    **self.issue,
                    "candidates": [
                        {**self.issue["candidates"][0], "symbol": f"f_{j}"} for j in range(n)
                    ],
                }
                index = n // 2 + 1
                fixed = completion(text=json.dumps({"candidate": index}))
                answer = verify_order(self.client(fixed, fixed), self.root, issue, "test", 2)
                self.assertIsNone(answer["candidate"])
                a, b = [json.loads(m["messages"][1]["content"]) for m in self.sent[-2:]]
                self.assertEqual(a["code"], b["code"])
                for first, second in zip(a["candidates"], b["candidates"], strict=True):
                    self.assertNotEqual(first, second)
                moved = verify_order(
                    self.client(fixed, completion(text='{"candidate":1}')),
                    self.root,
                    issue,
                    "test",
                    2,
                )
                self.assertEqual(moved["outcome"], "local_conflict")
                self.assertIsNone(moved["candidate"])
                self.assertEqual(moved["checks"][1]["original_rank"], index)
                matching = verify_order(
                    self.client(
                        completion(text='{"candidate":1}'),
                        completion(text=json.dumps({"candidate": n - n // 2 + 1})),
                    ),
                    self.root,
                    issue,
                    "test",
                    2,
                )
                self.assertEqual(matching["candidate"], 1)

    def test_ambiguous_duplicate_model_keys_are_rejected(self):
        response = completion(text='{"candidate":2,"candidate":1}')
        answer = advise(self.client(response), self.root, self.issue, "test", compact=True)
        self.assertEqual(answer["outcome"], "invalid_output")
        self.assertIsNone(answer["candidate"])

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

    def test_live_rotation_replay_no_stable_wrong_recommendation(self):
        from app.triage.advisor import verify_order
        from bench.challenge import summary

        snapshot = Path(__file__).resolve().parents[1] / "docs/measurements/challenge.json"
        data = json.loads(snapshot.read_bytes())
        self.assertEqual(summary(data["rows"]), data["totals"])
        for row in data["rows"]:
            with self.subTest(case=row["case"]):
                n = row["count"]
                replies = {t["shift"]: t for t in row["trials"]}
                self.assertEqual(set(replies), set(range(n)))
                choices = [replies[s] for s in (0, n // 2)]
                issue = {
                    **self.issue,
                    "candidates": [
                        {**self.issue["candidates"][0], "symbol": f"f_{j}"} for j in range(n)
                    ],
                }
                client = self.client(
                    *(completion(text=json.dumps({"candidate": t["candidate"]})) for t in choices)
                )
                answer = verify_order(client, self.root, issue, "replay", 2)
                self.assertIsNone(answer["candidate"])
                self.assertEqual(
                    answer["outcome"],
                    "local_conflict" if row["case"] == "catalog_name" else "order_disagreement",
                )
                self.assertEqual(
                    [r["original_rank"] for r in answer["checks"]],
                    [r["original_rank"] for r in choices],
                )
