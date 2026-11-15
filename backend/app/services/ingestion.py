# /backend/app/services/ingestion.py
"""Tavily retrieval orchestration: search, clean, structure, validate."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import List, Optional, Tuple

from pydantic import ValidationError

from app.models.briefing import BriefingRequest
from app.models.fact_base import CoverageRecord, FactBase, FactItem, IncidentalFact
from app.services.fact_extraction import (
    dedup_key,
    extract_analyst_opinions,
    extract_hard_facts,
    find_prefix_twin,
    order_by_publisher,
    publisher_of,
)
from app.services.freshness import (
    is_stale_period,
    parse_publish_date,
    resolve_publish_dates,
)
from app.services.forward_looking import split_forward_looking
from app.services.market_data import fetch_quote
from app.services.ticker import resolve_ticker
from app.services.article_subject import classify_article_subjects
from app.services.company_identity import (
    CompanyIdentity,
    disambiguate_with_model,
    jurisdiction_from_description,
    jurisdiction_from_url,
    needs_caller_choice,
    rank_candidates,
    resolve_identity,
)
from app.services.coverage import build_coverage_report
from app.services.corroboration import corroborate_incidental_facts
from app.services.counterparty import counterparties, counterparty_queries
from app.services.dedup import drop_duplicate_facts, merge_duplicate_facts
from app.services.entity_disambiguation import filter_by_entity
from app.services.hiring import (
    LINKEDIN_JOB_DOMAINS,
    hiring_queries,
    is_careers_url,
    is_hiring_line,
    linkedin_hiring_queries,
)
from app.services.incidental import opening_sentence
from app.services.job_postings import JobPosting, postings_from_url
from app.services.keywords import match_word
from app.services.urls import host_of
from app.services.incidental_harvest import harvest_incidental_facts
from app.services.legal_signals import legal_queries
from app.services.media_trust import (
    MediaPolicy,
    generate_local_queries,
    infer_jurisdiction,
    is_refused_host,
    order_by_trust,
    resolve_policy,
)
from app.services.job_progress import report_fact, report_query, report_url
from app.services.logger_service import get_logger
from app.services.publisher_filter import (
    extract_clean_text,
    names_company,
)
from app.services.search_planner import SearchPlan, plan_searches, replan_after_empty
from app.services.tavily_search import extract_bodies, tavily_search
from app.services.window import EvidenceWindow, compute_evidence_window

logger = get_logger("ingestion")


# The loop exits once a round contributes no new usable URL, so the round cap is
# only a guard against a runaway plan and rarely reached.
MAX_SEARCH_ROUNDS = 8
MAX_EXTRA_QUERIES = 6

# Wall-clock budget for retrieval. The UI polls with its own timeout, so the
# search layer stops planning new rounds rather than letting a request outlive
# the client.
SEARCH_BUDGET_SECONDS = 45.0

# A round is judged by URLs that carry an article body, not by raw hit count,
# because a round of quote shells adds nothing to the fact base.
MIN_USABLE_PER_ROUND = 1

# Retrieval stops after this many consecutive rounds that produced nothing new
# compared with both the URLs seen this run and the URLs already stored. One
# fully-duplicate round can be a reordering; two in a row means the queries are
# exhausted.
#
# Measured on a real run (four lanes, 28 planned queries): the opening concurrent
# round returned 75 URLs, then rounds 2..5 added 0, 2, 0, 0. Two consecutive
# empty rounds is the right stopping point — the run stopped at round 5 having
# spent four extra Tavily rounds for two articles, and stopping at round 4 would
# have missed them. The cap is therefore correct; what was wrong was that nothing
# documented it, so a reader could not tell whether the run had converged or been
# truncated.
MAX_STALE_ROUNDS = 2

# Once this many results already carry a body, the body refill is skipped: it
# re-runs a full round of queries and mostly returns the same shells again.
REFILL_MIN_USABLE_RESULTS = 8

# A career page line shorter than this is a label ("Careers", "Filter by")
# rather than a role worth reading.
MIN_POSTING_LINE_CHARS = 20

# Bodies are extracted in worker threads. The work is CPU-bound (markdown ->
# trafilatura -> plain-text rebuild), so running it inline blocks the event loop
# and serialises the reading stage; too many threads at once only adds contention.
EXTRACT_CONCURRENCY = 12

# A rich opening round already is the coverage; follow-up rounds add a marginal
# tail and hold the brief for it. Measured: YETI's three follow-ups cost 37s and
# added one URL; Crocs' cost 36s and added twenty to an opening of 149. The tail
# is capped by opening size, and a round adding fewer than LOW_YIELD_NEW_URLS
# stops it early. Coverage is bounded by the query list, not by these rounds.
RICH_OPENING_USABLE = 40
VERY_RICH_OPENING_USABLE = 80
MAX_FOLLOWUP_ROUNDS_RICH = 2
MAX_FOLLOWUP_ROUNDS_VERY_RICH = 1
LOW_YIELD_NEW_URLS = 2

# Cap roles per source so one aggregator page cannot fill the hiring block.
MAX_POSTINGS_PER_SOURCE = 10

# Queries a replanned round may propose after the opening lanes came back thin.
# Deliberately small: this round exists to try a different angle, not to run a
# second full plan.
SUPPLEMENT_MAX_QUERIES = 3

# The opening round is judged thin below this many usable bodies, and a replanned
# round is attempted once. Measured on a real run: 77 URLs from the opening round
# still produced only a handful of usable bodies, and a brief built from fewer than
# six sources cannot carry a conclusion — the coverage ledger already calls that
# "partial". Six is the point where a second angle is worth one more paid round.
SUPPLEMENT_BELOW_USABLE = 6

async def _search_query(
    query: str,
    domains: List[str],
    start_date: str,
    end_date: str,
    company_name: str,
    aliases: Optional[List[str]] = None,
    dated: bool = True,
    failures: Optional[List[str]] = None,
) -> List[dict]:
    """Run one query; a failed query returns nothing instead of killing the run.

    One query against one lane is not the brief. Letting its exception escape
    propagated out of ``asyncio.gather`` and failed the whole request — a
    measured YKK run died on a single rejected Japanese query while the other
    three lanes were returning results normally. The failure is recorded so the
    coverage ledger can say retrieval was cut off rather than empty.
    """
    try:
        report_query(query)
        return await asyncio.to_thread(
            tavily_search, query, start_date, end_date, company_name, domains, aliases, dated
        )
    except Exception as exc:
        logger.info("Query dropped | query=%r | %s: %s", query, type(exc).__name__, exc)
        if failures is not None:
            failures.append(f"{type(exc).__name__}: {exc}")
        return []


def _usable_count(batch: List[dict]) -> int:
    """Count results that actually carry an article body."""
    return sum(1 for result in batch if (result.get("raw_content") or "").strip())


def _merge_batch(merged: List[dict], seen_urls: set, batch: List[dict]) -> int:
    """Append new URLs from a batch and return how many were added."""
    added = 0
    for result in batch:
        url = str(result.get("url") or "").strip().rstrip("/")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        merged.append(result)
        added += 1
        title = str(result.get("title") or "").strip() or None
        report_url(url, title=title)
    return added


async def _run_round(
    queries: List[str],
    domains: List[str],
    start_date: str,
    end_date: str,
    company_name: str,
    merged: List[dict],
    seen_urls: set,
    aliases: Optional[List[str]] = None,
    dated: bool = True,
    failures: Optional[List[str]] = None,
) -> Tuple[List[dict], int, int]:
    """Run a round of queries concurrently and fold the results in.

    ``seen_urls`` already contains every URL stored from earlier runs, so a
    result the company has already been briefed on is not counted as new.
    Returns (results_kept, usable_with_body, newly_added). The kept results are
    returned as well so independent lanes can be merged by the caller after they
    finish, instead of racing over one shared list.

    ``failures`` collects the queries the search API refused, so a round that
    came back empty because it was blocked is not later read as a round that
    found nothing.
    """
    batches = await asyncio.gather(
        *[
            _search_query(
                query, domains, start_date, end_date, company_name, aliases,
                dated, failures,
            )
            for query in queries
        ]
    )

    kept: List[dict] = []
    usable = 0
    added = 0
    for batch in batches:
        usable += _usable_count(batch)
        added += _merge_batch(merged, seen_urls, batch)
        kept.extend(batch)

    return kept, usable, added


async def _refill_missing_bodies(
    merged: List[dict],
    plan: SearchPlan,
    start_date: str,
    end_date: str,
    company_name: str,
    aliases: Optional[List[str]] = None,
    deadline: Optional[float] = None,
) -> List[dict]:
    """Recover the results that arrived without a body.

    Some publishers answer a search with a page shell, so their stories would
    otherwise be lost. Two repairs run in order: the empty-body URLs are
    fetched directly first, because a targeted extract recovers the page that
    the search result already points at (measured: 1 of 1 shell recovered,
    24892 chars). Only if that leaves coverage short are the empty-body hosts
    dropped and the queries re-run, letting a syndicated telling take the slot.

    This is a one-shot repair: it runs only once per request and only when
    bodies are genuinely missing, because every run costs Tavily calls.

    ``deadline`` is the retrieval budget's monotonic end. The re-run round is
    the expensive half of this repair and it used to run whatever the clock said,
    so a run already 45 seconds into its budget started another full round —
    measured on Wipro, the whole search stage took 52.7 seconds against a
    declared budget of 45. Recovery by targeted extract is cheap and always runs.
    """
    empty = [
        str(result.get("url") or "")
        for result in merged
        if not (result.get("raw_content") or "").strip()
    ]
    empty_urls = [url for url in empty if url]
    if not empty_urls:
        return merged

    recovered = await asyncio.to_thread(extract_bodies, empty_urls)
    if recovered:
        filled = 0
        for result in merged:
            url = str(result.get("url") or "")
            if (result.get("raw_content") or "").strip():
                continue
            body = recovered.get(url)
            if body:
                result["raw_content"] = body
                filled += 1
        logger.info(
            "Body recovery | requested=%s | recovered=%s | filled=%s",
            len(empty_urls),
            len(recovered),
            filled,
        )

    empty_hosts = {
        host_of(str(result.get("url") or ""))
        for result in merged
        if not (result.get("raw_content") or "").strip()
    }
    if not empty_hosts:
        return merged

    with_body = _usable_count(merged)
    if with_body >= REFILL_MIN_USABLE_RESULTS:
        logger.info(
            "Body refill skipped | coverage already sufficient | with_body=%s | empty=%s",
            with_body,
            sorted(empty_hosts),
        )
        return merged

    retry_domains = [domain for domain in plan.domains if domain not in empty_hosts]
    if not retry_domains:
        logger.info("Body refill skipped | every planned publisher was empty")
        return merged

    if deadline is not None and time.monotonic() >= deadline:
        logger.info(
            "Body refill skipped | retrieval budget spent | with_body=%s | empty=%s",
            with_body,
            sorted(empty_hosts),
        )
        return merged

    logger.info(
        "Bodies missing | results=%s | with_body=%s | empty=%s | retry_with=%s",
        len(merged),
        with_body,
        sorted(empty_hosts),
        retry_domains,
    )

    seen_urls = {str(r.get("url") or "").strip().rstrip("/") for r in merged}
    _kept, _usable, added = await _run_round(
        plan.queries,
        retry_domains,
        start_date,
        end_date,
        company_name,
        merged,
        seen_urls,
        aliases,
    )
    logger.info("Body refill | new_results=%s | total=%s", added, len(merged))
    return merged


async def _supplement_thin_round(
    plan: SearchPlan,
    start_date: str,
    end_date: str,
    company_name: str,
    merged: List[dict],
    seen_urls: set,
    aliases: Optional[List[str]],
    meeting_purpose: str = "",
    tried_queries: Optional[List[str]] = None,
    national_domains: Optional[List[str]] = None,
) -> int:
    """One replanned round when the opening lanes came back thin.

    The opening round asks the planner what to search. When it returns fewer than
    ``SUPPLEMENT_BELOW_USABLE`` usable bodies, that plan was not enough, so the
    model is shown what already failed — the queries, the domains, the result
    counts — and asked for a different angle.

    ``national_domains`` is the trusted press list learned for the company's own
    country. The supplement searches it **first**, because a company invisible to
    the international wire list is usually covered where it lives: measured, an
    English query against Japanese titles returned the English edition of one
    paper, while a query in Japanese against the same titles returned nine usable
    bodies. The open web runs behind that list, so a company genuinely missing
    from its national press is still reachable.

    Returns how many usable results it added. Zero is a normal and expected
    answer: the model may reply that the company has no coverage in the window,
    and that finding belongs in the coverage ledger rather than in another paid
    search.
    """
    result = await replan_after_empty(
        company_name,
        meeting_purpose,
        tried_queries or list(plan.queries),
        list(plan.domains),
        max_queries=SUPPLEMENT_MAX_QUERIES,
    )

    if result.window_too_narrow:
        logger.info(
            "Supplement skipped | nothing published inside the window | company=%r",
            company_name,
        )
        return 0

    if not result.queries:
        logger.info(
            "Supplement skipped | no further queries proposed | company=%r | reason=%s",
            company_name,
            result.reason or "(none given)",
        )
        return 0

    # The national list leads, the open web follows. A supplement has no publish
    # date guarantee either way, so it runs undated and the window filter rejects
    # anything outside it afterwards.
    domains = [d for d in (national_domains or []) if not is_refused_host(d)]

    logger.info(
        "Supplement round | domains=%s | queries=%s | reason=%s",
        domains or "(open web)",
        result.queries,
        result.reason,
    )

    _kept, usable, _added = await _run_round(
        result.queries, domains, start_date, end_date, company_name,
        merged, seen_urls, aliases, dated=False,
    )

    # If the national list produced nothing, the same queries against the open
    # web are still worth one pass: the usual reason a company is invisible to
    # the press is that it is covered somewhere else entirely.
    if usable == 0 and domains:
        logger.info("Supplement | national list empty, retrying on the open web")
        _kept2, usable2, _added2 = await _run_round(
            result.queries, [], start_date, end_date, company_name,
            merged, seen_urls, aliases, dated=False,
        )
        usable += usable2

    return usable


async def _search_plan(
    plan: SearchPlan,
    start_date: str,
    end_date: str,
    company_name: str,
    known_urls: Optional[set] = None,
    open_queries: Optional[List[str]] = None,
    aliases: Optional[List[str]] = None,
    linkedin_queries: Optional[List[str]] = None,
    local_queries: Optional[List[str]] = None,
    local_domains: Optional[List[str]] = None,
    meeting_purpose: str = "",
    national_press: Optional[List[str]] = None,
    failures: Optional[List[str]] = None,
) -> List[dict]:
    """Run the planned queries until two consecutive rounds bring nothing new.

    Freshness is measured against everything already known: the URLs collected
    during this run and the URLs stored by earlier runs for the same company.
    A single repeat round can just be result reordering, so retrieval continues
    through one of them and stops only when the next round repeats as well.

    ``open_queries`` run without the publisher registry, because the source
    registry lists news outlets and some answers only exist outside them: a
    regulator's own case page is not a publisher. Their results enter the same
    dedup pool, so an outlet telling is still preferred by publisher priority.

    ``local_queries`` are written in the company's own country's language and run
    only against that country's domains (``local_domains``). Keeping the domain
    scope tight is what makes them worth running: in the local language, a general
    search returns local blogs and message boards, while the same query against
    established national press returns reporting.

    Two budgets also apply: MAX_SEARCH_ROUNDS guards a runaway plan, and
    SEARCH_BUDGET_SECONDS keeps the request inside the client's poll window.

    ``failures`` collects refused queries. A run whose searches were blocked
    returns fewer articles, and without that being recorded the coverage ledger
    reports it as a company nobody writes about.
    """
    merged: List[dict] = []
    seen_urls: set = set(known_urls or set())
    known_before = set(seen_urls)
    started_at = time.monotonic()

    # Each lane folds into its own list; the lists are merged once afterwards.
    lanes = [
        _run_round(
            plan.queries, plan.domains, start_date, end_date, company_name,
            [], set(seen_urls), aliases, failures=failures,
        )
    ]
    lane_labels = ["news"]

    if open_queries:
        # Open-domain answers are structural, not news: a regulator's case page
        # and a careers listing carry no publish date, so a dated search drops
        # all of them. Both lanes therefore run undated.
        lanes.append(
            _run_round(
                open_queries, [], start_date, end_date, company_name,
                [], set(seen_urls), aliases, dated=False, failures=failures,
            )
        )
        lane_labels.append("open")

    if linkedin_queries:
        # A job board lists roles that no press release covers, so the hiring
        # lane reads LinkedIn directly as well. It runs against a fixed domain
        # list and undated, because a posting has no publish date.
        lanes.append(
            _run_round(
                linkedin_queries, list(LINKEDIN_JOB_DOMAINS), start_date, end_date,
                company_name, [], set(seen_urls), aliases, dated=False,
                failures=failures,
            )
        )
        lane_labels.append("linkedin")

    if local_queries and local_domains:
        # Queries written in the country's own language, run against that
        # country's own press. An English query on Japanese domains returns the
        # English edition of one title; a Japanese query on the same domains
        # returned nine usable bodies including the national wire.
        lanes.append(
            _run_round(
                local_queries, list(local_domains), start_date, end_date,
                company_name, [], set(seen_urls), aliases, failures=failures,
            )
        )
        lane_labels.append("local")

    lane_results = await asyncio.gather(*lanes)

    usable = 0
    added = 0
    for label, (lane_kept, lane_usable, _lane_added) in zip(lane_labels, lane_results):
        usable += lane_usable
        merged_added = _merge_batch(merged, seen_urls, lane_kept)
        added += merged_added
        logger.info(
            "Lane complete | lane=%s | usable=%s | unique_added=%s | total=%s",
            label,
            lane_usable,
            merged_added,
            len(merged),
        )

    logger.info(
        "Opening lanes ran in parallel | lanes=%s | usable=%s | new_urls=%s "
        "| known_before=%s | total=%s | elapsed=%.1fs",
        lane_labels, usable, added, len(known_before), len(merged),
        time.monotonic() - started_at,
    )

    # A thin opening round is not enough to brief from. Replanning is not a retry:
    # repeating a search that returned little returns little again, so the model is
    # asked for a different angle (a legal name, a broader topic, another kind of
    # source) and the answer may legitimately be "this company has no coverage".
    #
    # The bound is one attempt per request. A company nobody writes about would
    # otherwise pay a model call and a round of Tavily on every run and learn
    # nothing, and the coverage ledger already tells the reader what to check by
    # hand when the open web cannot answer.
    if usable < SUPPLEMENT_BELOW_USABLE and time.monotonic() - started_at < SEARCH_BUDGET_SECONDS:
        supplement = await _supplement_thin_round(
            plan, start_date, end_date, company_name, merged, seen_urls, aliases,
            meeting_purpose=meeting_purpose,
            tried_queries=list(plan.queries) + list(open_queries or []),
            national_domains=list(national_press),
        )
        if supplement:
            usable += supplement
            added += supplement
            logger.info(
                "Supplement round added sources | usable=%s | total=%s",
                supplement, len(merged),
            )

    merged = await _refill_missing_bodies(
        merged, plan, start_date, end_date, company_name, aliases,
        deadline=started_at + SEARCH_BUDGET_SECONDS,
    )

    # A rich opening round already is the coverage. Cap the follow-up tail by
    # how rich it was, and stop early when a round buys almost nothing.
    opening_usable = usable
    if opening_usable >= VERY_RICH_OPENING_USABLE:
        max_follow_ups = MAX_FOLLOWUP_ROUNDS_VERY_RICH
    elif opening_usable >= RICH_OPENING_USABLE:
        max_follow_ups = MAX_FOLLOWUP_ROUNDS_RICH
    else:
        max_follow_ups = MAX_SEARCH_ROUNDS - 1

    round_index = 1
    stale_rounds = 0 if added else 1
    pending = list(plan.fallback_queries)
    follow_ups = 0

    while (
        round_index < MAX_SEARCH_ROUNDS
        and follow_ups < max_follow_ups
        and usable >= MIN_USABLE_PER_ROUND
        and pending
        and stale_rounds < MAX_STALE_ROUNDS
        and time.monotonic() - started_at < SEARCH_BUDGET_SECONDS
    ):
        round_index += 1
        follow_ups += 1
        take = pending[:MAX_EXTRA_QUERIES]
        pending = pending[MAX_EXTRA_QUERIES:]

        if take:
            report_query(take[0], round_number=round_index)

        _kept, usable, added = await _run_round(
            take, plan.domains, start_date, end_date, company_name,
            merged, seen_urls, aliases, failures=failures,
        )
        stale_rounds = 0 if added else stale_rounds + 1

        logger.info(
            "Search round %s | queries=%s | usable=%s | new_urls=%s | stale_streak=%s "
            "| total=%s | elapsed=%.1fs",
            round_index, len(take), usable, added, stale_rounds, len(merged),
            time.monotonic() - started_at,
        )

        if opening_usable >= RICH_OPENING_USABLE and added < LOW_YIELD_NEW_URLS:
            logger.info(
                "Follow-up tail stopped | opening_usable=%s | round_added=%s "
                "| elapsed=%.1fs",
                opening_usable, added, time.monotonic() - started_at,
            )
            break

    logger.info(
        "Search plan executed | rounds=%s | merged=%s | pending_queries=%s "
        "| stale_streak=%s | opening_usable=%s | elapsed=%.1fs",
        round_index, len(merged), len(pending), stale_rounds, opening_usable,
        time.monotonic() - started_at,
    )
    return merged


def _build_fact_item(
    content: str,
    source_url: object,
    publish_date: Optional[datetime],
) -> Optional[FactItem]:
    """Build a FactItem, validating source_url through HttpUrl."""
    if not content or not source_url:
        return None

    try:
        return FactItem(
            content=content, source_url=source_url, publish_date=publish_date
        )
    except ValidationError:
        return None


def _build_company_id(company_name: str) -> str:
    """Build a stable company_id with a readable slug and a hash suffix."""
    normalized = company_name.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]

    if slug:
        return f"{slug}-{digest}"

    return f"company-{digest}"


def title_names_company(result: dict, company: str, aliases: Optional[List[str]] = None) -> bool:
    """True when the publisher's own headline names the company being briefed.

    The headline is the publisher's statement of what the article is about, so it
    settles the subject when the body is ambiguous. Word boundaries are used so
    "NVIDIA" does not match inside a longer token, and the registry legal name is
    accepted as well, because a headline often uses the formal name.

    An exchange-prefixed ticker does not count as naming the company: the check
    runs through ``publisher_filter.names_company`` so the headline rule and the
    result filter agree on what a name is.
    """
    title = " ".join(str(result.get("title") or "").split())
    if not title:
        return False

    return names_company(title, company, aliases)


async def _route_and_collect(
    results: List[dict],
    window_start: str,
    company: str,
    company_description: str = "",
    aliases: Optional[List[str]] = None,
    objective: str = "",
) -> Tuple[List[FactItem], List[FactItem], List[FactItem], List[dict], dict]:
    """Route each article by its subject, then read it accordingly.

    An article whose subject is us writes our fact base. An article about someone
    else is not thrown away: it is returned so the incidental stage can mine the
    sentences in it that are about us. Routing on subject rather than on "did the
    name appear" is what stops a competitor's results being filed as ours.

    Careers pages skip routing entirely: a posting has no article subject, so
    asking the subject classifier about it wastes a call and always answers
    wrong.

    ``company_description`` is passed to the classifier so a shared name can be
    split: two businesses both called Instinct publish their own numbers, and only
    the caller's description says which one the brief is about.
    """
    prepared: List[dict] = []
    postings_entries: List[dict] = []

    # Body extraction is CPU-bound: every article goes through markdown, then
    # trafilatura, then the plain-text rebuild. Run inline on a 100-article run
    # it blocked the event loop and held the whole routing stage: measured on
    # Wipro, extraction plus routing took 54 seconds, and the classifier call
    # inside it is a single request. Extracting in worker threads costs nothing
    # in correctness — the inputs are already in memory and the outputs are
    # per-article — and lets the classifier start as soon as all bodies exist.

    extract_concurrency = asyncio.Semaphore(EXTRACT_CONCURRENCY)

    async def _extract(result: dict, url: str) -> Optional[str]:
        async with extract_concurrency:
            return await asyncio.to_thread(
                extract_clean_text,
                result.get("raw_content"),
                url,
                company,
                objective,
            )

    # A careers page needs the page's structured markup, which the searched body
    # does not contain: it is a JavaScript shell. They are fetched directly and
    # in parallel, so a board listing cannot stall the run.
    careers_entries: List[dict] = []
    extractable: List[dict] = []
    for result in results:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "")
        if not url:
            continue
        if is_careers_url(url):
            careers_entries.append({"result": result, "url": url})
        else:
            extractable.append({"result": result, "url": url})

    bodies = await asyncio.gather(
        *[_extract(entry["result"], entry["url"]) for entry in extractable],
        *[_extract(entry["result"], entry["url"]) for entry in careers_entries],
    )
    article_bodies = bodies[: len(extractable)]
    careers_bodies = bodies[len(extractable) :]

    if careers_entries:
        fetched = await asyncio.gather(
            *[
                asyncio.to_thread(postings_from_url, entry["url"], company)
                for entry in careers_entries
            ]
        )
        for entry, postings_found, clean_text in zip(
            careers_entries, fetched, careers_bodies
        ):
            entry["clean_text"] = clean_text or ""
            entry["postings"] = postings_found
            if postings_found:
                postings_entries.append(entry)
            elif entry["clean_text"]:
                # No structured data, but the page does carry readable text.
                postings_entries.append(entry)

    for entry, clean_text in zip(extractable, article_bodies):
        if not clean_text:
            continue
        entry["clean_text"] = clean_text
        prepared.append(entry)

    routes = await classify_article_subjects(
        [opening_sentence(item["clean_text"]) for item in prepared],
        company,
        company_description,
    )
    by_index = {route.index: route for route in routes}

    own_articles: List[dict] = []
    other_articles: List[dict] = []
    promoted = 0
    for index, item in enumerate(prepared):
        route = by_index.get(index)
        entry = {
            "result": item["result"],
            "url": item["url"],
            "clean_text": item["clean_text"],
        }
        title_hit = title_names_company(item["result"], company, aliases=aliases)
        if title_hit:
            # A headline that names the company is about the company. The opening
            # sentence decides routing everywhere else, but on a large company the
            # classifier errs the other way: an article whose headline says
            # "NVIDIA reports record revenue" and whose body also discusses peers
            # came back as "comparison", and its facts were then offered as
            # unconfirmed leads instead of as news. The headline is the publisher's
            # own statement of the subject, so it outranks a body reading.
            if route is not None and route.subject != "primary":
                promoted += 1
            own_articles.append(entry)
            continue

        if route is not None and route.subject == "primary":
            own_articles.append(entry)
        else:
            # Either a comparison or a passing mention: the article is not ours,
            # but it may contain a sentence that is. Both go to the incidental
            # stage so the mention is kept instead of discarded with the article.
            other_articles.append(entry)

    if promoted:
        logger.info(
            "Headline named the company | promoted_to_news=%s | company=%r",
            promoted,
            company,
        )

    hard_facts, analyst_opinions, hiring_items, stats = _collect_hard_facts(
        own_articles + postings_entries, window_start, company
    )
    return hard_facts, analyst_opinions, hiring_items, other_articles, prepared, stats


def _collect_hard_facts(
    articles: List[dict],
    window_start: str,
    company: str = "",
) -> Tuple[List[FactItem], List[FactItem], List[FactItem], dict]:
    """Read articles about our company and return (facts, opinions, hiring, stats).

    Opinions are collected in the same pass so the two lists stay two views of
    one reading of each article, not two separate extractions. Careers pages are
    diverted to the hiring list: a posting states intent, so it informs the
    model without being asserted as a reported fact.
    """
    hard_facts: List[FactItem] = []
    analyst_opinions: List[FactItem] = []
    hiring_items: List[FactItem] = []
    # Normalized text per stored fact, positionally aligned with hard_facts.
    normalized_facts: List[str] = []
    opinion_keys: set[str] = set()
    fact_index: dict[str, int] = {}
    stats = {
        "extracted": 0,
        "skipped": 0,
        "duplicate": 0,
        "stale_source": 0,
        "stale_fact": 0,
        "hiring_sources": 0,
    }
    seen_publishers: set[str] = set()

    for article in articles:
        source_url = article["url"]
        publish_date = parse_publish_date(
            article["result"].get("published_date")
        )
        clean_text = article["clean_text"]

        # A careers page is not a news article. Its openings are read from the
        # page's own schema.org markup, because the HTML a crawler receives is a
        # JavaScript shell with no roles in it. Text extraction is the fallback
        # for pages that do publish their listings as prose.
        if is_careers_url(source_url):
            postings = article.get("postings") or []
            if postings:
                posting_facts = _posting_items(postings, source_url, publish_date)
                stats["hiring_sources"] += 1
            else:
                posting_facts, posting_stats = _collect_posting(
                    clean_text, source_url, publish_date, window_start, company
                )
                stats["hiring_sources"] += posting_stats["hiring_sources"]
                stats["stale_fact"] += posting_stats["stale_fact"]

            hiring_items.extend(posting_facts)
            logger.info(
                "Posting source | url=%s | roles_listed=%s | via=%s",
                source_url,
                len(posting_facts),
                "structured data" if postings else "page text",
            )
            continue

        publisher = publisher_of(source_url)
        if publisher not in seen_publishers:
            seen_publishers.add(publisher)
            logger.info(
                "Reading publisher #%s | %s | accumulated=%s",
                len(seen_publishers), publisher, len(hard_facts),
            )

        title = str(article["result"].get("title") or "").strip() or None
        report_url(str(source_url), title=title, force=True)

        stats["extracted"] += 1
        texts = extract_hard_facts(clean_text)

        for sentence in extract_analyst_opinions(clean_text, texts):
            if is_stale_period(sentence, window_start):
                stats["stale_fact"] += 1
                continue
            key = dedup_key(sentence)
            if key in opinion_keys or key in fact_index:
                continue
            opinion_item = _build_fact_item(sentence, source_url, publish_date)
            if opinion_item is None:
                continue
            opinion_keys.add(key)
            analyst_opinions.append(opinion_item)

        fresh: List[str] = []
        for text in texts:
            if is_stale_period(text, window_start):
                stats["stale_fact"] += 1
                continue
            fresh.append(text)

        if texts and not fresh:
            stats["stale_source"] += 1
            logger.info("Skipped source (only stale periods) | url=%s", source_url)
            continue

        logger.info(
            "Extracted source | url=%s | paragraphs=%s | stale_dropped=%s",
            source_url, len(fresh), len(texts) - len(fresh),
        )

        added = 0
        replaced = 0
        for text in fresh:
            fact_item = _build_fact_item(text, source_url, publish_date)
            if fact_item is None:
                continue

            report_fact(text, url=str(source_url))

            key = dedup_key(text)
            if key in fact_index:
                stats["duplicate"] += 1
                continue

            # A syndicated telling reappears with an extra clause. The fuller
            # telling replaces the shorter one only when the overlap is long
            # enough to be the same sentence, so two distinct facts that share a
            # short opening both stay.
            twin_index = find_prefix_twin(normalized_facts, text)
            if twin_index is not None:
                del fact_index[normalized_facts[twin_index]]
                hard_facts[twin_index] = fact_item
                normalized_facts[twin_index] = key
                fact_index[key] = twin_index
                replaced += 1
                continue

            fact_index[key] = len(hard_facts)
            normalized_facts.append(key)
            hard_facts.append(fact_item)
            added += 1

        if added == 0 and replaced == 0:
            stats["duplicate"] += 1
            logger.info("Skipped source (duplicate content) | url=%s", source_url)
        elif replaced:
            logger.info(
                "Richer duplicate replaced earlier fact | url=%s | replaced=%s",
                source_url, replaced,
            )

    return hard_facts, analyst_opinions, hiring_items, stats


def _posting_items(
    postings: List["JobPosting"],
    source_url: str,
    publish_date: Optional[datetime],
) -> List[FactItem]:
    """Turn structured postings into hiring items, one line each."""
    items: List[FactItem] = []
    for posting in postings:
        item = _build_fact_item(posting.to_line(), source_url, publish_date)
        if item is not None:
            items.append(item)
    return items


def _drop_out_of_window(
    results: List[dict],
    window_start: date,
    window_end: date,
) -> List[dict]:
    """Remove articles published outside the evidence window.

    Two rounds deliberately search without date bounds, because the pages they
    need carry no publish date at all: a regulator's case page and a job posting.
    That also lets those rounds return genuine news articles from months earlier
    (measured: a TechCrunch piece from 2026-08-24 inside a 30-day window), and
    nothing downstream caught it — the staleness check reads dates named in the
    sentence, not the article's own publication date.

    An article with no resolvable date is kept: dropping it would discard the
    structural pages this exists for. Its content is still checked against the
    window sentence by sentence.
    """
    kept: List[dict] = []
    dropped: List[str] = []

    for result in results:
        if not isinstance(result, dict):
            continue
        published = parse_publish_date(result.get("published_date"))
        if published is None:
            kept.append(result)
            continue

        published_date = published.date()
        if window_start <= published_date <= window_end:
            kept.append(result)
        else:
            dropped.append(f"{published_date} {str(result.get('url') or '')[:70]}")

    if dropped:
        logger.info(
            "Dropped %s article(s) published outside %s..%s | %s",
            len(dropped),
            window_start,
            window_end,
            dropped[:5],
        )
    return kept


def jurisdiction_from_registry(
    identity: Optional["CompanyIdentity"], company: str
) -> Optional[str]:
    """Return the country the registry vouches for, or None.

    The registry match is used only when it is confident. A fuzzy match on a
    group's name routinely lands on a subsidiary in the wrong country — measured:
    "YKK" resolved to "YKK FRANCE" at 0.52 confidence, which pointed the Japanese
    parent's press list at French titles and made every national query search the
    wrong country's press. A subsidiary's jurisdiction is not the group's, so an
    unconfident match is treated as no match: the caller then falls back to the
    company's own domain and, failing that, to the model.
    """
    if identity is None:
        return None
    if getattr(identity, "confident", False):
        return identity.jurisdiction

    logger.info(
        "Registry match not confident | company=%r | legal=%r | juris=%s | "
        "using the domain or the model instead",
        company,
        getattr(identity, "name", None),
        identity.jurisdiction,
    )
    return None


def _likely_company_domain(company: str) -> str:
    """Return the most likely official domain of a company, or an empty string.

    Built from the company's own name, not from search results: a result set
    about a Japanese firm is full of American law-firm pages, and taking any host
    from it would read as "this company is American". Only the name's own
    lowercase token is tried, which is how corporate domains are usually formed.
    """
    token = re.sub(r"[^a-z0-9]+", "", (company or "").lower())
    if len(token) < 3:
        return ""
    return f"{token}.com"


def _company_tokens(company: str) -> List[str]:
    """Return the searchable name tokens of a company, used to attribute a page."""
    import re as _re

    parts = [part for part in _re.split(r"[^a-z0-9]+", company.lower()) if len(part) > 2]
    return parts


CAREERS_URL_SHAPES = (
    "https://{domain}/careers",
    "https://{domain}/en-us/pages/careers",
    "https://{domain}/pages/careers",
    "https://{domain}/about/careers",
    "https://careers.{domain}",
)


async def _probe_own_careers(
    company: str,
    fetched: List[dict],
    aliases: Optional[List[str]],
) -> List[FactItem]:
    """Read the company's own careers page when no search result produced roles.

    A careers page is the one hiring source that does not depend on a search engine
    ranking it. Only URLs Tavily returned were ever read, so a company whose board
    does not surface for its own name had no hiring lane at all — measured, Canada
    Goose reported `hiring=0` on every run while its own site linked to a Workday
    board carrying 96 roles.

    The candidates are the shapes a company careers page actually takes. The
    domain comes from the search results that were already fetched (the most
    frequent host that belongs to the company), falling back to the name-derived
    domain. Each candidate is tried once and the search stops at the first board
    that answers, so a run costs at most a handful of requests and usually one.
    """
    domain = _company_host_from(fetched, company) or _likely_company_domain(company)
    if not domain:
        return []

    for template in CAREERS_URL_SHAPES:
        url = template.format(domain=domain)
        try:
            postings = await asyncio.to_thread(postings_from_url, url, company)
        except Exception as exc:
            logger.info("Careers probe unreadable | url=%s | %s", url, exc)
            continue
        if not postings:
            continue
        logger.info("Careers probe found a board | url=%s | roles=%s", url, len(postings))
        return [
            FactItem(content=posting.to_line(), source_url=url)
            for posting in postings[:MAX_POSTINGS_PER_SOURCE]
        ]

    logger.info("Careers probe found no board | company=%r | domain=%s", company, domain)
    return []


def _company_host_from(fetched: List[dict], company: str) -> str:
    """Return the company's own host from results already fetched, or empty.

    Judged by the host containing the company's own name token, so a run for
    "Canada Goose" accepts canadagoose.com and not the wires that covered it.
    """
    token = re.sub(r"[^a-z0-9]+", "", (company or "").lower())
    if len(token) < 3:
        return ""

    counts: dict[str, int] = {}
    for result in fetched:
        host = host_of(str(result.get("url") or ""))
        if token in host.replace("-", "").replace(".", ""):
            counts[host] = counts.get(host, 0) + 1

    if not counts:
        return ""
    best = max(counts, key=counts.get)
    return best[4:] if best.startswith("www.") else best


def _collect_posting(
    clean_text: str,
    source_url: str,
    publish_date: Optional[datetime],
    window_start: str,
    company: str = "",
) -> Tuple[List[FactItem], dict]:
    """Read a careers page and keep only the lines that describe a role.

    The decision is per line, not per page: a careers URL can legitimately hold
    a walk-in notice posted as an ordinary social update, and a markets column
    that says "jobs data" holds nothing. ``is_hiring_line`` makes that call, so
    this function only reads and deduplicates.

    ``company`` guards against a job board's generic pages. LinkedIn returns an
    index for "jobs hiring jobs" alongside the company's own, and those pages list
    other employers' roles; a line is kept only when the page itself names the
    company being briefed.
    """
    stats = {"hiring_sources": 0, "stale_fact": 0}
    items: List[FactItem] = []
    seen: set[str] = set()

    tokens = _company_tokens(company)
    page_is_ours = tokens and any(token in clean_text.lower() for token in tokens)

    if tokens and not page_is_ours:
        logger.info(
            "Posting page skipped | does not name the company | url=%s", source_url
        )
        return items, stats

    for line in clean_text.splitlines():
        text = " ".join(line.split())
        if len(text) < MIN_POSTING_LINE_CHARS:
            continue
        if not is_hiring_line(text):
            continue
        if is_stale_period(text, window_start):
            stats["stale_fact"] += 1
            continue

        key = text.lower()
        if key in seen:
            continue
        seen.add(key)

        item = _build_fact_item(text, source_url, publish_date)
        if item is not None:
            items.append(item)

        if len(items) >= MAX_POSTINGS_PER_SOURCE:
            break

    if items:
        stats["hiring_sources"] = 1

    return items, stats


@dataclass(frozen=True)
class _CompanyContext:
    """What identifying the company settles before any search runs."""

    label: str
    identity: Optional[CompanyIdentity]
    aliases: Optional[List[str]]
    press_jurisdiction: Optional[str]
    trust_policy: MediaPolicy


async def _resolve_company_context(
    request: BriefingRequest,
    preferred_jurisdiction: Optional[str],
) -> _CompanyContext:
    """Identify the company and resolve its press policy once.

    The registry result decides which regulator the legal queries name; an
    unidentified company gets generic queries instead of a guessed jurisdiction.
    A ticker collides with unrelated registered companies, so when the name is too
    short for an exact match to mean anything the model is asked which entity is
    meant. Until that is settled the jurisdiction is left unused: aiming legal
    searches at the wrong country is worse than not aiming them.

    A caller who rejected every registry candidate ("other") supplies a
    description instead, and that description becomes the only source of
    jurisdiction. The registry is then never used as a fallback, because its
    closest match is an unrelated business that shares the name.
    """
    label = request.company_name.strip()
    description = request.company_description

    description_hint = jurisdiction_from_description(description)
    confirmed_other = bool(description.strip()) and preferred_jurisdiction is None

    identity = await asyncio.to_thread(
        resolve_identity,
        label,
        preferred_jurisdiction=preferred_jurisdiction or description_hint,
        allow_fallback=not confirmed_other,
    )
    if not confirmed_other and preferred_jurisdiction is None and identity is not None:
        candidates = await asyncio.to_thread(rank_candidates, label)
        if needs_caller_choice(label, candidates):
            decided = await disambiguate_with_model(label, candidates)
            if decided and decided != "none":
                identity = await asyncio.to_thread(
                    resolve_identity,
                    label,
                    preferred_jurisdiction=decided,
                )
            elif decided == "none":
                logger.info(
                    "Identity withheld | company=%r | registry matches are unrelated",
                    label,
                )
                identity = None

    if confirmed_other:
        logger.info(
            "Caller described the company | company=%r | description=%r | "
            "jurisdiction=%s | registry_identity=%s",
            label,
            description.strip()[:120],
            description_hint,
            identity.name if identity is not None else None,
        )

    if description.strip():
        logger.info("Description available for entity separation | company=%r", label)

    # The registry name is the company's other name, and the routing stage reads
    # headlines with it, whether or not retrieval ran this time.
    aliases = [identity.name] if identity is not None else None

    # A company's registered country decides its press list. When the registry
    # could not name a legal entity the country is taken from the company's own
    # domain, and failing that the model is asked: reading a Japanese firm through
    # an English-language wire list is what turned its coverage into a decade of
    # American litigation filings.
    press_jurisdiction = jurisdiction_from_registry(identity, label)
    if not press_jurisdiction:
        press_jurisdiction = jurisdiction_from_url(_likely_company_domain(label))
        if press_jurisdiction:
            logger.info(
                "Jurisdiction from company domain | company=%r | country=%s",
                label,
                press_jurisdiction,
            )
    if not press_jurisdiction:
        press_jurisdiction = await infer_jurisdiction(label)

    # One press list per company, resolved once and reused by the planner and by
    # the reading order. Generation costs a model call per country, so a stored
    # list is preferred and a company with no known country gets no national tier
    # rather than a guessed one.
    trust_policy = await resolve_policy(press_jurisdiction)
    logger.info("Media trust | %s", trust_policy.description)
    return _CompanyContext(
        label=label,
        identity=identity,
        aliases=aliases,
        press_jurisdiction=press_jurisdiction,
        trust_policy=trust_policy,
    )


async def _retrieve_evidence(
    request: BriefingRequest,
    window: EvidenceWindow,
    context: _CompanyContext,
    *,
    known_urls: Optional[set],
    failures: List[str],
) -> List[dict]:
    """Plan, search, date-resolve and order the evidence for one run.

    ``failures`` is filled with the queries the search API refused, so the
    coverage ledger can report a cut-off run as cut off rather than as empty.
    """
    if not window.needs_fetch:
        # Everything up to today is already covered, so reuse what is stored
        # instead of paying for an identical search.
        logger.info(
            "Retrieval skipped | coverage already reaches %s", window.available_end
        )
        return []

    # The company's registered country decides which national press is searched:
    # a company is covered where it lives, and the international wire list alone
    # returns foreign filings about a mid-sized firm instead of its own business
    # press.
    plan = await plan_searches(
        context.label,
        request.meeting_purpose.strip(),
        context.trust_policy,
    )
    logger.info(
        "Search plan | industry=%s | categories=%s | fundamentals=%s",
        plan.industry, plan.categories, plan.fundamentals,
    )

    # Legal exposure is searched by jurisdiction, not by the model's plan: the
    # planner knows the industry, not where the company is registered. Hiring runs
    # here too: a careers page is usually on the company's own site, which the
    # publisher registry does not contain by design.
    open_queries = legal_queries(context.label, context.identity) + hiring_queries(
        context.label
    )

    # The other company the objective names gets its own queries. A relationship
    # query ("Canada Goose YKK zipper pricing") returns the briefed company's
    # coverage and mentions the supplier in passing, so the supplier side of a
    # negotiation was never actually looked up: one measured brief concluded
    # "silent on YKK" because nothing had searched for YKK.
    partners = counterparties(request.meeting_purpose, context.label)
    if partners:
        open_queries.extend(
            query
            for partner in partners
            for query in counterparty_queries(partner)
        )
        logger.info("Counterparty lane | named=%s", partners)

    linkedin_queries = linkedin_hiring_queries(context.label)

    # Queries in the country's own language, scoped to that country's own press.
    # Generated only when the press list names a language: an untranslated query
    # is better than a bad translation.
    local_queries = await generate_local_queries(context.label, context.trust_policy)
    local_domains = list(context.trust_policy.national) if local_queries else []

    # The registry name is the company's other name, and headlines use it: a
    # search for "IBM" otherwise discards "International Business Machines".
    fetched = await _search_plan(
        plan,
        window.fetch_start.isoformat(),
        window.fetch_end.isoformat(),
        context.label,
        known_urls=known_urls,
        open_queries=open_queries,
        aliases=context.aliases,
        linkedin_queries=linkedin_queries,
        local_queries=local_queries,
        local_domains=local_domains,
        meeting_purpose=request.meeting_purpose.strip(),
        national_press=list(context.trust_policy.national),
        failures=failures,
    )

    fetched = await resolve_publish_dates(fetched)
    fetched = _drop_out_of_window(fetched, window.window_start, window.available_end)
    fetched = order_by_publisher(fetched)
    # Trust ordering, applied last so it is what the reading budget actually
    # follows: national press of the company's own country is read before foreign
    # wires, because that is where a mid-sized non-US firm is covered.
    return order_by_trust(fetched, context.trust_policy)


async def ingest_company_data(
    request: BriefingRequest,
    *,
    coverage_end: Optional[date] = None,
    stored_facts: Optional[List[FactItem]] = None,
    stored_opinions: Optional[List[FactItem]] = None,
    stored_hiring: Optional[List[FactItem]] = None,
    known_urls: Optional[set] = None,
    preferred_jurisdiction: Optional[str] = None,
) -> FactBase:
    """Ingest company data and return a validated FactBase.

    The evidence window ends at the meeting, not at today, so a meeting six days
    out only looks at the 24 days that have already happened. Facts already
    stored for this company are folded back into the result, so a second run
    searches the increment instead of the whole window.

    analyst_opinions stays empty on purpose: commentator framing must not reach
    the LLM, so the report is generated from hard facts alone.
    """
    logger.info(
        "Ingestion started | company=%r | purpose=%r | meeting_time=%s",
        request.company_name,
        request.meeting_purpose,
        request.meeting_time.isoformat(),
    )

    window = compute_evidence_window(
        request.meeting_time, coverage_end=coverage_end
    )
    logger.info(
        "Evidence window | window=%s..%s | observable_to=%s | fetch=%s..%s | "
        "pending_days=%s | complete=%s | needs_fetch=%s | preliminary=%s",
        window.window_start, window.window_end, window.available_end,
        window.fetch_start, window.fetch_end, window.pending_days,
        window.is_complete, window.needs_fetch, window.preliminary,
    )

    context = await _resolve_company_context(request, preferred_jurisdiction)
    company_label = context.label
    identity = context.identity
    aliases = context.aliases
    press_jurisdiction = context.press_jurisdiction

    # Queries the search API refused. Threaded into the coverage ledger below so
    # a cut-off run is reported as cut off, not as empty.
    search_failures: List[str] = []
    fetched = await _retrieve_evidence(
        request, window, context, known_urls=known_urls, failures=search_failures
    )

    hard_facts, analyst_opinions, hiring_items, other_articles, prepared, stats = (
        await _route_and_collect(
            fetched, window.window_start.isoformat(), company_label,
            request.company_description, aliases, request.meeting_purpose,
        )
    )

    # The own-careers probe, the quote and the incidental harvest each depend only
    # on what retrieval already produced, so they run together further below
    # instead of one after another.
    # Stored evidence was retrieved on an earlier run; it belongs to the same
    # company and the same window, so it is merged rather than re-fetched.
    #
    # A stored fact whose publication date could not be recovered used to be
    # dropped here, which made the store lossy: 74% of one measured company's
    # facts were undated, so every run silently shrank the evidence set it had
    # already paid to collect (35 stored → 28 usable on the next run). Undated
    # facts are now reused as-is. The window filter already ran before they were
    # stored, so they were inside the window when they were admitted; re-checking
    # a date we do not have is not a check, it is a deletion.
    hard_facts = _merge_reused_facts(list(stored_facts or []), hard_facts)
    analyst_opinions = _merge_reused_facts(list(stored_opinions or []), analyst_opinions)

    # A promise is not an event. Splitting them here keeps stated intent out of
    # the evidence the model reasons over, so a recommendation can never rest on
    # something the company merely said it would do. The promises are still
    # delivered, in their own lane, for the reader to weigh.
    hard_facts, forward_looking = split_forward_looking(hard_facts)
    if forward_looking:
        logger.info(
            "Forward-looking statements separated | company=%r | promises=%s | events=%s",
            company_label,
            len(forward_looking),
            len(hard_facts),
        )

    # Three stages below are independent of each other and only depend on what
    # retrieval already produced:
    #
    #   * the quote needs the company name and its country,
    #   * the own-careers probe needs the fetched result set,
    #   * the incidental harvest needs the articles routed to someone else.
    #
    # Run in parallel, because waiting for each in turn is pure latency: measured
    # on a Wipro run they cost 15.8s + 15.2s + 18.0s one after another, and none
    # of them reads the others' output.

    # The fact merge depends only on the routed facts — not on the quote, the
    # careers probe, the incidental harvest or its corroboration. Start it here
    # so its dedup model calls overlap those stages instead of following them:
    # measured on a full run, merge and corroboration each cost several seconds
    # and neither reads the other's output.
    merge_task: Optional["asyncio.Task"] = None
    if hard_facts:
        merge_task = asyncio.create_task(
            merge_duplicate_facts(hard_facts, protected=len(stored_facts or []))
        )

    quote_item, probed_items, harvested = await asyncio.gather(
        _fetch_quote_fact(request, window, company_label, press_jurisdiction),
        _probe_own_board(window, hiring_items, company_label, fetched, aliases),
        _harvest_incidental_stage(window, other_articles, company_label, hard_facts),
    )

    if probed_items:
        hiring_items.extend(probed_items)

    # Postings already stored are part of the evidence set the brief is built
    # from; reload them so a run that fetched nothing new keeps the same fact
    # base — and the same evidence fingerprint — as the run that stored them.
    hiring_items = _merge_reused_facts(list(stored_hiring or []), hiring_items)

    incidental, incidental_stats = harvested
    if incidental and window.needs_fetch:
        incidental = await corroborate_incidental_facts(
            incidental,
            window.fetch_start.isoformat(),
            window.fetch_end.isoformat(),
            company_label,
            known_urls=known_urls,
        )

    # Same-name businesses share these words, so a sentence that names our
    # company may be about another one entirely. The caller's description is the
    # only thing that distinguishes them, so it filters the trailing reference
    # block. Nothing here can reach the brief itself: these are leads beside it.
    if incidental and request.company_description.strip():
        incidental = filter_by_entity(
            incidental, request.company_description, company_label
        )

    # Two stages, in the order the reader benefits from them.
    #
    # First the fact base itself is merged: the same fact reported by five
    # outlets becomes one entry carrying all five links, and the fuller telling
    # wins because it holds more of the detail.
    if merge_task is not None:
        hard_facts, merge_stats = await merge_task
        logger.info(
            "Hard fact merge | before=%s | after=%s",
            merge_stats["considered"],
            len(hard_facts),
        )

    # Then incidental mentions are checked against the merged base: a one-line
    # mention adds nothing once the fact itself is already stored with its
    # sources, so it is dropped. A mention that says something the base does not
    # is kept, because it is its own fact.
    if incidental and hard_facts:
        duplicate_indices = await drop_duplicate_facts(
            [item.content for item in hard_facts],
            [item.content for item in incidental],
        )
        if duplicate_indices:
            dropped_set = set(duplicate_indices)
            incidental = [
                item
                for index, item in enumerate(incidental)
                if index not in dropped_set
            ]
            logger.info(
                "Incidental dedup | dropped=%s | remaining=%s",
                len(dropped_set),
                len(incidental),
            )

    coverage_report = build_coverage_report(
        total_facts=len(hard_facts),
        distinct_sources=_count_sources(hard_facts),
        identity=identity,
        has_hiring=bool(hiring_items),
        has_legal=_mentions_legal(hard_facts),
        has_opinions=bool(analyst_opinions),
        preliminary=window.preliminary,
        window_start=window.window_start,
        window_end=window.available_end,
        search_failures=search_failures,
    )
    logger.info(
        "Coverage | level=%s | facts=%s | sources=%s | missing=%s | checks=%s",
        coverage_report.level,
        coverage_report.total_facts,
        coverage_report.distinct_sources,
        coverage_report.lanes_missing,
        len(coverage_report.checks_to_run),
    )

    fact_base = FactBase(
        company_id=_build_company_id(request.company_name),
        last_refresh_date=datetime.now(timezone.utc),
        hard_facts=hard_facts,
        analyst_opinions=analyst_opinions,
        hiring=hiring_items,
        quote=quote_item,
        conflicts=[],
        incidental_facts=incidental,
        forward_looking=forward_looking,
        company_aliases=list(aliases or []),
        coverage=CoverageRecord(
            level=coverage_report.level,
            total_facts=coverage_report.total_facts,
            distinct_sources=coverage_report.distinct_sources,
            can_support_leverage=coverage_report.can_support_leverage,
            lanes_missing=coverage_report.lanes_missing,
            notes=coverage_report.notes,
            checks_to_run=coverage_report.checks_to_run,
            search_failures=coverage_report.search_failures,
        ),
    )

    from .conflict_detection import detect_fact_conflicts

    fact_base.conflicts = detect_fact_conflicts(fact_base)

    logger.info(
        "Ingestion complete | company_id=%s | extracted=%s | skipped=%s | "
        "duplicate=%s | stale_source=%s | stale_fact=%s | reused_facts=%s | "
        "hard_facts=%s | analyst_opinions=%s | hiring=%s | incidental=%s | conflicts=%s",
        fact_base.company_id,
        stats["extracted"],
        stats["skipped"],
        stats["duplicate"],
        stats["stale_source"],
        stats["stale_fact"],
        len(stored_facts or []),
        len(fact_base.hard_facts),
        len(fact_base.analyst_opinions),
        len(fact_base.hiring),
        len(fact_base.incidental_facts),
        len(fact_base.conflicts),
    )
    return fact_base


async def _fetch_quote_fact(
    request: BriefingRequest,
    window: EvidenceWindow,
    company_label: str,
    press_jurisdiction: Optional[str],
) -> Optional[FactItem]:
    """Resolve the symbol and fetch its price, or return None."""
    if not window.needs_fetch:
        return None
    ticker = request.ticker.strip()
    if not ticker:
        match = await asyncio.to_thread(
            resolve_ticker, company_label, press_jurisdiction or ""
        )
        ticker = match.symbol if match else ""
        if ticker:
            logger.info(
                "Ticker resolved from the name | company=%r | symbol=%s",
                company_label,
                ticker,
            )
    if not ticker:
        return None
    quote = await asyncio.to_thread(fetch_quote, ticker)
    if quote is None:
        return None
    return FactItem(
        content=quote.to_line(),
        source_url=quote.source_url,
        publish_date=quote.as_of,
    )


async def _probe_own_board(
    window: EvidenceWindow,
    hiring_items: List[FactItem],
    company_label: str,
    fetched: List[dict],
    aliases: Optional[List[str]],
) -> List[FactItem]:
    """Read the company's own board when the hiring lane is still empty."""
    if not (window.needs_fetch and not hiring_items):
        return []
    probed = await _probe_own_careers(company_label, fetched, aliases)
    if probed:
        logger.info("Hiring from the company's own board | roles=%s", len(probed))
    return probed


async def _harvest_incidental_stage(
    window: EvidenceWindow,
    other_articles: List[dict],
    company_label: str,
    hard_facts: List[FactItem],
) -> Tuple[List[IncidentalFact], dict]:
    """Facts about us found inside other companies' articles."""
    return await harvest_incidental_facts(
        other_articles,
        company_label,
        window.window_start.isoformat(),
        already_collected=[item.content for item in hard_facts],
    )


def _count_sources(facts: List[FactItem]) -> int:
    """Count distinct outlets across a fact list, including merged sources."""
    hosts: set[str] = set()
    for item in facts:
        for url in item.all_sources():
            hosts.add(host_of(url))
    return len(hosts)


# Words that mark a fact as legal or regulatory rather than merely financial.
LEGAL_MARKERS = (
    "lawsuit",
    "litigation",
    "court",
    "settlement",
    "fine",
    "penalty",
    "investigation",
    "probe",
    "antitrust",
    "regulator",
    "recall",
    "warning letter",
    "subpoena",
)


def _mentions_legal(facts: List[FactItem]) -> bool:
    """True when at least one fact reports legal or regulatory exposure."""
    return any(
        match_word(item.content, marker)
        for item in facts
        for marker in LEGAL_MARKERS
    )


def _merge_reused_facts(
    stored: List[FactItem],
    fresh: List[FactItem],
) -> List[FactItem]:
    """Fold previously stored facts into a freshly fetched set.

    Stored facts come first so a run that retrieves nothing at all still
    produces a usable fact base. Exact duplicates keep the stored entry, and a
    fresh telling that extends a stored one replaces it.
    """
    merged: List[FactItem] = list(stored)
    normalized = [dedup_key(item.content) for item in merged]

    for item in fresh:
        key = dedup_key(item.content)
        if key in normalized:
            continue

        twin_index = find_prefix_twin(normalized, item.content)
        if twin_index is not None:
            merged[twin_index] = item
            normalized[twin_index] = key
            continue

        merged.append(item)
        normalized.append(key)

    return merged

