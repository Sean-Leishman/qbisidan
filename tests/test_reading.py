"""The morning page (fetched words, what needs updating, reading picks) and /sort."""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from src import morning
from src.agents.vault_writer import VaultWriter
from src.processor import Processor
from tests.test_redrill import FakeTelegram

TBR = """---
title: To Be Read
---
- [x] Picture of Dorian Gray
- [ ] Babel
- [ ] Never Let me Go, Kazuo Ishiguro
"""


def source(title, created, status="#ToRead", extra=""):
    return (f'---\ntitle: "{title}"\nsource: "https://example.com/{created}_x"\ncreated: {created}\n{extra}---\n'
            f"> [!note]- **Properties**\n> **Status:** {status}\n\n# Overview\n\n## Summary\nAbout {title}.\n")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No network: each test says what the sites answer, by a word in the URL."""
    answers = {}

    def get(url, **params):
        return next(v for k, v in answers.items() if k in url)  # StopIteration = site down
    monkeypatch.setattr(morning, "_get_json", get)
    return answers


class Telegram(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.markups = []

    def edit_message_reply_markup(self, chat_id, message_id, keyboard):
        self.markups.append(keyboard)
        return True


class Agent:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def draft(self, prompt):
        self.prompts.append(prompt)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


RECS = {"recs": [
    {"title": "Babel", "author": "R. F. Kuang", "why": "already listed, must be dropped"},
    {"title": "The Remains of the Day", "author": "Kazuo Ishiguro", "why": "Same author as Never Let Me Go."},
    {"title": "no why"},
]}


def make(tmp_path, answer=RECS):
    vault = tmp_path / "vault"
    (vault / "08 Trackers").mkdir(parents=True)
    (vault / "08 Trackers/To Be Read.md").write_text(TBR)
    (vault / "02 Sources/Videos").mkdir(parents=True)
    (vault / "02 Sources/Videos/new.md").write_text(source("New video", "2026-12-19"))
    (vault / "02 Sources/Videos/read.md").write_text(source("Already read", "2026-01-01", "#Done"))
    p = Processor.__new__(Processor)  # skip __init__: no config/AI needed
    p.vault_writer = VaultWriter(vault_path=vault)
    p.telegram = Telegram()
    agent = Agent(answer)
    p._digest_agent = lambda: agent
    p.config = SimpleNamespace(telegram=SimpleNamespace(allowed_chat_ids=[1], send_notifications=False))
    return p, agent, vault


def test_once_a_day_from_8_with_picks_and_new_recs(tmp_path):
    p, agent, _ = make(tmp_path)
    p._maybe_reading_digest(datetime(2026, 12, 19, 7, 59))
    assert p.telegram.sent == []
    p._maybe_reading_digest(datetime(2026, 12, 19, 8, 0))
    p._maybe_reading_digest(datetime(2026, 12, 19, 20, 0))
    assert len(p.telegram.sent) == 1
    text, keyboard = p.telegram.sent[0]
    assert "_From your queue_" in text
    assert "New video · Videos" in text and "Already read" not in text
    assert "Dorian Gray" not in text  # finished books are taste, not picks
    assert "Book: " in text
    assert "The Remains of the Day* — Kazuo Ishiguro: Same author" in text
    assert "R. F. Kuang" not in text and "no why" not in text
    assert [b["text"] for row in keyboard for b in row] == [
        "\u2705 Done: New video", "+ To Be Read: The Remains of the Day"]
    assert "Picture of Dorian Gray" in agent.prompts[0] and "New video" in agent.prompts[0]
    p._maybe_reading_digest(datetime(2026, 12, 20, 8, 0))
    assert len(p.telegram.sent) == 2


def test_reading_buttons_work_once_and_old_ones_expire(tmp_path):
    p, _, vault = make(tmp_path)
    p._maybe_reading_digest(datetime(2026, 12, 19, 8, 0))
    done, keep = (row[0]["callback_data"] for row in p.telegram.sent[0][1])
    for data in (keep, keep, done):
        p.process_message(SimpleNamespace(chat_id=1, message_id=99, callback_data=data))
    tbr = (vault / "08 Trackers/To Be Read.md").read_text()
    assert tbr.count("- [ ] The Remains of the Day, Kazuo Ishiguro") == 1
    assert "**Status:** #Done" in (vault / "02 Sources/Videos/new.md").read_text()
    assert p.telegram.markups[-1] == []
    p.process_message(SimpleNamespace(chat_id=1, message_id=50, callback_data="rr:2026-12-18:0"))
    assert p.telegram.notes[-1] == "That button is from an older morning page."


def test_failed_recs_still_send_the_picks(tmp_path):
    p, _, _ = make(tmp_path, answer=RuntimeError("model down"))
    p._maybe_reading_digest(datetime(2026, 12, 19, 9, 0))
    text, _ = p.telegram.sent[0]
    assert "New video" in text and "_For you_" not in text


def test_morning_page_goes_to_the_phone_and_the_vault_and_repeats(tmp_path, offline):
    p, agent, vault = make(tmp_path)
    offline.update({
        "poetrydb": [{"title": "Lines", "author": "A. Poet", "lines": ["One", "", "  Two"]}],
        "wikiquote": {"parse": {"wikitext": "{{T\n| quote = <!-- x -->[[Lie|Lies]] fade.\n| author = [[M. M.]]\n}}"}},
        "opentdb": {"results": [{"question": "Longest &quot;river&quot;?", "correct_answer": "Volga",
                                 "incorrect_answers": ["Ural", "Don", "Rhine"]}]},
    })
    (vault / "01 Fleeting Notes").mkdir()
    (vault / "01 Fleeting Notes/Game Ideas.md").write_text("---\nsummary: Conducting games\n---\n" + "word " * 30)
    (vault / "01 Fleeting Notes/scratch.md").write_text("test")
    p._maybe_reading_digest(datetime(2026, 12, 19, 8, 0))  # a Saturday, so trivia
    text, keyboard = p.telegram.sent[0]
    for part in ("Lines, A. Poet", "Lies fade.\n— M. M.", 'Longest "river"?', "Game Ideas\nConducting games"):
        assert part in text
    p.process_message(SimpleNamespace(chat_id=1, message_id=99, callback_data=keyboard[0][0]["callback_data"]))
    assert p.telegram.notes[-1] == "Answer: Volga"
    page = (vault / "04 Indexes/Today.md").read_text()
    assert "One  \n\nTwo  " in page and "[[Game Ideas]]" in page and "[[new]]" in page and "> Volga" in page
    offline.clear()
    p._send_today(1, date(2026, 12, 19))
    assert p.telegram.sent[2][0] == text and len(agent.prompts) == 1


def test_to_update_lists_what_is_due_passed_and_quiet():
    deadlines = "- [ ] 2026-12-25 — Call Dad #family\n- [ ] 2026-04-30 — Tax\n- [x] 2026-04-01 — Old\n- [ ] 2028-01-01 — Far\n"
    board = ("## Active\n- **[[Rugby/Notes|Rugby]]** — x\n  - *Last: 2026-12-20 — y*\n"
             "- **Precedent** — x\n  - *Last: 2026-09-07 — y*\n  - *Prev: 2026-01-01 — y*\n"
             "- **Recall**\n  - *Last: 2026-07-12 — parked.*\n## Parked\n- **Gone**\n  - *Last: 2026-01-01 — y*\n")
    _, lines = morning.to_update(deadlines, board, date(2026, 12, 23))
    assert lines == ["- Due Fri 25 Dec: Call Dad", "- Passed 30 Apr: Tax. Tick it or give it a new date.",
                     "- Quiet since 7 Sep: [[Precedent]]"]


def test_sort_goes_through_the_inbox_and_batches_suggested_done(tmp_path):
    p, _, vault = make(tmp_path)
    videos = vault / "02 Sources/Videos"
    (videos / "act.md").write_text(source("Act", "2026-12-20", "#Inbox", "suggested: act\nwhy: Try it\n"))
    for name in "abc":
        (videos / f"{name}.md").write_text(source(name, "2026-12-20", "#Inbox", "suggested: done\n"))
    p.telegram.taps = []
    p.process_message(SimpleNamespace(chat_id=1, message_id=1, text="/sort", callback_data=None, image_file_id=None,
                                      audio_file_id=None, reply_to_text=None))

    def tap(card, label):
        data = next(b["callback_data"] for row in card[1] for b in row if label in b["text"])
        assert len(data.encode()) <= 64
        p.process_message(SimpleNamespace(chat_id=1, message_id=99, callback_data=data))
        return p.telegram.edits[-1]

    card = p.telegram.sent[0]
    assert "About Act." in card[0] and "*Suggested:* act on it. Try it" in card[0]
    card = tap(card, "To do")
    assert "Try it [[act]]" in (vault / "08 Trackers/Inbox.md").read_text()
    assert "Suggested as done" in card[0]
    card = tap(card, "Keep 2")
    assert tap(card, "Mark these done")[1] == []
    status = {n: (videos / f"{n}.md").read_text().split("**Status:** ")[1].split("\n")[0] for n in ("act", "a", "b", "c")}
    assert status == {"act": "#Done", "a": "#Done", "b": "#ToRead", "c": "#Done"}
