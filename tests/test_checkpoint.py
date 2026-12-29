import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import main
from app.checkpoint import CheckpointError, binding, session
from app.demo import completion, offline_client, tool
from app.runtime import Task, TaskError
from app.tools import Workspace


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder / "work"
        self.root.mkdir()
        self.folder = folder / "state"
        self.ws = Workspace(self.root, write=True)
        self.config = binding(self.ws, "m", "https://test.invalid", 8)
        self.messages = [{"role": "user", "content": "save example"}]
        self.write = tool("Write", "w", file_path="a.txt", content="ok")
        self.file = self.root / "a.txt"

    def checkpoint(self, create=False):
        return session("run", self.config, folder=self.folder, create=create)

    def task(self, *responses, workspace=None):
        def handle(request):
            reply = next(queue)
            if isinstance(reply, Exception):
                raise reply
            return reply

        queue = iter(responses)
        client = self.enterContext(offline_client(handle))
        return Task(client, workspace or self.ws, model="m")

    def interrupted(self):
        with self.checkpoint(True) as state:
            task = self.task(completion(calls=[self.write]), httpx.ReadTimeout("private"))
            with self.assertRaisesRegex(TaskError, "timeout"):
                task.run(self.messages, checkpoint=state)
            self.assertEqual(state.load()["stats"]["requests"], 2)

    def test_resume_and_result_replay(self):
        self.interrupted()
        with self.checkpoint() as state:
            task = self.task(completion(text="ok"))
            with patch.object(self.ws, "execute") as execute:
                self.assertEqual(task.run([], checkpoint=state, resume=True), "ok")
                execute.assert_not_called()
            self.assertFalse(task.stats.usage_complete)
            self.assertEqual(task.stats.requests, 3)
            self.assertEqual(task.stats.tool_calls, 1)
            self.assertEqual(self.task().run([], checkpoint=state, resume=True), "ok")

    def test_repeated_plan_across_restart(self):
        self.interrupted()
        with self.checkpoint() as state, self.assertRaisesRegex(TaskError, "repeated_plan"):
            self.task(completion(calls=[self.write])).run([], checkpoint=state, resume=True)

    def test_changed_file_blocks_resume(self):
        self.interrupted()
        self.file.write_text("edited")
        with self.checkpoint() as state, self.assertRaisesRegex(TaskError, "workspace_changed"):
            self.task().run([], checkpoint=state, resume=True)
        self.assertEqual(self.file.read_text(), "edited")

    def test_partial_tool_batch(self):
        with self.checkpoint(True) as state:
            task = self.task(completion(calls=[self.write, tool(file_path="a.txt")]))
            original = self.ws.execute

            def interrupt(name, args, remaining):
                if name == "Read":
                    raise KeyboardInterrupt()
                return original(name, args, remaining)

            with (
                patch.object(self.ws, "execute", side_effect=interrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                task.run(self.messages, checkpoint=state)
        with self.checkpoint() as state:
            task = self.task(completion())
            with patch.object(self.ws, "execute", wraps=original) as execute:
                task.run([], checkpoint=state, resume=True)
                self.assertEqual([c.args[0] for c in execute.call_args_list], ["Read"])
            self.assertEqual(task.stats.tool_calls, 2)

    def test_crash_after_effect_refuses_resume(self):
        original = self.ws.execute

        def crash(*args):
            original(*args)
            raise KeyboardInterrupt()

        with (
            self.checkpoint(True) as state,
            patch.object(self.ws, "execute", side_effect=crash),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.task(completion(calls=[self.write])).run(self.messages, checkpoint=state)
        self.assertEqual(self.file.read_text(), "ok")
        with self.checkpoint() as state, self.assertRaisesRegex(CheckpointError, "outcome_unknown"):
            self.task().run([], checkpoint=state, resume=True)

    def test_endpoint_policy_and_budget_cannot_change(self):
        self.interrupted()
        for key, value in [
            ("endpoint_hash", "other"),
            ("model", "next"),
            ("write", False),
            ("commands", ["extra"]),
            ("max_requests", 30),
        ]:
            with (
                self.subTest(key=key),
                session("run", {**self.config, key: value}, folder=self.folder) as state,
                self.assertRaisesRegex(CheckpointError, "session_config_mismatch"),
            ):
                state.load()

    def test_corrupt_snapshot_is_not_sent(self):
        self.interrupted()
        with self.checkpoint() as state:
            state.path.write_text(state.path.read_text().replace("save example", "changed"))
            with self.assertRaisesRegex(CheckpointError, "invalid_session"):
                self.task().run([], checkpoint=state, resume=True)

    def test_command_history_survives_restart(self):
        command = "python --version"
        workspace = Workspace(self.root, commands=[command])
        config = binding(workspace, "m", "offline", 8)
        with session("cmd", config, create=True, folder=self.folder) as state:
            task = self.task(
                completion(calls=[tool("Bash", command=command)]),
                httpx.ReadTimeout("unknown"),
                workspace=workspace,
            )
            with self.assertRaisesRegex(TaskError, "timeout"):
                task.run(self.messages, checkpoint=state)
        with (
            session("cmd", config, folder=self.folder) as state,
            patch("app.tools.subprocess.run") as runner,
        ):
            task = self.task(
                completion(calls=[tool(file_path="absent")]),
                completion(calls=[tool("Bash", command=command)]),
                completion(),
                workspace=Workspace(self.root, commands=[command]),
            )
            task.run([], checkpoint=state, resume=True)
            runner.assert_not_called()
            self.assertIn("already_executed", task.messages[-1]["content"])

    def test_saved_budget_not_reset(self):
        with self.checkpoint(True) as state:
            task = self.task(httpx.ReadTimeout("unknown"))
            task.max_requests = 1
            with self.assertRaisesRegex(TaskError, "timeout"):
                task.run(self.messages, checkpoint=state)
            second = self.task()
            second.max_requests = 1
            with self.assertRaisesRegex(TaskError, "request_limit"):
                second.run([], checkpoint=state, resume=True)

    def test_lock_and_duplicate_name(self):
        with self.checkpoint(True) as state:
            self.task(completion()).run(self.messages, checkpoint=state)
            with self.assertRaisesRegex(CheckpointError, "session_busy"), self.checkpoint():
                pass
        with self.assertRaisesRegex(CheckpointError, "session_exists"), self.checkpoint(True):
            pass

    def test_no_project_storage_and_no_path_names(self):
        for folder, name in ((self.root, "a"), (self.folder, "../a")):
            with self.assertRaises(CheckpointError), session(name, self.config, folder=folder):
                pass

    def test_cli_replays_without_provider_or_key_and_forgets(self):
        with (
            contextlib.chdir(self.root),
            patch.object(Path, "home", return_value=self.folder.parent),
            patch.object(main, "API_KEY", "unit-key"),
            patch.object(
                main, "OpenAI", return_value=offline_client(lambda _: completion(text="saved"))
            ) as client,
        ):
            for args in (["-p", "hi", "--session", "task"], ["--resume", "task"]):
                with (
                    patch.object(sys, "argv", ["app", *args]),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    main.main()
                self.assertEqual(output.getvalue(), "saved\n")
                main.API_KEY = None
            client.assert_called_once()
            snapshot = self.folder.parent / ".coding-agent-state" / "task-task.json"
            self.assertNotIn("unit-key", snapshot.read_text())
            with (
                patch.object(sys, "argv", ["app", "--forget", "task"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main.main()
            self.assertFalse(snapshot.exists())
