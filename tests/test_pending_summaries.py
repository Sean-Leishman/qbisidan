"""A page whose summary failed: saved at once, summarised later, in place."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.linker import NoteLinkEngine
from src.obsidian import ObsidianNoteGenerator
from src.pending import PendingSummaries
from src.processor import Processor
from src.scrapers.base import ScrapedContent
from src.summarizer import SummaryResult

DEPLETED = RuntimeError("402 credits are depleted")
SUMMARY = SummaryResult(summary="Ten pubs worth the trip.", title="Best Pubs in London",
                        places=[{"category": "pub", "venue": "The Harp", "area": "Covent Garden"}])


@pytest.fixture
def p(tmp_path):
    p = Processor.__new__(Processor)
    flags = {}
    p.telegram = MagicMock()
    p.telegram.get_flag.side_effect = flags.get
    p.telegram.set_flag.side_effect = flags.__setitem__
    p.flags = flags
    p.pending = PendingSummaries(tmp_path / "pending.json")
    p.vault = tmp_path / "vault"
    p.linker = NoteLinkEngine(vault_path=p.vault)
    p.note_generator = ObsidianNoteGenerator(vault_path=p.vault, output_folders={})
    p.summarizer = MagicMock()
    p.config = SimpleNamespace(telegram=SimpleNamespace(allowed_chat_ids=[1]))
    p._offer_places = MagicMock()
    return p


def reel(code="abc"):
    return ScrapedContent(url=f"https://www.instagram.com/reel/{code}/", title="Video by londoneats", author="londoneats",
                          content="## Transcript\n\nThe Harp is a must.", content_type="instagram", extra={"shortcode": code})


def notes(p):
    return sorted((p.vault / "02 Sources/Reels").glob("*.md"))


def test_a_failed_summary_still_saves_the_text(p):
    p.summarizer.summarize.side_effect = DEPLETED
    result = p._save_scraped(reel(), user_notes=None)

    assert result.success and "credits are depleted" in result.message
    [note] = notes(p)
    assert "The Harp is a must." in note.read_text()
    p._retry_summaries()  # same hour: leaves the provider alone
    assert p.summarizer.summarize.call_count == 1


def test_the_summary_is_added_to_the_page_and_edits_survive(p):
    p.summarizer.summarize.side_effect = DEPLETED
    p._save_scraped(reel(), user_notes="for Friday")
    [page] = notes(p)
    page.write_text(page.read_text().replace("#Inbox", "#ToRead").replace("## Notes", "## Notes\nAsk Sam to come."))

    p.flags.clear()  # an hour later
    p.summarizer.summarize.side_effect = None
    p.summarizer.summarize.return_value = SUMMARY
    p._retry_summaries()

    [note] = notes(p)
    text = note.read_text()
    assert note.name == "londoneats – Best Pubs in London.md" and 'title: "Best Pubs in London"' in text
    assert text.index("Ten pubs worth the trip.") < text.index("Ask Sam to come.") < text.index("The Harp is a must.")
    assert "**Status:** #ToRead" in text and "for Friday" in text
    assert p.pending.load() == []
    p._offer_places.assert_called_once()


def test_one_page_that_keeps_failing_does_not_block_the_others(p):
    p.summarizer.summarize.side_effect = DEPLETED
    p._save_scraped(reel("bad"), user_notes=None)
    p._save_scraped(reel("good"), user_notes=None)

    def summarize(scraped, user_notes):
        if "bad" in scraped.url:
            raise DEPLETED
        return SUMMARY
    p.summarizer.summarize.side_effect = summarize
    for _ in range(2):
        p.flags.clear()
        p._retry_summaries()

    assert [e["scraped"]["extra"]["shortcode"] for e in p.pending.load()] == ["bad"]


def test_a_deleted_page_is_dropped_and_said_so(p):
    p.summarizer.summarize.side_effect = DEPLETED
    p._save_scraped(reel(), user_notes=None)
    notes(p)[0].unlink()
    p.flags.clear()
    p._retry_summaries()
    assert p.pending.load() == []
    assert "moved or deleted" in p.telegram.send_notification.call_args.args[1]
