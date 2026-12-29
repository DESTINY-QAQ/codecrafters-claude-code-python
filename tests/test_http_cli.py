"""Exercise the actual CLI and SDK against a disposable loopback HTTP server."""

import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.demo import completion, tool


class CLITests(unittest.TestCase):
    def test_cli_retries_against_local_endpoint(self):
        bodies = []
        routes = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                routes.append(self.path)
                bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if len(bodies) == 1:
                    status = 200
                    data = completion(calls=[tool(file_path="pyproject.toml")]).content
                elif len(bodies) == 2:
                    status = 503
                    data = b'{"error":{"message":"temporary"}}'
                else:
                    status = 200
                    data = completion(text="Python 3.14").content
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(data)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                env = {
                    **os.environ,
                    "OPENROUTER_API_KEY": "fixture-secret",
                    "OPENROUTER_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                    "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1",
                }
                proc = subprocess.run(
                    [sys.executable, "-m", "app.main", "-p", "Read the Python version", "--stats"],
                    cwd=Path(__file__).resolve().parents[1],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(routes, ["/v1/chat/completions"] * 3)
        self.assertEqual(bodies[1], bodies[2])
        self.assertIn("requires-python", bodies[1]["messages"][-1]["content"])
        self.assertEqual(proc.stdout.strip(), "Python 3.14")
        self.assertNotIn("fixture-secret", proc.stderr)
        stats = json.loads(proc.stderr.strip().splitlines()[-1])
        self.assertEqual([stats[k] for k in ("requests", "retries", "tool_calls")], [3, 1, 1])
