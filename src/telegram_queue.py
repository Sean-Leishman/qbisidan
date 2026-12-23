"""Telegram bot integration - uses Telegram as the bookmark queue."""
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator
import logging

logger = logging.getLogger(__name__)

import requests

from .web_chat import WEB_CHAT_ID, WebChat

logger = logging.getLogger(__name__)


@dataclass
class TelegramMessage:
    """A message from Telegram."""

    update_id: int
    message_id: int
    chat_id: int
    text: str  # Raw message text
    date: int
    reply_to_text: str | None = None  # Text of the message being replied to
    image_file_id: str | None = None  # a photo, or an image sent as a file
    image_mime: str | None = None
    audio_file_id: str | None = None  # a voice note, or an audio file
    audio_mime: str | None = None
    attempts: int = 0  # failed processing runs so far; see requeue()
    callback_data: str | None = None  # a button tap (message_id is the message the button is on)
    # Legacy fields kept for backward compatibility
    url: str | None = None
    user_notes: str | None = None


class TelegramQueue:
    """Manages the Telegram bot queue for bookmark URLs."""

    def __init__(
        self,
        bot_token: str,
        allowed_chat_ids: list[int],
        state_file: str = "data/telegram_state.json",
    ):
        self.bot_token = bot_token
        self.allowed_chat_ids = allowed_chat_ids
        self.base_url = f"https://api.telegram.org/bot{bot_token}"
        self.state_file = Path(state_file)
        self.last_update_id = self._load_last_update_id()
        # The chat window at bot.<domain>: replies to WEB_CHAT_ID go there, not to Telegram.
        self.web = WebChat(self.state_file.parent / "web_chat")

    def _load_state(self) -> dict:
        if self.state_file.exists():
            with open(self.state_file, "r") as f:
                return json.load(f)
        return {}

    def _save_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state_file, "w") as f:
            json.dump(state, f, indent=2)

    # ── Buffered messages ──────────────────────────────────────────────────────
    # Messages wait_for_callback saw while polling for a button tap. They must be
    # persisted, not held in memory: last_update_id is saved past them the moment
    # they're seen, so Telegram will never resend them. A run-once/cron process
    # exits as soon as the crawl ends — an in-memory buffer would lose whatever
    # the user sent while the manifest was open, permanently.

    def _buffer_message(self, msg: TelegramMessage) -> None:
        state = self._load_state()
        state.setdefault("buffered", []).append(asdict(msg))
        self._save_state(state)

    def requeue(self, msg: TelegramMessage) -> None:
        """Hand a failed message back to the next get_pending_messages() call."""
        msg.attempts += 1
        self._buffer_message(msg)

    def _take_buffered(self) -> list[TelegramMessage]:
        state = self._load_state()
        buffered = state.pop("buffered", [])
        if buffered:
            self._save_state(state)
        return [TelegramMessage(**m) for m in buffered]

    def _load_last_update_id(self) -> int:
        return self._load_state().get("last_update_id", 0)

    def _save_last_update_id(self) -> None:
        state = self._load_state()
        state["last_update_id"] = self.last_update_id
        self._save_state(state)

    # ── Activity tracking ──────────────────────────────────────────────────────

    def log_activity(self, activity_type: str) -> None:
        """Increment today's counter for the given activity type."""
        from datetime import date
        today = date.today().isoformat()
        state = self._load_state()
        activity = state.setdefault("activity", {})
        day = activity.setdefault(today, {})
        day[activity_type] = day.get(activity_type, 0) + 1
        self._save_state(state)

    def get_today_stats(self) -> dict[str, int]:
        """Return today's activity counters."""
        from datetime import date
        today = date.today().isoformat()
        state = self._load_state()
        return state.get("activity", {}).get(today, {})

    def _parse_message_update(self, update: dict) -> "TelegramMessage | None":
        """Turn a getUpdates `message` update into a TelegramMessage, or None if it
        should be dropped (wrong chat, blank text). Shared by get_pending_messages
        and wait_for_callback's buffering."""
        msg = update.get("message", {})
        chat_id = msg.get("chat", {}).get("id")

        # Security: only process messages from allowed chats
        if self.allowed_chat_ids and chat_id not in self.allowed_chat_ids:
            return None

        # A photo has no `text`, only an optional `caption`. Before 2026-10-06 that meant every
        # screenshot sent to the bot was dropped here -- and the update offset moved past it,
        # so it was gone for good, with no reply.
        image_file_id = image_mime = None
        photos = msg.get("photo") or []
        if photos:
            largest = max(photos, key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))
            image_file_id, image_mime = largest["file_id"], "image/jpeg"
        document = msg.get("document") or {}
        if not image_file_id and str(document.get("mime_type", "")).startswith("image/"):
            image_file_id, image_mime = document["file_id"], document["mime_type"]

        # Voice notes had the same bug as photos: no `text`, so dropped without a reply.
        audio_file_id = audio_mime = None
        if msg.get("voice"):
            audio_file_id, audio_mime = msg["voice"]["file_id"], "audio/ogg"
        elif msg.get("audio"):
            audio_file_id, audio_mime = msg["audio"]["file_id"], msg["audio"].get("mime_type") or "audio/mpeg"

        text = msg.get("text") or msg.get("caption") or ""
        if not text.strip() and not image_file_id and not audio_file_id:
            return None

        reply_to_text = None
        reply_msg = msg.get("reply_to_message")
        if reply_msg:
            reply_to_text = reply_msg.get("text")

        return TelegramMessage(
            update_id=update["update_id"],
            message_id=msg["message_id"],
            chat_id=chat_id,
            text=text,
            date=msg.get("date", 0),
            reply_to_text=reply_to_text,
            image_file_id=image_file_id,
            image_mime=image_mime,
            audio_file_id=audio_file_id,
            audio_mime=audio_mime,
        )

    def get_pending_messages(self) -> list[TelegramMessage]:
        """Fetch all new messages from Telegram (URLs, commands, plain text).

        Also returns any messages wait_for_callback buffered while it was
        blocked waiting on a button tap.
        """
        messages = self._take_buffered() + [self._from_web(e) for e in self.web.take()]

        try:
            response = requests.get(
                f"{self.base_url}/getUpdates",
                params={"offset": self.last_update_id + 1, "timeout": 10},
                timeout=15,
            )
            response.raise_for_status()
            updates = response.json().get("result", [])
        except requests.RequestException as e:
            print(f"Error fetching Telegram updates: {self._err(e)}")
            return messages

        if updates:
            self._report_missed(updates[0])
        for update in updates:
            self.last_update_id = update["update_id"]

            # A button tap nobody is waiting on (e.g. a todo button tapped after the run that
            # sent it ended): handled like a message. Buttons carry their whole action.
            if "callback_query" in update:
                tap = self._parse_callback(update)
                if tap:
                    messages.append(tap)
                continue

            msg = self._parse_message_update(update)
            if msg:
                messages.append(msg)

        # Save state after processing
        self._save_last_update_id()
        return messages

    # Update ids rise by one per update, so a jump past our saved position means Telegram
    # dropped updates it held over 24 h (laptop off). The content is gone for the bot, but
    # still in your chat: the missed ones are your messages with no bot reply after them.
    # After a week with no updates at all Telegram picks the next id at random, so past
    # that a jump says nothing exact.
    WEEK_S = 7 * 24 * 3600

    def _report_missed(self, first_update: dict) -> None:
        state = self._load_state()
        last_seen = state.get("last_update_at")
        state["last_update_at"] = time.time()
        self._save_state(state)
        missed = first_update["update_id"] - self.last_update_id - 1
        if not self.last_update_id or missed <= 0:
            return
        if last_seen and time.time() - last_seen < self.WEEK_S:
            what = f"{missed} message{'s' if missed != 1 else ''}"
        else:
            what = "some messages (the count is unknowable after a week offline)"
        text = (f"\u26a0\ufe0f Missed {what} while switched off: Telegram only holds them for 24 h.\n"
                "Scroll up for your messages with no reply from me after them, and resend those.")
        print(f"Missed updates detected: {what}")
        chat = (first_update.get("message") or {}).get("chat", {}).get("id")
        for chat_id in [chat] if chat in self.allowed_chat_ids else self.allowed_chat_ids[:1]:
            self.send_notification(chat_id, text)

    @staticmethod
    def _from_web(entry: dict) -> TelegramMessage:
        return TelegramMessage(update_id=0, message_id=entry["message_id"], chat_id=WEB_CHAT_ID,
                               text=entry.get("text", ""), date=entry.get("at", 0),
                               callback_data=entry.get("data"))

    def _parse_callback(self, update: dict) -> "TelegramMessage | None":
        cq = update["callback_query"]
        self.answer_callback_query(cq["id"])
        msg = cq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        if self.allowed_chat_ids and chat_id not in self.allowed_chat_ids:
            return None
        return TelegramMessage(update_id=update["update_id"], message_id=msg.get("message_id", 0),
                               chat_id=chat_id, text="", date=msg.get("date", 0),
                               callback_data=cq.get("data", ""))

    def get_flag(self, name: str):
        return self._load_state().get(name)

    def set_flag(self, name: str, value) -> None:
        state = self._load_state()
        state[name] = value
        self._save_state(state)

    def register_commands(self, commands: list[tuple[str, str]]) -> bool:
        """Publish the "/" autocomplete menu (setMyCommands), once per change to the list.

        The bot runs every few minutes, so the last list sent is kept in state and
        Telegram is only called again when it differs.
        """
        payload = [{"command": name, "description": text} for name, text in commands]
        if self.get_flag("registered_commands") == payload:
            return True
        try:
            response = requests.post(f"{self.base_url}/setMyCommands", json={"commands": payload}, timeout=10)
            response.raise_for_status()
        except requests.RequestException as e:
            logger.warning(f"Could not register bot commands: {self._err(e)}")
            return False
        self.set_flag("registered_commands", payload)
        logger.info(f"Registered {len(payload)} bot commands")
        return True

    # Keep old method as alias for backward compatibility
    def get_pending_urls(self) -> list[TelegramMessage]:
        """Deprecated: use get_pending_messages() instead."""
        return self.get_pending_messages()

    def _err(self, e: requests.RequestException) -> str:
        """Error text safe to log or show: Telegram's own reason added, the bot token removed.

        requests puts the full URL in its message, and Telegram URLs carry the token.
        """
        detail = getattr(e.response, "text", "") if e.response is not None else ""
        text = f"{e} {detail}".strip()
        return text.replace(self.bot_token, "<token>") if self.bot_token else text

    def download_file(self, file_id: str, max_bytes: int = 20_000_000) -> bytes:
        """Fetch a file the user sent (getFile, then the file URL). Bots may download up to 20 MB."""
        try:
            return self._download_file(file_id, max_bytes)
        except requests.RequestException as e:
            raise RuntimeError(self._err(e)) from None

    def _download_file(self, file_id: str, max_bytes: int) -> bytes:
        response = requests.get(f"{self.base_url}/getFile", params={"file_id": file_id}, timeout=15)
        response.raise_for_status()
        info = response.json().get("result") or {}
        if not info.get("file_path"):
            raise RuntimeError("Telegram returned no file path")
        if (info.get("file_size") or 0) > max_bytes:
            raise RuntimeError(f"file is {info['file_size'] // 1_000_000} MB, over the {max_bytes // 1_000_000} MB limit")
        url = self.base_url.replace("/bot", "/file/bot", 1) + "/" + info["file_path"]
        data = requests.get(url, timeout=30)
        data.raise_for_status()
        return data.content

    def send_notification(self, chat_id: int, text: str) -> bool:
        """Send a notification message back to the user."""
        if chat_id == WEB_CHAT_ID:
            return bool(self.web.post(text))
        logger.info(f"Notification → {chat_id}: {text.splitlines()[0][:120] if text else ''}"
                    + (f" (+{len(text.splitlines()) - 1} lines)" if text and len(text.splitlines()) > 1 else ""))
        try:
            response = requests.post(
                f"{self.base_url}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
                timeout=10,
            )
            # Unescaped Markdown (e.g. "_" in a URL or error) is rejected; resend as plain text.
            if response.status_code == 400 and "parse entities" in response.text:
                response = requests.post(
                    f"{self.base_url}/sendMessage",
                    json={"chat_id": chat_id, "text": text},
                    timeout=10,
                )
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Error sending Telegram notification: {self._err(e)}")
            return False

    def send_plain(self, chat_id: int, text: str) -> bool:
        """Send text with no parse mode: Claude's markdown would trip Telegram's parser."""
        if chat_id == WEB_CHAT_ID:
            return bool(self.web.post(text))
        try:
            response = requests.post(f"{self.base_url}/sendMessage",
                                     json={"chat_id": chat_id, "text": text}, timeout=10)
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            logger.error(f"Error sending Telegram message: {self._err(e)}")
            return False

    def send_message_get_id(self, chat_id: int, text: str) -> int | None:
        """Send a message and return its message_id (for later edits). None on failure."""
        if chat_id == WEB_CHAT_ID:
            return self.web.post(text)
        try:
            response = requests.post(
                f"{self.base_url}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
                timeout=10,
            )
            response.raise_for_status()
            return response.json().get("result", {}).get("message_id")
        except requests.RequestException as e:
            print(f"Error sending Telegram message: {self._err(e)}")
            return None

    def edit_message(self, chat_id: int, message_id: int, text: str,
                     keyboard: list[list[dict]] | None = None) -> bool:
        """Edit an existing bot message in-place (progress bars; todo cards, with their buttons)."""
        if chat_id == WEB_CHAT_ID:  # editMessageText without reply_markup drops the buttons
            return self.web.edit(message_id, text, keyboard if keyboard is not None else [])
        body = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "Markdown"}
        if keyboard is not None:
            body["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            response = requests.post(f"{self.base_url}/editMessageText", json=body, timeout=10)
            # Telegram rejects edits with identical content; treat that as success.
            if response.status_code == 400 and "not modified" in response.text.lower():
                return True
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Error editing Telegram message: {self._err(e)}")
            return False

    # ── Inline keyboards (model-choice manifest) ────────────────────────────────

    def send_buttons(self, chat_id: int, text: str, keyboard: list[list[dict]]) -> int | None:
        """Send a message with an inline keyboard. Returns message_id, or None on failure."""
        if chat_id == WEB_CHAT_ID:
            return self.web.post(text, keyboard)
        try:
            response = requests.post(
                f"{self.base_url}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "Markdown",
                    "reply_markup": {"inline_keyboard": keyboard},
                },
                timeout=10,
            )
            response.raise_for_status()
            return response.json().get("result", {}).get("message_id")
        except requests.RequestException as e:
            print(f"Error sending Telegram buttons: {self._err(e)}")
            return None

    def edit_message_reply_markup(self, chat_id: int, message_id: int, keyboard: list[list[dict]]) -> bool:
        """Redraw a message's inline keyboard in place (after a button tap)."""
        if chat_id == WEB_CHAT_ID:
            return self.web.edit(message_id, keyboard=keyboard)
        try:
            response = requests.post(
                f"{self.base_url}/editMessageReplyMarkup",
                json={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
                timeout=10,
            )
            if response.status_code == 400 and "not modified" in response.text.lower():
                return True
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Error editing Telegram keyboard: {self._err(e)}")
            return False

    def answer_callback_query(self, callback_query_id: str) -> bool:
        """Acknowledge a button tap. Required after every tap or the Telegram
        client shows an endless loading spinner on the button."""
        try:
            response = requests.post(
                f"{self.base_url}/answerCallbackQuery",
                json={"callback_query_id": callback_query_id},
                timeout=10,
            )
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Error answering Telegram callback query: {self._err(e)}")
            return False

    def wait_for_callback(self, chat_id: int, message_id: int, timeout: float) -> Iterator[str]:
        """Block, polling getUpdates, yielding each button tap's callback_data for
        `message_id` until the timeout elapses. The caller drives the loop: keep
        iterating to redraw between taps, stop iterating (break) once it sees a
        terminal tap like "start"/"cancel". If the generator runs out (for/else)
        the wait timed out with no terminal tap.

        # ponytail: this is a blocking in-process wait — fine because this bot
        # serves a single user running one crawl at a time. If the process dies
        # mid-wait, the crawl resumes and re-asks on the next run. Upgrade path
        # if that ever gets annoying: a persistent pending-decision store instead
        # of blocking here.

        Any non-callback message seen while polling is buffered (not lost, not
        silently dropped) and handed back by the next get_pending_messages() call
        — a button tap must never eat a message the user sent in the meantime.
        """
        deadline = time.monotonic() + timeout
        if chat_id == WEB_CHAT_ID:
            yield from self._wait_for_web_callback(message_id, deadline)
            return
        poll_timeout = 2  # short long-poll so we can keep rechecking the deadline

        while time.monotonic() < deadline:
            try:
                response = requests.get(
                    f"{self.base_url}/getUpdates",
                    params={"offset": self.last_update_id + 1, "timeout": poll_timeout},
                    timeout=poll_timeout + 5,
                )
                response.raise_for_status()
                updates = response.json().get("result", [])
            except requests.RequestException as e:
                print(f"Error polling Telegram updates: {self._err(e)}")
                updates = []
                time.sleep(poll_timeout)  # avoid hammering the API on a network error

            if not updates:
                continue

            # Process the whole batch (buffering messages, advancing
            # last_update_id) BEFORE yielding anything. Otherwise a caller that
            # breaks out right after the first yielded callback would leave
            # later updates in this same batch unbuffered and unprocessed.
            callbacks = []
            for update in updates:
                self.last_update_id = update["update_id"]
                cq = update.get("callback_query")
                if cq:
                    if cq.get("message", {}).get("message_id") == message_id:
                        self.answer_callback_query(cq["id"])
                        callbacks.append(cq.get("data", ""))
                    elif tap := self._parse_callback(update):
                        self._buffer_message(tap)  # a tap on another message: next run handles it
                    continue
                buffered = self._parse_message_update(update)
                if buffered:
                    self._buffer_message(buffered)
            self._save_last_update_id()

            for data in callbacks:
                yield data

    def _wait_for_web_callback(self, message_id: int, deadline: float) -> Iterator[str]:
        """wait_for_callback for the web chat: the same contract, read from its inbox."""
        while time.monotonic() < deadline:
            callbacks = []
            for entry in self.web.take():  # the whole batch first, as with Telegram's
                if entry.get("data") is not None and entry["message_id"] == message_id:
                    callbacks.append(entry["data"])
                else:
                    self._buffer_message(self._from_web(entry))
            yield from callbacks
            time.sleep(1)

    def send_processing_started(self, chat_id: int, url: str) -> bool:
        """Notify user that processing has started."""
        return self.send_notification(chat_id, f"Processing: {url}")

    def send_success(self, chat_id: int, title: str, folder: str) -> bool:
        """Notify user of successful processing."""
        return self.send_notification(
            chat_id, f"Created note: *{title}*\nSaved to: `{folder}`"
        )

    def send_error(self, chat_id: int, url: str, error: str) -> bool:
        """Notify user of processing error."""
        return self.send_notification(chat_id, f"Failed to process: {url}\nError: {error}")
