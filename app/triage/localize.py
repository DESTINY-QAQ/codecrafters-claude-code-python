"""Spectrum-based fault localization for a Python unittest run. No prompt or key required."""

import ast
import hashlib
import math
import re
import sys
import traceback
import unittest
from collections import Counter, defaultdict
from pathlib import Path


class CoverageResult(unittest.TextTestResult):
    """Count a line at most once per test, ignoring skipped and expected failures."""

    def __init__(self, *args, root, **kwargs):
        super().__init__(*args, **kwargs)
        self.root = Path(root).resolve()
        self.hits = defaultdict(set)
        self.passed = set()
        self.failed = {}
        self.hints = {}
        self.paths = {}
        self.current = None
        self.started_ids = []
        self.failure_sites = []

    def observation(self):
        """Compare equivalent runs without storing assertion values or exception messages."""

        def digest(value):
            return hashlib.sha256(repr(value).encode()).hexdigest()

        active = self.passed | self.failed.keys()
        inventory = sorted((name, name in active) for name in self.started_ids)
        return {
            "inventory": digest(inventory),
            "active": len(active),
            "failures": len(self.failed),
            "signature": digest((sorted(self.failed.items()), sorted(self.failure_sites))),
        }

    def startTest(self, test):
        super().startTest(test)
        self.current = test.id()
        self.started_ids.append(self.current)
        self.old_trace = sys.gettrace()
        sys.settrace(self.trace)

    def stopTest(self, test):
        sys.settrace(self.old_trace)
        self.current = None
        super().stopTest(test)

    def relative(self, filename):
        if filename.startswith("<"):
            return None
        try:
            path = Path(filename).resolve()
            if (
                path.is_relative_to(self.root / "app")
                and not path.is_relative_to(self.root / "app" / "triage")
                and path.suffix == ".py"
                and path
                not in {self.root / "app" / "demo.py", self.root / "app" / "restart_demo.py"}
            ):
                return path.relative_to(self.root).as_posix()
        except ValueError, OSError:
            pass
        return None

    def trace(self, frame, event, arg):
        filename = frame.f_code.co_filename
        if filename not in self.paths:
            self.paths[filename] = self.relative(filename)
        path = self.paths[filename]
        if not path:
            return None
        if event == "line" and self.current:
            self.hits[self.current].add((path, frame.f_lineno))
        return self.trace

    def addSuccess(self, test):
        self.passed.add(test.id())
        super().addSuccess(test)

    def record(self, test, err):
        test_id = self.current or test.id()
        self.failed[test_id] = err[0].__name__
        assertion = ""
        site = ("", 0)
        frame = None
        for item in traceback.extract_tb(err[2]):
            path = self.relative(item.filename)
            if path:
                frame = (path, item.lineno)
            elif Path(item.filename).name.startswith("test_"):
                assertion = item.line or ""
                site = (Path(item.filename).name, item.lineno)
        self.failure_sites.append((test_id, err[0].__name__, site))
        # Use identifiers locally. Neither raw error messages nor assertion literals leave the runner.
        self.hints[test_id] = (set(re.findall(r"[.]([a-zA-Z_]\w{3,})", assertion)), frame)

    def addFailure(self, test, err):
        self.record(test, err)
        super().addFailure(test, err)

    def addError(self, test, err):
        self.record(test, err)
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.record(test, err)
        super().addSubTest(test, subtest, err)

    def addUnexpectedSuccess(self, test):
        self.failed[test.id()] = "UnexpectedSuccess"
        super().addUnexpectedSuccess(test)


def rank(hits, failed, passed):
    """Ochiai association between statement coverage and a failing test."""
    negative = Counter(row for test in failed for row in hits.get(test, set()))
    positive = Counter(row for test in passed for row in hits.get(test, set()))
    scored = []
    for (path, line), nf in negative.items():
        np = positive[path, line]
        score = nf / math.sqrt(len(failed) * (nf + np))
        scored.append(
            {
                "path": path,
                "line": line,
                "score": round(score, 6),
                "failed_hits": nf,
                "passed_hits": np,
            }
        )
    return sorted(scored, key=lambda item: (-item["score"], item["path"], item["line"]))


def index_functions(text):
    """Map each line to its innermost enclosing Python function."""
    result = {}
    try:
        tree = ast.parse(text)
    except ValueError, SyntaxError:
        return result
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for line in range(node.lineno, node.end_lineno + 1):
                result[line] = (node.name, node.lineno, node.end_lineno)
    return result


def report(result, top=5):
    """Include evidence locators, never raw exception strings or file bodies."""
    groups = defaultdict(list)
    for name, error in sorted(result.failed.items()):
        attributes, frame = result.hints.get(name, (set(), None))
        groups[(error, frozenset(result.hits.get(name, ())), frozenset(attributes), frame)].append(
            name
        )
    sources = {}
    incidents = []
    for (error, _, attributes, frame), names in groups.items():
        candidates = []
        seen = set()
        statements = []
        for item in rank(result.hits, names, result.passed):
            path, number = item["path"], item["line"]
            if path not in sources:
                try:
                    data = (result.root / path).read_bytes()
                    sources[path] = (
                        hashlib.sha256(data).hexdigest(),
                        index_functions(data.decode()),
                        data.decode().splitlines(),
                    )
                except OSError, UnicodeError:
                    sources[path] = (None, {}, [])
            digest, functions, lines = sources[path]
            if not digest:
                continue
            symbol, start, end = functions.get(number, ("<module>", number, number))
            if number > len(lines):
                continue
            identifiers = set(re.findall(r"[a-zA-Z_]\w*", lines[number - 1]))
            matched = sorted(attributes.intersection(identifiers) - {"self", "stats"})
            trace = frame == (path, number)
            priority = item["score"] + int(trace) + 0.7 * bool(matched)
            statements.append(
                {
                    **item,
                    "symbol": symbol,
                    "start": start,
                    "end": end,
                    "sha256": digest,
                    "trace": trace,
                    "matched": matched,
                    "priority": priority,
                }
            )
        for item in sorted(statements, key=lambda row: -row["priority"]):
            key = (item["path"], item["start"])
            if key in seen:
                continue
            seen.add(key)
            candidates.append(item)
            if len(candidates) == top:
                break
        incidents.append(
            {"error": error, "tests": names, "candidates": candidates, "fields": sorted(attributes)}
        )
    return {
        "schema": 1,
        "tests_run": result.testsRun,
        "passed": len(result.passed),
        "failures": len(result.failed),
        "successful": result.wasSuccessful(),
        "incidents": incidents,
    }
