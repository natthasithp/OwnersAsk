"""CLI and MCP server tests."""

from __future__ import annotations

import asyncio
import json

import pytest

from conftest import OK_REPLY
from ownersask import OwnersAsk, cli
from ownersask.mcp_server import build_server


@pytest.fixture
def env(monkeypatch, fake, tmp_path):
    monkeypatch.setenv("OWNERSASK_BASE_URL", fake.url)
    monkeypatch.setenv("OWNERSASK_API_KEY", "sk-test-worker")
    monkeypatch.setenv("OWNERSASK_DB", str(tmp_path / "cli.sqlite3"))
    monkeypatch.delenv("LOGFIRE_TOKEN", raising=False)
    return fake


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, out


def test_cli_submit_rate_report(env, capsys, tmp_path):
    facts = tmp_path / "facts.txt"
    facts.write_text("total 1,200", encoding="utf-8")
    code, out = run(capsys, "submit", "What is the total?", "--context-file", str(facts))
    assert code == 0
    p = json.loads(out)
    assert p["status"] == "ok" and p["answer"] == OK_REPLY["answer"]
    assert "total 1,200" in env.requests[-1]["body"]["messages"][-1]["content"]

    code, out = run(capsys, "rate", p["job_id"], "poor", "--reason", "wrong")
    assert code == 0 and json.loads(out)["gap"] == "rated_poor"

    code, out = run(capsys, "report", "--line")
    assert code == 0 and out.startswith("OwnersAsk, last 7 days: 1 jobs, 1 gaps")

    code, out = run(capsys, "status", p["job_id"])
    assert json.loads(out)["status"] == "ok"


def test_cli_queue_then_worker(env, capsys):
    code, out = run(capsys, "submit", "later", "--queue")
    assert code == 0 and json.loads(out)["status"] == "queued"
    assert not [r for r in env.requests if r["path"].endswith("/chat/completions")]
    code, out = run(capsys, "worker", "--once")
    assert code == 0 and out.strip().endswith(" ok")


def test_cli_failure_exit_code(env, capsys):
    env.script.append({"status": 500, "body": {"error": {"message": "down"}}})
    code, out = run(capsys, "submit", "x")
    assert code == 1 and json.loads(out)["status"] == "failed"


def test_cli_key_and_budget(env, capsys, monkeypatch):
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    assert cli.main(["key", "--daily-usd", "3"]) == 2
    capsys.readouterr()
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-master-test")
    code, out = run(capsys, "key", "--daily-usd", "3", "--models", "cheap,mid")
    assert code == 0
    sent = env.requests[-1]
    assert sent["path"] == "/key/generate" and sent["auth"] == "Bearer sk-master-test"
    assert sent["body"] == {"max_budget": 3.0, "budget_duration": "1d", "models": ["cheap", "mid"],
                            "key_alias": "ownersask-worker"}
    assert json.loads(out)["key"] == "sk-generated-for-test"

    code, out = run(capsys, "budget")
    assert code == 0 and json.loads(out)["remaining"] == pytest.approx(1.75)


def test_mcp_server_tools(oa, fake):
    server = build_server(oa)

    async def go():
        tools = {t.name for t in await server.list_tools()}
        result = await server.call_tool("ask", {"task": "What is the total?"})
        return tools, result

    tools, result = asyncio.run(go())
    assert tools == {"ask", "status", "rate", "report"}
    text = json.dumps(result, default=str)
    assert "ok" in text and "invoice total" in text


@pytest.mark.parametrize("argv", [("status", "nojob"), ("rate", "nojob", "good")])
def test_cli_unknown_job_is_a_clean_error(env, capsys, argv):
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    assert code == 2
    assert "no job 'nojob'" in cap.err
    assert "Traceback" not in cap.err + cap.out
