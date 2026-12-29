import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import main
from app.demo import completion, offline_client, tool
from app.runtime import Task, TaskError
from app.tools import MAX_BYTES, ToolError, Workspace


def error(code, retry="0"):
    return httpx.Response(
        code, headers={"Retry-After": retry}, json={"error": {"message": "private provider detail"}}
    )


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = Workspace(self.root)
        self.file = self.root / "example.txt"
        self.file.write_text("input", encoding="utf-8")
        self.sent = []

    def task(self, *responses, **options):
        queue = iter(responses)

        def handle(request):
            self.sent.append(json.loads(request.content))
            value = next(queue)
            if isinstance(value, Exception):
                raise value
            return value

        client = self.enterContext(offline_client(handle))
        return Task(client, self.workspace, model="offline", **options)

    def run_task(self, task):
        return task.run([{"role": "user", "content": "test"}])

    def test_429_replays_only_pending_request_after_write(self):
        self.workspace = Workspace(self.root, write=True)
        write = tool("Write", file_path="example.txt", content="changed")
        task = self.task(completion(calls=[write]), error(429, "2"), completion())
        with patch("app.runtime.time.sleep") as sleep:
            self.assertEqual(self.run_task(task), "done")
            sleep.assert_called_once_with(2)
        self.assertEqual(self.file.read_text(), "changed")
        self.assertEqual(self.sent[1], self.sent[2])
        self.assertEqual(task.stats.tool_calls, 1)
        self.assertEqual(task.stats.retries, 1)
        self.assertEqual(task.stats.requests, 3)
        self.assertEqual(task.stats.prompt_tokens, 40)
        self.assertFalse(task.stats.usage_complete)

    def test_503_stops_after_two_retries(self):
        task = self.task(error(503), error(503), error(503))
        with self.assertRaisesRegex(TaskError, "http_503"):
            self.run_task(task)
        self.assertEqual(len(self.sent), 3)

    def test_deadline_never_sleeps_past_budget(self):
        task = self.task(error(429, "90"), seconds=2)
        with (
            patch("app.runtime.time.sleep") as sleep,
            self.assertRaisesRegex(TaskError, "deadline"),
        ):
            self.run_task(task)
        sleep.assert_not_called()

    def test_expired_result_cannot_write(self):
        self.workspace = Workspace(self.root, write=True)
        task = self.task(completion(calls=[tool("Write", file_path="example.txt", content="late")]))
        with (
            patch.object(task, "remaining", side_effect=[1, TaskError("deadline")]),
            self.assertRaisesRegex(TaskError, "deadline"),
        ):
            self.run_task(task)
        self.assertEqual(self.file.read_text(), "input")

    def test_timeout_and_bad_credentials_are_not_retried(self):
        for value, code in (
            (httpx.ReadTimeout("internal"), "timeout"),
            (error(401), "http_401"),
            (error(400), "http_400"),
        ):
            task = self.task(value)
            with self.assertRaisesRegex(TaskError, code):
                self.run_task(task)
            self.assertEqual(task.stats.requests, 1)

    def test_bad_responses(self):
        for value in (
            httpx.Response(200, json={"choices": []}),
            completion(text=""),
            completion(finish="length"),
            httpx.Response(200, text="<html>oops"),
        ):
            with self.assertRaises(TaskError):
                self.run_task(self.task(value))

    def test_request_budget_counts_retries(self):
        task = self.task(error(429), error(503), max_requests=2)
        with self.assertRaisesRegex(TaskError, "request_limit"):
            self.run_task(task)
        self.assertEqual(len(self.sent), 2)

    def test_duplicate_plan_stops_before_second_execution(self):
        task = self.task(
            *(completion(calls=[tool(call_id=str(i), file_path="example.txt")]) for i in range(2))
        )
        with self.assertRaisesRegex(TaskError, "repeated_plan"):
            self.run_task(task)
        self.assertEqual((task.stats.requests, task.stats.tool_calls), (2, 1))

    def test_interleaved_calls_cannot_loop_forever(self):
        task = self.task(
            *(completion(calls=[tool(file_path=f"{i}.txt")]) for i in range(3)), max_requests=3
        )
        with self.assertRaisesRegex(TaskError, "request_limit"):
            self.run_task(task)
        self.assertEqual((task.stats.requests, task.stats.tool_calls), (3, 2))

    def test_multi_tool_errors_keep_ids(self):
        bad = tool(call_id="bad")
        bad["function"]["arguments"] = "{"
        task = self.task(
            completion(
                calls=[
                    bad,
                    tool("Write", "blocked", file_path="example.txt", content="blocked"),
                    tool(call_id="ok", file_path="example.txt"),
                ]
            ),
            completion(),
        )
        self.run_task(task)
        messages = self.sent[-1]["messages"][-3:]
        self.assertEqual([m["tool_call_id"] for m in messages], ["bad", "blocked", "ok"])
        self.assertEqual(messages[-1]["content"], "input")
        self.assertEqual(task.stats.tool_errors, 2)

    def test_duplicate_ids_and_excessive_tool_batches_rejected(self):
        self.workspace = Workspace(self.root, write=True)
        write = tool("Write", file_path="example.txt", content="bad")
        for batch in ([write, write], [write] * 6):
            with self.assertRaises(TaskError):
                self.run_task(self.task(completion(calls=batch)))
            self.assertEqual(self.file.read_text(), "input")

    def test_context_limit_applies_before_network(self):
        task = self.task()
        with self.assertRaisesRegex(TaskError, "context_limit"):
            task.run([{"role": "user", "content": "字" * 40000}])
        self.assertEqual(len(self.sent), 0)

    def test_cli_usage_separates_output_from_stats(self):
        task = self.task(completion(text="answer"))
        with (
            patch.object(main, "API_KEY", "secret"),
            patch.object(main, "OpenAI", return_value=task.client) as factory,
            patch.object(sys, "argv", ["app", "-p", "sensitive", "--stats"]),
            contextlib.chdir(self.root),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            main.main()
        self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
        self.assertEqual(out.getvalue(), "answer\n")
        self.assertEqual(json.loads(err.getvalue())["completion_tokens"], 5)
        self.assertNotIn("sensitive", err.getvalue())
        self.assertNotIn("secret", err.getvalue())

    def test_restricted_files_and_large_inputs(self):
        self.file.write_bytes(b"A" * (MAX_BYTES + 1))
        for path in (
            "../outside",
            str(self.file),
            ".env.local",
            ".git/config",
            "a.key",
            "example.txt",
        ):
            with self.assertRaises(ToolError):
                self.workspace.execute("Read", {"file_path": path}, 1)

    def test_symlinks_are_not_project_files(self):
        link = self.root / "alias"
        try:
            link.symlink_to(self.file)
        except OSError:
            self.skipTest("symlinks not supported")
        with self.assertRaisesRegex(ToolError, "path_denied"):
            self.workspace.execute("Read", {"file_path": "alias"}, 1)

    def test_interrupted_write_preserves_original(self):
        with patch("app.tools.os.replace", side_effect=OSError()), self.assertRaises(ToolError):
            Workspace(self.root, write=True).execute(
                "Write", {"file_path": "example.txt", "content": "new"}, 1
            )
        self.assertEqual(self.file.read_text(), "input")
        self.assertEqual(list(self.root.iterdir()), [self.file])

    def test_approved_command_runs_only_once_with_filtered_environment(self):
        command = "python -c \"import os;print(os.getenv('OPENROUTER_API_KEY','unset'))\""
        ws = Workspace(self.root, commands=[command])
        with self.assertRaises(ToolError):
            ws.execute("Bash", {"command": "python --version"}, 5)
        with patch.dict(os.environ, OPENROUTER_API_KEY="secret"):
            result = ws.execute("Bash", {"command": command}, 5)
        self.assertEqual(result.strip(), "exit=0\nunset")
        with self.assertRaisesRegex(ToolError, "already_executed"):
            ws.execute("Bash", {"command": command}, 5)

    def test_slash_command_arguments(self):
        skills = self.root / ".claude" / "skills"
        folder = skills / "review"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\ndescription: test\n---\nReview $ARGUMENTS")
        self.assertEqual(
            main.resolve_skill_prompt("/review src/file.py", skills), "Review src/file.py"
        )
