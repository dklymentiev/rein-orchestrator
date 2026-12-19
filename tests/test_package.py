"""The package as a user gets it: one version everywhere, one top-level name, a working MCP entry point."""

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

import rein

ROOT = Path(__file__).resolve().parent.parent


def test_every_file_names_the_same_version():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    top = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.M).group(1)
    assert {server["version"], server["packages"][0]["version"], top} == {rein.__version__}


def test_readme_carries_the_registry_name():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert f"mcp-name: {server['name']} " in (ROOT / "README.md").read_text(encoding="utf-8")


@pytest.fixture
def mcp_session(tmp_path):
    """Start `rein --mcp` on a small agents folder. Returns (path of the flow, send, wait for an answer)."""
    flow = tmp_path / "flows" / "demo" / "demo.yaml"
    (flow.parent / "logic").mkdir(parents=True)
    (tmp_path / "specialists").mkdir()
    (tmp_path / "teams").mkdir()
    (tmp_path / "specialists" / "worker.md").write_text("# Worker\n", encoding="utf-8")
    (tmp_path / "teams" / "team-demo.yaml").write_text("name: team-demo\nspecialists: [worker]\n", encoding="utf-8")
    (flow.parent / "logic" / "run.py").write_text(
        "import json, sys, time\n"
        "ctx = json.load(sys.stdin)\n"
        "time.sleep(2)\n"
        "json.dump({'result': 'ok'}, open(ctx['output_file'], 'w'))\n",
        encoding="utf-8",
    )
    block = {"name": "only", "specialist": "worker", "prompt": "x", "logic": {"custom": "logic/run.py"}}
    flow.write_text(
        yaml.safe_dump(
            {
                "schema_version": "3.4.0",
                "name": "demo",
                "description": "A script block, no model needed",
                "team": "team-demo",
                "provider": "ollama",
                "model": "none",
                "blocks": [block],
            }
        ),
        encoding="utf-8",
    )
    server = subprocess.Popen(
        [sys.executable, "-m", "rein", "--mcp", "--agents-dir", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    answers = {}

    def read():
        for line in server.stdout:
            message = json.loads(line)
            if "id" in message:
                answers[message["id"]] = message.get("result")

    threading.Thread(target=read, daemon=True).start()

    def send(method, id=None, **params):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        server.stdin.write(json.dumps(body if id is None else {**body, "id": id}) + "\n")
        server.stdin.flush()

    def answer(id, seconds=20):
        deadline = time.monotonic() + seconds
        while id not in answers and time.monotonic() < deadline:
            time.sleep(0.05)
        assert id in answers, f"no answer to message {id}"
        return answers[id]

    client = {"name": "test", "version": "1"}
    send("initialize", 1, protocolVersion="2025-06-18", capabilities={}, clientInfo=client)
    answer(1)
    send("notifications/initialized")
    yield flow, send, answer
    server.kill()
    server.wait()


def test_messages_sent_while_a_workflow_runs_are_answered(mcp_session):
    """The workflow must not read them: over stdio the server's input is the protocol."""
    flow, send, answer = mcp_session
    send("tools/call", 2, name="run_workflow", arguments={"workflow_path": str(flow)})
    for id in range(10, 18):
        time.sleep(0.25)
        send("tools/list", id)
    result = json.loads(answer(2)["content"][0]["text"])
    assert result["status"] == "completed", result
    for id in range(10, 18):
        assert len(answer(id, seconds=5)["tools"]) == 8


def test_a_refused_workflow_says_why(mcp_session):
    flow, send, answer = mcp_session
    flow.write_text(flow.read_text(encoding="utf-8").replace("team: team-demo", "team: Wrong Name"), encoding="utf-8")
    send("tools/call", 2, name="run_workflow", arguments={"workflow_path": str(flow)})
    result = json.loads(answer(2)["content"][0]["text"])
    assert result["status"] == "failed"
    assert "Wrong Name" in result["stdout"]
