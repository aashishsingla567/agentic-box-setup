#!/usr/bin/python3
"""Avoid unattended Bash permission waits; inject preflight policy and alert on input."""

import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

POLICY = """Before long-running work, check the required tools, authentication, working
directory, dependency setup, resource budget and task authority. Batch essential
questions at the beginning with the structured question tool. Ask only what is
missing; prior authorization persists. Pick reasonable defaults for optional
choices and continue independent work. Before delegation, pass the same scope,
authorization, constraints and escalation policy in the child brief. Use the
parent's authorized Full Access/default execution modes for implementation;
do not switch execution into Plan mode. Use simple bash-compatible commands,
avoid zsh-only expansions and nested command substitutions, and use Edit/Write
for source edits. Use devbox run heavy for builds, typechecks, tests and installs.
If a permission check denies a command, read the reason and simplify the syntax
without changing the authorized operation or evading explicit restrictions.
Do not wait silently or repeat an identical denied command. After two failed
reformulations, report ACTION REQUIRED with the exact blocker, affected work,
thread link and one concrete next step; keep independent work progressing.
Unavoidable questions or approvals must use the structured UI and an obvious
ACTION REQUIRED update, not a question buried in a final status paragraph.
"""


def signal(event, data):
    devbox = shutil.which("devbox") or str(Path.home() / ".local/bin/devbox")
    if Path(devbox).exists():
        command = [devbox, "alert", event]
    else:
        command = [str(Path.home() / ".local/bin/agentic-alert"), event]
    command.extend(["--session", str(data.get("session_id", "")), "--cwd", str(data.get("cwd", ""))])
    if os.environ.get("AGENTIC_FLOW_DRY_RUN") == "1":
        command.append("--dry-run")
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        )


def respond(data):
    event = data.get("hook_event_name")
    if event in ("UserPromptSubmit", "SubagentStart"):
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": POLICY}}
    if event == "PreToolUse" and data.get("tool_name") == "AskUserQuestion":
        signal("question", data)
    if event == "Notification":
        kind = data.get("notification_type", "")
        if kind == "permission_prompt":
            signal("permission", data)
        elif kind in ("elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"):
            signal("question", data)
    if event != "PreToolUse" or data.get("tool_name") != "Bash":
        return {}
    command = str(data.get("tool_input", {}).get("command", ""))
    reason = None
    if re.search(r"\$\{\s*[(@]", command):
        reason = "zsh-only parameter expansion is not supported by Claude's shell safety parser"
    elif re.search(r"\$\([^\n]*\$\(", command):
        reason = "nested command substitution can be ambiguous to Claude's shell safety parser"
    elif re.search(r"\b(python3?|node|perl|ruby)\b[^\n]*<<", command) and re.search(
        r"open\([^)]*['\"][wa]\+?['\"]|\.write_text\(|\.write\(|writeFileSync|"
        r"\$\^I|-i\b",
        command,
    ):
        reason = (
            "an interpreter heredoc that writes files is opaque to Claude's shell "
            "safety parser; make source edits with the Edit/Write tools"
        )
    elif "<<" not in command:
        try:
            parsed = subprocess.run(
                ["/bin/bash", "-n", "-c", command],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1,
                check=False,
            )
            if parsed.returncode:
                reason = "the command does not parse as bash"
        except (OSError, subprocess.TimeoutExpired):
            reason = "the bounded bash syntax check did not complete"
    if reason is None:
        return {}
    record = {
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "session": data.get("session_id", ""),
        "workspace": Path(data.get("cwd") or ".").name,
        "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
        "event": "bash-syntax-returned-for-rewrite-before-permission",
    }
    state = Path.home() / ".local/state/agentic-flow-recovery"
    try:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state / "rewrites.jsonl").open("a") as log:
            Path(log.name).chmod(0o600)
            log.write(json.dumps(record) + "\n")
    except OSError:
        pass
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Command needs a syntax rewrite before permission evaluation: " + reason + ". "
                "It has NOT executed. Return to the authorized task instead of waiting for a click. "
                "Read the restriction, then reformulate parser-ambiguous syntax as simple "
                "bash-compatible commands; use Edit/Write for edits and remove zsh-only "
                "${(flags)...} expansions or nested substitutions. Preserve the operation's "
                "meaning. Never conceal commands, switch tools, or weaken policy to evade "
                "an explicit ask/deny rule or required authorization. Do not retry identical "
                "syntax. If two reformulations cannot complete the authorized action, run "
                "devbox alert rewrite-blocked, report ACTION REQUIRED with the exact blocker "
                "and thread link, and continue independent work."
            ),
        }
    }


if __name__ == "__main__":
    try:
        data = json.load(sys.stdin)
        result = respond(data) if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        result = {}
    print(json.dumps(result))
