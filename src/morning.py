"""The morning page: a poem, a quote, trivia, and what in the vault needs attention.

The poem, quote and trivia are fetched, never written by a model: models misquote. Each fetch
returns None when its site is down, and the page goes out without that part.
"""
import html
import logging
import random
import re
from datetime import date, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

PAGE = "04 Indexes/Today.md"
BOARD = "08 Trackers/Current WIP.md"
FLEETING = "01 Fleeting Notes"
# Open Trivia DB: general, science, computers, geography, history, art, books.
TRIVIA_CATEGORIES = [9, 17, 18, 22, 23, 25, 10]
QUIET_DAYS = 14
DUE_SOON_DAYS = 7

Section = tuple[str, list[str]]  # (heading, lines)


def _get_json(url: str, **params):
    response = requests.get(url, params=params, headers={"User-Agent": "personal-digest/1.0"}, timeout=15)
    response.raise_for_status()
    return response.json()


def _or_none(fetch):
    def wrapped(today: date):
        try:
            return fetch(today)
        except Exception as e:
            logger.warning(f"{fetch.__name__} failed: {e}")
            return None
    return wrapped


@_or_none
def poem(today: date) -> Section:
    """A public-domain poem of 8 to 14 lines, from PoetryDB."""
    found = _get_json(f"https://poetrydb.org/random,linecount/1;{8 + today.toordinal() % 7}")[0]
    return "Poem", [f"{found['title']}, {found['author']}", "", *(line.strip() for line in found["lines"])]


@_or_none
def quote(today: date) -> Section:
    """Wikiquote's quote of the day."""
    page = f"Wikiquote:Quote of the day/{today:%B} {today.day}, {today.year}"
    text = _get_json("https://en.wikiquote.org/w/api.php", action="parse", page=page, prop="wikitext",
                     format="json", formatversion=2)["parse"]["wikitext"]
    said, author = (_plain(re.search(rf"^\| *{field} *=(.*?)(?=^\||^}}}})", text, re.M | re.S)[1])
                    for field in ("quote", "author"))
    if not said:
        raise ValueError("empty quote")
    return "Quote", [said, f"— {author}"]


def _plain(wikitext: str) -> str:
    text = re.sub(r"<!--.*?-->", "", wikitext, flags=re.S)
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"<[^>]+>|'{2,}|\{\{[^}]*\}\}", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


@_or_none
def trivia(today: date) -> tuple[Section, str]:
    """(question with its options, answer)."""
    category = TRIVIA_CATEGORIES[today.toordinal() % len(TRIVIA_CATEGORIES)]
    q = _get_json("https://opentdb.com/api.php", amount=1, type="multiple", category=category)["results"][0]
    options = [q["correct_answer"], *q["incorrect_answers"]]
    random.shuffle(options)
    return (("Question", [html.unescape(q["question"]), "", *(f"- {html.unescape(o)}" for o in options)]),
            html.unescape(q["correct_answer"]))


def to_update(deadlines: str, board: str, today: date) -> Section | None:
    """Deadlines due this week, two that have passed, and one project that has gone quiet."""
    from .reading import rotate
    items = [(date.fromisoformat(d), re.sub(r"\s*#\w+", "", text).strip()) for d, text in
             re.findall(r"^- \[ \] (\d{4}-\d{2}-\d{2}) — (.+)$", deadlines, re.M)]
    lines = [f"- Due {d:%a} {d.day} {d:%b}: {text}" for d, text in items
             if today <= d <= today + timedelta(days=DUE_SOON_DAYS)]
    lines += [f"- Passed {d.day} {d:%b}: {text}. Tick it or give it a new date."
              for d, text in rotate([i for i in items if i[0] < today], 2, today)]
    quiet = [p for p in projects(board) if (today - p[1]).days >= QUIET_DAYS]
    lines += [f"- Quiet since {d.day} {d:%b}: [[{name}]]" for name, d in rotate(quiet, 1, today)]
    return ("To update", lines) if lines else None


def projects(board: str) -> list[tuple[str, date]]:
    """(name, last stamp) for each project in the board's Active and Cross-cutting sections."""
    out, name, live = [], None, False
    for line in board.splitlines():
        if line.startswith("## "):
            live, name = line.startswith(("## Active", "## Cross-cutting")), None
        elif live and (m := re.match(r"- (?:\[ \] )?\*\*(?:\[\[)?([^\]|*]+)", line)):
            name = m[1].removesuffix("/Notes").strip()
        elif name and (m := re.match(r"\s+- \*Last: (\d{4}-\d{2}-\d{2})", line)):
            if "parked" not in line[:60]:
                out.append((name, date.fromisoformat(m[1])))
            name = None
    return out


def revisit(vault: Path, today: date) -> Section | None:
    """One of the user's own fleeting notes, a different one each day."""
    from .digest import split_frontmatter
    from .reading import rotate
    notes = []
    for path in sorted((vault / FLEETING).glob("*.md")):
        meta, body = split_frontmatter(path.read_text(encoding="utf-8"))
        prose = [line.strip() for line in body.splitlines() if line.strip() and line.strip()[0] not in ">#-|!`"]
        if len(" ".join(prose).split()) >= 30:  # skips empty and scratch notes
            notes.append((path.stem, str(meta.get("summary") or prose[0]).replace("*", "").strip()))
    if not notes:
        return None
    (stem, line), = rotate(notes, 1, today)
    return "A note to revisit", [f"[[{stem}]]", line if len(line) <= 280 else line[:279] + "…"]


def page(sections: list[Section], today: date) -> str:
    """The whole of Today.md, rewritten each morning."""
    head = (f'---\ntitle: Today\ncreated: {today.isoformat()}\ntype: index\nvisibility: private\n'
            f'summary: "The bot\'s morning page: a poem, a quote, a question, and what needs attention."\n---\n'
            f"*{today:%A} {today.day} {today:%B}. The bot rewrites this page every morning, so don't write here.*\n")
    return head + "".join(f"\n### {title}\n" + "\n".join(_page_lines(lines)) + "\n" for title, lines in sections)


def _page_lines(lines: list[str]) -> list[str]:
    """Hard line breaks between plain lines, so a poem keeps its shape."""
    return [line + "  " if line and not line.startswith(("- ", "> ")) else line for line in lines]
