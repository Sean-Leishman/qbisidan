"""Webpage scraper - extracts article content and metadata."""
import re
from datetime import datetime
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from .base import BaseScraper, ScrapedContent

# Less extracted text than this usually means a paywall teaser or a page built by
# JavaScript, so the scraper tries the fallbacks below before settling.
MIN_FULL_TEXT = 1500

# Many publishers serve the full article to Google's crawler so it gets indexed;
# fetching as Googlebot is the trick self-hosted paywall removers such as 13ft use.
GOOGLEBOT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Referer": "https://www.google.com/",
}


class WebpageScraper(BaseScraper):
    """Scraper for general webpages using trafilatura and BeautifulSoup."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
        )

    def can_handle(self, url: str) -> bool:
        """This scraper handles any HTTP(S) URL as fallback."""
        return url.startswith(("http://", "https://"))

    def _extract_with_trafilatura(self, html: str, url: str) -> dict:
        """Extract content using trafilatura."""
        try:
            import trafilatura

            # Extract main content
            content = trafilatura.extract(
                html,
                output_format="markdown",
                include_comments=False,
                include_tables=True,
                include_links=True,
                include_images=True,
                include_formatting=True,
                no_fallback=False,
            )

            # Extract metadata
            metadata = trafilatura.extract_metadata(html)

            # Spacer and tracking images come out as links with no source.
            content = re.sub(r"!\[[^\]]*\]\(\)\s*", "", content or "")
            return {
                "content": content,
                "title": metadata.title if metadata else None,
                "author": metadata.author if metadata else None,
                "date": metadata.date if metadata else None,
                "description": metadata.description if metadata else None,
                "image": metadata.image if metadata else None,
            }
        except Exception as e:
            print(f"Trafilatura extraction failed: {e}")
            return {}

    def _extract_with_beautifulsoup(self, html: str) -> dict:
        """Fallback extraction using BeautifulSoup."""
        soup = BeautifulSoup(html, "html.parser")

        # Extract title
        title = None
        if soup.title:
            title = soup.title.string
        if not title:
            og_title = soup.find("meta", property="og:title")
            if og_title:
                title = og_title.get("content")

        # Extract author
        author = None
        author_meta = soup.find("meta", attrs={"name": "author"})
        if author_meta:
            author = author_meta.get("content")

        # Extract description
        description = None
        desc_meta = soup.find("meta", attrs={"name": "description"})
        if desc_meta:
            description = desc_meta.get("content")
        if not description:
            og_desc = soup.find("meta", property="og:description")
            if og_desc:
                description = og_desc.get("content")

        # Extract image
        image = None
        og_image = soup.find("meta", property="og:image")
        if og_image:
            image = og_image.get("content")

        # Extract date
        date = None
        date_meta = soup.find("meta", attrs={"name": "date"})
        if date_meta:
            date = date_meta.get("content")
        if not date:
            time_tag = soup.find("time")
            if time_tag:
                date = time_tag.get("datetime")

        # Extract main content (simple approach)
        content = ""
        article = soup.find("article")
        if article:
            content = article.get_text(separator="\n", strip=True)
        else:
            main = soup.find("main")
            if main:
                content = main.get_text(separator="\n", strip=True)

        return {
            "title": title,
            "author": author,
            "date": date,
            "description": description,
            "image": image,
            "content": content,
        }

    def _extract(self, html: str, url: str) -> dict:
        data = self._extract_with_trafilatura(html, url)
        # Fall back to BeautifulSoup for missing fields
        if not data.get("title") or not data.get("content"):
            bs_data = self._extract_with_beautifulsoup(html)
            for key in ["title", "author", "date", "description", "image", "content"]:
                if not data.get(key) and bs_data.get(key):
                    data[key] = bs_data[key]
        return data

    def _as_googlebot(self, url: str) -> dict:
        response = requests.get(url, headers=GOOGLEBOT_HEADERS, timeout=30)
        response.raise_for_status()
        return self._extract(response.text, url)

    def _from_wayback(self, url: str) -> dict:
        """The Wayback Machine's latest snapshot. Soft paywalls are applied by JavaScript
        after the page loads, so the archived HTML often still has the whole article."""
        found = requests.get(
            "https://archive.org/wayback/available", params={"url": url}, timeout=30
        ).json()
        snapshot = (found.get("archived_snapshots") or {}).get("closest") or {}
        if not snapshot.get("available"):
            return {}
        # "id_" after the timestamp serves the page as captured, without the archive's toolbar.
        raw = f"https://web.archive.org/web/{snapshot['timestamp']}id_/{url}"
        response = self.session.get(raw, timeout=60)
        response.raise_for_status()
        return self._extract(response.text, url)

    def _from_jina(self, url: str) -> dict:
        """Jina Reader renders the page in a browser and returns markdown: the fallback for
        pages that are built by JavaScript. It is an outside service and sees the URL."""
        response = requests.get("https://r.jina.ai/" + quote(url, safe=":/?=&%#"), timeout=60)
        response.raise_for_status()
        title, _, body = response.text.partition("Markdown Content:")
        heading = next((ln[6:].strip() for ln in title.splitlines() if ln.startswith("Title:")), None)
        return {"title": heading, "content": body.strip()}

    def _scrape_pdf(self, url: str, pdf: bytes) -> ScrapedContent:
        import pymupdf
        import pymupdf4llm

        doc = pymupdf.open(stream=pdf, filetype="pdf")
        meta = doc.metadata or {}
        content = pymupdf4llm.to_markdown(doc)
        # Papers rarely fill in the title metadata; their first heading is the title.
        heading = re.search(r"^#+\s+(.+)$", content, re.MULTILINE)
        name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".pdf")
        title = (meta.get("title") or "").strip() or (heading and heading.group(1).strip("* ")) or name
        return ScrapedContent(
            url=url,
            title=title or "Untitled PDF",
            author=(meta.get("author") or "").strip() or None,
            content=content,
            content_type="article",
        )

    def scrape(self, url: str) -> ScrapedContent:
        """Scrape webpage content and metadata, as markdown.

        A thin result (a paywall, a JavaScript page, or a refused fetch) is retried as
        Googlebot, then from the Wayback Machine, then through Jina Reader. The longest text
        wins; if none reaches MIN_FULL_TEXT the note is marked partial.
        """
        if re.match(r"https?://(www\.)?instagram\.com(/|$)", url):
            # Reels and posts have their own scraper; anything else would save the login page.
            raise ValueError("Instagram hides this page behind a login. Send the link to a post or reel.")
        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()
        except requests.RequestException as e:
            response, error = None, e
        if response is not None and (
            "application/pdf" in response.headers.get("Content-Type", "")
            or response.content[:5] == b"%PDF-"
        ):
            return self._scrape_pdf(url, response.content)

        data = self._extract(response.text, url) if response is not None else {}
        for fallback in (self._as_googlebot, self._from_wayback, self._from_jina):
            if len(data.get("content") or "") >= MIN_FULL_TEXT:
                break
            try:
                better = fallback(url)
            except Exception as e:
                print(f"{fallback.__name__} failed for {url}: {e}")
                continue
            if len(better.get("content") or "") > len(data.get("content") or ""):
                data = {**data, **{k: v for k, v in better.items() if v}}
        if response is None and not data.get("content"):
            raise error

        # Parse date
        published = None
        if data.get("date"):
            try:
                # Try common date formats
                for fmt in ["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"]:
                    try:
                        published = datetime.strptime(data["date"][:19], fmt)
                        break
                    except ValueError:
                        continue
            except Exception:
                pass

        return ScrapedContent(
            url=url,
            title=data.get("title") or "Untitled Article",
            author=data.get("author"),
            published=published,
            content=data.get("content", ""),
            description=data.get("description"),
            image_url=data.get("image"),
            content_type="article",
            extra={"partial_text": len(data.get("content") or "") < MIN_FULL_TEXT},
        )
