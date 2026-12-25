"""WebpageScraper: markdown out, PDFs, and the fallbacks for thin (paywalled or JavaScript) pages.
No network: requests is replaced by a fake that answers per URL."""
from types import SimpleNamespace

import pymupdf
import pytest
import requests

from src.scrapers import webpage
from src.scrapers.webpage import MIN_FULL_TEXT, WebpageScraper

ARTICLE = "<html><head><title>Big Story</title></head><body><article>{}</article></body></html>"
FULL = "".join(f"<p>Paragraph {i} of the article, long enough to count as real text.</p>" for i in range(60))
TEASER = "<p>Subscribe to keep reading.</p>"


def response(body: bytes | str, status=200, content_type="text/html"):
    raw = body.encode() if isinstance(body, str) else body

    def raise_for_status():
        if status >= 400:
            raise requests.HTTPError(f"{status}")

    return SimpleNamespace(text=raw.decode(errors="ignore"), content=raw, status_code=status,
                           headers={"Content-Type": content_type}, raise_for_status=raise_for_status,
                           json=lambda: {})


@pytest.fixture
def scraper(monkeypatch):
    """direct: what the plain fetch returns; googlebot: what a Googlebot fetch returns (None = refused)."""
    s = WebpageScraper()
    pages = {"direct": response(ARTICLE.format(TEASER)), "googlebot": None}
    s.session.get = lambda url, **kw: pages["direct"]

    def get(url, headers=None, **kw):
        if headers == webpage.GOOGLEBOT_HEADERS and pages["googlebot"] is not None:
            return pages["googlebot"]
        return response("", status=404)  # Wayback and Jina have nothing

    monkeypatch.setattr(webpage.requests, "get", get)
    return s, pages


def test_teaser_is_replaced_by_the_googlebot_copy(scraper):
    s, pages = scraper
    pages["googlebot"] = response(ARTICLE.format(FULL))
    scraped = s.scrape("https://news.example/story")
    assert len(scraped.content) >= MIN_FULL_TEXT
    assert "Paragraph 59" in scraped.content
    assert not scraped.extra["partial_text"]


def test_teaser_with_no_better_copy_is_kept_and_marked_partial(scraper):
    s, _ = scraper
    scraped = s.scrape("https://news.example/story")
    assert "Subscribe" in scraped.content
    assert scraped.extra["partial_text"]


def test_refused_fetch_with_no_fallback_raises(scraper):
    s, pages = scraper
    pages["direct"] = response("", status=403)
    with pytest.raises(requests.HTTPError):
        s.scrape("https://news.example/story")


def test_pdf_becomes_markdown(scraper):
    s, pages = scraper
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Attention is all you need")
    doc.set_metadata({"title": "Transformers", "author": "Vaswani"})
    pages["direct"] = response(doc.tobytes(), content_type="application/pdf")
    scraped = s.scrape("https://arxiv.example/1706.03762.pdf")
    assert scraped.title == "Transformers"
    assert scraped.author == "Vaswani"
    assert "Attention is all you need" in scraped.content


def test_instagram_page_that_is_not_a_post_is_refused(scraper):
    with pytest.raises(ValueError, match="post or reel"):
        scraper[0].scrape("https://www.instagram.com/some_chef/")
