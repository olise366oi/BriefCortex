"""Live progress on a briefing job is written by the worker and read by the poll.

The UI must not invent stages. These cases check the payload shape, the mock
path that exercises every writing stage, the status response, and that a
reusable evidence set reports ``reusing`` instead of the writing stages.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.models.briefing import (
    Analysis,
    BriefingJobStatus,
    BriefingProgress,
    BriefingProgressStage,
    BriefingReport,
    ClaimModule,
    ExecutiveSummary,
    ProgressArtifactKind,
    PROGRESS_STAGE_LABELS,
)
from app.models.fact_base import FactBase, FactItem
from app.services import briefing_service
from app.services import job_progress
from app.services.analysis import generate_briefing_report
from app.services.report_stages import (
    AnalysisStage,
    FindingsStage,
    RecommendationStage,
)


def test_reporter_publishes_url_and_fact_artifacts(monkeypatch):
    payloads: list[dict] = []

    class _Repo:
        def __init__(self, _db) -> None:
            pass

        def update(self, _id, *, progress=None, **_kwargs):
            if progress is not None:
                payloads.append(progress)
            return object()

    monkeypatch.setattr(job_progress, "BriefingRepository", _Repo)

    with job_progress.progress_scope(
        object(), uuid.uuid4(), BriefingProgressStage.GATHERING
    ):
        job_progress.report_query("Gupshup funding")
        job_progress.report_url(
            "https://techcrunch.com/gupshup",
            title="Gupshup raises funding",
            force=True,
        )
        job_progress.report_fact(
            "Gupshup raised $240 million at a $1.4 billion valuation.",
            url="https://techcrunch.com/gupshup",
        )

    assert payloads
    last = BriefingProgress.model_validate(payloads[-1])
    assert last.artifact is not None
    assert last.artifact.kind is ProgressArtifactKind.FACT
    assert "240 million" in (last.artifact.text or "")
    assert last.detail
    assert last.stats is not None
    assert last.stats.facts == 1
    assert last.stats.urls == 1


def test_progress_payload_carries_stage_label_and_timestamp():
    payload = briefing_service._progress_payload(
        BriefingProgressStage.GATHERING, detail="round 1"
    )
    progress = BriefingProgress.model_validate(payload)

    assert progress.stage is BriefingProgressStage.GATHERING
    assert progress.label == PROGRESS_STAGE_LABELS[BriefingProgressStage.GATHERING]
    assert progress.detail == "round 1"
    assert progress.updated_at.tzinfo is not None


def test_status_response_includes_progress():
    record = SimpleNamespace(
        id=uuid.uuid4(),
        status=BriefingJobStatus.PROCESSING.value,
        company_name="Acme",
        meeting_time=datetime.now(timezone.utc),
        meeting_purpose="pricing",
        report=None,
        evidence=None,
        progress=briefing_service._progress_payload(
            BriefingProgressStage.STRUCTURING, detail="12 facts"
        ),
        error=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    response = briefing_service._to_status_response(record)

    assert response.progress is not None
    assert response.progress.stage is BriefingProgressStage.STRUCTURING
    assert response.progress.detail == "12 facts"


def test_status_response_tolerates_missing_progress():
    record = SimpleNamespace(
        id=uuid.uuid4(),
        status=BriefingJobStatus.PENDING.value,
        company_name="Acme",
        meeting_time=datetime.now(timezone.utc),
        meeting_purpose="pricing",
        report=None,
        evidence=None,
        progress=None,
        error=None,
        created_at=None,
        updated_at=None,
    )

    response = briefing_service._to_status_response(record)

    assert response.progress is None


def test_mock_path_walks_every_writing_stage(monkeypatch):
    payloads: list[dict] = []

    class _Repo:
        def __init__(self, _db) -> None:
            pass

        def update(self, _id, *, progress=None, **_kwargs):
            if progress is not None:
                payloads.append(progress)
            return object()

    monkeypatch.setattr(briefing_service, "BriefingRepository", _Repo)

    asyncio.run(
        briefing_service._run_mock_with_progress(object(), uuid.uuid4(), 0.3)
    )

    stages = [BriefingProgressStage(p["stage"]) for p in payloads]
    assert stages[0] is BriefingProgressStage.IDENTIFYING
    assert BriefingProgressStage.GATHERING in stages
    assert stages[-3:] == [
        BriefingProgressStage.WRITING_FINDINGS,
        BriefingProgressStage.WRITING_ANALYSIS,
        BriefingProgressStage.WRITING_RECOMMENDATION,
    ]
    # Every mock tick carries an artifact so the UI is never blank.
    assert all(p.get("artifact") for p in payloads)
    assert any(p["artifact"]["kind"] == "url" for p in payloads)
    assert any(p["artifact"]["kind"] == "fact" for p in payloads)


def test_generate_report_reports_each_writing_stage(monkeypatch):
    seen: list[BriefingProgressStage] = []

    async def _fake_stage(*_args, **kwargs):
        stage = kwargs.get("stage")
        if stage == "findings":
            return FindingsStage()
        if stage == "analysis":
            return AnalysisStage(analysis=Analysis(assessment="ok"))
        return RecommendationStage(
            executive_summary=ExecutiveSummary(
                summary="s", recommendation="r", confidence="c"
            )
        )

    async def _fake_audit(report, *_a, **_k):
        return report, SimpleNamespace(removed=[], total_removed=0)

    monkeypatch.setattr(
        "app.services.analysis.build_client", lambda: (MagicMock(), "model")
    )
    monkeypatch.setattr(
        "app.services.analysis.build_bifrost_headers",
        lambda *_a, **_k: {},
    )
    monkeypatch.setattr(
        "app.services.analysis._call_stage_with_retry", _fake_stage
    )
    monkeypatch.setattr("app.services.analysis.audit_report", _fake_audit)
    monkeypatch.setattr(
        "app.services.analysis.order_news", lambda report: report
    )

    fact_base = FactBase(
        company_id="acme",
        last_refresh_date=datetime.now(timezone.utc),
        hard_facts=[
            FactItem(content="Revenue rose.", source_url="https://x/1")
        ],
        analyst_opinions=[],
    )

    asyncio.run(
        generate_briefing_report(
            fact_base,
            "pricing",
            on_progress=lambda stage, detail=None: seen.append(stage),
        )
    )

    assert seen == [
        BriefingProgressStage.WRITING_FINDINGS,
        BriefingProgressStage.WRITING_ANALYSIS,
        BriefingProgressStage.WRITING_RECOMMENDATION,
    ]


def test_cache_hit_sets_reusing_and_skips_writing(monkeypatch):
    """A reusable evidence set must never look like it is writing a new brief."""
    seen: list[BriefingProgressStage] = []

    class _Repo:
        def __init__(self, _db) -> None:
            pass

        def update(self, _id, *, progress=None, **_kwargs):
            if progress is not None:
                seen.append(BriefingProgressStage(progress["stage"]))
            return object()

        def list_by_kind(self, *_a, **_k):
            return []

        def coverage_end(self, *_a, **_k):
            return None

        def known_urls(self, *_a, **_k):
            return set()

        def add_many(self, *_a, **_k):
            return 0

        def keep_only(self, *_a, **_k):
            return 0

        def record_urls(self, *_a, **_k):
            return 0

        def record_coverage(self, *_a, **_k):
            return None

        def find_by_fingerprint(self, *_a, **_k):
            report = BriefingReport(
                news=ClaimModule(items=[]),
                hires=ClaimModule(items=[]),
                executive_summary=ExecutiveSummary(
                    summary="s", recommendation="r", confidence="c"
                ),
            )
            return SimpleNamespace(
                id=uuid.uuid4(),
                report=report.model_dump(mode="json"),
                evidence={"hard_facts": []},
            )

        def list_all(self):
            return []

    fact_base = FactBase(
        company_id="acme",
        last_refresh_date=datetime.now(timezone.utc),
        hard_facts=[
            FactItem(content="Revenue rose.", source_url="https://x/1")
        ],
        analyst_opinions=[],
    )

    async def _ingest(*_a, **_k):
        return fact_base

    monkeypatch.setattr(briefing_service, "BriefingRepository", _Repo)
    monkeypatch.setattr(job_progress, "BriefingRepository", _Repo)
    monkeypatch.setattr(briefing_service, "EvidenceRepository", _Repo)
    monkeypatch.setattr(briefing_service, "ingest_company_data", _ingest)
    monkeypatch.setattr(
        briefing_service,
        "check_reuse",
        lambda *_a, **_k: SimpleNamespace(reusable=True, reason="ok", conflicts=[]),
    )
    monkeypatch.setattr(
        briefing_service, "resolve_profile", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        briefing_service,
        "compute_evidence_window",
        lambda *_a, **_k: SimpleNamespace(fetch_end=datetime.now(timezone.utc)),
    )

    writing_called = False

    async def _should_not_write(*_a, **_k):
        nonlocal writing_called
        writing_called = True
        raise AssertionError("writing must be skipped on reuse")

    monkeypatch.setattr(
        briefing_service, "generate_briefing_report", _should_not_write
    )

    record = SimpleNamespace(
        id=uuid.uuid4(),
        company_name="Acme",
        meeting_time=datetime.now(timezone.utc),
        meeting_purpose="pricing",
        company_description="",
        ticker="",
        own_profile_name="",
        own_profile_inline="",
        own_company_name="",
        own_company_ticker="",
        own_company_source="retrieval",
    )

    report, _evidence = asyncio.run(
        briefing_service._generate_live_report(record, object())
    )

    assert report.executive_summary.summary == "s"
    assert not writing_called
    assert BriefingProgressStage.REUSING in seen
    assert BriefingProgressStage.WRITING_FINDINGS not in seen
