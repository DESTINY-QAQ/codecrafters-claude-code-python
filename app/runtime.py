"""One bounded task. Only explicitly retryable HTTP responses are retried."""

import json
import random
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import openai

from app.tools import ToolError, Workspace

MAX_CONTEXT_BYTES = 96 * 1024
MAX_CALLS_PER_ROUND = 5


class TaskError(Exception):
    """A stable public error code, without a raw provider message."""


@dataclass
class Stats:
    requests: int = 0
    retries: int = 0
    rounds: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_complete: bool = True

    def summary(self, outcome, elapsed):
        return {**asdict(self), "outcome": outcome, "elapsed_ms": round(elapsed * 1000)}


def retry_delay(header, attempt):
    """Respect both forms of Retry-After. Never shorten a provider's delay."""
    if header:
        try:
            return (
                float(int(header))
                if header.isdecimal()
                else max(0.0, (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())
            )
        except TypeError, ValueError, OverflowError:
            pass
    return random.uniform(0.25, 0.5) * (2**attempt)


class Task:
    def __init__(self, client, workspace: Workspace, *, model, max_requests=8, seconds=60):
        self.client = client
        self.workspace = workspace
        self.model = model
        self.max_requests = max_requests
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        self.stats = Stats()
        self.checkpoint = None
        self.previous = None
        self.pending = []

    def save(self, phase, answer=None):
        if self.checkpoint is not None:
            self.checkpoint.save(
                phase=phase,
                messages=self.messages,
                pending=self.pending,
                previous=self.previous,
                executed=sorted(self.workspace.executed),
                files=self.workspace.files,
                stats=asdict(self.stats),
                answer=answer,
            )

    def run(self, messages, *, checkpoint=None, resume=False):
        self.checkpoint = checkpoint
        self.messages = messages
        if resume:
            data = checkpoint.load()
            self.stats = Stats(**data["stats"])
            if data["phase"] == "done":
                return data["answer"]
            if not self.workspace.unchanged(data["files"]):
                raise TaskError("workspace_changed")
            self.workspace.files = data["files"]
            self.workspace.executed = set(data["executed"])
            self.messages = data["messages"]
            self.previous = data["previous"]
            self.pending = data["pending"]
            if data["phase"] == "request":
                self.stats.usage_complete = False
        else:
            self.save("ready")
        if self.pending:
            self.execute_pending()
        return self.loop(self.messages)

    def execute_pending(self):
        while self.pending:
            call_id, name, data = self.pending[0]
            remaining = self.remaining()
            # A crash after this barrier makes the effect uncertain. Never retry it automatically.
            if name in {"Write", "Bash"}:
                self.save("executing")
            self.stats.tool_calls += 1
            try:
                result = self.workspace.execute(name, data, remaining)
            except ToolError as exc:
                self.stats.tool_errors += 1
                result = json.dumps({"ok": False, "error": str(exc)})
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
            self.pending.pop(0)
            self.save("ready")

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TaskError("deadline")
        return remaining

    def complete(self, messages, *, diagnosis=False):
        try:
            size = len(json.dumps(messages, ensure_ascii=False).encode())
        except UnicodeError, RecursionError, TypeError:
            raise TaskError("invalid_context") from None
        if size > MAX_CONTEXT_BYTES:
            raise TaskError("context_limit")
        for attempt in range(3):
            if self.stats.requests >= self.max_requests:
                raise TaskError("request_limit")
            timeout = min(120.0 if diagnosis else 30.0, self.remaining())
            self.stats.requests += 1
            self.stats.retries += int(attempt > 0)
            self.save("request")
            try:
                result = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    **(
                        {
                            "response_format": {"type": "json_object"},
                            "temperature": 0,
                            "max_tokens": 96,
                        }
                        if diagnosis
                        else {"tools": self.workspace.schemas(), "max_tokens": 1024}
                    ),
                    timeout=timeout,
                )
            except openai.APIStatusError as exc:
                self.stats.usage_complete = False
                status = exc.status_code
                if status not in {429, 503} or attempt == 2:
                    raise TaskError(f"http_{status}") from None
                if self.stats.requests >= self.max_requests:
                    raise TaskError("request_limit") from None
                delay = retry_delay(exc.response.headers.get("retry-after"), attempt)
                if delay >= self.remaining():
                    raise TaskError("deadline") from None
                time.sleep(delay)
            except openai.APITimeoutError:
                self.stats.usage_complete = False
                raise TaskError("timeout") from None
            except openai.APIConnectionError:
                self.stats.usage_complete = False
                raise TaskError("connection_error") from None
            except openai.OpenAIError, ValueError, TypeError:
                self.stats.usage_complete = False
                raise TaskError("invalid_response") from None
            else:
                self.stats.rounds += 1
                usage = getattr(result, "usage", None)
                counts = [
                    getattr(usage, field, None) for field in ("prompt_tokens", "completion_tokens")
                ]
                if all(type(n) is int and n >= 0 for n in counts):
                    self.stats.prompt_tokens += counts[0]
                    self.stats.completion_tokens += counts[1]
                else:
                    self.stats.usage_complete = False
                self.remaining()
                return result

    def loop(self, messages):
        while True:
            response = self.complete(messages)
            choices = getattr(response, "choices", None)
            if not isinstance(choices, list) or not choices:
                raise TaskError("invalid_response")
            choice = choices[0]
            message = getattr(choice, "message", None)
            calls = getattr(message, "tool_calls", None)
            reason = getattr(choice, "finish_reason", None)
            if not calls:
                if reason not in ("stop", None):
                    raise TaskError("incomplete_response")
                text = getattr(message, "content", None)
                if not isinstance(text, str) or not text.strip():
                    raise TaskError("invalid_response")
                self.save("done", text)
                return text

            if reason not in ("tool_calls", None):
                raise TaskError("incomplete_response")
            if not isinstance(calls, list) or len(calls) > MAX_CALLS_PER_ROUND:
                raise TaskError("tool_limit")
            if self.stats.requests >= self.max_requests:
                raise TaskError("request_limit")

            # Validate the whole envelope before any tool has side effects.
            plan = []
            seen = set()
            for call in calls:
                fn = getattr(call, "function", None)
                call_id = getattr(call, "id", None)
                name = getattr(fn, "name", None)
                args = getattr(fn, "arguments", None)
                if (
                    not all(isinstance(v, str) and v for v in (call_id, name, args))
                    or call_id in seen
                    or len(args) > 32768
                ):
                    raise TaskError("invalid_tool_call")
                seen.add(call_id)
                try:
                    data = json.loads(args)
                except ValueError, RecursionError:
                    data = None
                plan.append((call_id, name, data))
            fingerprint = [[name, data] for _, name, data in plan]
            if fingerprint == self.previous:
                raise TaskError("repeated_plan")
            self.previous = fingerprint
            self.pending = plan
            messages.append(message.model_dump(exclude_none=True))
            self.save("ready")
            self.execute_pending()
