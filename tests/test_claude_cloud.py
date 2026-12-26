"""`claude-cloud`, run against a stub `claude`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

PROGRAM = Path(__file__).resolve().parents[1] / "bin/claude-cloud"

# Answers from state.json: `sessions` by id, each a list of the answers to give in turn.
STUB = """\
import json, sys
from pathlib import Path

folder = Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": (folder / "state.json").exists()}))
    sys.exit()
state = json.loads((folder / "state.json").read_text())
if "--cloud" in args:
    (folder / "sent.txt").write_text(sys.stdin.read())
    print(json.dumps({"ok": True}))
    sys.exit()
for line in sys.stdin:
    message = json.loads(line)
    request = message["request"]
    body = {"status": "ok"}
    if request["subtype"] == "list_cloud_sessions":
        body["sessions"] = [answers[0]["session"] for answers in state.values()]
    if request["subtype"] == "get_cloud_session":
        answers = state[request["session_id"]]
        body |= answers[0]
        if len(answers) > 1:
            answers.pop(0)
            (folder / "state.json").write_text(json.dumps(state))
        if body.get("broken"):
            sys.exit()
    response = {"subtype": "success", "request_id": message["request_id"], "response": body}
    print(json.dumps({"type": "control_response", "response": response}), flush=True)
"""


def session(name: str, status: str, at: str = "2030-01-01T10:00:00Z", **more: Any) -> dict[str, Any]:
    return {"session": {"id": name, "title": f"Title of {name}", "status": status, "last_event_at": at, **more}}


def prompt(name: str) -> dict[str, Any]:
    needs = {"needs_action": "Approve or deny 1234 - CreateIs..."}
    connectors = [{"tool_name": "mcp__1234__CreateIssue", "tool_use_id": "t", "id": "1234"}]
    return session(name, "requires_action", summary=needs) | {"waiting_connectors": connectors}


@pytest.fixture
def cloud(tmp_path: Path):
    stub = tmp_path / "claude"
    stub.write_text(f"#!{sys.executable}\n{STUB}")
    stub.chmod(0o755)
    (tmp_path / "profile").mkdir()

    def run(state: dict[str, list[dict[str, Any]]] | None, *args: str) -> subprocess.CompletedProcess[str]:
        if state is not None:
            (tmp_path / "state.json").write_text(json.dumps(state))
        env = os.environ | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CLAUDE_CLOUD_PROFILE": str(tmp_path / "profile"),
        }
        return subprocess.run(
            [sys.executable, str(PROGRAM), *args], env=env, text=True, capture_output=True, timeout=30
        )

    return run


def test_pending_names_the_tool_and_the_page(cloud):
    question = session("s-question", "idle", summary={"needs_action": "Which branch?"})
    result = cloud(
        {"s-idle": [session("s-idle", "idle")], "s-ask": [prompt("s-ask")], "s-question": [question]}, "pending"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "s-ask  Title of s-ask\n"
        "  waits for permission: CreateIssue\n"
        "  https://claude.ai/code/s-ask\n"
        "s-question  Title of s-question\n"
        "  waits for answer: Which branch?\n"
        "  https://claude.ai/code/s-question\n"
    )


def test_pending_of_one_session_as_json(cloud):
    result = cloud({"s-ask": [prompt("s-ask")]}, "pending", "s-ask", "--json")
    (item,) = json.loads(result.stdout)
    assert (item["kind"], item["tools"]) == ("prompt", ["CreateIssue"])


def test_pending_when_nothing_waits(cloud):
    result = cloud({"s-idle": [session("s-idle", "idle")]}, "pending")
    assert result.stdout == "Nothing waits for you.\n"


def test_wait_ends_when_the_session_stops(cloud):
    result = cloud({"s": [session("s", "running"), session("s", "idle")]}, "wait", "s", "--every", "1")
    assert (result.returncode, result.stdout) == (0, "idle\t2030-01-01T10:00:00Z\n")


def test_wait_ignores_the_old_status_after_a_message(cloud):
    answers = [session("s", "idle"), session("s", "idle", at="2030-01-01T10:05:00Z")]
    result = cloud({"s": answers}, "wait", "s", "--every", "1", "--after", "2030-01-01T10:01:00Z")
    assert (result.returncode, result.stdout) == (0, "idle\t2030-01-01T10:05:00Z\n")


def test_wait_stops_at_a_permission_prompt(cloud):
    result = cloud({"s": [prompt("s")]}, "wait", "s", "--after", "2031-01-01T00:00:00Z")
    assert result.returncode == 3
    assert "waits for permission: CreateIssue" in result.stdout


def test_wait_goes_on_after_failed_checks(cloud):
    answers = [session("s", "running"), {"broken": True}, {"broken": True}, session("s", "idle")]
    result = cloud({"s": answers}, "wait", "s", "--every", "1")
    assert (result.returncode, result.stdout) == (0, "idle\t2030-01-01T10:00:00Z\n")
    assert result.stderr.count("Trying again.") == 2


def test_wait_ends_when_the_first_check_fails(cloud):
    result = cloud({"s": [{"broken": True}]}, "wait", "s", "--every", "1")
    assert result.returncode == 1
    assert "before it answered get_cloud_session" in result.stderr


def test_wait_gives_up(cloud):
    result = cloud({"s": [session("s", "running")]}, "wait", "s", "--timeout", "1", "--every", "1")
    assert result.returncode == 4
    assert "Still running after 1 seconds." in result.stderr


def test_send_warns_that_a_message_does_not_answer_a_prompt(cloud, tmp_path):
    result = cloud({"s": [prompt("s")]}, "send", "s", "hello")
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"ok": True}
    assert "will not answer the open permission prompt" in result.stderr
    assert (tmp_path / "sent.txt").read_text() == "hello"


def test_send_to_a_session_without_a_prompt_is_silent(cloud):
    assert cloud({"s": [session("s", "idle")]}, "send", "s", "hello").stderr == ""


def test_signed_out(cloud):
    result = cloud(None, "pending")
    assert result.returncode == 1
    assert "claude-cloud login" in result.stderr
