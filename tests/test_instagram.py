"""Tests for the Instagram scraper: cheap metadata path, reading a reel or photo post, and
falling back to caption-only. Mocks yt-dlp, Gemini and the local reader; no network."""
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.scrapers.instagram import InstagramScraper


def _fake_ydl(info: dict):
    """Return a context-manager mock whose extract_info returns `info`."""
    ydl = MagicMock()
    ydl.__enter__.return_value = ydl
    ydl.__exit__.return_value = False  # don't swallow exceptions raised inside `with`
    ydl.extract_info.return_value = info
    return ydl


def _metadata_info(**overrides) -> dict:
    info = {
        "title": "A reel",
        "description": "Caption text #food",
        "uploader": "some_chef",
        "upload_date": "20250601",
        "thumbnail": "https://example.com/thumb.jpg",
        "duration": 45,
    }
    info.update(overrides)
    return info


@pytest.fixture
def local(tmp_path, monkeypatch):
    """The local reader, stubbed, with downloads going to an empty folder."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with patch("src.scrapers.instagram.local_media") as reader:
        reader.transcribe.return_value = "Come check out this dish."
        reader.read_screen.return_value = "- The Harp, Covent Garden"
        yield reader


# ── can_handle ────────────────────────────────────────────────────────────

class TestCanHandle:
    def test_reel_url(self):
        scraper = InstagramScraper()
        assert scraper.can_handle("https://www.instagram.com/reel/Cabc123XYZ/")

    def test_reels_url(self):
        scraper = InstagramScraper()
        assert scraper.can_handle("https://www.instagram.com/reels/Cabc123XYZ/")

    def test_p_url(self):
        scraper = InstagramScraper()
        assert scraper.can_handle("https://www.instagram.com/p/Cabc123XYZ/")
        assert scraper.can_handle("https://www.instagram.com/some.chef/p/Cabc123XYZ/?img_index=2")

    def test_rejects_non_instagram_url(self):
        scraper = InstagramScraper()
        assert not scraper.can_handle("https://www.youtube.com/watch?v=abc123")
        assert not scraper.can_handle("https://example.com/article")

    def test_rejects_instagram_profile_url(self):
        scraper = InstagramScraper()
        assert not scraper.can_handle("https://www.instagram.com/some_chef/")


# ── cheap metadata path ──────────────────────────────────────────────────

class TestGetMetadata:
    def test_metadata_only_does_not_download_video(self):
        scraper = InstagramScraper()
        ydl = _fake_ydl(_metadata_info())
        with patch("yt_dlp.YoutubeDL", return_value=ydl) as ydl_cls:
            metadata = scraper.get_metadata("https://www.instagram.com/reel/abc/")

        # extract_info called with download=False, and .download() (the
        # actual video-fetching call) never touched.
        ydl.extract_info.assert_called_once()
        assert ydl.extract_info.call_args.kwargs.get("download") is False
        ydl.download.assert_not_called()

        # skip_download must be set in the yt-dlp options used to build it.
        opts = ydl_cls.call_args[0][0]
        assert opts.get("skip_download") is True

        assert metadata["caption"] == "Caption text #food"
        assert metadata["author"] == "some_chef"
        assert metadata["duration"] == 45

    def test_metadata_uses_cookies_file(self):
        scraper = InstagramScraper(cookies_file="/tmp/cookies.txt")
        ydl = _fake_ydl(_metadata_info())
        with patch("yt_dlp.YoutubeDL", return_value=ydl) as ydl_cls:
            scraper.get_metadata("https://www.instagram.com/reel/abc/")
        opts = ydl_cls.call_args[0][0]
        assert opts.get("cookiefile") == "/tmp/cookies.txt"


# ── reading a post ────────────────────────────────────────────────────────

class TestReel:
    def test_speech_and_screen_text_end_up_in_the_content(self, local, tmp_path):
        with patch("yt_dlp.YoutubeDL", return_value=_fake_ydl(_metadata_info())):
            result = InstagramScraper().scrape("https://www.instagram.com/reel/abc/")

        assert "## Transcript\n\nCome check out this dish." in result.content
        assert "## On-Screen\n\n- The Harp, Covent Garden" in result.content
        assert "## Caption\n\nCaption text \\#food" in result.content
        assert result.content_type == "instagram"
        assert list(tmp_path.iterdir()) == []  # the video is not left behind

    @pytest.mark.parametrize("broken", ["download", "reader", "too long"])
    def test_an_unreadable_reel_keeps_its_caption_and_says_so(self, local, tmp_path, broken):
        ydl = _fake_ydl(_metadata_info(duration=600 if broken == "too long" else 45))
        if broken == "download":
            ydl.download.side_effect = RuntimeError("network blip")
        if broken == "reader":
            local.transcribe.side_effect = RuntimeError("boom")
        with patch("yt_dlp.YoutubeDL", return_value=ydl):
            result = InstagramScraper().scrape("https://www.instagram.com/reel/abc/")

        assert result.content.startswith("> [!warning] Only the caption was read: ")
        assert result.content.endswith("## Caption\n\nCaption text \\#food")
        assert list(tmp_path.iterdir()) == []


class TestPhotoPost:
    def _scrape(self, client):
        slides = [{"thumbnail": f"https://example.com/{n}.jpg", "formats": []} for n in (1, 2)]
        ydl = _fake_ydl(_metadata_info(duration=None, thumbnail=None, entries=slides))
        with patch("yt_dlp.YoutubeDL", return_value=ydl), patch("google.genai.Client", return_value=client), \
                patch("requests.get", side_effect=lambda url, **_: MagicMock(content=url.encode())):
            return InstagramScraper(gemini_api_key="fake-key").scrape("https://www.instagram.com/p/abc/")

    def test_gemini_reads_the_pictures(self, local):
        client = MagicMock()
        client.models.generate_content.return_value = SimpleNamespace(text="Slide 1: The Harp, Covent Garden")
        result = self._scrape(client)
        assert "## On-Screen\n\nSlide 1: The Harp, Covent Garden" in result.content
        assert "Caption text" in result.content
        sent = client.models.generate_content.call_args.kwargs["contents"]
        assert [part for part in sent if isinstance(part, str)][:2] == ["Slide 1:", "Slide 2:"]

    def test_pictures_are_read_locally_when_gemini_fails(self, local):
        client = MagicMock()
        client.models.generate_content.side_effect = RuntimeError("402 credits are depleted")
        local.read_pictures.side_effect = lambda pictures: f"Slide 1: read {len(pictures)} here"
        assert "Slide 1: read 2 here" in self._scrape(client).content
