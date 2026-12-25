"""Vault file writer — daily notes, trackers, fleeting notes, events, questions."""
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from .. import morning, reading, redrill, todos
from ..digest import DIGESTS_FOLDER, split_frontmatter
from ..places import Place, km, links

logger = logging.getLogger(__name__)

_ORDINAL_SUFFIXES = {1: "st", 2: "nd", 3: "rd", 21: "st", 22: "nd", 23: "rd", 31: "st"}


def _ordinal(n: int) -> str:
    return f"{n}{_ORDINAL_SUFFIXES.get(n, 'th')}"


def _format_daily_date(d: date) -> str:
    return f"{d.strftime('%A')}, {d.strftime('%B')} {_ordinal(d.day)}, {d.year}"


def _sanitize_filename(text: str, max_len: int = 80) -> str:
    """Convert text to a safe filename."""
    name = re.sub(r'[<>:"/\\|?*\n\r\t]', "", text)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:max_len]


def _auto_title(text: str) -> str:
    """Generate a title from the first 6-8 words of text."""
    words = text.split()
    return " ".join(words[:7]) if len(words) > 7 else text


class VaultWriter:
    """Handles all vault file mutations outside the main note pipeline."""

    def __init__(
        self,
        vault_path: Path,
        daily_notes_folder: str = "06 Daily Notes",
        ics_folder: str = "",
        books_folder: str = "02 Sources/Books",
    ):
        self.vault_path = Path(vault_path)
        self.daily_notes_folder = daily_notes_folder
        self.ics_folder = Path(ics_folder) if ics_folder else None
        self.books_folder = books_folder

    # ── Tracker helpers ────────────────────────────────────────────────────────

    def _append_to_tracker(self, relative_path: str, line: str) -> None:
        """Append a line to a tracker file. Creates the file with minimal header if missing."""
        path = self.vault_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)

        if not path.exists():
            title = path.stem
            header = f"""---
title: {title}
created: {date.today().isoformat()}
tags:
  - tracker
cssclasses:
  - center-images
  - status-tag
  - base-notes
---
> [!note]+ **Properties**
> **Created:** {date.today().isoformat()}
> **Status:** #Inbox

---

"""
            path.write_text(header + line + "\n", encoding="utf-8")
            logger.info(f"Created tracker: {path}")
            return

        content = path.read_text(encoding="utf-8")
        content = content.rstrip() + "\n" + line + "\n"
        path.write_text(content, encoding="utf-8")
        logger.info(f"Appended to tracker {relative_path}")

    # ── Todo / Inbox trackers ──────────────────────────────────────────────────

    def append_to_inbox(self, text: str) -> None:
        """Append to 08 Trackers/Inbox.md — unsorted, to be triaged."""
        date_stamp = date.today().isoformat()
        self._append_to_tracker(
            "08 Trackers/Inbox.md",
            f"- [ ] {text}  <!-- {date_stamp} -->",
        )

    def append_to_deadlines(self, text: str, due_date: date) -> None:
        """Insert into 08 Trackers/Deadlines.md as "YYYY-MM-DD — text", in date order."""
        if not (self.vault_path / todos.TRACKERS["d"]).exists():
            self._append_to_tracker(todos.TRACKERS["d"], f"- [ ] {due_date.isoformat()} — {text}")
            return
        self.edit_tracker("d", lambda c: (todos.add_deadline(c, text, due_date), None))

    def read_tracker(self, code: str) -> str:
        """Contents of a todo tracker (see todos.TRACKERS), "" if it doesn't exist yet."""
        path = self.vault_path / todos.TRACKERS[code]
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def edit_tracker(self, code: str, change):
        """change(content) -> (new content, result). Writes only if something changed."""
        path = self.vault_path / todos.TRACKERS[code]
        content = self.read_tracker(code)
        new, result = change(content)
        if new != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new, encoding="utf-8")
            logger.info(f"Updated tracker {todos.TRACKERS[code]}")
        return result

    def set_status(self, path: Path, status: str) -> None:
        """Change a source note's status tag, e.g. #Inbox to #Done. Nothing else in the note moves."""
        text = path.read_text(encoding="utf-8")
        path.write_text(reading.STATUS.sub(rf"\g<1>{status}", text, count=1), encoding="utf-8")
        logger.info(f"{status}: {path.name}")

    def write_today(self, content: str) -> None:
        path = self.vault_path / morning.PAGE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    # ── Re-drills ──────────────────────────────────────────────────────────────

    def read_redrill_sources(self) -> tuple[list[tuple[str, str]], str]:
        """([(lesson filename, content)] sorted by name, Quiz-log Todo.md content or "")."""
        folder = self.vault_path / redrill.LESSONS
        lessons = sorted((p.name, p.read_text(encoding="utf-8")) for p in folder.glob("*.md")) \
            if folder.is_dir() else []
        quiz = self.vault_path / redrill.QUIZ_LOG
        return lessons, quiz.read_text(encoding="utf-8") if quiz.exists() else ""

    def read_base_notes(self) -> list[tuple[str, "date | None", str]]:
        """[(stem, created date or None, content)] for every Base Note; for the Base Note gate."""
        folder = self.vault_path / redrill.BASE_NOTES
        out = []
        for path in sorted(folder.glob("*.md")) if folder.is_dir() else []:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            m = re.search(r"^created:\s*(\d{4}-\d{2}-\d{2})", text, re.M)
            out.append((path.stem, date.fromisoformat(m.group(1)) if m else None, text))
        return out

    def read_redrill_results(self, today: date) -> str:
        path = self.vault_path / redrill.LESSONS / redrill.note_name(today)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def append_redrill_result(self, item, grade: str, today: date) -> Path:
        """One graded re-drill → today's "YYYY-MM-DD Re-drill (phone).md" lesson note."""
        path = self.vault_path / redrill.LESSONS / redrill.note_name(today)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(redrill.add_result(self.read_redrill_results(today), item, grade, today),
                        encoding="utf-8")
        logger.info(f"Re-drill result ({grade}) → {path.name}")
        return path

    def append_to_someday(self, text: str) -> None:
        """Append to 08 Trackers/Someday.md — no-urgency parking lot."""
        self._append_to_tracker("08 Trackers/Someday.md", f"- [ ] {text}")

    # ── Media trackers ─────────────────────────────────────────────────────────

    def append_to_read(self, text: str) -> None:
        """Append to 08 Trackers/To Be Read.md."""
        self._append_to_tracker("08 Trackers/To Be Read.md", f"- [ ] {text}")

    def append_to_watch(self, text: str) -> None:
        """Append to 08 Trackers/To Be Watched.md."""
        self._append_to_tracker("08 Trackers/To Be Watched.md", f"- [ ] {text}")

    # ── Digests ────────────────────────────────────────────────────────────────

    def digest_path(self, label: str) -> Path:
        """04 Indexes/Digests/<label>.md, label being an ISO week (2026-W46) or a month (2026-11)."""
        return self.vault_path / DIGESTS_FOLDER / f"{label}.md"

    def write_digest(self, label: str, content: str) -> Path | None:
        """Create a digest. Never overwrites: returns None if that period's digest already exists,
        because the user may have corrected the draft."""
        path = self.digest_path(label)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf-8") as f:  # "x": atomic create-or-fail
                f.write(content)
        except FileExistsError:
            logger.info(f"Digest {label} already exists, not overwriting")
            return None
        logger.info(f"Wrote digest: {path}")
        return path

    # ── Fleeting notes ─────────────────────────────────────────────────────────

    def create_fleeting_note(self, text: str, source_url: str | None = None) -> Path:
        """Create a new fleeting note in 01 Fleeting Notes/.

        If source_url is provided the note stores it as a raw link (no AI processing).
        Returns the path to the created file.
        """
        now = datetime.now()
        title = _auto_title(text) if not source_url else _auto_title(text)
        filename = _sanitize_filename(title) + ".md"
        path = self.vault_path / "01 Fleeting Notes" / filename

        # Handle filename collision
        counter = 1
        while path.exists():
            path = self.vault_path / "01 Fleeting Notes" / f"{_sanitize_filename(title)} ({counter}).md"
            counter += 1

        source_line = f"source: {source_url}" if source_url else "source:"
        created_str = now.strftime("%Y-%m-%dT%H-%M")

        content = f"""---
title: {title}
created: {created_str}
links:
tags:
{source_line}
cssclasses:
  - center-images
  - status-tag
  - base-notes
---
> [!note]+ **Properties**
> **Created:** {created_str}
> **Origin:**
> **Status:** #Inbox
> **Tags:**
> **Sources:** {"[[" + source_url + "]]" if source_url else ""}

---

{text if not source_url else f"[{text}]({source_url})" if text != source_url else source_url}
"""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        logger.info(f"Created fleeting note: {path}")
        return path

    def create_ai_output_note(self, text: str, model: str | None = None) -> Path:
        """Save a pasted ChatGPT/Claude answer to 02 Sources/AI/ as reference material, verbatim.
        A source, not a Base Note: what a model said is evidence to weigh, not settled knowledge."""
        # Title from the first line only (a heading, usually), without its "#"/"**"/"-" marks.
        first_line = re.sub(r"^[\s#>*`_-]+", "", text).split("\n", 1)[0]
        title = _sanitize_filename(_auto_title(first_line)) or "AI output"
        folder = self.vault_path / "02 Sources" / "AI"
        path = folder / f"{title}.md"
        counter = 1
        while path.exists():
            path = folder / f"{title} ({counter}).md"
            counter += 1

        model_line = f"model: {model}\n" if model else ""
        content = f"""---
title: "{title}"
type: ai-output
created: {datetime.now().strftime("%Y-%m-%dT%H-%M")}
{model_line}tags:
  - ai-output
---

{text}
"""
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        logger.info(f"Saved AI output: {path}")
        return path

    # ── Daily note ─────────────────────────────────────────────────────────────

    def _daily_note_path(self, target_date: date | None = None) -> Path:
        d = target_date or date.today()
        return self.vault_path / self.daily_notes_folder / f"{d.isoformat()}.md"

    def _create_daily_note_content(self, target_date: date) -> str:
        now = datetime.now()
        weekday = target_date.strftime("%A").lower()
        time_str = now.strftime("%H:%M") if target_date == date.today() else "00:00"
        return f"""---
date: {target_date.isoformat()}T{time_str}
tags:
  - Daily
cssclasses:
  - daily
  - {weekday}
---
# DAILY NOTE
## {_format_daily_date(target_date)}
***
### Journal

***
### Tasks

***
### Notes

***
### Future Thoughts

### Task List
"""

    def _append_to_daily_section(
        self,
        text: str,
        section: str,
        as_todo: bool = False,
        target_date: date | None = None,
    ) -> None:
        d = target_date or date.today()
        path = self._daily_note_path(d)
        line = f"- [ ] {text}" if as_todo else f"- {text}"

        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            content = self._create_daily_note_content(d)
            content = content.replace(f"### {section}\n", f"### {section}\n{line}\n")
            path.write_text(content, encoding="utf-8")
            logger.info(f"Created daily note: {path}")
            return

        content = path.read_text(encoding="utf-8")
        match = re.search(rf"(### {re.escape(section)}\n)", content)
        if match:
            # Append at the END of the section, so the day reads in the order it happened.
            pos = match.end()
            nxt = re.search(r"^(\*\*\*|#{1,3} )", content[pos:], re.MULTILINE)
            end = pos + nxt.start() if nxt else len(content)
            body = content[pos:end].rstrip("\n")
            content = content[:pos] + (body + "\n" if body else "") + line + "\n\n" + content[end:]
        else:
            content = content.rstrip() + f"\n\n### {section}\n{line}\n"
        path.write_text(content, encoding="utf-8")
        logger.info(f"Appended to daily note ({section}): {path}")

    def append_to_daily_note(self, text: str, target_date: date | None = None) -> None:
        """Append to the ### Notes section of a daily note."""
        self._append_to_daily_section(text, "Notes", target_date=target_date)

    def append_task_to_daily_note(self, text: str, target_date: date | None = None) -> None:
        """Append a checkbox to the ### Tasks section of a daily note."""
        self._append_to_daily_section(text, "Tasks", as_todo=True, target_date=target_date)

    # ── Project files ──────────────────────────────────────────────────────────

    def append_to_project_todo(self, project: str, text: str, due_date: date | None = None) -> None:
        """Append a todo to 07 Projects/<project>/Todo.md."""
        project_dir = self.vault_path / "07 Projects" / project
        todo_path = project_dir / "Todo.md"
        due_str = f" @{due_date.isoformat()}" if due_date else ""
        line = f"- [ ] {text}{due_str}\n"

        if not todo_path.exists():
            project_dir.mkdir(parents=True, exist_ok=True)
            todo_path.write_text(
                f'---\ntitle: "{project} Todo"\ncreated: {date.today().isoformat()}\ntags:\n  - project\n  - todo\n---\n\n# {project} — Todo\n\n{line}',
                encoding="utf-8",
            )
            logger.info(f"Created project todo: {todo_path}")
            return

        content = todo_path.read_text(encoding="utf-8")
        todo_path.write_text(content.rstrip() + "\n" + line, encoding="utf-8")
        logger.info(f"Appended to project todo: {todo_path}")

    def append_to_project_note(self, project: str, text: str) -> None:
        """Append a note to 07 Projects/<project>/Notes.md."""
        project_dir = self.vault_path / "07 Projects" / project
        notes_path = project_dir / "Notes.md"
        date_stamp = date.today().isoformat()
        line = f"- {text}  <!-- {date_stamp} -->\n"

        if not notes_path.exists():
            project_dir.mkdir(parents=True, exist_ok=True)
            notes_path.write_text(
                f'---\ntitle: "{project} Notes"\ncreated: {date.today().isoformat()}\ntags:\n  - project\n---\n\n# {project} — Notes\n\n{line}',
                encoding="utf-8",
            )
            logger.info(f"Created project notes: {notes_path}")
            return

        content = notes_path.read_text(encoding="utf-8")
        notes_path.write_text(content.rstrip() + "\n" + line, encoding="utf-8")
        logger.info(f"Appended to project notes: {notes_path}")

    # ── Questions ──────────────────────────────────────────────────────────────

    def append_question_to_note(self, note_title: str, question: str) -> bool:
        """Find a note by title and append a question under ## Questions."""
        search_dirs = [
            self.vault_path / "02 Sources",
            self.vault_path / "05 Base Notes",
            self.vault_path / "Clippings",
        ]
        sanitized = re.sub(r'[<>:"/\\|?*]', "", note_title)
        target = None
        for search_dir in search_dirs:
            if not search_dir.exists():
                continue
            for md_file in search_dir.rglob("*.md"):
                if sanitized.lower() in md_file.stem.lower():
                    target = md_file
                    break
            if target:
                break

        if not target:
            logger.warning(f"Could not find note matching '{note_title}'")
            return False

        content = target.read_text(encoding="utf-8")
        line = f"- {question}\n"
        match = re.search(r"(## Questions\n)", content)
        if match:
            content = content[: match.end()] + line + content[match.end():]
        else:
            final_sep = content.rfind("\n---\n")
            if final_sep != -1:
                content = content[:final_sep] + f"\n## Questions\n{line}" + content[final_sep:]
            else:
                content = content.rstrip() + f"\n\n## Questions\n{line}"
        target.write_text(content, encoding="utf-8")
        logger.info(f"Appended question to: {target}")
        return True

    # ── Source entities (books, magazines, papers, podcasts) ───────────────────

    def ensure_source_note(
        self,
        title: str,
        source_type: str,
        author: str | None = None,
        referenced_by: str | None = None,
    ) -> Path:
        """Create the entity note for a mentioned book/magazine/paper/podcast if
        it doesn't already exist, and append a backlink to the referencing note
        under '## Referenced by'. Idempotent: calling twice with the same
        (title, referenced_by) does not duplicate the backlink line.

        # ponytail: exact title match, one canonical file per title — no fuzzy
        # matching ("Sapiens" vs "Sapiens: A Brief History..." make two notes
        # until that earns itself; see PLAN-ingest.md Phase 5).
        """
        path = self.vault_path / self.books_folder / (_sanitize_filename(title) + ".md")

        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = ["---", f'title: "{title}"', f"type: {source_type}"]
            if author:
                lines.append(f'author: "{author}"')
            lines += [
                f"created: {date.today().isoformat()}",
                "tags:",
                "  - source-entity",
                "---",
                "",
                f"# {title}",
                "",
                "## Referenced by",
                "",
            ]
            path.write_text("\n".join(lines), encoding="utf-8")
            logger.info(f"Created source note: {path}")

        if referenced_by:
            self._link_back(path, referenced_by)
        return path

    def _link_back(self, path: Path, referenced_by: str) -> None:
        """Add a line under '## Referenced by', which must be the note's last section."""
        content = path.read_text(encoding="utf-8")
        link_line = f"- [[{referenced_by}]]"
        if link_line not in content.splitlines():
            content = content.rstrip("\n") + f"\n{link_line}\n"
            path.write_text(content, encoding="utf-8")
            logger.info(f"Linked {referenced_by!r} -> {path}")

    PLACES_FOLDER = "02 Sources/Places"

    def ensure_place_note(self, place: Place, referenced_by: str | None = None) -> Path:
        """The note for a place to go to; `08 Trackers/Places.base` lists and maps them.
        An existing note is the user's: it only gains a link back."""
        folder = self.vault_path / self.PLACES_FOLDER
        path = folder / (_sanitize_filename(place.venue) + ".md")
        if path.exists() and place.point and (place.area or place.city):
            there = split_frontmatter(path.read_text(encoding="utf-8"))[0].get("coordinates")
            if there and km(place.point, (float(there[1]), float(there[0]))) > 0.3:
                # Another pub of the same name, or another branch.
                path = folder / (_sanitize_filename(f"{place.venue}, {place.area or place.city}") + ".md")

        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            quoted = lambda text: json.dumps(text, ensure_ascii=False)  # any caption text is then valid YAML
            lines = ["---", f"title: {quoted(place.venue)}", "type: place", f"category: {place.category}"]
            lines += [f"{name}: {quoted(value)}" for name, value in
                      (("area", place.area), ("city", place.city), ("why", place.why)) if value]
            if place.point:  # latitude first, as text: the format Obsidian's map view reads
                lines += ["coordinates:", f'  - "{place.point[1]}"', f'  - "{place.point[0]}"']
            maps = " \u00b7 ".join(f"[{app.capitalize()}]({url})" for app, url in links(place).items())
            lines += ["been: false", f"created: {date.today().isoformat()}", "tags:", "  - place", "---", "",
                      f"# {place.venue}", "", maps, "", "## Notes", "", "## Referenced by", ""]
            path.write_text("\n".join(lines), encoding="utf-8")
            logger.info(f"Created place note: {path}")

        if referenced_by:
            self._link_back(path, referenced_by)
        return path

    # ── Channel crawls ─────────────────────────────────────────────────────────

    def write_channel_index(
        self,
        channel_name: str,
        date_from: date | None,
        date_to: date | None,
        topic: str | None,
        note_titles: list[str],
        skipped: list[str] | None = None,
    ) -> Path:
        """Write an index page listing every note created by a /crawl run."""
        sanitized_channel = _sanitize_filename(channel_name) or "channel"
        from_str = date_from.isoformat() if date_from else "all"
        to_str = date_to.isoformat() if date_to else "all"
        filename = f"{sanitized_channel}-{from_str}-{to_str}.md"
        path = self.vault_path / "04 Indexes" / "Channels" / filename
        path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            "---",
            f"title: {channel_name} crawl ({from_str} → {to_str})",
            f"created: {date.today().isoformat()}",
            "tags:",
            "  - channel-index",
            "---",
            "",
            f"# {channel_name}",
            "",
            f"- Range: {from_str} → {to_str}",
        ]
        if topic:
            lines.append(f"- Topic filter: {topic}")
        lines.append(f"- Videos saved: {len(note_titles)}")
        lines.append("")
        lines.append("## Notes")
        lines.extend(f"- [[{t}]]" for t in note_titles)
        if skipped:
            lines.append("")
            lines.append("## Skipped (already in vault)")
            lines.extend(f"- [[{t}]]" for t in skipped)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"Wrote channel index: {path}")
        return path

    # ── Calendar events ────────────────────────────────────────────────────────

    def create_event(self, title: str, dt: datetime, duration_minutes: int = 60) -> Path | None:
        """Create an ICS calendar event file. Returns path or None if unconfigured."""
        if not self.ics_folder:
            logger.warning("ICS folder not configured, skipping event creation")
            return None

        self.ics_folder.mkdir(parents=True, exist_ok=True)
        end_dt = dt + timedelta(minutes=duration_minutes)

        def _fmt(d: datetime) -> str:
            return d.strftime("%Y%m%dT%H%M%S")

        ics = (
            f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//ObsidianHelper//EN\n"
            f"BEGIN:VEVENT\nUID:{uuid.uuid4()}\nDTSTAMP:{_fmt(datetime.utcnow())}\n"
            f"DTSTART:{_fmt(dt)}\nDTEND:{_fmt(end_dt)}\nSUMMARY:{title}\n"
            f"END:VEVENT\nEND:VCALENDAR\n"
        )
        filename = _sanitize_filename(title) + f"_{dt.strftime('%Y%m%d')}.ics"
        path = self.ics_folder / filename
        path.write_text(ics, encoding="utf-8")
        logger.info(f"Created ICS event: {path}")
        return path

    def add_event_to_daily_note(self, title: str, dt: datetime) -> None:
        """Add an event entry to the daily note for the event's date."""
        self._append_to_daily_section(
            f"**{dt.strftime('%H:%M')}** — {title}",
            "Notes",
            target_date=dt.date(),
        )
