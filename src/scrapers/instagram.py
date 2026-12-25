"""Instagram reel/post scraper: turns a post into text for the summariser.

A reel is read on this machine (local_media.py): what is said, and the text on screen. A photo
post goes to Gemini first, because it can read handwriting, and is read here when that fails.
If neither works the note has only the caption: a thin note beats no note.
"""
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path

from . import local_media
from .base import BaseScraper, ScrapedContent

logger = logging.getLogger(__name__)

INSTAGRAM_PATTERNS = [
    # Copied from a browser, a link can have the account in it: instagram.com/<account>/p/<code>/
    r"instagram\.com/(?:(?!share/)[\w.]+/)?(?:reels?|p)/([\w-]+)",
]

_SLIDES_PROMPT = (
    "These are the pictures of one Instagram post, in order. For each, write \"Slide N:\", "
    "then every piece of readable text exactly as written (names, addresses, prices, handles), "
    "then one line saying what the picture shows. Add nothing that is not visible."
)


class InstagramScraper(BaseScraper):
    """Scraper for Instagram reels/posts.

    `get_metadata()` is the cheap path — a yt-dlp metadata-only fetch (no
    video download) that returns caption/uploader/thumbnail/duration. This is
    the path Phase 4's backfill filter calls to judge relevance BEFORE paying
    for a video download + transcription; `scrape()` calls it too, as
    the first step of the expensive path.
    """

    def __init__(
        self,
        gemini_api_key: str = "",
        video_model: str = "gemini-flash-latest",
        cookies_file: str | None = None,
        max_duration_seconds: int = 180,
    ):
        self.gemini_api_key = gemini_api_key
        self.video_model = video_model
        self.cookies_file = cookies_file
        self.max_duration_seconds = max_duration_seconds

    def can_handle(self, url: str) -> bool:
        """Check if URL is an Instagram reel or post."""
        return any(re.search(pattern, url) for pattern in INSTAGRAM_PATTERNS)

    def _extract_shortcode(self, url: str) -> str | None:
        for pattern in INSTAGRAM_PATTERNS:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return None

    # ── Cheap path: metadata only, no video download ────────────────────────

    def get_metadata(self, url: str) -> dict:
        """Metadata-only yt-dlp fetch (skip_download=True) — caption, uploader,
        thumbnail, duration. Raises on failure so callers can fail loudly, same
        idiom as YouTubeScraper._get_metadata."""
        import yt_dlp

        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "skip_download": True,
            # A photo post has no video, which yt-dlp treats as an error. For a reel it is one.
            "ignore_no_formats_error": "/p/" in url,
        }
        if self.cookies_file:
            ydl_opts["cookiefile"] = self.cookies_file

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            slides = info.get("entries") or [info]
            return {
                "images": [s["thumbnail"] for s in slides if s.get("thumbnail") and not (s.get("formats") or s.get("duration"))],
                "title": info.get("title") or (info.get("description") or "Untitled Reel")[:80],
                "caption": info.get("description") or "",
                "author": info.get("channel") or info.get("uploader"),  # channel = @handle, uploader = display name
                "upload_date": info.get("upload_date"),  # YYYYMMDD format
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
            }

    def _build_content(self, url: str, metadata: dict, content: str) -> ScrapedContent:
        published = None
        if metadata.get("upload_date"):
            try:
                published = datetime.strptime(metadata["upload_date"], "%Y%m%d")
            except ValueError:
                pass

        return ScrapedContent(
            url=url,
            title=metadata.get("title") or "Instagram Reel",
            author=metadata.get("author"),
            published=published,
            content=content,
            description=metadata.get("caption") or None,
            image_url=metadata.get("thumbnail"),
            content_type="instagram",
            extra={
                "shortcode": self._extract_shortcode(url),
                "duration": metadata.get("duration"),
            },
        )

    # ── Expensive path: download, then read the video or pictures ───────────

    def scrape(self, url: str) -> ScrapedContent:
        """Scrape an Instagram reel/post: metadata, then (if possible) the
        actual spoken words and on-screen text. Falls back to caption-only on
        any degradation condition — never crashes the bookmark pipeline over a
        flaky download."""
        metadata = self.get_metadata(url)

        transcript = visual = ""
        sections = []
        try:
            duration = metadata.get("duration")
            if duration and duration > self.max_duration_seconds:
                raise ValueError(f"it is {duration}s long, over the {self.max_duration_seconds}s limit")
            if metadata.get("images"):
                visual = self._read_slides(metadata["images"])
            else:
                transcript, visual = self._read_video(url)
        except Exception as e:
            logger.warning(f"Only the caption was read for {url}: {e}")
            # On the page too: a caption alone looks like a reel with nothing in it.
            sections.append(f"> [!warning] Only the caption was read: {str(e).partition(chr(10))[0][:200]}")

        if transcript:
            sections.append(f"## Transcript\n\n{transcript}")
        if visual:
            sections.append(f"## On-Screen\n\n{visual}")
        if metadata.get("caption"):
            # Escaped, or every caption hashtag becomes a tag in the vault.
            caption = re.sub(r"(?<!\S)#(?=\w)", r"\#", metadata["caption"])
            sections.append(f"## Caption\n\n{caption}")
        content = "\n\n".join(sections)

        return self._build_content(url, metadata, content=content)

    def _read_slides(self, image_urls: list[str]) -> str:
        """The text on a photo post's pictures: where "10 best pubs" posts keep the names."""
        import requests

        pictures = []
        for image_url in image_urls:
            response = requests.get(image_url, timeout=30)
            response.raise_for_status()
            pictures.append(response.content)
        try:
            from google import genai
            from google.genai import types

            # Numbered, or Flash-Lite shuffles a long post's slides and can drop one.
            parts = [part for n, picture in enumerate(pictures, 1)
                     for part in (f"Slide {n}:", types.Part.from_bytes(data=picture, mime_type="image/jpeg"))]
            client = genai.Client(api_key=self.gemini_api_key)
            return (client.models.generate_content(model=self.video_model, contents=[*parts, _SLIDES_PROMPT]).text or "").strip()
        except Exception as e:
            logger.warning(f"Gemini couldn't read the pictures, reading them here: {e}")
            return local_media.read_pictures(pictures)

    def _download_video(self, url: str) -> str:
        """Download the reel to a temp mp4 file. Caller owns cleanup of the
        returned path — but a failed download must not leak the (possibly
        empty) temp file `NamedTemporaryFile` already created on disk, so
        this cleans up after itself on failure too."""
        import yt_dlp

        tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        tmp_path = tmp.name
        tmp.close()

        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "outtmpl": tmp_path,
            "format": "mp4/best",
            "overwrites": True,
        }
        if self.cookies_file:
            ydl_opts["cookiefile"] = self.cookies_file

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        except Exception:
            Path(tmp_path).unlink(missing_ok=True)
            raise
        return tmp_path

    def _read_video(self, url: str) -> tuple[str, str]:
        """(what is said, the text on screen)"""
        video_path = self._download_video(url)
        try:
            transcript = local_media.transcribe(video_path)
            return transcript, local_media.read_screen(video_path, spoken=transcript)
        finally:
            Path(video_path).unlink(missing_ok=True)
