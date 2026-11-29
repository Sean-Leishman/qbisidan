"""YouTube transcript fetch (youtube-transcript-api 1.x) and timestamp formatting."""
from types import SimpleNamespace
from unittest.mock import patch

import youtube_transcript_api as yta

from src.scrapers.base import ScrapedContent
from src.scrapers.youtube import YouTubeScraper, format_transcript
from src.summarizer import Summarizer


def snip(start, text):
    return SimpleNamespace(start=start, text=text)


class TestFormatTranscript:
    def test_groups_into_blocks_with_stamps(self):
        out = format_transcript([(0, "hello"), (10, "world"), (31, "next"), (65, "later")])
        assert out.splitlines() == ["[00:00] hello world", "[00:31] next", "[01:05] later"]

    def test_hours_and_whitespace(self):
        out = format_transcript([(3725.4, "  two\nlines "), (3730, "")])
        assert out == "[1:02:05] two lines"

    def test_empty(self):
        assert format_transcript([]) == ""


class FakeApi:
    def __init__(self, fetch=None, tracks=()):
        self._fetch, self._tracks = fetch, tracks

    def fetch(self, video_id, languages=("en",)):
        if isinstance(self._fetch, Exception):
            raise self._fetch
        return self._fetch

    def list(self, video_id):
        return iter(self._tracks)


def get(api):
    with patch.object(yta, "YouTubeTranscriptApi", lambda: api):
        return YouTubeScraper(transcript_languages=["en"])._get_transcript("abc")


class TestGetTranscript:
    def test_preferred_language(self):
        assert get(FakeApi(fetch=[snip(0, "hi"), snip(40, "bye")])) == "[00:00] hi\n[00:40] bye"

    def test_falls_back_to_manual_track_in_other_language(self):
        auto = SimpleNamespace(is_generated=True, fetch=lambda: [snip(0, "auto")])
        manual = SimpleNamespace(is_generated=False, fetch=lambda: [snip(0, "manuel")])
        api = FakeApi(fetch=yta.NoTranscriptFound("abc", ["en"], None), tracks=[auto, manual])
        assert get(api) == "[00:00] manuel"

    def test_no_tracks(self):
        assert get(FakeApi(fetch=yta.NoTranscriptFound("abc", ["en"], None))) == ""

    def test_blocked_or_disabled_returns_empty(self):
        assert get(FakeApi(fetch=RuntimeError("blocked"))) == ""


class TestSummarizerPrompt:
    def _prompt(self, content, duration):
        s = Summarizer.__new__(Summarizer)
        s.routing_categories, s.existing_notes = ["Other"], []
        seen = {}
        s._call = lambda prompt: seen.setdefault("p", prompt) and "summary"
        s.summarize(ScrapedContent(url="u", title="T", content=content, content_type="youtube",
                                   extra={"duration": duration}))
        return seen["p"]

    def test_duration_and_transcript_in_prompt(self):
        p = self._prompt("[00:00] hi", 3725)
        assert "Duration: 1:02:05" in p and "[00:00] hi" in p

    def test_missing_transcript_is_explicit(self):
        p = self._prompt("", None)
        assert "Duration: unknown" in p and "(no transcript available)" in p

    def test_long_transcript_not_cut_at_old_limit(self):
        s = Summarizer.__new__(Summarizer)
        text, cut = s._truncate_content("x" * 200_000)
        assert not cut and len(text) == 200_000
