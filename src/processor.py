"""Main processing orchestrator."""
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .agents.question_agent import QuestionAgent
from .agents.redrill_agent import RedrillQuestionAgent
from .agents.topic_filter import TopicFilterAgent
from .agents.vault_writer import VaultWriter
from .commands import BOT_COMMANDS, ParsedCommand, parse_message
from .config import Config
from .crawl_state import CrawlRunState, CrawlStateStore
from .linker import NoteLinkEngine
from .obsidian import ObsidianNoteGenerator
from .pending import PendingSummaries, scraped_from
from .scrapers import ChannelEnumerator, InstagramScraper, WebpageScraper, YouTubeScraper
from .scrapers.channel import StaleCookiesError
from .scrapers.instagram_export import ExportNotFoundError, load_instagram_export
from .search import VaultSearch, format_search_results
from .summarizer import Summarizer
from . import digest, morning, places, reading, redrill, todos
from .teach_relay import RelayError, build_relay, messages_for_phone
from .telegram_queue import TelegramMessage, TelegramQueue

logger = logging.getLogger(__name__)

# Model-choice manifest: cycling order for a single video's override button,
# and for the playlist-wide default-model button (no skip/default there).
_MODEL_CYCLE = ["default", "gemini", "groq", "claude", "skip"]
_DEFAULT_CYCLE = ["gemini", "groq", "claude"]
_MODEL_LABELS = {"default": "default", "gemini": "Gemini", "groq": "Groq", "claude": "Claude", "skip": "skip"}
# Telegram caps inline keyboards at 100 buttons. Reserve one for the default-model
# row and two for Start/Cancel.
_MANIFEST_MAX_VIDEOS = 97


@dataclass
class ProcessingResult:
    url: str | None
    success: bool
    title: str | None = None
    folder: str | None = None
    message: str | None = None
    error: str | None = None
    places: list = field(default_factory=list)  # places.Place, named in it: offered as buttons
    note: str | None = None  # file name without .md, for a link back from those places


class Processor:
    def __init__(self, config: Config):
        self.config = config

        self.telegram = TelegramQueue(
            bot_token=config.telegram.bot_token,
            allowed_chat_ids=config.telegram.allowed_chat_ids,
        )
        self.scrapers = [
            YouTubeScraper(
                transcript_languages=config.youtube.transcript_languages,
                cookies_from_browser=config.youtube.cookies_from_browser,
                cookies_file=config.youtube.cookies_file,
            ),
            InstagramScraper(
                gemini_api_key=config.ai.gemini_api_key,
                video_model=config.instagram.video_model,
                cookies_file=config.instagram.cookies_file,
                max_duration_seconds=config.instagram.max_duration_seconds,
            ),
            # WebpageScraper.can_handle() is a catch-all for any http(s) URL —
            # it MUST stay last, or it would "handle" youtube/instagram URLs
            # itself and produce garbage.
            WebpageScraper(),
        ]
        self.summarizer = Summarizer(
            provider=config.ai.provider,
            api_key=config.ai.api_key,
            model=config.ai.model,
            max_tokens=config.ai.max_tokens,
            routing_categories=config.get_routing_category_names(),
        )
        # Per-provider summarizers, for the crawl manifest's per-video model
        # overrides. Seeded with the one built above so the config-default
        # provider never gets built twice.
        self._summarizers: dict[str, Summarizer] = {config.ai.provider: self.summarizer}
        self.question_agent = QuestionAgent(
            provider=config.ai.provider,
            api_key=config.ai.api_key,
            model=config.ai.model,
            max_tokens=512,
        )
        self.redrill_agent = RedrillQuestionAgent(
            provider=config.ai.provider,
            api_key=config.ai.api_key,
            model=config.ai.model,
            max_tokens=512,
        )
        self.topic_filter = TopicFilterAgent(
            provider=config.ai.provider,
            api_key=config.ai.api_key,
            model=config.ai.model,
            max_tokens=512,
        )
        self.channel_enumerator = ChannelEnumerator(
            cookies_from_browser=config.youtube.cookies_from_browser,
            cookies_file=config.youtube.cookies_file,
        )
        self.crawl_state = CrawlStateStore(config.channel_crawl.state_file)
        self.pending = PendingSummaries()
        self.linker = NoteLinkEngine(vault_path=config.vault_path)
        self.note_generator = ObsidianNoteGenerator(
            vault_path=config.vault_path,
            output_folders={
                "youtube": config.output_folders.youtube,
                "article": config.output_folders.article,
                "instagram": config.output_folders.instagram,
                "default": config.output_folders.default,
            },
        )
        self.vault_writer = VaultWriter(
            vault_path=config.vault_path,
            daily_notes_folder=config.vault_writer.daily_notes_folder,
            ics_folder=config.vault_writer.ics_folder,
            books_folder=config.output_folders.books,
        )
        self.search = VaultSearch(vault_path=config.vault_path)
        self.teach_relay = build_relay(config.vault_path, config.teach_relay)

    def _get_scraper(self, url: str):
        for scraper in self.scrapers:
            if scraper.can_handle(url):
                return scraper
        return None

    def _get_folder_for_content(self, scraped, summary) -> str | None:
        # youtube and instagram both have a fixed content-type folder
        # (output_folders.youtube / .instagram) rather than an AI-routed
        # category subfolder — returning None here means save_note falls back
        # to ObsidianNoteGenerator._get_output_folder(content_type), which is
        # exactly that fixed folder. Reels get the same treatment as videos:
        # "what kind of source is this" beats "what category does the AI think
        # this is" for a reel same as it does for a YouTube video.
        if scraped.content_type in ("youtube", "instagram"):
            return None
        folder = self.config.get_folder_for_category(summary.category)
        if folder:
            logger.info(f"AI routed to category '{summary.category}' -> {folder}")
            return folder
        return None

    HELP_TEXT = (
        "*Obsidian Helper — Commands*\n\n"
        "*Bookmarks*\n"
        "`<URL>` — scrape + AI summary → vault note\n"
        "`<URL> | my notes` — same, with personal context\n"
        "_(reply to Created note: msg)_ — append question to that note\n\n"
        "*Capture*\n"
        "`<text>` — timed line in today's daily note\n"
        "`/todo <text>` — Inbox\n"
        "`/todo <text> @<date>` — Deadlines\n"
        "`/someday <text>` — Someday\n"
        "`/done <words>` — tick off a todo (a few words is enough)\n"
        "`/week` — This Week\n"
        "`/triage` — sort Inbox (also every Sunday 18:00)\n"
        "`/sort` — go through saved reels, videos and articles\n"
        "`/today` — the morning page again (sent daily from 08:00)\n"
        "`/digest` — this week's digest (also every Sunday 18:00, monthly on the 1st)\n"
        "`/drill` — re-drill due lesson gaps (nudge from 19:00 when any are due)\n"
        "`/teach <topic>` — a lesson with Claude; your messages go to it until `/teach stop`\n"
        "`/teach screen` — the bottom of Claude's terminal (answer a prompt with its number)\n"
        "`/note <text>` — new Fleeting Note\n"
        "`/note <url>` — raw link, no AI\n"
        "`/ai [claude:|chatgpt:] <pasted answer>` — 02 Sources/AI (one message, max 4096 chars)\n"
        "_voice note_ — transcribed, then like text (start with \"todo\" for Inbox)\n\n"
        "*Lists*\n"
        "`/read <url>` — full text into the vault, tagged #ToRead (no AI)\n"
        "`/readsum <url>` — same, plus the AI summary\n"
        "`/read <title>` — To Be Read list\n"
        "`/watch <title or url>` — To Be Watched\n"
        "`/place <name>, <area>` — somewhere to go, on the places map\n"
        "_(a reel, link or screenshot that names places gets a button for each)_\n\n"
        "*Daily Note*\n"
        "`/daily <text>` — ### Notes\n"
        "`/daily task <text>` — ### Tasks\n\n"
        "*Projects*\n"
        "`/project <name> todo <text>` — Todo.md\n"
        "`/project <name> todo <text> @<date>` — with due date\n"
        "`/project <name> <text>` — Notes.md\n\n"
        "*Calendar*\n"
        "`/event <title> <YYYY-MM-DD> <HH:MM>` — ICS + daily note\n\n"
        "*Channel crawl*\n"
        "`/crawl <channel_url> [from:YYYY-MM-DD] [to:YYYY-MM-DD] [topic:\"...\"]`\n"
        "_Shows a manifest to pick a default model and override a few videos —_\n"
        "_tap Start to run, Cancel to abort, or leave it — it proceeds on the default model after a timeout._\n\n"
        "*Backfill*\n"
        "`/backfill instagram saved [from:YYYY-MM-DD] [to:YYYY-MM-DD]`\n"
        "`/backfill instagram likes [from:YYYY-MM-DD] [to:YYYY-MM-DD]`\n"
        "`/backfill <playlist_url>` — e.g. YouTube Liked = `?list=LL`\n"
        "_Filters down to your configured `interests` by default; runs in chunks_\n"
        "_(`backfill.max_items` per run) since Instagram rate-limits hard — just re-run to continue._\n\n"
        "*Date syntax:* `@today` `@tomorrow` `@friday` `@2026-05-01`\n\n"
        "`/search <query>` — search vault notes\n"
        "`/status` — today's capture summary\n"
        "`/help` — show this message"
    )

    # ── Command handlers ───────────────────────────────────────────────────────

    def _process_help(self, _cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/help → send command reference to chat."""
        self.telegram.send_notification(message.chat_id, self.HELP_TEXT)
        return ProcessingResult(url=None, success=True)

    def _process_search(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/search <query> → full-text vault search, reply with ranked results."""
        if not cmd.text:
            self.telegram.send_notification(message.chat_id, "Usage: `/search <query>`")
            return ProcessingResult(url=None, success=True)
        results = self.search.search(cmd.text)
        reply = format_search_results(cmd.text, results)
        self.telegram.send_notification(message.chat_id, reply)
        return ProcessingResult(url=None, success=True)

    def _process_status(self, _cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/status → today's activity summary."""
        from datetime import date
        stats = self.telegram.get_today_stats()
        today_label = date.today().strftime("%B %-d")

        if not stats:
            self.telegram.send_notification(
                message.chat_id, f"*Today ({today_label})* — nothing captured yet."
            )
            return ProcessingResult(url=None, success=True)

        _LABELS = {
            "note": "Notes saved",
            "todo": "Todos",
            "someday": "Someday",
            "read": "To Be Read",
            "watch": "To Be Watched",
            "fleeting": "Fleeting notes",
            "daily": "Daily note entries",
            "project": "Project entries",
            "event": "Events",
            "other": "Other",
        }
        lines = [f"*Today ({today_label})*\n"]
        for key, label in _LABELS.items():
            count = stats.get(key, 0)
            if count:
                lines.append(f"{label}: {count}")
        self.telegram.send_notification(message.chat_id, "\n".join(lines))
        return ProcessingResult(url=None, success=True)

    def _summarizer_for(self, provider: str) -> Summarizer:
        """Cached per-provider Summarizer, so the crawl manifest's model overrides
        don't rebuild an AI client for every video."""
        cached = self._summarizers.get(provider)
        if cached is None:
            cached = Summarizer(
                provider=provider,
                api_key=self.config.ai.key_for(provider),
                model=self.config.ai.model_for(provider),
                max_tokens=self.config.ai.max_tokens,
                routing_categories=self.config.get_routing_category_names(),
            )
            self._summarizers[provider] = cached
        return cached

    def _ensure_mentioned_sources(self, mentioned: list[dict], referencing_note: str) -> list[str]:
        """Create/update an entity note per book/magazine/paper/podcast the
        summarizer found explicitly named in the content, and return
        pre-resolved wikilinks for the referencing note's own "Mentioned
        sources" line — mirrors the resolved_tags idiom (resolve here, the
        generator only renders).

        `referencing_note` is the note's file name without .md. The bare title
        is not enough: videos and reels are saved as "Author – Title", so a
        title link points at nothing. The name is known before the note is
        written, so the source note can still be written first.
        """
        resolved = []
        for src in mentioned or []:
            title = (src.get("title") or "").strip()
            if not title:
                continue
            path = self.vault_writer.ensure_source_note(
                title=title,
                source_type=src.get("type") or "book",
                author=src.get("author") or None,
                referenced_by=referencing_note,
            )
            resolved.append(self.linker._make_wikilink(path, path.stem))
        return resolved

    def _save_scraped(
        self, scraped, user_notes: str | None, provider: str | None = None,
        summarise: bool = True, status: str = "#Inbox",
    ) -> ProcessingResult:
        """Summarise pre-scraped content and write the vault note. Shared by URL + crawl paths.

        `provider` overrides the configured AI provider for this one item (crawl
        manifest per-video choice); None uses the config default.
        summarise=False writes the full text only, with no AI call (/read).
        """
        url = scraped.url
        if not summarise:
            try:
                file_path, folder = self.note_generator.save_note(scraped, None, user_notes, status=status)
                logger.info(f"Created: {file_path}")
                self.telegram.log_activity("read")
                return ProcessingResult(url=url, success=True, title=scraped.title, folder=folder)
            except Exception as e:
                logger.exception(f"Error saving {url}")
                return ProcessingResult(url=url, success=False, error=str(e))
        try:
            summary, ai_parts = self._summarise(scraped, user_notes, provider)
        except Exception as e:
            logger.exception(f"Summary failed for {url}, saving the page without it")
            return self._save_unsummarised(scraped, user_notes, provider, status, e)
        try:
            file_path, folder = self.note_generator.save_note(
                scraped, summary, user_notes, status=status, **ai_parts)
            logger.info(f"Created: {file_path}")
            self.telegram.log_activity("note")
            return ProcessingResult(url=url, success=True, title=scraped.title, folder=folder,
                                    places=places.from_summary(summary.places), note=file_path.stem)
        except Exception as e:
            logger.exception(f"Error saving scraped content for {url}")
            return ProcessingResult(url=url, success=False, error=str(e))

    def _summarise(self, scraped, user_notes: str | None, provider: str | None) -> tuple:
        """(summary, the parts of the note that come from it). Sets the AI's title on an Instagram post."""
        summarizer = self._summarizer_for(provider) if provider else self.summarizer
        summary = summarizer.summarize(scraped, user_notes=user_notes)
        logger.info(f"AI category: {summary.category}, tags: {summary.tags}")
        if scraped.content_type == "instagram" and summary.title:
            scraped.title = summary.title  # Instagram only ever gives "Video by <account>"

        if scraped.content_type == "youtube":
            try:
                questions = self.question_agent.run(summary.summary, scraped.title)
                if questions:
                    summary.review_questions = questions
                    logger.info(f"Generated {len(questions)} review questions")
            except Exception as e:
                logger.warning(f"Question generation failed: {e}")

        resolved_tags = self.linker.resolve_tags(summary.tags)
        related_links = self.linker.find_related_notes(summary.key_concepts, summary.tags)
        resolved_sources = self._ensure_mentioned_sources(
            summary.mentioned_sources,
            self.note_generator._generate_filename(scraped).removesuffix(".md"),
        )
        return summary, {
            "related_links": related_links,
            "folder_override": self._get_folder_for_content(scraped, summary),
            "resolved_tags": resolved_tags,
            "resolved_sources": resolved_sources,
        }

    def _save_unsummarised(self, scraped, user_notes, provider, status, error: Exception) -> ProcessingResult:
        """Keep what was read even though the AI call failed; _retry_summaries() finishes the page."""
        try:
            file_path, folder = self.note_generator.save_note(scraped, None, user_notes, status=status)
            self.pending.add(file_path, scraped, user_notes, provider)
        except Exception as e:
            logger.exception(f"Error saving {scraped.url}")
            return ProcessingResult(url=scraped.url, success=False, error=str(e))
        self.telegram.set_flag("summary_failed_hour", _this_hour())
        self.telegram.log_activity("note")
        return ProcessingResult(
            url=scraped.url, success=True, title=scraped.title, folder=folder, note=file_path.stem,
            message=f"No summary yet: {_md(str(error)[:200])}\nThe text is saved, and I'll try again every hour.")

    def _retry_summaries(self) -> None:
        """Summarise pages saved without one. After a failure, wait for the next hour."""
        entries = self.pending.load()
        if not entries or self.telegram.get_flag("summary_failed_hour") == _this_hour():
            return
        chat = self.config.telegram.allowed_chat_ids[0]
        for entry in entries[:5]:  # a few per run, so new messages aren't kept waiting
            scraped, path = scraped_from(entry), Path(entry["note"])
            if not path.exists():
                self.telegram.send_notification(chat, f"Skipped a summary: *{_md(path.stem)}* was moved or deleted.")
                self.pending.save(self.pending.load()[1:])
                continue
            try:
                summary, ai_parts = self._summarise(scraped, entry["user_notes"], entry["provider"])
                path, folder = self.note_generator.add_summary(path, scraped, summary, **ai_parts)
            except Exception:
                logger.exception(f"Summary failed again for {scraped.url}")
                self.telegram.set_flag("summary_failed_hour", _this_hour())
                self.pending.save(self.pending.load()[1:] + [entry])  # to the back: one bad page mustn't block the rest
                return
            self.pending.save(self.pending.load()[1:])
            logger.info(f"Summary added: {path}")
            self.telegram.send_notification(chat, f"Summary added: *{_md(scraped.title)}*\nIn: `{folder}`")
            if found := places.from_summary(summary.places):
                self._offer_places(chat, found, path.stem)

    def _process_url(
        self, cmd: ParsedCommand, message: TelegramMessage,
        summarise: bool = True, status: str = "#Inbox",
    ) -> ProcessingResult:
        """Full bookmark pipeline: scrape → summarise → create note."""
        url = cmd.url
        logger.info(f"Processing URL: {url}")

        # Duplicate detection — skip if already in vault
        existing = self.linker.find_note_by_url(url)
        if existing:
            logger.info(f"Duplicate URL detected: {url} → {existing}")
            if self.config.telegram.send_notifications:
                self.telegram.send_notification(
                    message.chat_id,
                    f"Already in vault: *{_md(existing)}*",
                )
            return ProcessingResult(url=url, success=True, title=existing)

        scraper = self._get_scraper(url)
        if not scraper:
            return ProcessingResult(url=url, success=False, error="No scraper available for this URL")

        try:
            scraped = scraper.scrape(url)
        except Exception as e:
            logger.exception(f"Error scraping {url}")
            return ProcessingResult(url=url, success=False, error=str(e))

        return self._save_scraped(scraped, cmd.user_notes, summarise=summarise, status=status)

    def _process_todo_inbox(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/todo (no date) → 08 Trackers/Inbox.md"""
        try:
            self.vault_writer.append_to_inbox(cmd.text)
            self.telegram.log_activity("todo")
            return ProcessingResult(url=None, success=True, message=f"Added to Inbox: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing todo inbox")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_todo_deadline(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/todo <text> @<date> → 08 Trackers/Deadlines.md"""
        try:
            self.vault_writer.append_to_deadlines(cmd.text, cmd.due_date)
            self.telegram.log_activity("todo")
            return ProcessingResult(
                url=None, success=True,
                message=f"Added to Deadlines: {cmd.text} ({cmd.due_date})",
            )
        except Exception as e:
            logger.exception("Error processing todo deadline")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_someday(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/someday → 08 Trackers/Someday.md"""
        try:
            self.vault_writer.append_to_someday(cmd.text)
            self.telegram.log_activity("someday")
            return ProcessingResult(url=None, success=True, message=f"Added to Someday: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing someday")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_read(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/read <url> → full-text note tagged #ToRead, no AI. /read <title> → 08 Trackers/To Be Read.md"""
        if cmd.url:
            return self._process_url(cmd, message, summarise=False, status="#ToRead")
        try:
            self.vault_writer.append_to_read(cmd.text)
            self.telegram.log_activity("read")
            return ProcessingResult(url=None, success=True, message=f"Added to To Be Read: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing read")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_readsum(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/readsum <url> → full text + AI summary, tagged #ToRead."""
        if not cmd.url:
            return ProcessingResult(url=None, success=True, message="Usage: `/readsum <url>`")
        return self._process_url(cmd, message, status="#ToRead")

    def _maybe_watch_later(self) -> None:
        """Once an hour: bookmark anything new on the Watch Later playlist (youtube.watch_later_url)."""
        from datetime import date
        url = self.config.youtube.watch_later_url
        hour = _this_hour()
        if not url or self.telegram.get_flag("watch_later_hour") == hour:
            return
        self.telegram.set_flag("watch_later_hour", hour)  # before acting: a crash must not re-run every 5 min
        result = self.run_backfill(url, topic="", write_index=False)
        if result.success and result.message and result.message.startswith("Nothing new"):
            return
        chat = self.config.telegram.allowed_chat_ids[0] if self.config.telegram.allowed_chat_ids else None
        if not result.success:
            logger.warning(f"Watch Later: {result.error}")
            if self.telegram.get_flag("watch_later_error_day") == date.today().isoformat():
                return  # once a day is enough to notice it's broken
            self.telegram.set_flag("watch_later_error_day", date.today().isoformat())
        if chat:
            self.telegram.send_notification(chat, _md(result.message or f"Watch Later failed: {result.error}"))

    def _process_watch(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/watch → 08 Trackers/To Be Watched.md"""
        try:
            self.vault_writer.append_to_watch(cmd.text)
            self.telegram.log_activity("watch")
            return ProcessingResult(url=None, success=True, message=f"Added to To Be Watched: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing watch")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_fleeting_note(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/note → 01 Fleeting Notes/<auto-title>.md (raw if URL, no AI)"""
        try:
            path = self.vault_writer.create_fleeting_note(
                text=cmd.text,
                source_url=cmd.url if cmd.is_raw else None,
            )
            self.telegram.log_activity("fleeting")
            return ProcessingResult(
                url=cmd.url, success=True,
                title=path.stem,
                folder="01 Fleeting Notes",
            )
        except Exception as e:
            logger.exception("Error creating fleeting note")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_daily_note(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/daily <text> → daily note ### Notes"""
        try:
            self.vault_writer.append_to_daily_note(cmd.text)
            self.telegram.log_activity("daily")
            return ProcessingResult(url=None, success=True, message=f"Added to daily note: {cmd.text[:60]}")
        except Exception as e:
            logger.exception("Error processing daily note")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_daily_task(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/daily task <text> → daily note ### Tasks"""
        try:
            self.vault_writer.append_task_to_daily_note(cmd.text)
            self.telegram.log_activity("daily")
            return ProcessingResult(url=None, success=True, message=f"Added task to daily note: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing daily task")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_project_todo(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/project <name> todo → 07 Projects/<name>/Todo.md"""
        try:
            self.vault_writer.append_to_project_todo(cmd.project, cmd.text, due_date=cmd.due_date)
            self.telegram.log_activity("project")
            return ProcessingResult(
                url=None, success=True,
                message=f"Added todo to {cmd.project}: {cmd.text}",
            )
        except Exception as e:
            logger.exception("Error processing project todo")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_project_note(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/project <name> → 07 Projects/<name>/Notes.md"""
        try:
            self.vault_writer.append_to_project_note(cmd.project, cmd.text)
            self.telegram.log_activity("project")
            return ProcessingResult(
                url=None, success=True,
                message=f"Added note to {cmd.project}: {cmd.text[:60]}",
            )
        except Exception as e:
            logger.exception("Error processing project note")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_event(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/event → ICS file + daily note entry"""
        try:
            if not cmd.event_datetime:
                return ProcessingResult(
                    url=None, success=False,
                    error="Could not parse event date/time. Use: /event Title YYYY-MM-DD HH:MM",
                )
            ics_path = self.vault_writer.create_event(cmd.text, cmd.event_datetime)
            self.vault_writer.add_event_to_daily_note(cmd.text, cmd.event_datetime)
            self.telegram.log_activity("event")
            msg = f"Event: {cmd.text} at {cmd.event_datetime.strftime('%Y-%m-%d %H:%M')}"
            if ics_path:
                msg += f"\nICS: {ics_path}"
            return ProcessingResult(url=None, success=True, message=msg)
        except Exception as e:
            logger.exception("Error processing event")
            return ProcessingResult(url=None, success=False, error=str(e))

    # ── Channel crawl ──────────────────────────────────────────────────────────

    def _channel_name_from_url(self, url: str) -> str:
        match = re.search(r"youtube\.com/(@[\w.-]+|c/[\w.-]+|channel/[\w.-]+|user/[\w.-]+)", url)
        if match:
            return match.group(1).lstrip("@").replace("c/", "").replace("channel/", "").replace("user/", "")
        return "channel"

    def _render_progress_bar(self, channel: str, done: int, total: int, current: str | None) -> str:
        bar_width = 20
        ratio = (done / total) if total else 0
        filled = int(ratio * bar_width)
        bar = "█" * filled + "░" * (bar_width - filled)
        line = f"*Crawling {channel}*\n`[{bar}]` {done}/{total}"
        if current:
            line += f"\nCurrent: {current[:60]}"
        return line

    # ── Model-choice manifest ────────────────────────────────────────────────

    def _build_manifest_keyboard(
        self, stubs: list, default_provider: str, choices: dict[str, str]
    ) -> list[list[dict]]:
        rows = [[{
            "text": f"Default model: [{_MODEL_LABELS[default_provider]} ▾]",
            "callback_data": "d",
        }]]
        for idx, stub in enumerate(stubs):
            choice = choices.get(stub.video_id, "default")
            # callback_data is capped at 64 bytes by Telegram — index only, never the title.
            rows.append([{
                "text": f"{idx + 1}. {stub.title[:40]}  [{_MODEL_LABELS[choice]}]",
                "callback_data": f"v{idx}",
            }])
        rows.append([
            {"text": "Start", "callback_data": "start"},
            {"text": "Cancel", "callback_data": "cancel"},
        ])
        return rows

    def _run_model_manifest(
        self, chat_id: int, display_name: str, stubs: list, timeout: float
    ) -> tuple[str, dict[str, str]] | None:
        """Show one editable manifest message; block until Start, Cancel, or timeout.

        Returns (default_provider, {video_id: choice}) after Start — choice is one
        of gemini/groq/claude/skip for videos the user touched, "default" videos are
        simply absent. Returns None if the user cancelled (crawl must abort, write
        nothing). On timeout, returns (config default provider, {}) — untapped taps
        before a timeout are discarded; only Start commits them.
        """
        config_default = self.config.ai.provider if self.config.ai.provider in _DEFAULT_CYCLE else "gemini"

        manifest_stubs = stubs
        if len(stubs) > _MANIFEST_MAX_VIDEOS:
            logger.warning(
                f"Manifest truncated to {_MANIFEST_MAX_VIDEOS} of {len(stubs)} videos "
                "(Telegram's 100-button inline keyboard cap); the rest run on the default model"
            )
            manifest_stubs = stubs[:_MANIFEST_MAX_VIDEOS]

        default_provider = config_default
        choices: dict[str, str] = {}
        text = f'*{display_name}* — {len(stubs)} videos\nTap a video to override its model, then *Start*.'
        keyboard = self._build_manifest_keyboard(manifest_stubs, default_provider, choices)
        message_id = self.telegram.send_buttons(chat_id, text, keyboard)
        if message_id is None:
            logger.warning("Could not show crawl manifest; proceeding on config default")
            return config_default, {}

        started = False
        for data in self.telegram.wait_for_callback(chat_id, message_id, timeout):
            if data == "start":
                started = True
                break
            if data == "cancel":
                return None
            if data == "d":
                i = _DEFAULT_CYCLE.index(default_provider)
                default_provider = _DEFAULT_CYCLE[(i + 1) % len(_DEFAULT_CYCLE)]
            elif data.startswith("v"):
                try:
                    stub = manifest_stubs[int(data[1:])]
                except (ValueError, IndexError):
                    continue
                current = choices.get(stub.video_id, "default")
                nxt = _MODEL_CYCLE[(_MODEL_CYCLE.index(current) + 1) % len(_MODEL_CYCLE)]
                if nxt == "default":
                    choices.pop(stub.video_id, None)
                else:
                    choices[stub.video_id] = nxt
            else:
                continue
            keyboard = self._build_manifest_keyboard(manifest_stubs, default_provider, choices)
            self.telegram.edit_message_reply_markup(chat_id, message_id, keyboard)

        if not started:
            logger.info("Crawl manifest timed out with no Start tap; proceeding on config default")
            return config_default, {}
        return default_provider, choices

    def run_crawl(
        self,
        stubs: list,
        state_key: str,
        display_name: str,
        topic: str | None = None,
        chat_id: int | None = None,
        progress_callback=None,
        resume: bool = True,
        date_from=None,
        date_to=None,
        max_items: int | None = None,
        write_index: bool = True,
    ) -> ProcessingResult:
        """Generic crawl engine: topic-filter -> dedupe vs vault -> scrape ->
        summarise -> write note -> resumable state -> index note.

        Shared by every batch-ingest entry point (`/crawl` channels and
        playlists, `/backfill` Instagram exports and YouTube Liked/Watch
        Later) — the caller's only job is to hand it a pre-built list of
        stubs (VideoStub: video_id/url/title/upload_date) plus a stable
        `state_key` for resume and a human-readable `display_name` for the
        manifest/index/summary text. This method has no idea where the stubs
        came from.

        date_from/date_to are only used for the index note's metadata line —
        stubs are assumed to already be date-filtered by whoever built them.

        progress_callback(done, total, current_title) is called before each
        item. If None, no progress is reported.

        chat_id, when set, shows the Telegram model-choice manifest before
        running and blocks for it — only the Telegram entry points pass this.
        The CLI paths leave it None and always run on the configured default
        model.
        """
        cfg = self.config.channel_crawl
        if not stubs:
            return ProcessingResult(url=None, success=False, error=f"No items found for {display_name}")

        state = self.crawl_state.load(state_key) if resume else CrawlRunState()
        processed = set(state.processed_ids)
        filtered_out = set(state.filtered_out_ids)

        # Stage 1: bulk title filter — only meaningful when stubs carry real
        # titles (YouTube titles). Enumerators whose scraper offers a cheap
        # per-item metadata path (Instagram) skip this: their stub titles are
        # placeholders (no caption at enumeration time — see instagram_export),
        # so there's nothing here for the LLM to vote on. The per-item
        # cheap-metadata filter below is the equivalent stage for those.
        scraper_for_stubs = self._get_scraper(stubs[0].url)
        has_cheap_metadata = bool(scraper_for_stubs and hasattr(scraper_for_stubs, "get_metadata"))
        if topic and not has_cheap_metadata and len(stubs) > cfg.title_filter_threshold:
            titles = [s.title for s in stubs]
            keep_ids = self.topic_filter.filter_titles(titles, topic)
            stubs = [stubs[i] for i in keep_ids]
            logger.info(f"Title filter retained {len(stubs)} of {len(titles)} items")

        # Drop items a previous capped run already handled BEFORE capping, so
        # each run spends its cap on new items instead of re-walking the first N.
        stubs = [s for s in stubs if s.video_id not in processed and s.video_id not in filtered_out]
        if not stubs:
            self.crawl_state.clear(state_key)
            return ProcessingResult(url=None, success=True, message=f"Nothing new in {display_name} — all items already handled.")

        cap = max_items if max_items is not None else cfg.max_videos
        capped_count = 0
        if len(stubs) > cap:
            capped_count = len(stubs) - cap
            # No silent truncation: logged here AND surfaced in the final
            # summary message below, so a capped backfill visibly says so
            # rather than quietly looking "done".
            logger.warning(f"Capping crawl at {cap} of {len(stubs)} items — {capped_count} not attempted this run")
            stubs = stubs[:cap]

        default_provider = None
        overrides: dict[str, str] = {}
        if chat_id is not None:
            manifest = self._run_model_manifest(chat_id, display_name, stubs, cfg.manifest_timeout_seconds)
            if manifest is None:
                logger.info(f"Crawl cancelled via manifest for {display_name}")
                return ProcessingResult(
                    url=None, success=True,
                    message=f"Crawl cancelled for {display_name}. Nothing written.",
                )
            default_provider, overrides = manifest

        total = len(stubs)
        for idx, stub in enumerate(stubs, start=1):
            if progress_callback:
                try:
                    progress_callback(idx - 1, total, stub.title)
                except Exception:
                    logger.exception("Progress callback raised; continuing crawl")

            if stub.video_id in processed or stub.video_id in filtered_out:
                logger.info(f"Resume: already handled {stub.video_id} ({stub.title})")
                continue

            existing = self.linker.find_note_by_url(stub.url)
            if existing:
                state.skipped_titles.append(existing)
                state.processed_ids.append(stub.video_id)
                self.crawl_state.save(state_key, state)
                continue

            choice = overrides.get(stub.video_id, "default")
            if choice == "skip":
                logger.info(f"Manifest skip: {stub.title}")
                state.filtered_out_ids.append(stub.video_id)
                self.crawl_state.save(state_key, state)
                continue
            chosen_provider = default_provider if choice == "default" else choice

            scraper = self._get_scraper(stub.url)
            if not scraper:
                state.errors.append(f"{stub.title}: no scraper")
                state.processed_ids.append(stub.video_id)
                self.crawl_state.save(state_key, state)
                continue

            # Stage 2, cheap path: when the scraper offers get_metadata (a
            # metadata-only fetch — no download, no Gemini call), filter on
            # THAT before ever calling scraper.scrape(). This is the ordering
            # that matters for Instagram: scrape() there means download +
            # speech and screen reading, so an item the interest filter would
            # reject must never reach it. YouTube's scraper has no
            # get_metadata, so it falls through to the stage-2b post-scrape
            # filter unchanged.
            used_cheap_filter = False
            if topic and hasattr(scraper, "get_metadata"):
                try:
                    metadata = scraper.get_metadata(stub.url)
                except Exception as e:
                    logger.warning(
                        f"Cheap metadata fetch failed for {stub.url}, falling back to post-scrape filter: {e}"
                    )
                    metadata = None
                if metadata is not None:
                    used_cheap_filter = True
                    cheap_title = metadata.get("title") or stub.title
                    excerpt = (metadata.get("caption") or metadata.get("description") or "")[
                        : cfg.transcript_filter_chars
                    ]
                    if not self.topic_filter.is_relevant(cheap_title, excerpt, topic):
                        logger.info(f"Cheap-metadata filter dropped: {cheap_title}")
                        state.filtered_out_ids.append(stub.video_id)
                        self.crawl_state.save(state_key, state)
                        if cfg.sleep_seconds:
                            time.sleep(cfg.sleep_seconds)
                        continue

            try:
                scraped = scraper.scrape(stub.url)
            except Exception as e:
                logger.exception(f"Scrape failed for {stub.url}")
                state.errors.append(f"{stub.title}: scrape failed: {e}")
                # Do NOT mark as processed — resume should retry transient failures
                # (bot detection, network blips). Persistent failures (deleted video)
                # will retry too; use --no-resume to start fresh.
                self.crawl_state.save(state_key, state)
                if cfg.sleep_seconds:
                    time.sleep(cfg.sleep_seconds)
                continue

            # Stage 2b: post-scrape transcript-level filter — only for
            # scrapers that had no cheap path (already filtered above if so).
            if topic and not used_cheap_filter:
                excerpt_parts = [scraped.description or "", scraped.content or ""]
                excerpt = "\n".join(p for p in excerpt_parts if p)[: cfg.transcript_filter_chars]
                if not self.topic_filter.is_relevant(scraped.title, excerpt, topic):
                    logger.info(f"Transcript filter dropped: {scraped.title}")
                    state.filtered_out_ids.append(stub.video_id)
                    self.crawl_state.save(state_key, state)
                    if cfg.sleep_seconds:
                        time.sleep(cfg.sleep_seconds)
                    continue

            result = self._save_scraped(scraped, user_notes=None, provider=chosen_provider)
            if result.success and result.title:
                state.created_titles.append(result.title)
            elif not result.success:
                state.errors.append(f"{stub.title}: {result.error}")
                logger.warning(f"Crawl item failed ({stub.url}): {result.error}")
            state.processed_ids.append(stub.video_id)
            self.crawl_state.save(state_key, state)

            if cfg.sleep_seconds:
                time.sleep(cfg.sleep_seconds)

        if progress_callback:
            try:
                progress_callback(total, total, None)
            except Exception:
                logger.exception("Progress callback raised at completion")

        summary = (
            f"Crawl done for {display_name}: {len(state.created_titles)} new, "
            f"{len(state.skipped_titles)} skipped, "
            f"{len(state.filtered_out_ids)} filtered out, "
            f"{len(state.errors)} failed."
        )
        # The index lists one run's notes, so a playlist polled every hour would keep
        # overwriting it with just the latest few.
        if write_index:
            index_path = self.vault_writer.write_channel_index(
                channel_name=display_name,
                date_from=date_from,
                date_to=date_to,
                topic=topic,
                note_titles=state.created_titles,
                skipped=state.skipped_titles,
            )
            summary += f"\nIndex: `{index_path.name}`"
        if capped_count:
            summary += f"\nCapped at {cap} items this run — {capped_count} more remain; resume to continue."
        # Clear state only once every item is done; a capped run keeps it so
        # the next run resumes where this one stopped.
        if not capped_count:
            self.crawl_state.clear(state_key)
        return ProcessingResult(url=None, success=True, message=summary)

    def run_channel_crawl(
        self,
        url: str,
        date_from=None,
        date_to=None,
        topic: str | None = None,
        progress_callback=None,
        resume: bool = True,
        chat_id: int | None = None,
    ) -> ProcessingResult:
        """/crawl <channel_url> ... — thin wrapper over run_crawl. Enumerates a
        YouTube channel or playlist via ChannelEnumerator and hands the stubs
        to the generic engine. Kept as its own method, with this exact
        signature, because both main.py's --crawl CLI flag and Telegram's
        /crawl command call it directly.
        """
        if not url:
            return ProcessingResult(
                url=None, success=False,
                error="Usage: /crawl <channel_url> [from:YYYY-MM-DD] [to:YYYY-MM-DD] [topic:\"...\"]",
            )

        channel = self._channel_name_from_url(url)
        state_key = CrawlStateStore.make_key(
            channel,
            date_from.isoformat() if date_from else "all",
            date_to.isoformat() if date_to else "all",
            topic,
        )

        try:
            stubs = self.channel_enumerator.list_videos(url, date_from=date_from, date_to=date_to)
        except StaleCookiesError as e:
            return ProcessingResult(url=url, success=False, error=str(e))
        if not stubs:
            return ProcessingResult(
                url=url, success=False,
                error=f"No regular videos found on {url} in given range",
            )

        display_name = self.channel_enumerator.last_title or channel
        result = self.run_crawl(
            stubs=stubs,
            state_key=state_key,
            display_name=display_name,
            topic=topic,
            chat_id=chat_id,
            progress_callback=progress_callback,
            resume=resume,
            date_from=date_from,
            date_to=date_to,
        )
        if result.url is None:
            result.url = url
        return result

    def _process_channel_crawl(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/crawl <url> ... → batch-bookmark a channel (Telegram entry point)."""
        channel = self._channel_name_from_url(cmd.url) if cmd.url else "channel"
        notify = self.config.telegram.send_notifications and bool(cmd.url)
        progress_id: int | None = None

        def callback(done: int, total: int, current: str | None) -> None:
            nonlocal progress_id
            if not notify:
                return
            text = self._render_progress_bar(channel, done, total, current)
            if progress_id is None:
                progress_id = self.telegram.send_message_get_id(message.chat_id, text)
            else:
                self.telegram.edit_message(message.chat_id, progress_id, text)

        return self.run_channel_crawl(
            url=cmd.url,
            date_from=cmd.crawl_from,
            date_to=cmd.crawl_to,
            topic=cmd.crawl_topic,
            progress_callback=callback if notify else None,
            chat_id=message.chat_id if notify else None,
        )

    # ── Backfill ────────────────────────────────────────────────────────────────

    def run_backfill(
        self,
        source: str,
        date_from=None,
        date_to=None,
        topic: str | None = None,
        progress_callback=None,
        resume: bool = True,
        chat_id: int | None = None,
        max_items: int | None = None,
        write_index: bool = True,
    ) -> ProcessingResult:
        """Backfill a large saved/liked history through the same run_crawl
        engine /crawl uses.

        `source` is either "instagram:saved", "instagram:likes", or any URL
        ChannelEnumerator can enumerate (a playlist works exactly like /crawl's
        channel URLs — YouTube Liked is `?list=LL`, Watch Later is `?list=WL`).

        `topic` defaults to the rendered `interests` config when not given, so
        a plain backfill with no explicit topic still filters down to what the
        user actually cares about.
        """
        topic = self.config.interests.render() if topic is None else topic  # "" = keep everything

        if source.startswith("instagram:"):
            kind = source.split(":", 1)[1]
            if kind not in ("saved", "likes"):
                return ProcessingResult(
                    url=None, success=False,
                    error=f"Unknown Instagram backfill kind {kind!r}; use 'saved' or 'likes'",
                )
            export_dir = self.config.instagram.export_dir
            if not export_dir:
                return ProcessingResult(
                    url=None, success=False,
                    error="instagram.export_dir not configured in config.yaml",
                )
            try:
                stubs = load_instagram_export(export_dir, kind, date_from, date_to)
            except ExportNotFoundError as e:
                return ProcessingResult(url=None, success=False, error=str(e))
            display_name = f"Instagram {kind}"
            state_key = CrawlStateStore.make_key(
                f"instagram-{kind}",
                date_from.isoformat() if date_from else "all",
                date_to.isoformat() if date_to else "all",
                topic,
            )
        else:
            try:
                stubs = self.channel_enumerator.list_videos(source, date_from=date_from, date_to=date_to)
            except StaleCookiesError as e:
                return ProcessingResult(url=source, success=False, error=str(e))
            display_name = self.channel_enumerator.last_title or self._channel_name_from_url(source)
            state_key = CrawlStateStore.make_key(
                self._channel_name_from_url(source),
                date_from.isoformat() if date_from else "all",
                date_to.isoformat() if date_to else "all",
                topic,
            )

        if not stubs:
            return ProcessingResult(url=None, success=False, error=f"No items found for {display_name}")

        result = self.run_crawl(
            stubs=stubs,
            state_key=state_key,
            display_name=display_name,
            topic=topic,
            chat_id=chat_id,
            progress_callback=progress_callback,
            resume=resume,
            date_from=date_from,
            date_to=date_to,
            max_items=max_items if max_items is not None else self.config.backfill.max_items,
            write_index=write_index,
        )
        if result.url is None:
            result.url = source
        return result

    def _process_backfill(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/backfill instagram [saved|likes] [from:...] [to:...] [topic:"..."]
        /backfill <playlist-url> [from:...] [to:...] [topic:"..."]
        (Telegram entry point)."""
        source = f"instagram:{cmd.backfill_kind}" if cmd.backfill_kind else cmd.url
        if not source:
            return ProcessingResult(
                url=None, success=False,
                error='Usage: /backfill instagram [saved|likes] [from:YYYY-MM-DD] [to:YYYY-MM-DD]  '
                      "or  /backfill <playlist-url>",
            )

        label = f"Instagram {cmd.backfill_kind}" if cmd.backfill_kind else self._channel_name_from_url(cmd.url)
        notify = self.config.telegram.send_notifications
        progress_id: int | None = None

        def callback(done: int, total: int, current: str | None) -> None:
            nonlocal progress_id
            if not notify:
                return
            text = self._render_progress_bar(label, done, total, current)
            if progress_id is None:
                progress_id = self.telegram.send_message_get_id(message.chat_id, text)
            else:
                self.telegram.edit_message(message.chat_id, progress_id, text)

        return self.run_backfill(
            source=source,
            date_from=cmd.crawl_from,
            date_to=cmd.crawl_to,
            topic=cmd.crawl_topic,
            progress_callback=callback if notify else None,
            chat_id=message.chat_id if notify else None,
        )

    def _process_question(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """Reply to bot message → append question to that note"""
        try:
            found = self.vault_writer.append_question_to_note(cmd.reply_to_title, cmd.text)
            if found:
                return ProcessingResult(
                    url=None, success=True,
                    message=f"Question added to: {cmd.reply_to_title}",
                )
            return ProcessingResult(
                url=None, success=False,
                error=f"Could not find note matching '{cmd.reply_to_title}'",
            )
        except Exception as e:
            logger.exception("Error processing question")
            return ProcessingResult(url=None, success=False, error=str(e))

    def _process_inbox(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """Plain text default → a timed line in that day's daily note, ### Notes (a log, not todos;
        /todo still goes to the Inbox). The command type keeps its old name, "inbox"."""
        from datetime import datetime
        sent = datetime.fromtimestamp(message.date) if message.date else datetime.now()
        try:
            # The send time, not now: a retried or late-fetched message lands where you wrote it.
            self.vault_writer.append_to_daily_note(f"{sent:%H:%M} {cmd.text}", target_date=sent.date())
            return ProcessingResult(url=None, success=True, message=f"Logged: {cmd.text[:60]}")
        except Exception as e:
            logger.exception("Error processing inbox")
            return ProcessingResult(url=None, success=False, error=str(e))

    # ── Todos: /done, /week, /triage ───────────────────────────────────────────
    # Taps are handled live for TAP_WAIT_S after a card is sent; a later tap comes in with the
    # next cron run (≤ 5 min). The wait must end before the next cron run starts polling.
    TAP_WAIT_S = 150
    DONE_MAX_BUTTONS = 8

    def _process_done(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        if not cmd.text:
            return ProcessingResult(url=None, success=True, message="Usage: `/done <a few words from the todo>`")
        hits = [(code, text) for code in todos.TRACKERS
                for text in todos.open_items(self.vault_writer.read_tracker(code)) if todos.matches(cmd.text, text)]
        if not hits:
            return ProcessingResult(url=None, success=True, message=f"No open todo matches \u201c{_md(cmd.text)}\u201d")
        if len(hits) == 1:
            return ProcessingResult(url=None, success=True, message=self._tick(*hits[0]))
        rows = [[{"text": f"{text[:48]} · {todos.NAMES[code]}", "callback_data": f"dn:{code}{todos.key(text)}"}]
                for code, text in hits[: self.DONE_MAX_BUTTONS]]
        more = f" (showing {self.DONE_MAX_BUTTONS} — add a word to narrow it)" if len(hits) > self.DONE_MAX_BUTTONS else ""
        self._send_card_and_wait(message.chat_id, f"{len(hits)} todos match. Which one?{more}", rows)
        return ProcessingResult(url=None, success=True)

    def _tick(self, code: str, text: str) -> str:
        from datetime import date
        ticked = self.vault_writer.edit_tracker(code, lambda c: todos.tick(c, todos.key(text), date.today()))
        return f"\u2705 Done: {_show(ticked)} _({todos.NAMES[code]})_" if ticked else "That todo is already gone."

    def _process_week(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        from datetime import date
        monday = todos.target_monday(date.today())
        items = todos.week_items(self.vault_writer.read_tracker("w"), monday)
        if not items:
            return ProcessingResult(url=None, success=True,
                                    message=f"Nothing in This Week for {monday:%-d %b} yet. `/triage` to fill it.")
        lines = "\n".join(f"{i}. {_show(t)}" for i, t in enumerate(items, 1))
        return ProcessingResult(url=None, success=True,
                                message=f"*This Week* ({monday:%-d %b}) — {len(items)}/{todos.WEEK_MAX}\n{lines}")

    def _process_triage(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        self._start_triage(message.chat_id)
        return ProcessingResult(url=None, success=True)

    def _triage_queue(self) -> list[tuple[str, str]]:
        """Last week's unfinished items first (they need a decision, not silent carry-over), then Inbox."""
        from datetime import date
        monday = todos.target_monday(date.today())
        return ([("w", t) for t in todos.stale_week_items(self.vault_writer.read_tracker("w"), monday)]
                + [("i", t) for t in todos.open_items(self.vault_writer.read_tracker("i"))])

    def _triage_card(self, pos: int, deadline_menu: bool = False):
        """(text, keyboard) for the item at pos, or None when the queue is done."""
        from datetime import date
        queue = self._triage_queue()
        if pos >= len(queue):
            return None
        code, text = queue[pos]
        week_n = len(todos.week_items(self.vault_writer.read_tracker("w"), todos.target_monday(date.today())))
        full = " (full)" if week_n >= todos.WEEK_MAX else ""
        body = (f"*Triage* {pos + 1}/{len(queue)} · This Week {week_n}/{todos.WEEK_MAX}{full}\n\n"
                f"{_show(text)}\n_from {todos.NAMES[code]}_")
        tail = f"{pos}:{code}{todos.key(text)}"
        b = lambda label, act: {"text": label, "callback_data": f"tg:{act}:{tail}"}
        if deadline_menu:
            dates = [b(label, f"d{d:%Y%m%d}") for label, d in todos.deadline_choices(date.today())]
            return body + "\n\nDue when?", [dates[:2], dates[2:], [b("\u2190 Back", "b")]]
        return body, [[b("\U0001f4c5 This week", "w"), b("\U0001f5d3 Deadline", "D"), b("\U0001f4a4 Someday", "s")],
                      [b("\u2705 Done", "x"), b("\U0001f5d1 Delete", "r"), b("\u23ed Skip", "k")]]

    def _start_triage(self, chat_id: int) -> None:
        card = self._triage_card(0)
        if not card:
            self.telegram.send_notification(chat_id, "Nothing to triage: Inbox is empty and last week is clear.")
            return
        self._send_card_and_wait(chat_id, *card)

    def _send_card_and_wait(self, chat_id: int, text: str, keyboard) -> None:
        message_id = self.telegram.send_buttons(chat_id, text, keyboard)
        if message_id is not None:
            self._wait_for_taps(chat_id, message_id)

    def _wait_for_taps(self, chat_id: int, message_id: int) -> None:
        for data in self.telegram.wait_for_callback(chat_id, message_id, self.TAP_WAIT_S):
            if self._handle_tap(chat_id, message_id, data):
                break

    def _handle_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        """Route a button tap by its prefix: rd: re-drills, rr: reading, sr: /sort, pl: places, dn:/tg: todos.
        True when the card is finished."""
        if data.startswith("rd:"):
            return self._handle_drill_tap(chat_id, message_id, data)
        if data.startswith("rr:"):
            return self._handle_reading_tap(chat_id, message_id, data)
        if data.startswith("sr:"):
            return self._handle_sort_tap(chat_id, message_id, data)
        if data.startswith("pl:"):
            return self._handle_place_tap(chat_id, message_id, data)
        return self._handle_todo_tap(chat_id, message_id, data)

    def _handle_todo_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        """Apply one tap and redraw its card. True when that card is finished."""
        from datetime import date, datetime
        if data.startswith("dn:"):
            code, k = data[3], data[4:]
            text = next((t for t in todos.open_items(self.vault_writer.read_tracker(code)) if todos.key(t) == k), None)
            self.telegram.edit_message(chat_id, message_id, self._tick(code, text) if text else "That todo is already gone.")
            return True
        if not data.startswith("tg:"):
            return False
        try:
            _, act, pos, ck = data.split(":", 3)
            pos, code, k = int(pos), ck[0], ck[1:]
        except ValueError:
            return False
        if act == "D":
            card = self._triage_card(pos, deadline_menu=True)
        else:
            if act in ("k", "b"):
                pos += act == "k"
            else:
                moved = self.vault_writer.edit_tracker(code, lambda c: todos.remove(c, k)) if act != "x" else \
                    self.vault_writer.edit_tracker(code, lambda c: todos.tick(c, k, date.today()))
                if moved and act == "w":
                    monday = todos.target_monday(date.today())
                    self.vault_writer.edit_tracker("w", lambda c: (todos.add_to_week(c, moved, monday), None))
                elif moved and act == "s":
                    self.vault_writer.edit_tracker("s", lambda c: (todos.add_someday(c, moved), None))
                elif moved and act.startswith("d"):
                    self.vault_writer.append_to_deadlines(moved, datetime.strptime(act[1:], "%Y%m%d").date())
            card = self._triage_card(pos)
        if not card:
            monday = todos.target_monday(date.today())
            n = len(todos.week_items(self.vault_writer.read_tracker("w"), monday))
            self.telegram.edit_message(chat_id, message_id,
                                       f"Triage done. This Week has {n}/{todos.WEEK_MAX}. `/week` to see it.", [])
            return True
        self.telegram.edit_message(chat_id, message_id, *card)
        return False

    def _maybe_weekly_triage(self) -> None:
        """Sunday from 18:00, or Monday if the laptop was off: start triage once for the coming week."""
        from datetime import datetime
        now = datetime.now()
        if not ((now.weekday() == 6 and now.hour >= 18) or now.weekday() == 0):
            return
        week = todos.target_monday(now.date()).isoformat()
        if self.telegram.get_flag("triage_week") == week or not self.config.telegram.allowed_chat_ids:
            return
        self.telegram.set_flag("triage_week", week)  # before sending: a crash must not re-send every 5 min
        self._start_triage(self.config.telegram.allowed_chat_ids[0])

    # ── Digests (Nordorn CLAUDE.md "Personal Tracking") ───────────────────────

    def _digest_agent(self):
        from .agents.digest_agent import DigestAgent
        return DigestAgent(provider=self.config.ai.provider, api_key=self.config.ai.api_key,
                           model=self.config.ai.model, max_tokens=4096)

    def _write_digest(self, inputs: "digest.DigestInputs", write: bool = True):
        """(path, highlights, reason). path is None when nothing was written; reason is then
        "exists", "empty" (no LLM call made), "failed" (the model call or its JSON failed),
        or "preview" (write=False: drafted, shown, not saved)."""
        if self.vault_writer.digest_path(inputs.label).exists():
            return None, [], "exists"  # checked before the LLM call too: no paying for a draft we'd discard
        if inputs.is_empty():
            return None, [], "empty"
        draft = self._digest_agent().draft(digest.build_prompt(inputs))
        if draft is None:
            return None, [], "failed"
        sections, dropped = digest.filter_cited(draft, inputs.citable())
        if not write:
            return None, digest.highlights(sections), "preview"
        prior = digest.prior_label(inputs)
        prior = prior if self.vault_writer.digest_path(prior).exists() else None
        path = self.vault_writer.write_digest(inputs.label, digest.render(inputs, sections, dropped, prior))
        return path, digest.highlights(sections), "" if path else "exists"

    @staticmethod
    def _digest_written(kind: str, path, highlights: list[str]) -> str:
        lines = [f"{kind} digest written: {_md(path.name)}"]
        lines += [f"• {_md(digest.plain(h))}" for h in highlights[:3]]
        return "\n".join(lines)

    def _gather_week(self, monday, until=None):
        return digest.gather_week(self.config.vault_path, monday,
                                  self.config.vault_writer.daily_notes_folder, until=until)

    def _process_digest(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/digest → this ISO week so far. Saved only on Sunday: digests are never overwritten, so a
        mid-week save would stop Sunday's full-week digest from ever being written. Before then it's a preview."""
        from datetime import date
        today = date.today()
        inputs = self._gather_week(digest.week_monday(today), until=today)
        path, highlights, reason = self._write_digest(inputs, write=today.weekday() == 6)
        if path:
            return ProcessingResult(url=None, success=True, message=self._digest_written("Weekly", path, highlights))
        if reason == "preview":
            lines = [f"*{inputs.label} so far* (preview, not saved: Sunday's digest will be)"]
            lines += [f"• {_md(digest.plain(h))}" for h in highlights[:3]] or ["• nothing with a source to cite yet"]
            return ProcessingResult(url=None, success=True, message="\n".join(lines))
        text = {
            "exists": f"Digest {inputs.label} already exists. Not overwriting it.",
            "empty": f"Nothing to digest for {inputs.label} yet: no daily-note lines or new sources.",
        }.get(reason)
        if text:
            return ProcessingResult(url=None, success=True, message=text)
        return ProcessingResult(url=None, success=False, error=f"digest {inputs.label}: the model call failed")

    def _maybe_weekly_digest(self) -> None:
        """Sunday from 18:00, or Monday if the laptop was off: digest the week once."""
        from datetime import datetime
        monday = digest.scheduled_week(datetime.now())
        if monday is None or not self.config.telegram.allowed_chat_ids:
            return
        label = digest.week_label(monday)
        if self.telegram.get_flag("digest_week") == label:
            return
        self.telegram.set_flag("digest_week", label)  # before acting: a crash must not re-run every 5 min
        path, highlights, reason = self._write_digest(self._gather_week(monday))
        chat = self.config.telegram.allowed_chat_ids[0]
        if path:
            self.telegram.send_notification(chat, self._digest_written("Weekly", path, highlights))
        elif reason == "failed":
            self.telegram.send_notification(chat, f"Weekly digest {label} failed (model call). It won't retry on its own.")

    def _maybe_monthly_digest(self) -> None:
        """First run on or after the 1st: synthesise the prior month's weeklies once. None → silent skip."""
        from datetime import date
        year, month = digest.prior_month(date.today())
        label = digest.month_label(year, month)
        if self.telegram.get_flag("digest_month") == label or not self.config.telegram.allowed_chat_ids:
            return
        self.telegram.set_flag("digest_month", label)
        inputs = digest.gather_month(self.config.vault_path, year, month)
        if inputs.is_empty():
            return
        path, highlights, reason = self._write_digest(inputs)
        chat = self.config.telegram.allowed_chat_ids[0]
        if path:
            self.telegram.send_notification(chat, self._digest_written("Monthly", path, highlights))
        elif reason == "failed":
            self.telegram.send_notification(chat, f"Monthly digest {label} failed (model call). It won't retry on its own.")

    # ── Re-drills: /drill ──────────────────────────────────────────────────────
    # Stateless like triage. Buttons carry "rd:a:<key>" (show answer) or "rd:g:<key>:<m|u|s>"
    # (grade). Each grade is written to today's results lesson note at once, which drops the
    # item out of the due list by the skip rules, so the next card is just the first item due.
    REDRILL_CACHE = Path(".cache/redrill")
    _GRADE_NOTE = {redrill.MISSED: "Missed, back {d}", redrill.UNSURE: "Unsure, back {d}",
                   redrill.SURE: "Retired"}

    def _drill_due(self) -> list:
        from datetime import date
        lessons, quiz = self.vault_writer.read_redrill_sources()
        return redrill.collect(lessons, quiz, date.today())

    def _drill_card(self, item, due: list, answer: bool = False, note: str = ""):
        from datetime import date
        today = date.today()
        done = sum(redrill.tally(self.vault_writer.read_redrill_results(today), today))
        qa = redrill.cached_qa(item, getattr(self, "redrill_agent", None), self.REDRILL_CACHE)
        text = (f"{note}*Re-drill* {done + 1}/{done + len(due)} · {_md(item.topic)}\n\n"
                f"{_md(qa['question'])}")
        if not answer:
            return text, [[{"text": "Show answer", "callback_data": f"rd:a:{item.key}"}]]
        g = lambda label, grade: {"text": label, "callback_data": f"rd:g:{item.key}:{grade}"}
        return (text + f"\n\n*Answer:* {_md(qa['answer'])}",
                [[g("\u2717 Missed", redrill.MISSED)],
                 [g("\u2713 Unsure (1\u20132)", redrill.UNSURE), g("\u2713 Sure (3\u20134)", redrill.SURE)]])

    def _drill_next(self, due: list, note: str = ""):
        """(text, keyboard) for the first due item; (done text, []) when none are left."""
        from datetime import date
        if due:
            return self._drill_card(due[0], due, note=note)
        today = date.today()
        m, u, r = redrill.tally(self.vault_writer.read_redrill_results(today), today)
        if not m + u + r:
            return "Nothing due to re-drill.", []
        return f"{note}Re-drill done: {m} missed, {u} unsure, {r} retired.", []

    def _process_drill(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        text, keyboard = self._drill_next(self._drill_due())
        if keyboard:
            self._send_card_and_wait(message.chat_id, text, keyboard)
        else:
            self.telegram.send_notification(message.chat_id, text)
        return ProcessingResult(url=None, success=True)

    def _handle_drill_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        """Apply one re-drill tap and redraw its card. True when the drill is finished."""
        from datetime import date
        parts = data.split(":")
        if len(parts) < 3:
            return False
        act, k = parts[1], parts[2]
        due = self._drill_due()
        item = next((it for it in due if it.key == k), None)
        if item is None:  # already graded (a double or stale tap): carry on with what's due
            card = self._drill_next(due)
        elif act == "a":
            card = self._drill_card(item, due, answer=True)
        elif act == "g" and len(parts) == 4 and parts[3] in self._GRADE_NOTE:
            today = date.today()
            self.vault_writer.append_redrill_result(item, parts[3], today)
            back = redrill.new_due(parts[3], today) or redrill.check_back(item, today)
            label = self._GRADE_NOTE[parts[3]] if parts[3] != redrill.SURE else \
                ("Retired, check {d}" if back else "Retired for good")
            note = "_" + label.format(d=f"{back:%a %-d %b}" if back else "") + "_\n\n"
            card = self._drill_next(self._drill_due(), note=note)
        else:
            return False
        self.telegram.edit_message(chat_id, message_id, *card)
        return not card[1]

    # ── Daily reading digest ───────────────────────────────────────────────────

    def _maybe_reading_digest(self, now=None) -> None:
        """From 08:00, once a day: the morning page."""
        from datetime import datetime
        now = now or datetime.now()
        if now.hour < 8 or not self.config.telegram.allowed_chat_ids:
            return
        today = now.date()
        if self.telegram.get_flag("reading_digest") == today.isoformat():
            return
        self.telegram.set_flag("reading_digest", today.isoformat())  # before sending: a crash must not re-send every 5 min
        self._send_today(self.config.telegram.allowed_chat_ids[0], today)

    def _process_today(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        from datetime import date
        self._send_today(message.chat_id, date.today())
        return ProcessingResult(url=None, success=True)

    def _send_today(self, chat_id: int, today) -> None:
        """Send the morning page and write it to the vault. Asking again the same day repeats it."""
        vault = self.vault_writer.vault_path
        day = self.telegram.get_flag("today") or {}
        if day.get("date") != today.isoformat():
            day = self._gather_today(today)
            self.telegram.set_flag("today", day)
        board = vault / morning.BOARD
        sections = [tuple(s) for s in day["words"]] + [s for s in (
            morning.to_update(self.vault_writer.read_tracker("d"),
                              board.read_text(encoding="utf-8") if board.exists() else "", today),
            morning.revisit(vault, today),
        ) if s]
        if sections:
            text = f"*{today:%A} {today.day} {today:%B}*\n\n" + "\n\n".join(
                f"*{title}*\n" + _md(re.sub(r"\[\[(.+?)\]\]", r"\1", "\n".join(lines))) for title, lines in sections)
            if day["answer"]:
                self.telegram.send_buttons(chat_id, text, [[{"text": "Show answer", "callback_data": f"rr:{day['date']}:a"}]])
            else:
                self.telegram.send_notification(chat_id, text)
        if day["answer"]:
            sections.append(("Answer", ["> [!question]- Show", f"> {day['answer']}"]))
        due = self._drill_due() if not day["answer"] else []
        if due:
            item = reading.rotate(due, 1, today)[0]
            self.telegram.send_buttons(chat_id, *self._drill_card(item, [item]))  # not the backlog total
            question = redrill.cached_qa(item, self.redrill_agent, self.REDRILL_CACHE)["question"]
            sections.append(("Question", [question, "Answer it on your phone with `/drill`."]))
        self._send_reading(chat_id, today, day)
        sections.append(("Reading", [
            *(f"- [[{p['stem']}]]" for p in day["picks"]), *(f"- Book: {b}" for b in day["books"]),
            *(f"- Suggested: {reading.rec_line(r)}. {r['why']}" for r in day["recs"]),
            "", "Everything still to sort: [[Sort.base|Sort]], or `/sort` on your phone."]))
        self.vault_writer.write_today(morning.page(sections, today))

    def _gather_today(self, today) -> dict:
        """What is fetched or generated once a day, so /today repeats the same page."""
        vault = self.vault_writer.vault_path
        saved = reading.saved_items(vault)
        tbr = vault / reading.TBR
        unread, finished = reading.books(tbr.read_text(encoding="utf-8") if tbr.exists() else "")
        recs = []
        try:
            draft = self._digest_agent().draft(reading.build_prompt(finished, unread, saved))
            recs = reading.clean_recs(draft, unread + finished + [s.title for s in saved])
        except Exception:
            logger.exception("Reading recommendations failed")  # the picks still go out
        words = [morning.poem(today), morning.quote(today)]
        # Weekdays ask a due re-drill, a question from the user's own lessons; otherwise it's trivia.
        quiz = morning.trivia(today) if today.weekday() >= 5 or not self._drill_due() else None
        if quiz:
            words.append(quiz[0])
        return {"date": today.isoformat(), "words": [w for w in words if w], "answer": quiz[1] if quiz else "",
                "picks": [{"stem": s.path.stem, "title": s.title, "kind": s.kind, "url": s.url}
                          for s in reading.rotate(saved, reading.SAVED_PICKS, today)],
                "books": [b.strip("* ") for b in reading.rotate(unread, 1, today)], "recs": recs}

    def _send_reading(self, chat_id: int, today, day: dict) -> None:
        lines = [f"*Reading for {today:%a %d %b}*"]
        if day["picks"] or day["books"]:
            lines += ["", "_From your queue_"]
        for p in day["picks"]:
            lines.append(f"\u2022 {_md(p['title'])} \u00b7 {p['kind']}" + (f"\n  {_md(p['url'])}" if p["url"] else ""))
        lines += [f"\u2022 Book: {_md(b)}" for b in day["books"]]
        if day["recs"]:
            lines += ["", "_For you_ (suggested by the model from your lists, not checked)"]
            lines += [f"{i}. *{_md(r['title'])}*" + (f" \u2014 {_md(r['author'])}" if r["author"] else "")
                      + f": {_md(r['why'])}" for i, r in enumerate(day["recs"], 1)]
        if len(lines) == 1:
            return  # nothing saved, no books, no recs
        lines += ["", "`/sort` to go through what you've captured"]
        self.telegram.send_buttons(chat_id, "\n".join(lines), self._reading_keyboard(day))

    @staticmethod
    def _reading_keyboard(day: dict) -> list[list[dict]]:
        b = lambda label, act: [{"text": label, "callback_data": f"rr:{day['date']}:{act}"}]
        return ([b(f"\u2705 Done: {p['title'][:40]}", f"p{i}") for i, p in enumerate(day["picks"]) if not p.get("done")]
                + [b(f"+ To Be Read: {r['title'][:40]}", str(i)) for i, r in enumerate(day["recs"]) if not r.get("added")])

    def _handle_reading_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        """A tap on the morning page: show the answer, mark a pick done, or keep a recommendation."""
        _, date_, act = (data.split(":") + ["", ""])[:3]
        day = self.telegram.get_flag("today") or {}
        items = day.get("picks" if act.startswith("p") else "recs", [])
        index = act.removeprefix("p")
        if day.get("date") != date_ or not (act == "a" or index.isdigit() and int(index) < len(items)):
            self.telegram.send_notification(chat_id, "That button is from an older morning page.")
            return True
        if act == "a":
            self.telegram.send_notification(chat_id, f"Answer: {_md(day['answer'])}")
            return True
        item = items[int(index)]
        if act.startswith("p") and not item.get("done"):
            item["done"] = True
            for s in reading.saved_items(self.vault_writer.vault_path):
                if s.path.stem == item["stem"]:
                    self.vault_writer.set_status(s.path, "#Done")
        elif not act.startswith("p") and not item.get("added"):
            item["added"] = True
            self.vault_writer.append_to_read(reading.rec_line(item))
            self.telegram.send_notification(chat_id, f"Added to To Be Read: {_md(reading.rec_line(item))}")
        self.telegram.set_flag("today", day)
        self.telegram.edit_message_reply_markup(chat_id, message_id, self._reading_keyboard(day))
        return True

    # ── Places: a reel names five bars, you tap the ones you'd go to ────────────

    OFFERS_KEPT = 20  # messages whose place buttons still work

    def _offer_places(self, chat_id: int, found: list[places.Place], note: str | None) -> None:
        offers = self.telegram.get_flag("place_offers") or []
        offer = {"id": offers[-1]["id"] + 1 if offers else 1, "note": note, "places": [asdict(p) for p in found]}
        self.telegram.set_flag("place_offers", [*offers, offer][-self.OFFERS_KEPT:])
        names = [f"\u2022 *{_md(p.venue)}*" + (f", {_md(p.area)}" if p.area else "") for p in found]
        text = "\n".join(name + (f": {_md(p.why)}" if p.why else "") for name, p in zip(names, found, strict=True))
        if len(text) > 4000:  # Telegram refuses a message over 4096 characters, buttons and all
            text = "\n".join(names)
        self.telegram.send_buttons(chat_id, "Want to go?\n" + text, self._places_keyboard(offer))

    @staticmethod
    def _places_keyboard(offer: dict) -> list[list[dict]]:
        return [[{"text": f"+ {p['venue'][:40]}", "callback_data": f"pl:{offer['id']}:{i}"}]
                for i, p in enumerate(offer["places"]) if not p.get("saved")]

    def _handle_place_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        _, offer_id, index = data.split(":")
        offers = self.telegram.get_flag("place_offers") or []
        offer = next((o for o in offers if str(o["id"]) == offer_id), None)
        if offer is None:
            self.telegram.send_notification(chat_id, "That button is too old. Add it with `/place <name>, <area>`.")
            return True
        row = offer["places"][int(index)]
        if not row.get("saved"):
            self.telegram.send_notification(chat_id, self._save_place(places.Place(**row), offer["note"]))
            row["saved"] = True
            self.telegram.set_flag("place_offers", offers)
        self.telegram.edit_message_reply_markup(chat_id, message_id, self._places_keyboard(offer))
        return True

    def _save_place(self, place: places.Place, note: str | None = None) -> str:
        """Pin it and write its note. The reply says where the pin landed, so a wrong one shows."""
        places.pin(place, self.config.places, places.Http(".cache/places/http"))
        path = self.vault_writer.ensure_place_note(place, referenced_by=note)
        if not place.point:
            return f"\U0001f4cd Saved *{_md(path.stem)}* without a pin: {_md(place.note)}."
        check = f"\n{place.ambiguous} places share this name, so check the pin." if place.ambiguous else ""
        return f"\U0001f4cd Saved *{_md(path.stem)}*\n{_md(place.found_as)}{check}"

    def _classify_place(self, item: dict) -> places.Place:
        from .agents.place_classifier import PlaceClassifierAgent
        classifier = PlaceClassifierAgent(provider=self.config.ai.provider, api_key=self.config.ai.api_key,
                                          model=self.config.ai.model, max_tokens=2048)
        return places.classify([item], classifier, Path(".cache/places"))[0]

    def _process_place(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/place Jazu, Deptford: never too loud to talk → 02 Sources/Places/Jazu.md"""
        if not cmd.text:
            return ProcessingResult(url=None, success=True, message="Which place? `/place <name>, <area>`")
        place = self._classify_place({"text": cmd.text})
        if place.category == "unsorted":
            return ProcessingResult(url=None, success=False, error="couldn't read that just now")
        if not place.venue:
            return ProcessingResult(url=None, success=True, message="I couldn't tell which place that is. Try `/place <name>, <area>`")
        return ProcessingResult(url=None, success=True, message=self._save_place(place))

    # ── /sort: captured links still marked #Inbox ──────────────────────────────
    # Stateless like triage: a button is "sr:<act>:<pos>:<keys>", 8 characters per note.

    SORT_BATCH = 6  # as many keys as Telegram's 64-byte button data holds
    SUGGESTED = {"act": "act on it", "watch": "watch or read it"}

    def _process_sort(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        card = self._sort_card(0)
        if card:
            self._send_card_and_wait(message.chat_id, *card)
            return ProcessingResult(url=None, success=True)
        return ProcessingResult(url=None, success=True, message="Nothing to sort.")

    def _sort_card(self, pos: int):
        """(text, keyboard) at pos: one note, or a batch of those suggested as done. None at the end."""
        items = reading.to_sort(self.vault_writer.vault_path)[pos:]
        if not items:
            return None
        b = lambda label, act, *notes: {"text": label, "callback_data": f"sr:{act}:{pos}:{''.join(n.key for n in notes)}"}
        if items[0].suggested == "done":
            batch = items[:self.SORT_BATCH]
            lines = [f"{i}. *{_md(n.path.stem)}*" + (f"\n{_md(n.why)}" if n.why else "") for i, n in enumerate(batch, 1)]
            keep = [b(f"Keep {i}", "l", n) for i, n in enumerate(batch, 1)]
            return ("*Suggested as done*\nKeep any you want to come back to, then mark the rest.\n\n" + "\n\n".join(lines),
                    [keep[:3], keep[3:], [b("\u2705 Mark these done", "x", *batch), b("\u23ed Skip", "k", *batch)]])
        n = items[0]
        text = f"*{_md(n.path.stem)}*\n\n{_show(n.summary, 500)}"
        if n.suggested:
            text += f"\n\n*Suggested:* {self.SUGGESTED[n.suggested]}" + (f". {_md(n.why)}" if n.why else "")
        return (text + (f"\n\n{_md(n.url)}" if n.url else ""),
                [[b("\U0001f4cc To do", "t", n), b("\U0001f4d6 Later", "l", n)],
                 [b("\u2705 Done", "x", n), b("\u23ed Skip", "k", n)]])

    def _handle_sort_tap(self, chat_id: int, message_id: int, data: str) -> bool:
        """Apply one tap and redraw the card. True when there is nothing left."""
        try:
            _, act, pos, keys = data.split(":")
            pos, keys = int(pos), [keys[i:i + 8] for i in range(0, len(keys), 8)]
        except ValueError:
            return False
        if act == "k":
            pos += len(keys)
        else:
            for n in reading.to_sort(self.vault_writer.vault_path):
                if n.key not in keys:
                    continue  # including one already sorted by an earlier tap
                if act == "t":
                    self.vault_writer.append_to_inbox(f"{n.why or 'Follow up'} [[{n.path.stem}]]")
                self.vault_writer.set_status(n.path, "#ToRead" if act == "l" else "#Done")
        card = self._sort_card(pos)
        self.telegram.edit_message(chat_id, message_id, *(card or ("That's everything. `/sort` shows any you skipped.", [])))
        return card is None

    def _maybe_redrill_nudge(self, now=None) -> None:
        """From 19:00, once a day, if anything is due: one message pointing at /drill."""
        from datetime import datetime
        now = now or datetime.now()
        if now.hour < 19 or not self.config.telegram.allowed_chat_ids:
            return
        today = now.date().isoformat()
        if self.telegram.get_flag("redrill_nudge") == today:
            return
        n = len(self._drill_due())
        lessons, _ = self.vault_writer.read_redrill_sources()
        missing = redrill.unwritten(lessons, self.vault_writer.read_base_notes(), now.date())
        if not n and not missing:
            return
        self.telegram.set_flag("redrill_nudge", today)  # before sending: a crash must not re-send every 5 min
        lines = [f"{n} re-drill{'s' if n != 1 else ''} due \u2014 /drill"] if n else []
        if missing:  # the Base Note gate: the close step most often skipped
            lines.append("No Base Note yet: " + ", ".join(f"{stem} ({age} d)" for stem, age in missing))
        self.telegram.send_notification(self.config.telegram.allowed_chat_ids[0], "\n".join(lines))

    # ── /teach relay ───────────────────────────────────────────────────────────

    def _deliver_teach_replies(self, items: list[dict]) -> int:
        status = self.teach_relay.status()
        if not items or not status:
            return 0
        texts = messages_for_phone(items)
        for text in texts:
            self.telegram.send_plain(status["chat_id"], text)
        return len(texts)

    def _relay_to_claude(self, chat_id: int, text: str) -> ProcessingResult:
        """Type text into the Claude pane, then send its reply back (or say it's still coming)."""
        try:
            self.teach_relay.send(text)
        except RelayError as e:
            return ProcessingResult(url=None, success=False, error=f"couldn't reach Claude: {e}")
        if not self._deliver_teach_replies(self.teach_relay.wait()):
            self.telegram.send_plain(chat_id, "Claude is still working. Its reply comes on the next run; "
                                              "/teach screen shows the terminal.")
        return ProcessingResult(url=None, success=True)

    def _process_teach(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
        """/teach <topic> starts a lesson in the Claude tmux window and relays this chat to it;
        /teach stop ends the relay (Claude keeps running); /teach screen shows the terminal."""
        arg = cmd.text.strip()
        status = self.teach_relay.status()
        if not arg:
            if status:
                return ProcessingResult(url=None, success=True, message=(
                    f"Relaying to Claude: _{_md(status.get('topic') or '')}_. Plain messages and voice "
                    "notes go to the lesson; `/teach stop` ends it."))
            return ProcessingResult(url=None, success=True, message=(
                "`/teach <topic>` starts a lesson with Claude (also `/teach redrill`, "
                "`/teach pattern <name>`). Your messages go to it until `/teach stop`."))
        if arg.lower() in {"stop", "off", "end"}:
            self.teach_relay.stop()
            return ProcessingResult(url=None, success=True, message=(
                "Relay off. Messages go to the vault again; the Claude session stays open in tmux."))
        if arg.lower() == "screen":
            try:
                screen = self.teach_relay.screen()
            except RelayError as e:
                return ProcessingResult(url=None, success=False, error=str(e))
            self.telegram.send_plain(message.chat_id, screen or "(empty screen)")
            return ProcessingResult(url=None, success=True)
        try:
            self.teach_relay.start(message.chat_id, arg)
        except RelayError as e:
            return ProcessingResult(url=None, success=False, error=f"couldn't start Claude: {e}")
        self.telegram.send_plain(message.chat_id, f"Started /teach {arg}. Plain messages and voice notes now "
                                                  "go to the lesson until /teach stop.")
        if not self._deliver_teach_replies(self.teach_relay.wait()):
            self.telegram.send_plain(message.chat_id, "Claude is still starting up. Its first question comes "
                                                      "on the next run; /teach screen shows the terminal.")
        return ProcessingResult(url=None, success=True)

    # ── Main entry points ──────────────────────────────────────────────────────

    _HANDLERS = {
        "help": "_process_help",
        "search": "_process_search",
        "status": "_process_status",
        "done": "_process_done",
        "week": "_process_week",
        "triage": "_process_triage",
        "sort": "_process_sort",
        "today": "_process_today",
        "digest": "_process_digest",
        "drill": "_process_drill",
        "teach": "_process_teach",
        "url": "_process_url",
        "todo_inbox": "_process_todo_inbox",
        "todo_deadline": "_process_todo_deadline",
        "someday": "_process_someday",
        "read": "_process_read",
        "readsum": "_process_readsum",
        "watch": "_process_watch",
        "place": "_process_place",
        "fleeting_note": "_process_fleeting_note",
        "daily_note": "_process_daily_note",
        "daily_task": "_process_daily_task",
        "project_todo": "_process_project_todo",
        "project_note": "_process_project_note",
        "event": "_process_event",
        "channel_crawl": "_process_channel_crawl",
        "backfill": "_process_backfill",
        "question": "_process_question",
        "inbox": "_process_inbox",
        "ai": "_process_ai",
    }

    def process_url(self, url: str, user_notes: str | None = None) -> ProcessingResult:
        """Process a single URL directly (for --test mode)."""
        cmd = ParsedCommand(command_type="url", text=url, url=url, user_notes=user_notes)
        stub = TelegramMessage(update_id=0, message_id=0, chat_id=0, text=url, date=0)
        return self._process_url(cmd, stub)

    def process_message(self, message: TelegramMessage) -> ProcessingResult:
        """Route a Telegram message to the correct handler."""
        if message.callback_data is not None:
            # A button tapped after its run stopped waiting. Buttons carry their whole action.
            finished = self._handle_tap(message.chat_id, message.message_id, message.callback_data)
            if not finished and message.callback_data.startswith("rd:"):
                # A drill is a back-and-forth: listen for the next tap rather than make every
                # answer wait for the next cron run.
                self._wait_for_taps(message.chat_id, message.message_id)
            return ProcessingResult(url=None, success=True)
        if message.image_file_id:
            logger.info("Routing image → screenshot")
            result = self._process_screenshot(message)
        elif message.audio_file_id:
            logger.info("Routing audio → voice")
            result = self._process_voice(message)
        elif (message.text and not message.text.lstrip().startswith("/")
              and self.teach_relay.is_active_for(message.chat_id)):
            logger.info("Routing text → teach relay")
            result = self._relay_to_claude(message.chat_id, message.text)
        else:
            cmd = parse_message(message.text, message.reply_to_text)
            logger.info(f"Routing '{message.text[:60]}' → {cmd.command_type}")

            if cmd.command_type == "url" and self.config.telegram.send_notifications:
                self.telegram.send_processing_started(message.chat_id, cmd.url)

            handler_name = self._HANDLERS.get(cmd.command_type, "_process_inbox")
            handler = getattr(self, handler_name)
            result = handler(cmd, message)

        if self.config.telegram.send_notifications:
            if result.success:
                if result.title:
                    self.telegram.send_success(message.chat_id, _md(result.title), result.folder or "")
                if result.message:
                    self.telegram.send_notification(message.chat_id, result.message)
            else:
                retrying = message.attempts + 1 < MAX_ATTEMPTS
                error = _md(result.error or "Unknown error") + ("\n_Will retry next run._" if retrying else "")
                self.telegram.send_error(message.chat_id, _md(message.text[:100]), error)
        if result.places:
            self._offer_places(message.chat_id, result.places, result.note)

        return result

    def _process_screenshot(self, message: TelegramMessage) -> ProcessingResult:
        """A screenshot sent to the bot: read it, keep it for the places map, say what it was."""
        from datetime import date

        from .places import LOCAL, add_to_inbox
        from .scrapers.screenshot import ScreenshotReader

        try:
            image = self.telegram.download_file(message.image_file_id)
            seen = ScreenshotReader(self.config.ai.gemini_api_key, self.config.ai.gemini_model).read(
                image, message.image_mime)
        except Exception as e:
            return ProcessingResult(url=None, success=False, error=f"couldn't read the screenshot: {e}")
        if not seen and not message.text.strip():
            return ProcessingResult(url=None, success=False, error="nothing readable in that image")

        item = {"text": "\n".join(x for x in (message.text.strip(), seen) if x),
                "source": "Screenshot", "saved": date.today().isoformat()}
        add_to_inbox(item)  # kept before classifying: a classifier failure must not lose it

        place = self._classify_place(item)
        return ProcessingResult(url=None, success=True, message=_screenshot_reply(place, LOCAL),
                                places=[place] if place.category in LOCAL and place.venue else [])

    def _process_voice(self, message: TelegramMessage) -> ProcessingResult:
        """A voice note: transcribe it, then handle it as if typed. A spoken leading "todo"
        means /todo; anything else is plain text. Lines are marked 🎙 so they read as spoken."""
        from .scrapers.voice import VoiceTranscriber

        try:
            audio = self.telegram.download_file(message.audio_file_id)
            transcript = VoiceTranscriber(self.config.ai.gemini_api_key, self.config.ai.gemini_model).transcribe(
                audio, message.audio_mime)
        except Exception as e:  # file_ids stay valid, so the retry queue can try again
            return ProcessingResult(url=None, success=False, error=f"couldn't transcribe the voice note: {e}")
        transcript = " ".join(transcript.split())  # one daily-note line, whatever Gemini's line breaks
        if not transcript:
            return ProcessingResult(url=None, success=False, error="no speech in that voice note")

        if self.teach_relay.is_active_for(message.chat_id):  # an answer spoken to the lesson
            return self._relay_to_claude(message.chat_id, transcript)

        todo = re.match(r"to[\s-]?do\b[\s.,:;!-]*(\S.*)", transcript, re.IGNORECASE)
        if todo:
            cmd = parse_message(f"/todo 🎙 {todo.group(1)}")
        else:
            cmd = parse_message(f"🎙 {transcript}", message.reply_to_text)
        result = getattr(self, self._HANDLERS.get(cmd.command_type, "_process_inbox"))(cmd, message)
        if result.success and not result.title:
            clip = transcript if len(transcript) <= 3500 else transcript[:3499] + "…"
            result.message = f"🎙 {'Todo' if todo else 'Logged'}: {_md(clip)}"
        return result

    def _process_ai(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/ai [model:] <pasted answer> → 02 Sources/AI/<auto-title>.md, verbatim, as reference."""
        if not cmd.text:
            return ProcessingResult(url=None, success=True, message="Usage: `/ai [claude:] <pasted answer>`")
        try:
            path = self.vault_writer.create_ai_output_note(cmd.text, cmd.model)
            self.telegram.log_activity("ai")
            return ProcessingResult(url=None, success=True, message=f"Saved AI output: {_md(path.stem)}")
        except Exception as e:
            logger.exception("Error saving AI output")
            return ProcessingResult(url=None, success=False, error=str(e))

    def run(self) -> list[ProcessingResult]:
        """Fetch pending Telegram messages and process them."""
        logger.info("Fetching pending messages from Telegram")
        messages = self.telegram.get_pending_messages()
        try:
            self.telegram.register_commands(BOT_COMMANDS)
        except Exception:
            logger.exception("Registering bot commands failed")  # never let it block message processing
        # Digests before triage: triage blocks waiting for button taps.
        for job, name in ((self._maybe_weekly_digest, "Weekly digest"),
                          (self._maybe_monthly_digest, "Monthly digest")):
            try:
                job()
            except Exception:
                logger.exception(f"{name} failed")  # never let it block message processing
        try:
            self._maybe_weekly_triage()
        except Exception:
            logger.exception("Weekly triage failed")  # never let it block message processing
        try:
            self._maybe_redrill_nudge()
        except Exception:
            logger.exception("Re-drill nudge failed")  # never let it block message processing
        try:
            self._maybe_reading_digest()
        except Exception:
            logger.exception("Reading digest failed")  # never let it block message processing
        try:
            self._deliver_teach_replies(self.teach_relay.take())  # replies that outlasted their wait
        except Exception:
            logger.exception("Delivering teach replies failed")

        results = []
        if not messages:
            logger.info("No pending messages to process")
        else:
            logger.info(f"Found {len(messages)} messages to process")
        for m in messages:
            try:
                result = self.process_message(m)
            except Exception as e:  # one bad message must not lose the rest of the batch
                logger.exception(f"Processing crashed for '{m.text[:60]}'")
                result = ProcessingResult(url=None, success=False, error=str(e))
            if not result.success and m.attempts + 1 < MAX_ATTEMPTS:
                # last_update_id is already past it, so Telegram won't resend: keep it ourselves.
                self.telegram.requeue(m)
            results.append(result)

        if results:
            successful = sum(1 for r in results if r.success)
            logger.info(f"Processed {len(results)}: {successful} ok, {len(results) - successful} failed")
        try:
            self._retry_summaries()
        except Exception:
            logger.exception("Retrying summaries failed")
        try:  # last: it can take minutes, and messages shouldn't wait for it
            self._maybe_watch_later()
        except Exception:
            logger.exception("Watch Later crawl failed")
        return results



# A failed message is retried on later runs up to this many tries in total, then dropped.
MAX_ATTEMPTS = 3


def _this_hour() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H")


def _show(text: str, limit: int = 300) -> str:
    """A todo for a Telegram card: vault bold/code marks dropped (they'd show as literal *), clipped."""
    text = re.sub(r"\*\*|`", "", text or "")
    return _md(text if len(text) <= limit else text[: limit - 1] + "\u2026")


def _md(text: str) -> str:
    """Escape Telegram legacy-Markdown specials so a venue called "Bob_s" cannot break the reply."""
    return re.sub(r"([_*`\[])", r"\\\1", text or "")


def _screenshot_reply(place, local) -> str:
    why = f" — _{_md(place.why)}_" if place.why else ""
    if place.category in local and place.venue:
        return f"📍 That's *{_md(place.venue)}* ({place.category}){why}."
    if place.category in local:
        return (f"📍 Saved as {place.category}{why}, but I couldn't read *which* place — "
                "it'll be on the unplaced list with the reason.")
    if place.category == "travel":
        return f"✈️ Saved to travel: {_md(place.area or 'somewhere')}{why}."
    if place.category == "other":
        return "Kept, but it doesn't look like a place, so it won't be on the map."
    return "Kept — couldn't classify it just now; the next map build will retry."
