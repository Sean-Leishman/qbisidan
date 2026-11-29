"""Main processing orchestrator."""
import logging
import re
import time
from dataclasses import dataclass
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
from .scrapers import ChannelEnumerator, InstagramScraper, WebpageScraper, YouTubeScraper
from .scrapers.channel import StaleCookiesError
from .scrapers.instagram_export import ExportNotFoundError, load_instagram_export
from .search import VaultSearch, format_search_results
from .summarizer import Summarizer
from . import digest, redrill, todos
from .teach_relay import RelayError, TeachRelay, messages_for_phone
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
        tr = config.teach_relay
        self.teach_relay = TeachRelay(
            config.vault_path, tmux_target=tr.tmux_target, tmux_socket=tr.tmux_socket,
            claude_command=tr.claude_command,
            startup_seconds=tr.startup_seconds, reply_timeout_seconds=tr.reply_timeout_seconds,
            quiet_seconds=tr.quiet_seconds,
        )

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
        "`/digest` — this week's digest (also every Sunday 18:00, monthly on the 1st)\n"
        "`/drill` — re-drill due lesson gaps (nudge from 19:00 when any are due)\n"
        "`/teach <topic>` — a lesson with Claude; your messages go to it until `/teach stop`\n"
        "`/teach screen` — the bottom of Claude's terminal (answer a prompt with its number)\n"
        "`/note <text>` — new Fleeting Note\n"
        "`/note <url>` — raw link, no AI\n"
        "`/ai [claude:|chatgpt:] <pasted answer>` — 02 Sources/AI (one message, max 4096 chars)\n"
        "_voice note_ — transcribed, then like text (start with \"todo\" for Inbox)\n\n"
        "*Lists*\n"
        "`/read <title or url>` — To Be Read\n"
        "`/watch <title or url>` — To Be Watched\n\n"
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

    def _ensure_mentioned_sources(self, mentioned: list[dict], referencing_title: str) -> list[str]:
        """Create/update an entity note per book/magazine/paper/podcast the
        summarizer found explicitly named in the content, and return
        pre-resolved wikilinks for the referencing note's own "Mentioned
        sources" line — mirrors the resolved_tags idiom (resolve here, the
        generator only renders).

        Note-ordering: uses `referencing_title` (== scraped.title, known
        before the note is written) as the backlink target rather than the
        note's eventual saved path, so the source note can be written before
        the referencing note exists and no second write to the referencing
        note is needed. This is the same "good enough" bare-title convention
        write_channel_index already relies on elsewhere in this file.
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
                referenced_by=referencing_title,
            )
            resolved.append(self.linker._make_wikilink(path, path.stem))
        return resolved

    def _save_scraped(
        self, scraped, user_notes: str | None, provider: str | None = None
    ) -> ProcessingResult:
        """Summarise pre-scraped content and write the vault note. Shared by URL + crawl paths.

        `provider` overrides the configured AI provider for this one item (crawl
        manifest per-video choice); None uses the config default.
        """
        url = scraped.url
        try:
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
            resolved_sources = self._ensure_mentioned_sources(summary.mentioned_sources, scraped.title)
            folder_override = self._get_folder_for_content(scraped, summary)

            file_path, folder = self.note_generator.save_note(
                scraped, summary, user_notes, related_links, folder_override,
                resolved_tags=resolved_tags,
                resolved_sources=resolved_sources,
            )
            logger.info(f"Created: {file_path}")
            self.telegram.log_activity("note")
            return ProcessingResult(url=url, success=True, title=scraped.title, folder=folder)
        except Exception as e:
            logger.exception(f"Error saving scraped content for {url}")
            return ProcessingResult(url=url, success=False, error=str(e))

    def _process_url(self, cmd: ParsedCommand, message: TelegramMessage) -> ProcessingResult:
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

        return self._save_scraped(scraped, cmd.user_notes)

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

    def _process_read(self, cmd: ParsedCommand, _: TelegramMessage) -> ProcessingResult:
        """/read → 08 Trackers/To Be Read.md"""
        try:
            self.vault_writer.append_to_read(cmd.text)
            self.telegram.log_activity("read")
            return ProcessingResult(url=None, success=True, message=f"Added to To Be Read: {cmd.text}")
        except Exception as e:
            logger.exception("Error processing read")
            return ProcessingResult(url=None, success=False, error=str(e))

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
            # Gemini video understanding, so an item the interest filter would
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

        index_path = self.vault_writer.write_channel_index(
            channel_name=display_name,
            date_from=date_from,
            date_to=date_to,
            topic=topic,
            note_titles=state.created_titles,
            skipped=state.skipped_titles,
        )
        summary = (
            f"Crawl done for {display_name}: {len(state.created_titles)} new, "
            f"{len(state.skipped_titles)} skipped, "
            f"{len(state.filtered_out_ids)} filtered out, "
            f"{len(state.errors)} failed.\nIndex: `{index_path.name}`"
        )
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
        topic = topic or self.config.interests.render()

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
        """Route a button tap by its prefix: rd: re-drills, dn:/tg: todos. True when the card is finished."""
        if data.startswith("rd:"):
            return self._handle_drill_tap(chat_id, message_id, data)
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
        "digest": "_process_digest",
        "drill": "_process_drill",
        "teach": "_process_teach",
        "url": "_process_url",
        "todo_inbox": "_process_todo_inbox",
        "todo_deadline": "_process_todo_deadline",
        "someday": "_process_someday",
        "read": "_process_read",
        "watch": "_process_watch",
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
                elif result.message:
                    self.telegram.send_notification(message.chat_id, result.message)
            else:
                retrying = message.attempts + 1 < MAX_ATTEMPTS
                error = _md(result.error or "Unknown error") + ("\n_Will retry next run._" if retrying else "")
                self.telegram.send_error(message.chat_id, _md(message.text[:100]), error)

        return result

    def _process_screenshot(self, message: TelegramMessage) -> ProcessingResult:
        """A screenshot sent to the bot: read it, keep it for the places map, say what it was."""
        from datetime import date
        from pathlib import Path

        from .agents.place_classifier import PlaceClassifierAgent
        from .places import LOCAL, add_to_inbox, classify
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

        classifier = PlaceClassifierAgent(provider=self.config.ai.provider, api_key=self.config.ai.api_key,
                                          model=self.config.ai.model, max_tokens=2048)
        place = classify([item], classifier, Path(".cache/places"))[0]
        return ProcessingResult(url=None, success=True, message=_screenshot_reply(place, LOCAL))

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
            self._deliver_teach_replies(self.teach_relay.take())  # replies that outlasted their wait
        except Exception:
            logger.exception("Delivering teach replies failed")

        if not messages:
            logger.info("No pending messages to process")
            return []

        logger.info(f"Found {len(messages)} messages to process")
        results = []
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

        successful = sum(1 for r in results if r.success)
        logger.info(f"Processed {len(results)}: {successful} ok, {len(results) - successful} failed")
        return results



# A failed message is retried on later runs up to this many tries in total, then dropped.
MAX_ATTEMPTS = 3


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
        return f"📍 Saved *{_md(place.venue)}* ({place.category}){why}. On the places map next build."
    if place.category in local:
        return (f"📍 Saved as {place.category}{why}, but I couldn't read *which* place — "
                "it'll be on the unplaced list with the reason.")
    if place.category == "travel":
        return f"✈️ Saved to travel: {_md(place.area or 'somewhere')}{why}."
    if place.category == "other":
        return "Kept, but it doesn't look like a place, so it won't be on the map."
    return "Kept — couldn't classify it just now; the next map build will retry."
