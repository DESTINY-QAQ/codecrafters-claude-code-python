"""Kill a disposable child at two boundaries and recover using the on-disk task only."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from app.checkpoint import CheckpointError, binding, session
from app.demo import completion, offline_client, tool
from app.runtime import Task
from app.tools import Workspace


class CountWrites(Workspace):
    def __init__(self, root, crash=False):
        super().__init__(root, write=True)
        self.crash = crash

    def execute(self, name, data, remaining):
        result = super().execute(name, data, remaining)
        if name == "Write":
            with (self.root / "events.txt").open("a", encoding="utf-8") as log:
                log.write("written\n")
            if self.crash:
                os._exit(23)  # After the actual write, before the tool returned its receipt.
        return result


def child(folder, scenario):
    workspace = CountWrites(folder / "project", crash=scenario == "uncertain")
    config = binding(workspace, "fixture", "offline", 8)

    def handler(request):
        body = json.loads(request.content)
        if body["messages"][-1]["role"] == "tool":
            os._exit(23)  # A result is already durable. The next API request was interrupted.
        return completion(calls=[tool("Write", file_path="plan.txt", content="run tests")])

    with (
        session("review", config, create=True, folder=folder / "state") as state,
        offline_client(handler) as client,
    ):
        Task(client, workspace, model="fixture").run(
            [{"role": "user", "content": "Write a plan."}], checkpoint=state
        )


def verify(scenario):
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        root = folder / "project"
        root.mkdir()
        proc = subprocess.run(
            [sys.executable, "-m", "app.restart_demo", "--child", directory, scenario],
            cwd=Path(__file__).resolve().parents[1],
            check=False,
            timeout=25,
        )
        if proc.returncode != 23:
            raise RuntimeError(f"child did not reach interruption: {proc.returncode}")
        workspace = CountWrites(root)
        config = binding(workspace, "fixture", "offline", 8)
        requests = []

        def handle(request):
            last = json.loads(request.content)["messages"][-1]
            requests.append(last["role"])
            return completion(text="recovered")

        try:
            with (
                session("review", config, folder=folder / "state") as state,
                offline_client(handle) as client,
            ):
                outcome = Task(client, workspace, model="fixture").run(
                    [], checkpoint=state, resume=True
                )
        except CheckpointError as error:
            outcome = str(error).split(":")[0]
        writes = len((root / "events.txt").read_text(encoding="utf-8").splitlines())
        expected = ("recovered", ["tool"]) if scenario == "saved" else ("outcome_unknown", [])
        if writes != 1 or (outcome, requests) != expected:
            raise RuntimeError("inconsistent recovery")
        return {
            "scenario": scenario,
            "writes": writes,
            "new_requests": len(requests),
            "outcome": outcome,
        }


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--child":
        child(Path(sys.argv[2]), sys.argv[3])
    else:
        for case in ("saved", "uncertain"):
            print(json.dumps(verify(case)))
