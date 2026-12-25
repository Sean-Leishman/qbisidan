"""Places to go: a reel or screenshot offers the venues it names, a tap writes the note."""
from types import SimpleNamespace

import pytest

from src import places
from src.agents.vault_writer import VaultWriter
from src.config import PlacesConfig
from src.digest import split_frontmatter
from src.linker import NoteLinkEngine
from src.obsidian import ObsidianNoteGenerator
from src.processor import Processor
from src.scrapers.base import ScrapedContent
from src.summarizer import SummaryResult
from tests.test_places import FakeHttp, venue
from tests.test_reading import Telegram

JAZU = {"venue": "Jazu", "category": "nightlife", "area": "Deptford", "city": "London", "why": 'never "too loud"'}
OLFACLUB = {"venue": "Olfaclub", "category": "nightlife", "area": "Walthamstow", "city": None, "why": None}
FOUND = {"Jazu, London": [venue("Jazu, Deptford Broadway, London", -0.0261, 51.4745)]}


@pytest.fixture
def http(monkeypatch):
    fake = FakeHttp(dict(FOUND))
    monkeypatch.setattr(places, "Http", lambda *a: fake)
    return fake


@pytest.fixture
def bot(tmp_path, http):
    p = Processor.__new__(Processor)  # skip __init__: no config/AI needed
    p.telegram = Telegram()
    p.telegram.log_activity = lambda *a: None
    p.telegram.send_processing_started = lambda *a: None
    p.vault_writer = VaultWriter(vault_path=tmp_path)
    p.linker = NoteLinkEngine(vault_path=tmp_path)
    p.note_generator = ObsidianNoteGenerator(tmp_path, {"instagram": "02 Sources/Reels", "default": "Clippings"})
    p.teach_relay = SimpleNamespace(is_active_for=lambda chat: False)
    p.config = SimpleNamespace(telegram=SimpleNamespace(send_notifications=False),
                               places=PlacesConfig(home=[-0.0886, 51.5134]))
    return p


def send(bot, text):
    return bot.process_message(SimpleNamespace(
        chat_id=1, message_id=5, text=text, callback_data=None, image_file_id=None, audio_file_id=None,
        reply_to_text=None, attempts=0))


def tap(bot, data):
    bot.process_message(SimpleNamespace(chat_id=1, message_id=99, callback_data=data))


def send_reel(bot, *named):
    reel = ScrapedContent(url="https://www.instagram.com/reel/X/", title="Video by a", author="andie",
                          content="...", content_type="instagram")
    bot.scrapers = [SimpleNamespace(can_handle=lambda url: True, scrape=lambda url: reel)]
    bot.summarizer = SimpleNamespace(summarize=lambda *a, **k: SummaryResult(
        summary="Two bars.", title="London Bars", places=list(named)))
    send(bot, reel.url)


def note(bot, name):
    text = (bot.vault_writer.vault_path / f"02 Sources/Places/{name}.md").read_text()
    return split_frontmatter(text)[0], text


def test_only_the_places_you_tap_are_saved_and_link_back_to_the_reel(bot):
    send_reel(bot, JAZU, OLFACLUB, {"venue": None, "category": "food"}, {"venue": "Chengdu", "category": "travel"})
    text, keyboard = bot.telegram.sent[0]
    assert "*Jazu*, Deptford" in text
    assert [row[0]["text"] for row in keyboard] == ["+ Jazu", "+ Olfaclub"]

    tap(bot, keyboard[0][0]["callback_data"])
    tap(bot, keyboard[0][0]["callback_data"])
    meta, body = note(bot, "Jazu")
    assert meta["coordinates"] == ["51.4745", "-0.0261"]  # latitude first, as Obsidian's map reads it
    assert (meta["category"], meta["area"], meta["why"], meta["been"]) == ("nightlife", "Deptford", 'never "too loud"', False)
    assert body.count("- [[andie – London Bars]]") == 1
    assert (bot.vault_writer.vault_path / "02 Sources/Reels/andie – London Bars.md").exists()
    assert not (bot.vault_writer.vault_path / "02 Sources/Places/Olfaclub.md").exists()
    assert "Deptford Broadway" in bot.telegram.notes[0]
    assert [row[0]["text"] for row in bot.telegram.markups[-1]] == ["+ Olfaclub"]


def test_a_list_too_long_for_one_telegram_message_drops_the_reasons_not_the_buttons(bot):
    send_reel(bot, *({**JAZU, "venue": f"Bar {i}", "why": "w" * 100} for i in range(50)))
    text, keyboard = bot.telegram.sent[0]
    assert len(text) <= 4096 and "*Bar 49*" in text
    assert len(keyboard) == 50


def test_a_place_that_cannot_be_found_is_saved_without_a_pin_and_says_so(bot):
    send_reel(bot, OLFACLUB)
    tap(bot, "pl:1:0")
    assert "coordinates" not in note(bot, "Olfaclub")[0]
    assert "without a pin: couldn't find" in bot.telegram.notes[-1]


def test_a_place_in_another_city_is_not_looked_for_around_home(bot, http):
    http.answers = {"The Royal Oak, Edinburgh": [venue("The Royal Oak, Infirmary Street, Edinburgh", -3.186, 55.948)]}
    send_reel(bot, {"venue": "The Royal Oak", "category": "pub", "city": "Edinburgh"})
    tap(bot, "pl:1:0")
    assert note(bot, "The Royal Oak")[0]["coordinates"] == ["55.948", "-3.186"]
    assert all("viewbox" not in params for params in http.gets)


def test_two_pubs_of_the_same_name_get_a_note_each(bot, http):
    for area, lon in (("Hackney", -0.07), ("Borough", -0.09)):
        http.answers = {"The Royal Oak, London": [venue(f"The Royal Oak, {area}, London", lon, 51.51)]}
        send_reel(bot, {"venue": "The Royal Oak", "category": "pub", "area": area})
        bot.linker.find_note_by_url = lambda url: None
        tap(bot, bot.telegram.sent[-1][1][0][0]["callback_data"])
    assert note(bot, "The Royal Oak")[0]["area"] == "Hackney"
    assert note(bot, "The Royal Oak, Borough")[0]["area"] == "Borough"


def test_a_button_older_than_the_kept_offers_says_so(bot):
    tap(bot, "pl:1:0")
    assert "too old" in bot.telegram.notes[-1]


def test_place_command_saves_at_once_and_a_failed_read_is_retried(bot, monkeypatch):
    monkeypatch.setattr(Processor, "_classify_place", lambda self, item: places.Place("nightlife", "Jazu", "Deptford"))
    assert "Saved *Jazu*" in send(bot, "/place Jazu, Deptford").message
    assert note(bot, "Jazu")[0]["area"] == "Deptford"
    monkeypatch.setattr(Processor, "_classify_place", lambda self, item: places.Place("unsorted"))
    assert not send(bot, "/place Olfaclub").success
