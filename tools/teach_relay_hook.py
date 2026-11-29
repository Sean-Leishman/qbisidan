#!/usr/bin/env python3
"""Claude Code hook for the Telegram /teach relay (see src/teach_relay.py).

Installed in the vault's .claude/settings.local.json for UserPromptSubmit, PreToolUse
(AskUserQuestion), Stop and Notification. It does nothing unless a relay is active AND this
Claude runs in the relay's tmux pane (on the relay's own tmux server), so desktop sessions in the vault are untouched.

  UserPromptSubmit  tells Claude the learner is on a phone (no pickers, short replies)
  PreToolUse        denies AskUserQuestion: a picker can't be tapped from Telegram, so Claude
                    re-asks it as a numbered list in chat
  Stop              appends the turn's reply to the outbox, which the bot sends to Telegram
  Notification      a permission prompt: appends it with the bottom of the screen, so it can be
                    answered from the phone ("1", "2", ...)

Stdlib only, and it never fails the hook: a relay bug must not break the Claude session.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

RELAY_DIR = Path(os.environ.get("QBISIDAN_RELAY_DIR") or Path(__file__).resolve().parent.parent / "data" / "teach_relay")
ACTIVE = RELAY_DIR / "active.json"
OUTBOX = RELAY_DIR / "outbox.jsonl"

PHONE_CONTEXT = (
    "Relay: this message came from the learner's phone via Telegram. They can't see the terminal, "
    "tap pickers or view images. Pose every statement set or choice as a numbered list in chat, "
    "answered as `1,3 · conf 70 · <why>` (`?` for don't know). Keep each reply short enough for a "
    "phone screen and describe any diagram in words."
)
NO_PICKER = (
    "The learner is on the Telegram relay and can't use a picker. Ask the same question as a "
    "numbered list in chat instead (answer format `1,3 · conf 70 · <why>`)."
)


def relay():
    try:
        a = json.loads(ACTIVE.read_text())
    except (OSError, ValueError):
        return None
    if a.get("pane") and os.environ.get("TMUX_PANE") != a["pane"]:
        return None
    # Pane ids are per tmux server ("%0" exists on every one), so the server has to match too.
    # $TMUX is "<socket path>,<server pid>,<session>"; the relay's socket is named a["socket"].
    if a.get("socket") and os.path.basename(os.environ.get("TMUX", "").split(",")[0]) != a["socket"]:
        return None
    return a


def post(kind, text):
    with OUTBOX.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "text": text, "ts": time.time()}) + "\n")


def _is_prompt(entry):
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return isinstance(content, str) and bool(content.strip())


def reply_text(ev):
    """The text Claude wrote this turn. Newer Claude Code passes it; else read the transcript."""
    text = ev.get("last_assistant_message")
    if isinstance(text, str) and text.strip():
        return text.strip()
    try:
        lines = Path(ev.get("transcript_path", "")).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            pass
    start = max((i for i, e in enumerate(entries) if _is_prompt(e)), default=-1) + 1
    parts = []
    for e in entries[start:]:
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            content = (e.get("message") or {}).get("content")
            if isinstance(content, list):
                parts += [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def screen_tail(lines=25):
    try:
        out = subprocess.run(["tmux", "capture-pane", "-p", "-t", os.environ["TMUX_PANE"]],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, KeyError, subprocess.SubprocessError):
        return ""
    rows = [r.rstrip() for r in out.splitlines()]
    while rows and not rows[-1]:
        rows.pop()
    return "\n".join(rows[-lines:])


def main():
    ev = json.load(sys.stdin)
    if not relay():
        return
    name = ev.get("hook_event_name")
    if name == "UserPromptSubmit":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": PHONE_CONTEXT}}))
    elif name == "PreToolUse" and ev.get("tool_name") == "AskUserQuestion":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": NO_PICKER}}))
    elif name == "Stop":
        text = reply_text(ev)
        if text:
            post("reply", text)
    elif name == "Notification":
        message = ev.get("message") or ""
        if "waiting for your input" in message.lower():
            return  # the idle ping: the reply was already sent on Stop
        post("notice", f"⏸ {message}\n\n{screen_tail()}\n\nReply with the option number to answer it.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
