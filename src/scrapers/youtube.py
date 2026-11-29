"""YouTube video scraper - extracts metadata and transcripts."""
import os
import re
import logging
from datetime import datetime
from typing import Iterable

from .base import BaseScraper, ScrapedContent

logger = logging.getLogger(__name__)


def _stamp(seconds: float) -> str:
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def format_transcript(snippets: Iterable[tuple[float, str]], block_seconds: float = 30) -> str:
    """(start_seconds, text) captions -> one "[MM:SS] text" line per ~block_seconds."""
    lines: list[str] = []
    block_start: float | None = None
    parts: list[str] = []
    for start, text in snippets:
        text = " ".join(text.split())
        if not text:
            continue
        if block_start is None or start - block_start >= block_seconds:
            if parts:
                lines.append(f"[{_stamp(block_start)}] {' '.join(parts)}")
            block_start, parts = start, []
        parts.append(text)
    if parts:
        lines.append(f"[{_stamp(block_start)}] {' '.join(parts)}")
    return "\n".join(lines)


class YouTubeScraper(BaseScraper):
    """Scraper for YouTube videos using yt-dlp and youtube-transcript-api."""

    YOUTUBE_PATTERNS = [
        r"(?:https?://)?(?:www\.)?youtube\.com/watch\?v=([a-zA-Z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?youtu\.be/([a-zA-Z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?youtube\.com/shorts/([a-zA-Z0-9_-]+)",
    ]

    def __init__(
        self,
        transcript_languages: list[str] | None = None,
        cookies_from_browser: str | None = None,
        cookies_file: str | None = None,
    ):
        self.transcript_languages = transcript_languages or ["en", "en-US", "en-GB"]
        self.cookies_from_browser = cookies_from_browser
        self.cookies_file = cookies_file

    def can_handle(self, url: str) -> bool:
        """Check if URL is a YouTube video."""
        return any(re.search(pattern, url) for pattern in self.YOUTUBE_PATTERNS)

    def _extract_video_id(self, url: str) -> str | None:
        """Extract video ID from YouTube URL."""
        for pattern in self.YOUTUBE_PATTERNS:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return None

    def _get_metadata(
        self,
        url: str,
        cookies_from_browser: str | None = None,
        cookies_file: str | None = None,
    ) -> dict:
        """Get video metadata using yt-dlp. Raises on failure so callers can fail loudly."""
        import yt_dlp

        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": False,
            "skip_download": True,
        }
        # ponytail: a missing cookies file crashes yt-dlp on save, so treat it as unset
        if cookies_file and os.path.exists(cookies_file):
            ydl_opts["cookiefile"] = cookies_file
        elif cookies_from_browser:
            ydl_opts["cookiesfrombrowser"] = (cookies_from_browser,)

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return {
                "title": info.get("title", "Untitled"),
                "author": info.get("uploader", info.get("channel")),
                "upload_date": info.get("upload_date"),  # YYYYMMDD format
                "description": info.get("description"),
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "view_count": info.get("view_count"),
            }

    def _get_transcript(self, video_id: str) -> str:
        """The transcript as timestamped lines ("[MM:SS] ..."), or "" if there is none.

        Uses the youtube-transcript-api 1.x instance API (the old static get_transcript is
        gone). Prefers the configured languages; otherwise takes whatever track exists,
        manual before auto-generated. Lines are grouped into ~30s blocks so the summariser
        can anchor real segment timestamps without a timestamp on every caption.
        """
        try:
            from youtube_transcript_api import NoTranscriptFound, YouTubeTranscriptApi

            api = YouTubeTranscriptApi()
            try:
                fetched = api.fetch(video_id, languages=self.transcript_languages)
            except NoTranscriptFound:
                tracks = list(api.list(video_id))
                if not tracks:
                    return ""
                tracks.sort(key=lambda t: t.is_generated)  # manual first
                fetched = tracks[0].fetch()
            return format_transcript((s.start, s.text) for s in fetched)
        except Exception as e:
            # No captions, disabled, private, or YouTube blocking this IP: summarise from
            # the description instead, but say so in the log.
            logger.warning(f"No transcript for {video_id}: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")
            return ""

    def scrape(self, url: str) -> ScrapedContent:
        """Scrape YouTube video metadata and transcript."""
        video_id = self._extract_video_id(url)
        if not video_id:
            raise ValueError(f"Could not extract video ID from URL: {url}")

        # Get metadata (raises on failure — bot detection / takedown / network).
        metadata = self._get_metadata(
            url,
            cookies_from_browser=self.cookies_from_browser,
            cookies_file=self.cookies_file,
        )

        # Parse upload date
        published = None
        if metadata.get("upload_date"):
            try:
                published = datetime.strptime(metadata["upload_date"], "%Y%m%d")
            except ValueError:
                pass

        # Get transcript
        transcript = self._get_transcript(video_id)

        return ScrapedContent(
            url=url,
            title=metadata.get("title", "Untitled Video"),
            author=metadata.get("author"),
            published=published,
            content=transcript,
            description=metadata.get("description"),
            image_url=metadata.get("thumbnail"),
            content_type="youtube",
            extra={
                "video_id": video_id,
                "duration": metadata.get("duration"),
                "view_count": metadata.get("view_count"),
            },
        )
