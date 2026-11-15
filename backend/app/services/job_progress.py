"""Request-scoped live progress for the briefing poll.

The worker sees every URL and fact as it arrives; the UI only sees what we
commit onto the briefing row. A ContextVar reporter lets deep ingest helpers
publish that without threading a callback through every function signature.
"""
from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Iterator, Optional
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.models.briefing import (
    BriefingProgress,
    BriefingProgressArtifact,
    BriefingProgressStage,
    BriefingProgressStats,
    ProgressArtifactKind,
    PROGRESS_STAGE_LABELS,
)
from app.repositories.briefing_repository import BriefingRepository

# Truncation keeps the poll payload readable and cheap to store.
_FACT_MAX = 160
_TITLE_MAX = 80
_QUERY_MAX = 120
# Floor between commits so a busy round does not hammer Postgres; facts force
# a write because that is the meat the user is waiting to see.
_MIN_INTERVAL_S = 0.8

_reporter: ContextVar[Optional["ProgressReporter"]] = ContextVar(
    "briefing_progress_reporter", default=None
)


def _host_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _clip(text: str, limit: int) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _detail_from_artifact(
    artifact: Optional[BriefingProgressArtifact],
    stats: Optional[BriefingProgressStats],
) -> Optional[str]:
    """One readable line so older UIs that only show ``detail`` still get meat."""
    parts: list[str] = []
    if artifact is not None:
        if artifact.kind is ProgressArtifactKind.FACT and artifact.text:
            parts.append(artifact.text)
            if artifact.url:
                host = _host_of(artifact.url)
                if host:
                    parts.append(host)
        elif artifact.kind is ProgressArtifactKind.URL and artifact.url:
            host = _host_of(artifact.url) or artifact.url
            title = artifact.title or ""
            parts.append(f"{host}" + (f" · {title}" if title else ""))
        elif artifact.kind is ProgressArtifactKind.QUERY and artifact.text:
            parts.append(f"Searching “{artifact.text}”")
    if stats is not None:
        bits: list[str] = []
        if stats.round is not None:
            bits.append(f"round {stats.round}")
        if stats.urls is not None:
            bits.append(f"{stats.urls} urls")
        if stats.facts is not None:
            bits.append(f"{stats.facts} facts")
        if bits:
            parts.append(" · ".join(bits))
    return " · ".join(parts) if parts else None


class ProgressReporter:
    """Commits stage + latest artifact onto one briefing row."""

    def __init__(
        self,
        db: Session,
        briefing_id: uuid.UUID,
        stage: BriefingProgressStage = BriefingProgressStage.QUEUED,
    ) -> None:
        self.db = db
        self.briefing_id = briefing_id
        self.stage = stage
        self._last_write = 0.0
        self._urls = 0
        self._facts = 0
        self._round: Optional[int] = None

    def set_stage(self, stage: BriefingProgressStage, *, force: bool = True) -> None:
        self.stage = stage
        self.emit(headline=PROGRESS_STAGE_LABELS[stage], force=force)

    def note_round(self, round_number: int) -> None:
        self._round = round_number

    def emit(
        self,
        *,
        kind: Optional[ProgressArtifactKind] = None,
        headline: Optional[str] = None,
        url: Optional[str] = None,
        title: Optional[str] = None,
        text: Optional[str] = None,
        force: bool = False,
        count: bool = True,
    ) -> None:
        now = time.monotonic()
        if not force and (now - self._last_write) < _MIN_INTERVAL_S:
            return

        artifact: Optional[BriefingProgressArtifact] = None
        if kind is not None:
            clipped_title = _clip(title, _TITLE_MAX) if title else None
            clipped_text = None
            if text:
                limit = _FACT_MAX if kind is ProgressArtifactKind.FACT else _QUERY_MAX
                clipped_text = _clip(text, limit)
            artifact = BriefingProgressArtifact(
                kind=kind,
                url=url or None,
                title=clipped_title or None,
                text=clipped_text or None,
            )
            # Only live ingest events bump counters; stage summaries re-show a
            # sample fact without pretending a new one was found.
            if count and kind is ProgressArtifactKind.URL and url:
                self._urls += 1
            if count and kind is ProgressArtifactKind.FACT:
                self._facts += 1

        stats = BriefingProgressStats(
            round=self._round,
            urls=self._urls if self._urls else None,
            facts=self._facts if self._facts else None,
        )
        # Drop an all-empty stats object so the payload stays small.
        if stats.round is None and stats.urls is None and stats.facts is None:
            stats = None

        resolved_headline = headline
        if resolved_headline is None and artifact is not None:
            if artifact.kind is ProgressArtifactKind.FACT:
                resolved_headline = "Found a fact"
            elif artifact.kind is ProgressArtifactKind.URL:
                resolved_headline = "Reading article"
            elif artifact.kind is ProgressArtifactKind.QUERY:
                resolved_headline = "Searching"

        payload = BriefingProgress(
            stage=self.stage,
            label=PROGRESS_STAGE_LABELS[self.stage],
            headline=resolved_headline,
            artifact=artifact,
            stats=stats,
            detail=_detail_from_artifact(artifact, stats),
            updated_at=datetime.now(timezone.utc),
        ).model_dump(mode="json")

        BriefingRepository(self.db).update(self.briefing_id, progress=payload)
        self._last_write = now


def bind_reporter(reporter: ProgressReporter) -> Token:
    return _reporter.set(reporter)


def reset_reporter(token: Token) -> None:
    _reporter.reset(token)


@contextmanager
def progress_scope(
    db: Session,
    briefing_id: uuid.UUID,
    stage: BriefingProgressStage,
) -> Iterator[ProgressReporter]:
    reporter = ProgressReporter(db, briefing_id, stage)
    token = bind_reporter(reporter)
    try:
        yield reporter
    finally:
        reset_reporter(token)


def current_reporter() -> Optional[ProgressReporter]:
    return _reporter.get()


def report_query(query: str, *, round_number: Optional[int] = None) -> None:
    reporter = _reporter.get()
    if reporter is None:
        return
    if round_number is not None:
        reporter.note_round(round_number)
    reporter.emit(
        kind=ProgressArtifactKind.QUERY,
        text=query,
        headline="Searching",
    )


def report_url(
    url: str,
    *,
    title: Optional[str] = None,
    round_number: Optional[int] = None,
    force: bool = False,
) -> None:
    reporter = _reporter.get()
    if reporter is None or not url:
        return
    if round_number is not None:
        reporter.note_round(round_number)
    reporter.emit(
        kind=ProgressArtifactKind.URL,
        url=url,
        title=title,
        headline="Reading article",
        force=force,
    )


def report_fact(text: str, *, url: Optional[str] = None) -> None:
    reporter = _reporter.get()
    if reporter is None or not text:
        return
    reporter.emit(
        kind=ProgressArtifactKind.FACT,
        text=text,
        url=url,
        headline="Found a fact",
        force=True,
    )
