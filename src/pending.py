"""Pages saved without a summary because the AI call failed, waiting for a later run to add it."""
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .scrapers.base import ScrapedContent


class PendingSummaries:
    def __init__(self, path: str | Path = "data/pending_summaries.json"):
        self.path = Path(path)

    def load(self) -> list[dict]:
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []

    def save(self, entries: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, default=str), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, note: Path, scraped: ScrapedContent, user_notes: str | None, provider: str | None) -> None:
        self.save(self.load() + [{"note": str(note), "scraped": asdict(scraped),
                                  "user_notes": user_notes, "provider": provider}])


def scraped_from(entry: dict) -> ScrapedContent:
    fields = dict(entry["scraped"])
    if fields["published"]:
        fields["published"] = datetime.fromisoformat(fields["published"])
    return ScrapedContent(**fields)
