"""The /teach relay: parsing, outbox handling, the wait loop, and the Claude Code hook."""
import json
import os
import subprocess
import sys
from pathlib import Path

from src.commands import parse_message
from src.config import TeachRelayConfig
from src.teach_relay import (HostTeachRelay, RelayError, TeachRelay, build_relay, messages_for_phone,
                             serve_requests)

HOOK = Path(__file__).resolve().parent.parent / "tools" / "teach_relay_hook.py"


def test_parse_teach():
    assert parse_message("/teach virtual memory").command_type == "teach"
    assert parse_message("/teach virtual memory").text == "virtual memory"
    assert parse_message("/teach").text == ""
    assert parse_message("/teacher").command_type != "teach"


def test_messages_for_phone_drops_repeats_and_splits():
    items = [{"text": "Part one."}, {"text": "Part one.\n\nPart two?"}, {"text": "  "}]
    assert messages_for_phone(items) == ["Part one.\n\nPart two?"]
    long = "\n".join(["x" * 100] * 90)  # ~9 kB
    parts = messages_for_phone([{"text": long}])
    assert all(len(p) <= 4000 for p in parts) and "".join(parts).count("x") == long.count("x")


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _relay(tmp_path, clock, **kw):
    return TeachRelay(tmp_path, relay_dir=tmp_path, sleep=clock.sleep, clock=clock, **kw)


def test_take_empties_the_outbox(tmp_path):
    r = _relay(tmp_path, FakeClock())
    r.outbox.write_text(json.dumps({"kind": "reply", "text": "hi"}) + "\nnot json\n")
    assert [i["text"] for i in r.take()] == ["hi"]
    assert r.take() == []


def test_wait_returns_after_quiet_period(tmp_path):
    clock = FakeClock()
    r = _relay(tmp_path, clock, quiet_seconds=6, reply_timeout_seconds=300)
    r.outbox.write_text(json.dumps({"text": "first"}) + "\n")
    assert [i["text"] for i in r.wait()] == ["first"]
    assert clock.t >= 6


def test_wait_times_out_empty(tmp_path):
    clock = FakeClock()
    r = _relay(tmp_path, clock, reply_timeout_seconds=30)
    assert r.wait() == []
    assert clock.t >= 30


def test_active_is_per_chat(tmp_path):
    r = _relay(tmp_path, FakeClock())
    assert not r.is_active_for(1)
    r.active_file.write_text(json.dumps({"chat_id": 1, "pane": "%3"}))
    assert r.is_active_for(1) and not r.is_active_for(2)
    r.stop()
    assert r.status() is None


class FakeTmux:
    """Records every command. A server with no sessions; the new pane runs zsh until the Claude
    command is typed at it, then `claude` (or stays zsh when starts=False)."""

    def __init__(self, starts=True, deaf_pastes=0):
        self.calls, self.starts, self.running = [], starts, "tmux"  # what a pane reports at birth
        self.deaf_pastes, self.buffer, self.screen = deaf_pastes, "", "$ "  # pastes lost before input is read

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        sub, out = cmd[3], ""
        if sub == "list-windows":
            out = "claude"
        elif sub == "display-message":
            out = "%0" if "#{pane_id}" in cmd else self.running
            if self.running == "tmux":
                self.running = "zsh"  # the shell has exec'd by the next look
        elif sub == "capture-pane":
            out = self.screen
        elif sub == "set-buffer":
            self.buffer = cmd[-1]
        elif sub == "paste-buffer":
            if self.deaf_pastes > 0:
                self.deaf_pastes -= 1
            else:
                self.screen += self.buffer
        elif sub == "send-keys" and cmd[-1] == "C-u":
            self.screen = "$ "
        elif sub == "send-keys" and self.starts and any("&& claude" in a for a in cmd):
            self.running = "claude"
        return subprocess.CompletedProcess(cmd, 1 if sub == "has-session" else 0, out, "")

    def typed(self):
        return [c[-1] for c in self.calls if c[3] in ("send-keys", "set-buffer")]


def test_every_tmux_call_names_the_relay_socket(tmp_path, monkeypatch):
    # $TMUX is what sent the first live test to the user's own server: -L must be on every call.
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    tmux = FakeTmux()
    r = _relay(tmp_path, FakeClock(), run=tmux, tmux_socket="relaytest")
    r.start(1, "virtual memory")
    r.screen()
    assert tmux.calls and all(c[:3] == ["tmux", "-L", "relaytest"] for c in tmux.calls)
    assert {"new-session", "paste-buffer", "capture-pane"} <= {c[3] for c in tmux.calls}
    assert r.status()["socket"] == "relaytest" and r.status()["pane"] == "%0"


def test_start_types_the_lesson_only_once_claude_runs(tmp_path):
    tmux = FakeTmux()
    r = _relay(tmp_path, FakeClock(), run=tmux)
    r.start(1, "virtual memory")
    typed = tmux.typed()
    assert typed.index("/teach virtual memory") > next(i for i, t in enumerate(typed) if "&& claude" in t)


def test_start_pastes_again_until_claude_shows_the_line(tmp_path):
    tmux = FakeTmux(deaf_pastes=2)
    r = _relay(tmp_path, FakeClock(), run=tmux)
    r.start(1, "virtual memory")
    subs = [c[3] if c[-1] != "Enter" else "Enter" for c in tmux.calls]
    assert subs.count("paste-buffer") == 3 and tmux.screen == "$ /teach virtual memory"
    assert subs.index("Enter", len(subs) - 1) == len(subs) - 1  # submitted only after the last paste


def test_start_gives_up_if_claude_never_takes_input(tmp_path):
    tmux = FakeTmux(deaf_pastes=10**6)
    r = _relay(tmp_path, FakeClock(), run=tmux, startup_seconds=10)
    try:
        r.start(1, "virtual memory")
    except RelayError as e:
        assert "isn't taking input" in str(e)
    else:
        raise AssertionError("claimed a lesson started")
    assert r.status() is None


def test_start_fails_rather_than_type_into_a_shell(tmp_path):
    tmux, clock = FakeTmux(starts=False), FakeClock()
    r = _relay(tmp_path, clock, run=tmux, startup_seconds=30)
    try:
        r.start(1, "virtual memory")
    except RelayError as e:
        assert "didn't start" in str(e)
    else:
        raise AssertionError("started a lesson with no Claude running")
    assert clock.t >= 30 and "/teach virtual memory" not in tmux.typed()
    assert r.status() is None  # no relay left active for a lesson that never began


def _host_pair(tmp_path, tmux, serving=True):
    """A container-side relay and the host-side one, sharing tmp_path. The host answers whenever
    the container side sleeps, so no threads are needed."""
    clock = FakeClock()
    host = _relay(tmp_path, clock, run=tmux)

    def sleep(s):
        clock.sleep(s)
        if serving:
            serve_requests(host, once=True, clock=clock)

    return HostTeachRelay("/state/vault", relay_dir=tmp_path, sleep=sleep, clock=clock), clock


def test_host_relay_round_trip(tmp_path):
    tmux = FakeTmux()
    bot, _ = _host_pair(tmp_path, tmux)
    bot.start(7, "virtual memory")
    assert bot.is_active_for(7) and "/teach virtual memory" in tmux.typed()
    bot.send("1,3 · conf 70")
    assert "1,3 · conf 70" in tmux.typed()
    assert bot.screen().startswith("$ /teach virtual memory")
    assert not list((tmp_path / "requests").iterdir()) and not list((tmp_path / "responses").iterdir())
    # the host drives its own vault, and Claude is told where the relay's files are
    start = next(t for t in tmux.typed() if "&& claude" in t)
    assert "/state/vault" not in start and f"QBISIDAN_RELAY_DIR={tmp_path}" in start


def test_host_relay_passes_the_helpers_error_on(tmp_path):
    bot, _ = _host_pair(tmp_path, FakeTmux(starts=False))
    try:
        bot.start(7, "virtual memory")
    except RelayError as e:
        assert "didn't start" in str(e)
    else:
        raise AssertionError("no error")
    assert bot.status() is None


def test_host_relay_without_a_helper_times_out_and_withdraws(tmp_path):
    bot, clock = _host_pair(tmp_path, FakeTmux(), serving=False)
    try:
        bot.send("hello")
    except RelayError as e:
        assert "helper" in str(e)
    else:
        raise AssertionError("no error")
    assert clock.t >= 20 and not list((tmp_path / "requests").iterdir())


def test_helper_drops_stale_requests(tmp_path):
    tmux, clock = FakeTmux(), FakeClock()
    host = _relay(tmp_path, clock, run=tmux)
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "1.json").write_text(json.dumps({"op": "send", "text": "late", "ts": 0}))
    clock.t = 500
    serve_requests(host, once=True, clock=clock)
    assert tmux.calls == [] and not list((tmp_path / "requests").iterdir())


def test_build_relay_picks_the_backend(tmp_path):
    assert type(build_relay(tmp_path, TeachRelayConfig())) is TeachRelay
    assert type(build_relay(tmp_path, TeachRelayConfig(backend="host"))) is HostTeachRelay
    assert build_relay(tmp_path, TeachRelayConfig(relay_dir=str(tmp_path))).dir == tmp_path


def test_socket_must_be_a_name(tmp_path):
    for bad in ("", "/tmp/tmux-1000/default"):
        try:
            _relay(tmp_path, FakeClock(), tmux_socket=bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def _hook(tmp_path, event, pane="%3", tmux="/tmp/tmux-1000/qbisidan,1,0"):
    env = {**os.environ, "QBISIDAN_RELAY_DIR": str(tmp_path), "TMUX_PANE": pane, "TMUX": tmux}
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), env=env,
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0
    return out.stdout


def _outbox(tmp_path):
    f = tmp_path / "outbox.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def test_hook_is_silent_without_a_relay(tmp_path):
    assert _hook(tmp_path, {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}) == ""
    _hook(tmp_path, {"hook_event_name": "Stop", "last_assistant_message": "hi"})
    assert _outbox(tmp_path) == []


def test_hook_ignores_other_panes(tmp_path):
    (tmp_path / "active.json").write_text(json.dumps({"chat_id": 1, "pane": "%3"}))
    _hook(tmp_path, {"hook_event_name": "Stop", "last_assistant_message": "hi"}, pane="%9")
    assert _outbox(tmp_path) == []


def test_hook_ignores_the_same_pane_id_on_another_server(tmp_path):
    (tmp_path / "active.json").write_text(json.dumps({"chat_id": 1, "socket": "qbisidan", "pane": "%3"}))
    _hook(tmp_path, {"hook_event_name": "Stop", "last_assistant_message": "hi"}, tmux="/tmp/tmux-1000/default,1,0")
    assert _outbox(tmp_path) == []


def test_hook_relays_while_active(tmp_path):
    (tmp_path / "active.json").write_text(json.dumps({"chat_id": 1, "socket": "qbisidan", "pane": "%3"}))
    deny = json.loads(_hook(tmp_path, {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}))
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    ctx = json.loads(_hook(tmp_path, {"hook_event_name": "UserPromptSubmit", "prompt": "1,3"}))
    assert "phone" in ctx["hookSpecificOutput"]["additionalContext"]
    _hook(tmp_path, {"hook_event_name": "Stop", "last_assistant_message": "Which are true?"})
    _hook(tmp_path, {"hook_event_name": "Notification", "message": "Claude is waiting for your input"})
    assert [i["text"] for i in _outbox(tmp_path)] == ["Which are true?"]


def test_hook_reads_transcript_when_no_last_message(tmp_path):
    (tmp_path / "active.json").write_text(json.dumps({"chat_id": 1, "pane": "%3"}))
    rows = [
        {"type": "user", "message": {"content": "old prompt"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "old reply"}]}},
        {"type": "user", "message": {"content": "1,3 · conf 70"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "..."}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Right on 1."}]}},
    ]
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in rows))
    _hook(tmp_path, {"hook_event_name": "Stop", "transcript_path": str(transcript)})
    assert [i["text"] for i in _outbox(tmp_path)] == ["Right on 1."]
