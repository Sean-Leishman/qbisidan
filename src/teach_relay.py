"""Relay a /teach lesson between Telegram and a Claude Code session running in tmux.

Phone → Claude: the bot pastes the message into the tmux pane, as teach-reply-watch.sh does
for Obsidian's _reply.md. Claude → phone: tools/teach_relay_hook.py (a Claude Code hook in the
vault) appends each finished reply to data/teach_relay/outbox.jsonl, and the bot sends it on.

The relay has its own tmux server (`tmux -L <tmux_socket>`), never the default one. Every call
names that socket, which also overrides $TMUX, so a bot started from inside a tmux pane can't
type into, or kill, the server it was started from. To watch a lesson from the desktop:
`tmux -L qbisidan attach -t study`.

Files (data/teach_relay/, beside the hook so both find them without config):
  active.json   {"chat_id", "socket", "pane", "topic", "started"} while a relay is on. The hook
                only acts for the pane named here on that server, so other Claude sessions in
                the vault are untouched.
  outbox.jsonl  one {"kind": "reply"|"notice", "text", "ts"} per line, appended by the hook.
"""
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path

logger = logging.getLogger(__name__)

RELAY_DIR = Path(__file__).resolve().parent.parent / "data" / "teach_relay"
SHELLS = {"bash", "zsh", "sh", "fish", "dash"}


class RelayError(RuntimeError):
    pass


class TeachRelay:
    def __init__(self, vault_path, tmux_target: str = "study:claude", claude_command: str = "claude",
                 tmux_socket: str = "qbisidan", startup_seconds: float = 30, reply_timeout_seconds: float = 300,
                 quiet_seconds: float = 6, relay_dir: Path = RELAY_DIR, run=subprocess.run,
                 sleep=time.sleep, clock=time.time):
        self.vault_path = str(vault_path)
        self.target = tmux_target
        if not tmux_socket or "/" in tmux_socket:
            raise ValueError("tmux_socket must be a socket name (tmux -L), e.g. 'qbisidan'")
        self.socket = tmux_socket
        self.claude_command = claude_command
        self.startup_seconds = startup_seconds
        self.reply_timeout = reply_timeout_seconds
        self.quiet = quiet_seconds
        self.dir = Path(relay_dir)
        self.active_file = self.dir / "active.json"
        self.outbox = self.dir / "outbox.jsonl"
        self._run, self._sleep, self._clock = run, sleep, clock

    # ── state ────────────────────────────────────────────────────────────────

    def status(self) -> dict | None:
        try:
            return json.loads(self.active_file.read_text())
        except (OSError, ValueError):
            return None

    def is_active_for(self, chat_id: int) -> bool:
        s = self.status()
        return bool(s) and s.get("chat_id") == chat_id

    def stop(self) -> None:
        self.active_file.unlink(missing_ok=True)

    # ── tmux ─────────────────────────────────────────────────────────────────

    def _tmux(self, *args: str, check: bool = True) -> str:
        try:
            r = self._run(["tmux", "-L", self.socket, *args], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            raise RelayError(f"tmux failed: {e}") from e
        if check and r.returncode != 0:
            raise RelayError(f"tmux {args[0]}: {(r.stderr or '').strip()}")
        return (r.stdout or "").strip()

    def _command(self, pane: str) -> str:
        return os.path.basename(self._tmux("display-message", "-p", "-t", pane, "#{pane_current_command}"))

    def _settle(self, pane: str, deadline: float, quiet: float) -> bool:
        """Wait until the pane shows something and it has stopped changing for `quiet` seconds.
        False if `deadline` comes first."""
        last, since = None, self._clock()
        while True:
            cur = self._tmux("capture-pane", "-p", "-t", pane)
            now = self._clock()
            if cur != last:
                last, since = cur, now
            elif cur.strip() and now - since >= quiet:
                return True
            if now >= deadline:
                return False
            self._sleep(0.3)

    def _ensure_claude(self) -> str:
        """The pane id of the target window with Claude running in it, starting what's missing.
        Returns only once Claude is up, and raises RelayError if it isn't within startup_seconds:
        a lesson must never be typed into a bare shell."""
        session, _, window = self.target.partition(":")
        window = window or "claude"
        created = False
        try:
            self._tmux("has-session", "-t", session)
        except RelayError:  # no such session, or the relay's server isn't running yet
            self._tmux("new-session", "-d", "-s", session, "-n", window, "-c", self.vault_path)
            created = True
        windows = self._tmux("list-windows", "-t", session, "-F", "#W").splitlines()
        if window not in windows:
            self._tmux("new-window", "-d", "-t", session, "-n", window, "-c", self.vault_path)
            created = True
        pane = self._tmux("display-message", "-p", "-t", f"{session}:{window}", "#{pane_id}")
        deadline = self._clock() + self.startup_seconds
        failed = RelayError(
            f"Claude didn't start in tmux window {session}:{window} within {self.startup_seconds:g}s "
            f"(look with: tmux -L {self.socket} attach -t {session})")
        if created:
            # A new pane reports "tmux" until its shell has exec'd, and a shell that is still
            # starting drops what is typed at it: wait for the shell, then for its prompt.
            while self._command(pane) not in SHELLS:
                if self._clock() >= deadline:
                    raise failed
                self._sleep(0.3)
            self._settle(pane, deadline, 0.6)
        elif self._command(pane) not in SHELLS:
            return pane  # already running
        self._tmux("send-keys", "-t", pane, "-l", f"cd {shlex.quote(self.vault_path)} && {self.claude_command}")
        self._tmux("send-keys", "-t", pane, "Enter")
        while self._command(pane) in SHELLS:
            if self._clock() >= deadline:
                raise failed
            self._sleep(0.3)
        self._settle(pane, deadline, 1.5)  # the process is up; give its screen time to finish drawing
        if self._command(pane) in SHELLS:  # it started and exited again
            raise failed
        return pane

    def send(self, text: str, pane: str | None = None) -> None:
        pane = pane or (self.status() or {}).get("pane")
        if not pane:
            raise RelayError("no relay is active")
        self._paste(pane, text)
        self._sleep(0.3)
        self._tmux("send-keys", "-t", pane, "Enter")

    def _paste(self, pane: str, text: str) -> None:
        self._tmux("set-buffer", "-b", "qbisidan-relay", "--", text)
        self._tmux("paste-buffer", "-p", "-d", "-b", "qbisidan-relay", "-t", pane)  # -p: bracketed, so newlines don't submit early

    def _send_checked(self, pane: str, text: str) -> None:
        """Type one short line and submit it only once it shows on the screen. Claude draws its
        input box a moment before it reads from it, and what is pasted in that gap vanishes, so
        the first line of a lesson is pasted again until it is seen (up to startup_seconds)."""
        deadline = self._clock() + self.startup_seconds
        seen = text[:30]
        while True:
            self._paste(pane, text)
            self._sleep(0.5)
            if seen in self._tmux("capture-pane", "-p", "-t", pane):
                self._tmux("send-keys", "-t", pane, "Enter")
                return
            if self._clock() >= deadline:
                raise RelayError(
                    f"Claude isn't taking input in tmux pane {pane} "
                    f"(look with: tmux -L {self.socket} attach)")
            self._sleep(1.0)
            self._tmux("send-keys", "-t", pane, "C-u")  # clear a paste that arrived late, so it isn't doubled

    def screen(self, lines: int = 30) -> str:
        pane = (self.status() or {}).get("pane") or self.target
        out = self._tmux("capture-pane", "-p", "-t", pane)
        rows = [r.rstrip() for r in out.splitlines()]
        while rows and not rows[-1]:
            rows.pop()
        return "\n".join(rows[-lines:])

    def start(self, chat_id: int, topic: str) -> None:
        """Turn the relay on for chat_id and start `/teach <topic>` in the Claude window."""
        pane = self._ensure_claude()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.take()  # drop anything a previous relay left unsent
        self.active_file.write_text(json.dumps(
            {"chat_id": chat_id, "socket": self.socket, "pane": pane, "topic": topic,
             "started": self._clock()}))
        try:
            self._send_checked(pane, f"/teach {topic}")
        except RelayError:
            self.stop()  # no lesson began: don't leave this chat's messages routed to it
            raise

    # ── replies ──────────────────────────────────────────────────────────────

    def take(self) -> list[dict]:
        """Everything in the outbox, oldest first, and empty it. The rename is atomic, so a reply
        the hook appends meanwhile lands in a fresh outbox for the next take."""
        if not self.outbox.exists():
            return []
        taking = self.outbox.with_suffix(".taking")
        os.replace(self.outbox, taking)
        items = []
        for line in taking.read_text(encoding="utf-8").splitlines():
            try:
                items.append(json.loads(line))
            except ValueError:
                pass
        taking.unlink(missing_ok=True)
        return items

    def wait(self) -> list[dict]:
        """Block until Claude has answered and gone quiet for `quiet` seconds, or the timeout.
        Quiet matters: a hook may send Claude back once after its first Stop (the teach skill's
        guards do), and the second reply belongs with the first."""
        got: list[dict] = []
        deadline = self._clock() + self.reply_timeout
        last = None
        while True:
            new = self.take()
            if new:
                got += new
                last = self._clock()
            now = self._clock()
            if got and now - last >= self.quiet:
                return got
            if now >= deadline:
                return got
            self._sleep(1.5)


def messages_for_phone(items: list[dict]) -> list[str]:
    """Outbox items → Telegram texts. A reply that a later reply in the batch contains is dropped
    (the transcript fallback repeats a turn's earlier text after a hook sends Claude back)."""
    texts = [i.get("text", "").strip() for i in items if i.get("text", "").strip()]
    kept = [t for n, t in enumerate(texts) if not any(t in later for later in texts[n + 1:])]
    out = []
    for t in kept:
        while len(t) > 4000:  # Telegram's limit is 4096
            cut = t.rfind("\n", 0, 4000)
            cut = cut if cut > 1000 else 4000
            out.append(t[:cut])
            t = t[cut:].lstrip("\n")
        out.append(t)
    return out
