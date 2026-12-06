import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from pydantic import BaseModel, TypeAdapter


def normalize_code(code: str) -> str:
    return unicodedata.normalize("NFKC", code).strip().upper()


def normalize_description(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


class ManualInfo(BaseModel):
    id: str
    title: str
    model: str
    version: str
    url: str


class Source(BaseModel):
    title: str
    model: str
    version: str
    page: int
    url: str
    excerpt: str | None = None


class AlarmEntry(BaseModel):
    code: str
    summary: str
    keywords: list[str]
    page: int
    pdf_page: int | None = None
    reference_url: str | None = None
    excerpt: str | None = None


class Manual(ManualInfo):
    alarms: list[AlarmEntry]


class AlarmMatch(BaseModel):
    code: str
    summary: str
    keywords: list[str]
    excerpt: str | None
    source: Source


@dataclass
class Catalog:
    manuals: dict[str, Manual]
    alarms: dict[str, dict[str, AlarmMatch]]

    @classmethod
    def load(cls, path: Path) -> Self:
        manuals = {}
        alarms = {}
        for manual in TypeAdapter(list[Manual]).validate_json(path.read_bytes()):
            if manual.id in manuals:
                raise ValueError(f"重复的手册 ID：{manual.id}")
            manuals[manual.id] = manual
            matches = {}
            for entry in manual.alarms:
                key = normalize_code(entry.code)
                if key in matches:
                    raise ValueError(f"手册 {manual.id} 有重复报警码：{entry.code}")
                source = Source(
                    title=manual.title,
                    model=manual.model,
                    version=manual.version,
                    page=entry.page,
                    url=entry.reference_url or f"{manual.url}#page={entry.pdf_page or entry.page}",
                    excerpt=entry.excerpt,
                )
                matches[key] = AlarmMatch(
                    code=entry.code,
                    summary=entry.summary,
                    keywords=entry.keywords,
                    excerpt=entry.excerpt,
                    source=source,
                )
            alarms[manual.id] = matches
        return cls(manuals, alarms)

    def exact(self, manual_id: str, alarm_code: str) -> AlarmMatch | None:
        return self.alarms[manual_id].get(normalize_code(alarm_code))

    def describe(self, manual_id: str, description: str) -> list[AlarmMatch]:
        code_tokens = set(re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", normalize_code(description)))
        entries = self.alarms[manual_id]
        explicit_matches = [entry for key, entry in entries.items() if key in code_tokens]
        if explicit_matches:
            return explicit_matches[:3]
        if any(code_tokens.intersection(manual_entries) for manual_entries in self.alarms.values()):
            return []

        query = normalize_description(description)
        if len(query) < 2:
            return []
        ranked = []
        for entry in entries.values():
            terms = {normalize_description(keyword) for keyword in entry.keywords}
            matching_terms = {term for term in terms if len(term) >= 2 and term in query}
            # Count one strongest phrase so repeated or overlapping tags do not inflate relevance.
            score = max(map(len, matching_terms), default=0)
            if not score and query in normalize_description(entry.summary):
                score = len(query)
            if score:
                ranked.append((score, entry))
        ranked.sort(key=lambda item: (-item[0], item[1].code))
        return [entry for _, entry in ranked[:3]]
