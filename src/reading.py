"""Reading: the daily picks, model recommendations, and sorting what has been captured.

Pure functions; the processor does the I/O and the sending.
"""
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .digest import created_date, split_frontmatter
from .todos import key

TBR = "08 Trackers/To Be Read.md"
SOURCES = "02 Sources"
TO_READ = re.compile(r"^> \*\*Status:\*\* #ToRead\s*$", re.MULTILINE)
BOOK = re.compile(r"^\s*- \[( |x)\] (.+?)\s*$", re.MULTILINE)
SAVED_PICKS = 2
RECS = 3


@dataclass
class Saved:
    title: str
    url: str
    kind: str  # the 02 Sources subfolder: Articles, Videos, ...
    created: date | None
    path: Path


def saved_items(vault: Path) -> list[Saved]:
    """Every source note still marked #ToRead, oldest first."""
    out = []
    for path in sorted((vault / SOURCES).rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not TO_READ.search(text):
            continue
        meta, _ = split_frontmatter(text)
        out.append(Saved(title=str(meta.get("title") or path.stem), url=str(meta.get("source") or ""),
                         kind=path.relative_to(vault / SOURCES).parts[0], created=created_date(meta), path=path))
    return sorted(out, key=lambda s: (s.created or date.min, s.title))


SORT_FOLDERS = ("Reels", "Videos", "Articles")
SORT_ORDER = {"act": 0, "watch": 1, "": 2, "done": 3}
STATUS = re.compile(r"^(> \*\*Status:\*\* )#\w+", re.MULTILINE)


@dataclass
class Unsorted:
    path: Path
    url: str
    kind: str
    summary: str
    suggested: str  # act, watch or done, from the note's frontmatter; "" when nobody has suggested one
    why: str

    @property
    def key(self) -> str:
        return key(self.path.stem)


def to_sort(vault: Path) -> list[Unsorted]:
    """Every captured link still marked #Inbox: suggested actions first, suggested "done" last."""
    out = []
    for folder in SORT_FOLDERS:
        for path in sorted((vault / SOURCES / folder).glob("*.md")):
            text = path.read_text(encoding="utf-8")
            status = STATUS.search(text)
            if not status or not status[0].endswith("#Inbox"):
                continue
            meta, body = split_frontmatter(text)
            summary = re.search(r"^## Summary\n(?:## 1\. Overview\n)?\s*(.+)", body, re.MULTILINE)
            suggested = str(meta.get("suggested") or "")
            out.append(Unsorted(path=path, url=str(meta.get("source") or ""), kind=folder,
                                summary=summary[1] if summary else "",
                                suggested=suggested if suggested in SORT_ORDER else "", why=str(meta.get("why") or "")))
    return sorted(out, key=lambda u: SORT_ORDER[u.suggested])


def books(tbr: str) -> tuple[list[str], list[str]]:
    """(unread, finished) titles from To Be Read.md."""
    unread, done = [], []
    for mark, title in BOOK.findall(tbr):
        (done if mark == "x" else unread).append(title)
    return unread, done


def rotate(items: list, n: int, today: date) -> list:
    """n items, a different window each day, so the same pick doesn't sit there for weeks."""
    if not items:
        return []
    start = today.toordinal() * n % len(items)
    return [items[(start + i) % len(items)] for i in range(min(n, len(items)))]


def build_prompt(finished: list[str], unread: list[str], saved: list[Saved]) -> str:
    return (
        "Recommend things for one person to read or watch next. Their taste, from their own lists:\n\n"
        f"Books finished: {'; '.join(finished) or 'none recorded'}\n"
        f"Books on their to-read list: {'; '.join(unread)}\n"
        f"Articles and videos they saved recently: {'; '.join(s.title for s in saved[-30:])}\n\n"
        f"Suggest exactly {RECS} items they do NOT already have on these lists: at least one book, "
        "and not all from the same topic. Only suggest real, published works you are confident exist. "
        "For each, one short sentence on why it fits, naming the item on their list it connects to.\n"
        'Answer with JSON only: {"recs": [{"title": "...", "author": "...", "why": "..."}]}'
    )


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", title.split(",")[0].lower())


def clean_recs(draft: dict | None, known: list[str]) -> list[dict]:
    """The model's recs that are well-formed and not already on a list, capped at RECS."""
    seen = {_norm(t) for t in known}
    out = []
    for rec in (draft or {}).get("recs", []) if isinstance(draft, dict) else []:
        if not (isinstance(rec, dict) and rec.get("title") and rec.get("why")):
            continue
        if _norm(rec["title"]) in seen:
            continue
        seen.add(_norm(rec["title"]))
        out.append({"title": str(rec["title"]), "author": str(rec.get("author") or ""), "why": str(rec["why"])})
    return out[:RECS]


def rec_line(rec: dict) -> str:
    """How a kept rec is written into To Be Read.md, matching the file's "Title, Author" lines."""
    return f"{rec['title']}, {rec['author']}" if rec["author"] else rec["title"]
