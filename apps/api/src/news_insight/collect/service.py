"""Collect one source: rate budget → collector → seen-ledger ingest → schedule / retry / DLQ."""

import logging
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from news_insight.collect.context import collect_context
from news_insight.collect.contracts import CollectorError
from news_insight.collect.models import DeadLetter, FetchOutcome, FetchRun, SourceRuntime
from news_insight.collect.registry import (
    HOST_METHODS,
    SUPPORTED_METHODS,
    CollectorFactory,
    collector_for,
)
from news_insight.content.ingest import IngestStats, ingest_items
from news_insight.content.models import Item
from news_insight.net.safe_fetch import SafeFetcher
from news_insight.scheduling.policy import (
    MAX_RETRIES,
    initial_interval,
    is_idle,
    next_interval,
    retry_delay,
)
from news_insight.scheduling.providers import ProviderGate, source_min_interval, source_provider
from news_insight.scheduling.redis_guards import RateLimiter
from news_insight.secrets import SecretError
from news_insight.sources.enums import STAGE_ORDER, AccessMethod, SourceStatus, ValidationStage
from news_insight.sources.ladder import is_schedulable, pause_source
from news_insight.sources.models import Source

COLLECTABLE_STAGES = frozenset(STAGE_ORDER[STAGE_ORDER.index(ValidationStage.V3) :])
LOCAL_RATE_LIMIT_DELAY = timedelta(seconds=60)
MESSAGE_LIMIT = 2000
log = logging.getLogger(__name__)
PAUSING_CODES = frozenset({"selector_drift", "config_error"})
# The host browser's own trouble (ego lite down, the Threads account needing a person) says
# nothing about a source: for a host-browser source it only delays the next try, with no
# retry count, dead letter or pause (a night's outage would pause all 24 for good, because
# `unavailable` is not a transient pause code). collect/host.py backs the browser off and
# stops the run; the 7-day trip (collect/ego.py) stops account_blocked.
BROWSER_CODES = frozenset({"unavailable", "account_blocked"})
# A wrong content type is often a temporary maintenance or consent page: two strikes, not one.
SECOND_STRIKE_CODES = frozenset({"blocked_mime"})
MAX_RETRY_AFTER = timedelta(hours=24)


def is_collectable(source: Source, methods: frozenset[AccessMethod] = SUPPORTED_METHODS) -> bool:
    """V3+ candidates collect in canary mode; active sources must be V6. The containers pass
    their methods; the host passes HOST_METHODS (collect/host.py)."""
    if source.access_method not in methods:
        return False
    if source.validation_stage not in COLLECTABLE_STAGES:
        return False
    if source.status is SourceStatus.ACTIVE:
        return source.validation_stage is ValidationStage.V6
    return source.status is SourceStatus.CANDIDATE


def ensure_runtime(session: Session, source: Source, now: datetime) -> SourceRuntime:
    runtime = session.get(SourceRuntime, source.id)
    if runtime is None:
        runtime = SourceRuntime(
            source_id=source.id,
            next_due_at=now,
            interval_seconds=initial_interval(source.poll_class),
            consecutive_failures=0,
            consecutive_idle=0,
        )
        session.add(runtime)
        session.flush()
    return runtime


PAGE_METHODS = frozenset({AccessMethod.CRAWLER, AccessMethod.SITEMAP})
KNOWN_ID_LIMIT = 2000
# A page source whose listing yields nothing unseen run after run has drifted: the endpoint
# froze (an archive sitemap) or new articles no longer parse. Until 2026-10-27 such runs
# counted as success (12 sources answered 0 items on every run for a week). Sources that
# publish rarely set `config.quiet_days`.
EMPTY_RUN_LIMIT = 10
QUIET_DAYS = 7


def source_floor(source: Source) -> int:
    """`config.min_interval_minutes`: a source polled less often than its class allows (the
    Threads keywords poll hourly or every four hours, 2026-11-18)."""
    minutes = source.config.get("min_interval_minutes")
    return int(minutes) * 60 if minutes else 0


def known_stable_ids(session: Session, source: Source) -> frozenset[str]:
    """Recent stable ids of a page-based source, so crawlers only fetch unseen articles."""
    if source.access_method not in PAGE_METHODS:
        return frozenset()
    statement = (
        select(Item.stable_id)
        .where(Item.source_id == source.id)
        .order_by(Item.first_seen_at.desc())
        .limit(KNOWN_ID_LIMIT)
    )
    return frozenset(session.scalars(statement))


def went_quiet(session: Session, source: Source, now: datetime) -> str | None:
    """Why an active page source counts as drifted, after an empty successful run."""
    if source.access_method not in PAGE_METHODS:
        return None
    succeeded = (FetchRun.source_id == source.id, FetchRun.outcome == FetchOutcome.SUCCESS)
    productive = session.scalar(
        select(func.max(FetchRun.started_at)).where(*succeeded, FetchRun.items_seen > 0)
    )
    empty = select(func.count(), func.min(FetchRun.started_at)).where(
        *succeeded, FetchRun.items_seen == 0
    )
    if productive is not None:
        empty = empty.where(FetchRun.started_at > productive)
    runs, since = session.execute(empty).one()
    days = float(source.config.get("quiet_days", QUIET_DAYS))
    if runs < EMPTY_RUN_LIMIT or since is None or since > now - timedelta(days=days):
        return None
    return f"no unseen items in {runs} runs since {since:%Y-%m-%d}"


def collect_source(
    session: Session,
    source: Source,
    *,
    fetcher: SafeFetcher,
    limiter: RateLimiter,
    now: datetime,
    collector_factory: CollectorFactory = collector_for,
    gate: ProviderGate | None = None,
    allow_methods: frozenset[AccessMethod] = SUPPORTED_METHODS,
) -> FetchRun:
    runtime = ensure_runtime(session, source, now)
    run = FetchRun(
        source_id=source.id,
        started_at=now,
        attempt=runtime.consecutive_failures + 1,
        canary=not is_schedulable(source),
        outcome=FetchOutcome.SKIPPED,
    )
    session.add(run)
    session.flush()
    runtime.last_attempt_at = now
    runtime.lease_until = None

    if not is_collectable(source, allow_methods):
        return _finish(session, run, now, error_code="not_collectable")
    domain = urlsplit(source.endpoint_url).hostname or ""
    provider = (
        source_provider(source.access_method, source.endpoint_url) if gate is not None else None
    )
    if provider is not None and gate is not None:
        # one budget and one back-off for every source on a shared API (OpenAlex, Crossref)
        # or on the host browser's own ego:threads budget
        waiting = gate.backoff_seconds(provider)
        if waiting:
            runtime.next_due_at = now + timedelta(seconds=waiting)
            return _finish(session, run, now, error_code="provider_backoff")
        if not gate.try_acquire(provider):
            runtime.next_due_at = now + timedelta(seconds=gate.wait_seconds(provider))
            return _finish(session, run, now, error_code="provider_budget")
    override = source.config.get("rate_per_minute")
    if not limiter.try_acquire(domain, per_minute=int(override) if override else None):
        runtime.next_due_at = now + LOCAL_RATE_LIMIT_DELAY
        return _finish(session, run, now, error_code="local_rate_limit")

    try:
        context = collect_context(
            source,
            now=now,
            etag=runtime.etag,
            last_modified=runtime.last_modified,
            last_success_at=runtime.last_success_at,
            known_ids=known_stable_ids(session, source),
        )
    except (SecretError, ValueError) as exc:
        error = CollectorError("config_error", str(exc), retryable=False)
        return _handle_failure(session, source, runtime, run, error, now)
    try:
        result = collector_factory(source.access_method, fetcher).collect(context)
    except CollectorError as exc:
        if provider is not None and gate is not None and exc.code == "rate_limited":
            gate.back_off(provider, exc.retry_after or gate.wait_seconds(provider))
        return _handle_failure(session, source, runtime, run, exc, now)

    stats = (
        IngestStats()
        if result.not_modified
        else ingest_items(session, source, result.items, fetch_run=run, now=now, canary=run.canary)
    )
    run.outcome = FetchOutcome.NOT_MODIFIED if result.not_modified else FetchOutcome.SUCCESS
    run.http_status = result.status_code
    run.elapsed_ms = result.elapsed_ms
    run.items_seen = stats.seen
    run.items_new = stats.new
    run.items_updated = stats.updated
    run.items_unchanged = stats.unchanged
    run.items_incomplete = result.incomplete + stats.rejected
    run.duplicate_urls = stats.duplicate_urls
    if run.outcome is FetchOutcome.SUCCESS and not stats.seen and not run.canary:
        quiet = went_quiet(session, source, now)
        if quiet is not None:
            error = CollectorError("selector_drift", quiet, retryable=False)
            return _handle_failure(session, source, runtime, run, error, now)

    idle = is_idle(
        not_modified=result.not_modified, new_items=stats.new, updated_items=stats.updated
    )
    runtime.interval_seconds = max(
        next_interval(source.poll_class, runtime.interval_seconds, idle=idle, new_items=stats.new),
        # a shared API's (or the ego:threads host browser's) daily budget split over its sources
        source_min_interval(source.access_method, source.endpoint_url),
        source_floor(source),
    )
    runtime.consecutive_failures = 0
    runtime.consecutive_idle = runtime.consecutive_idle + 1 if idle else 0
    runtime.etag = result.etag or runtime.etag
    runtime.last_modified = result.last_modified or runtime.last_modified
    runtime.last_success_at = now
    runtime.next_due_at = now + timedelta(seconds=runtime.interval_seconds)
    _recover_letters(session, source, now)
    return _finish(session, run, now + timedelta(milliseconds=result.elapsed_ms))


def _recover_letters(session: Session, source: Source, now: datetime) -> None:
    """A success ends the failure: its open letters close, so "repeated" in _handle_failure
    means the same failure with no success in between. Until 2026-10-29 letters stayed open
    after the source recovered, and one Europe PMC outage weeks later paused 80 searches."""
    session.execute(
        update(DeadLetter)
        .where(DeadLetter.source_id == source.id, DeadLetter.resolved_at.is_(None))
        .values(resolved_at=now, resolution="recovered")
    )


def _handle_failure(
    session: Session,
    source: Source,
    runtime: SourceRuntime,
    run: FetchRun,
    exc: CollectorError,
    now: datetime,
) -> FetchRun:
    message = str(exc)[:MESSAGE_LIMIT]
    run.outcome = FetchOutcome.FAILED
    run.http_status = exc.status_code
    run.error_message = message
    if source.access_method in HOST_METHODS and exc.code in BROWSER_CODES:
        delay = timedelta(seconds=retry_delay(1))
        if exc.retry_after:
            delay = max(delay, min(timedelta(seconds=exc.retry_after), MAX_RETRY_AFTER))
        runtime.next_due_at = now + delay
        return _finish(session, run, now, error_code=exc.code)
    pauses = exc.code in PAUSING_CODES or (
        exc.code.startswith("blocked_") and exc.code not in SECOND_STRIKE_CODES
    )
    if exc.retryable and not pauses and run.attempt <= MAX_RETRIES:
        runtime.consecutive_failures = run.attempt
        delay = timedelta(seconds=retry_delay(run.attempt))
        if exc.retry_after:
            delay = max(delay, min(timedelta(seconds=exc.retry_after), MAX_RETRY_AFTER))
        runtime.next_due_at = now + delay
        return _finish(session, run, now, error_code=exc.code)

    # The same unresolved failure again: fold it into the open letter and stop polling the
    # source, so a blocked site is not hit (and the DLQ not refilled) on every interval.
    open_letter = session.scalars(
        select(DeadLetter).where(
            DeadLetter.source_id == source.id,
            DeadLetter.error_code == exc.code,
            DeadLetter.resolved_at.is_(None),
        )
    ).first()
    if open_letter is not None:
        open_letter.attempts += run.attempt
        open_letter.fetch_run_id = run.id
        open_letter.error_message = message
        pauses = True
    else:
        session.add(
            DeadLetter(
                source_id=source.id,
                fetch_run_id=run.id,
                error_code=exc.code,
                error_message=message,
                attempts=run.attempt,
            )
        )
    run.outcome = FetchOutcome.DEAD_LETTERED
    runtime.consecutive_failures = 0
    runtime.next_due_at = now + timedelta(seconds=runtime.interval_seconds)
    if pauses:
        prefix = "repeated " if open_letter is not None else ""
        pause_source(session, source, reason=f"{prefix}{exc.code}: {message}"[:500])
    return _finish(session, run, now, error_code=exc.code)


def _finish(
    session: Session, run: FetchRun, finished_at: datetime, *, error_code: str | None = None
) -> FetchRun:
    run.finished_at = finished_at
    if error_code is not None:
        run.error_code = error_code
    session.flush()
    if run.outcome in (FetchOutcome.FAILED, FetchOutcome.DEAD_LETTERED):
        log.warning(
            "collect failed",
            extra={
                "source_id": run.source_id,
                "outcome": run.outcome.value,
                "error_code": run.error_code,
                "attempt": run.attempt,
            },
        )
    return run
