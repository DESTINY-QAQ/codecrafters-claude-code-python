"""Reproducible API fault experiment. No credentials, sockets or real provider calls."""

import json
import tempfile
import time
from pathlib import Path

import httpx
from openai import OpenAI

from app.runtime import Task, TaskError
from app.tools import Workspace


def completion(*, calls=None, text="done", finish=None):
    message = {"role": "assistant", "content": None if calls else text}
    if calls:
        message["tool_calls"] = calls
    return httpx.Response(
        200,
        json={
            "id": "offline",
            "object": "chat.completion",
            "created": 0,
            "model": "fixture",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish or ("tool_calls" if calls else "stop"),
                    "message": message,
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        },
    )


def tool(name="Read", call_id="r1", **args):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def offline_client(handler):
    return OpenAI(
        api_key="fixture",
        base_url="https://offline.invalid/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def experiment(scenario, root):
    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        n = len(requests)
        if scenario == "unauthorized":
            return httpx.Response(401, json={"error": {"message": "test only"}})
        if scenario == "recovery" and n == 2:
            return httpx.Response(
                429, headers={"Retry-After": "0"}, json={"error": {"message": "busy"}}
            )
        if n == 1 or scenario == "loop":
            return completion(calls=[tool(call_id=f"r{n}", file_path="service.txt")])
        assert body["messages"][-1]["content"] == "status=ready"
        return completion(text="ready")

    with offline_client(handle) as client:
        task = Task(client, Workspace(root), model="fixture")
        outcome = "ok"
        try:
            answer = task.run([{"role": "user", "content": "Read the service status."}])
            assert answer == "ready"
        except TaskError as exc:
            outcome = str(exc)
        result = task.stats.summary(outcome, time.monotonic() - task.started)
    if scenario == "recovery":
        assert requests[1] == requests[2]
    expected = {
        "recovery": ("ok", 3, 1),
        "loop": ("repeated_plan", 2, 1),
        "unauthorized": ("http_401", 1, 0),
    }
    assert (outcome, len(requests), task.stats.tool_calls) == expected[scenario]
    return result


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "service.txt").write_text("status=ready", encoding="utf-8")
        for scenario in ("recovery", "loop", "unauthorized"):
            print(json.dumps({"scenario": scenario, **experiment(scenario, root)}))


if __name__ == "__main__":
    main()
