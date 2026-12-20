"""A fake LiteLLM proxy on localhost, so the tests need no network and no keys."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from logfire.testing import capfire  # noqa: F401  (pytest fixture)

os.environ.setdefault("LOGFIRE_IGNORE_NO_CONFIG", "1")

from ownersask import OwnersAsk, Settings  # noqa: E402

OK_REPLY = {
    "answer": "The invoice total is 1,200 and it is due on the 5th.",
    "missing_facts": [],
    "confidence": "high",
    "evidence": ["line 3 of the facts"],
    "drafts": [],
    "risks": [],
}

BUDGET_BODY = {
    "error": {
        "message": "Budget has been exceeded! Current cost: 3.01, Max budget: 3.0",
        "type": "budget_exceeded",
        "param": None,
        "code": "422",
    }
}


class FakeLiteLLM(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.script: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.key_info: dict[str, Any] = {
            "spend": 1.25,
            "max_budget": 3.0,
            "budget_duration": "1d",
            "budget_reset_at": "2030-01-02T00:00:00Z",
        }

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def next(self) -> dict[str, Any]:
        return self.script.pop(0) if self.script else {"reply": OK_REPLY}


class _Handler(BaseHTTPRequestHandler):
    server: FakeLiteLLM

    def log_message(self, *args: Any) -> None:  # keep test output clean
        return

    def _send(self, code: int, body: Any, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self.server.requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        if self.path.startswith("/key/info"):
            self._send(200, {"key": "hashed", "info": self.server.key_info})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        if self.path == "/key/generate":
            self._send(200, {"key": "sk-generated-for-test", **body})
            return
        if not self.path.endswith("/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        step = self.server.next()
        if "delay" in step:
            time.sleep(step["delay"])
        if "status" in step:
            self._send(step["status"], step.get("body", {"error": {"message": "boom"}}))
            return
        content = step.get("raw") if "raw" in step else json.dumps(step["reply"])
        message: dict[str, Any] = {"role": "assistant", "content": None}
        finish = "stop"
        if body.get("tools"):
            name = body["tools"][0]["function"]["name"]
            message["tool_calls"] = [
                {"id": "call_1", "type": "function", "function": {"name": name, "arguments": content}}
            ]
            finish = "tool_calls"
        else:
            message["content"] = content
        self._send(
            200,
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model"),
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            },
            {"x-litellm-response-cost": str(step.get("cost", "0.0012"))},
        )


@pytest.fixture
def fake():
    server = FakeLiteLLM()
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def settings(fake, tmp_path):
    return Settings(
        base_url=fake.url,
        api_key="sk-test-worker",
        db_path=str(tmp_path / "jobs.sqlite3"),
        routes={"answer": "cheap", "research": "mid"},
        default_model="cheap",
        timeout_s=5.0,
        wait_max_s=10.0,
    )


@pytest.fixture
def oa(settings):
    return OwnersAsk(settings)
