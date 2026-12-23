"""The bot's chat window at bot.<domain>: a second way in, beside Telegram.

The page never runs a command itself. Its server appends what you send to an inbox file;
the bot's own run takes it through TelegramQueue.get_pending_messages(), and replies to
WEB_CHAT_ID land in a log file the page shows. So the bot stays the vault's only writer,
and every command, buttons included, behaves the same from either side.

The server and a bot run are separate processes, so every read-modify-write holds a lock.
"""
import fcntl
import json
import time
from contextlib import contextmanager
from pathlib import Path

# Telegram never issues it: private chats are positive, groups are below -100000.
WEB_CHAT_ID = -1

LOG_KEEP = 300  # the page is a chat window, not an archive; the vault is the record


class WebChat:
    def __init__(self, root: str | Path = "data/web_chat"):
        self.root = Path(root)
        self.inbox = self.root / "inbox.jsonl"
        self.log_file = self.root / "log.json"

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / "lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _load(self) -> dict:
        if self.log_file.exists():
            return json.loads(self.log_file.read_text())
        return {"next_id": 1, "messages": []}

    def _save(self, log: dict) -> None:
        log["messages"] = log["messages"][-LOG_KEEP:]
        tmp = self.log_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(log))
        tmp.replace(self.log_file)

    def _append(self, who: str, text: str, keyboard=None) -> int:
        log = self._load()
        message_id = log["next_id"]
        log["next_id"] += 1
        log["messages"].append({"id": message_id, "who": who, "text": text,
                                "keyboard": keyboard, "at": int(time.time())})
        self._save(log)
        return message_id

    def _enqueue(self, entry: dict) -> None:
        with open(self.inbox, "a") as f:
            f.write(json.dumps(entry) + "\n")

    # ── page side ──────────────────────────────────────────────────────────────

    def send(self, text: str) -> int:
        """What you typed: shown at once, and queued for the bot."""
        with self._locked():
            message_id = self._append("you", text)
            self._enqueue({"message_id": message_id, "text": text, "at": int(time.time())})
        return message_id

    def tap(self, message_id: int, data: str) -> None:
        """A button on one of the bot's messages. Like Telegram, the button carries its whole action."""
        with self._locked():
            self._enqueue({"message_id": message_id, "data": data, "at": int(time.time())})

    def messages(self) -> list[dict]:
        with self._locked():
            return self._load()["messages"]

    def pending(self) -> bool:
        """Is anything waiting for the bot? Lets the container's loop wake early."""
        return self.inbox.exists() and self.inbox.stat().st_size > 0

    # ── bot side ───────────────────────────────────────────────────────────────

    def take(self) -> list[dict]:
        """Everything queued since the last take, oldest first; the inbox is emptied."""
        with self._locked():
            if not self.inbox.exists():
                return []
            lines = self.inbox.read_text().splitlines()
            self.inbox.write_text("")
        return [json.loads(line) for line in lines if line.strip()]

    def post(self, text: str, keyboard=None) -> int:
        with self._locked():
            return self._append("bot", text, keyboard)

    def edit(self, message_id: int, text: str | None = None, keyboard=None) -> bool:
        with self._locked():
            log = self._load()
            for m in log["messages"]:
                if m["id"] == message_id:
                    if text is not None:
                        m["text"] = text
                    if keyboard is not None:
                        m["keyboard"] = keyboard
                    self._save(log)
                    return True
        return False
