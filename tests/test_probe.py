import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.triage.__main__ import main
from app.triage.probe import (
    Uncertain,
    capture,
    diff,
    from_git,
    git_sources,
    probe,
    revert,
)

PASS = {"inventory": "suite", "active": 3, "failures": 0, "signature": "green"}
FAIL = {**PASS, "failures": 1, "signature": "red"}
BASE = {"app/cost.py": b"a=1\nunchanged=0\nb=2\nmore=0\nc=3\n"}
HEAD = {"app/cost.py": b"a=10\nunchanged=0\nb=20\nmore=0\nc=30\n"}
REPLAYS = (FAIL, PASS, FAIL, PASS, FAIL, FAIL, PASS, FAIL)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def play(self, *replies, **kwargs):
        return probe(HEAD, BASE, "test*.py", runner=Mock(side_effect=replies), **kwargs)

    def test_bidirectional_replay_preserves_head(self):
        original = HEAD.copy()
        trials = []

        def runner(files, pattern, timeout):
            self.assertLessEqual(timeout, 30)
            trials.append(files["app/cost.py"])
            return FAIL if b"b=20" in trials[-1] else PASS

        data = probe(HEAD, BASE, "test*.py", runner=runner, expected=FAIL)
        self.assertEqual(data["outcome"], "isolated")
        self.assertEqual(data["location"]["line"], 3)
        self.assertEqual(len(trials), 8)
        self.assertEqual(trials[5], BASE["app/cost.py"].replace(b"b=2", b"b=20"))
        self.assertEqual(trials[3], trials[6])
        self.assertEqual(HEAD, original)
        self.assertNotIn("b=20", json.dumps(data))

    def test_insert_delete_and_multiple_files_use_current_offsets(self):
        before = {"app/a.py": b"one\ntwo\nthree\nfour\n", "app/b.py": b"x\n"}
        after = {"app/a.py": b"zero\none\ntwo\nfour\n", "app/b.py": b"new\n"}
        edits = diff(before, after)
        self.assertEqual(len(edits), 3)
        self.assertEqual(revert(after, edits), before)
        self.assertEqual(
            diff(before, {k: v.replace(b"\n", b"\r\n") for k, v in before.items()}), []
        )

    def test_ambiguous_and_unstable_runs_never_claim_one_change(self):
        for reason, responses in {
            "no_single_change": (FAIL, PASS, FAIL, FAIL, FAIL),
            "multiple_candidates": (FAIL, PASS, PASS, PASS, FAIL),
            "different_failure": (FAIL, PASS, {**FAIL, "signature": "different"}),
            "test_set_changed": (FAIL, {**PASS, "inventory": "skipped"}),
            "base_failed": (FAIL, FAIL),
            "empty_suite": ({**PASS, "active": 0},),
            "not_reproduced": (PASS,),
            "interaction": (*REPLAYS[:5], PASS),
            "unstable": (*REPLAYS[:7], PASS),
            "worker_error": (OSError("internal"),),
            "timeout": (subprocess.TimeoutExpired("worker", 2),),
        }.items():
            with self.subTest(reason=reason):
                result = self.play(*responses)
                self.assertEqual(result["outcome"], reason)
                self.assertIsNone(result["location"])

    def test_original_failure_must_match(self):
        self.assertEqual(
            self.play(FAIL, expected={**FAIL, "signature": "other"})["outcome"], "failure_changed"
        )

    def test_budget_checked_before_starting(self):
        self.assertEqual(self.play(max_runs=7)["outcome"], "budget_exhausted")
        self.assertEqual(self.play(seconds=0)["outcome"], "budget_exhausted")
        self.assertEqual(probe(HEAD, HEAD, "x")["outcome"], "no_changes")

    def test_no_unrelated_files_or_symlinks(self):
        app = self.root / "app"
        app.mkdir()
        (app / "ok.py").write_text("x=1")
        (app / ".env").write_text("SECRET")
        self.assertEqual(list(capture(self.root)), ["app/ok.py"])
        try:
            (app / "alias.py").symlink_to(app / "ok.py")
        except OSError:
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(Uncertain, "unsafe_entry"):
            capture(self.root)

    def test_missing_or_unsafe_revision(self):
        with self.assertRaisesRegex(Uncertain, "invalid_revision"):
            git_sources(self.root, "--help", {})
        with patch.dict(os.environ, TRIAGE_CHILD=""):
            self.assertEqual(
                from_git(self.root, "HEAD", "x", FAIL, 8)["outcome"], "base_unavailable"
            )

    def test_changed_checkout_invalidates_evidence(self):
        with (
            patch.dict(os.environ, TRIAGE_CHILD=""),
            patch("app.triage.probe.capture", side_effect=[HEAD, BASE]),
            patch("app.triage.probe.git_sources", return_value=("commit", BASE)),
            patch(
                "app.triage.probe.probe",
                return_value={"location": {"line": 3}, "outcome": "isolated"},
            ),
        ):
            result = from_git(self.root, "HEAD", "x", FAIL, 12)
        self.assertEqual(result["outcome"], "workspace_changed")
        self.assertIsNone(result["location"])

    def test_verified_cause_skips_api_and_preserves_failure_exit(self):
        dest = self.root / "report.json"
        fixture = {
            "observation": FAIL,
            "successful": False,
            "passed": 2,
            "tests_run": 3,
            "failures": 1,
            "incidents": [{"error": "AssertionError", "tests": ["t.example"], "candidates": []}],
        }
        with (
            patch("app.triage.__main__.collect", return_value=fixture),
            patch("app.triage.__main__.from_git", return_value=self.play(*REPLAYS)),
            patch("app.triage.__main__.OpenAI") as api,
            patch.dict(os.environ, OPENROUTER_API_KEY="fixture"),
            patch.object(
                sys,
                "argv",
                ["triage", "--probe-base", "HEAD", "--verify-order", "--out", str(dest)],
            ),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 1)
        api.assert_not_called()
        result = json.loads(dest.read_bytes())
        self.assertEqual(result["review"], "skipped_isolated")
        self.assertEqual(result["probe"]["location"]["line"], 3)

    def test_summary_never_interpolates_raw_incident_data(self):
        from app.triage.summary import render_summary

        data = {
            "tests_run": 3,
            "failures": 1,
            "incidents": [{"details": "private_test_prompt"}],
            "probe": self.play(*REPLAYS),
        }
        output = render_summary(data)
        self.assertIn("app/cost.py:3", output)
        self.assertNotIn("private_test_prompt", output)
        self.assertIn("| only_suspect |", output)
        data["probe"]["location"]["path"] = "bad\n## injected"
        self.assertNotIn("injected", render_summary(data))
