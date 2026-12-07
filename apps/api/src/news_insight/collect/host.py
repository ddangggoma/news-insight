"""One host run for host-browser sources (collect/ego.py), launchd every 10 minutes.

Candidates below V3 climb the ladder with the browser collector; due sources at V3+ are
collected. One browser visit at a time, at most `limit` per run, a random 60-120 s pause
between visits, inside the ego:threads budget. A trip (login wall, checkpoint) ends the run.
"""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from news_insight.collect.contracts import Collector
from news_insight.collect.dispatch import claim_due_sources
from news_insight.collect.ego import EgoThreadsCollector, EgoTrip, Notify, PageReader
from news_insight.collect.models import SourceRuntime
from news_insight.collect.registry import HOST_METHODS
from news_insight.collect.service import collect_source, ensure_runtime
from news_insight.net.safe_fetch import SafeFetcher
from news_insight.scheduling.providers import (
    EGO_THREADS,
    ProviderGate,
    provider,
    source_min_interval,
)
from news_insight.scheduling.redis_guards import RateLimiter
from news_insight.sources.autovalidate import SessionScope, due_candidates
from news_insight.sources.enums import AccessMethod, ValidationStage
from news_insight.sources.models import Source
from news_insight.sources.service import climb

logger = logging.getLogger(__name__)

PAUSE_SECONDS = (60.0, 120.0)
OUT_OF_BUDGET = frozenset({"provider_budget", "provider_backoff"})
STALE_AFTER = timedelta(hours=24)
STALE_KEY = "ego:threads:stale-alert"


@dataclass
class HostStats:
    skipped: str | None = None
    validated: int = 0
    collected: int = 0
    deferred: int = 0
    outcomes: dict[str, int] = field(default_factory=dict)
    stale_alert: bool = False
    errors: int = 0


def run_host(
    open_session: SessionScope,
    *,
    reader: PageReader,
    trip: EgoTrip,
    gate: ProviderGate,
    fetcher: SafeFetcher,
    limiter: RateLimiter,
    now: datetime,
    limit: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    uniform: Callable[[float, float], float] = random.uniform,
) -> HostStats:
    stats = HostStats()
    stopped = trip.active()
    if stopped is not None:
        stats.skipped = f"tripped: {stopped}"
        return stats

    def browser(_method: AccessMethod, _fetcher: SafeFetcher) -> Collector:
        return EgoThreadsCollector(reader, trip)

    visits = 0

    def pace() -> None:
        nonlocal visits
        if visits:
            sleep(uniform(*PAUSE_SECONDS))
        visits += 1

    try:
        with open_session() as session:
            # at most validate_per_batch (1) V3 climbs per run; auto_validate never sees these
            per_run = min(limit, provider(EGO_THREADS).validate_per_batch)
            candidates = due_candidates(session, now=now, limit=per_run, host=True)
        for source_id in candidates:
            if visits >= limit or trip.active() is not None:
                break
            if gate.backoff_seconds(EGO_THREADS) or not gate.try_acquire(EGO_THREADS):
                stats.deferred += 1
                break
            pace()
            try:
                with open_session() as session:
                    source = session.get(Source, source_id)
                    if source is None:
                        continue
                    climb(session, source, fetcher=fetcher, now=now, collector_factory=browser)
                    stats.validated += 1
                    if source.validation_stage is ValidationStage.V3:
                        # the V3 check just read the page: the first collection waits a full
                        # interval instead of visiting it again minutes later
                        runtime = ensure_runtime(session, source, now)
                        runtime.next_due_at = now + timedelta(
                            seconds=source_min_interval(source.access_method, source.endpoint_url)
                        )
            except Exception:  # noqa: BLE001 - one broken candidate must not stop the run
                logger.exception("host climb failed for source %s", source_id)
                stats.errors += 1
        remaining = limit - visits
        if remaining > 0 and trip.active() is None:
            with open_session() as session:
                due = claim_due_sources(session, now, limit=remaining, methods=HOST_METHODS)
            for source_id in due:
                if trip.active() is not None:
                    break
                try:
                    with open_session() as session:
                        source = session.get(Source, source_id)
                        if source is None:
                            continue
                        if not gate.backoff_seconds(EGO_THREADS):
                            pace()
                        run = collect_source(
                            session,
                            source,
                            fetcher=fetcher,
                            limiter=limiter,
                            now=now,
                            collector_factory=browser,
                            gate=gate,
                            allow_methods=HOST_METHODS,
                        )
                        key = run.error_code or run.outcome.value
                        stats.outcomes[key] = stats.outcomes.get(key, 0) + 1
                        stats.collected += 1
                except Exception:  # noqa: BLE001 - one broken source must not stop the run
                    logger.exception("host collection failed for source %s", source_id)
                    stats.errors += 1
                    continue
                if key in OUT_OF_BUDGET:
                    # every remaining source shares the ego:threads budget and back-off
                    break
    finally:
        if visits:
            reader.finish()
    return stats


def stale_alert(session: Session, *, now: datetime, client: redis.Redis, notify: Notify) -> bool:
    """Once a day, when host-browser sources have collected before but not in the last day
    (ego lite closed, the Mac asleep or restarted)."""
    last = session.scalar(
        select(func.max(SourceRuntime.last_success_at))
        .join(Source, Source.id == SourceRuntime.source_id)
        .where(Source.access_method.in_(list(HOST_METHODS)))
    )
    if last is None or last >= now - STALE_AFTER:
        return False
    if not client.set(STALE_KEY, "1", nx=True, ex=int(STALE_AFTER.total_seconds())):
        return False
    notify(
        "Threads 로그인 수집 멈춤",
        f"{last:%m-%d %H:%M} UTC 이후 24시간 넘게 수집이 없습니다. "
        "ego lite가 켜져 있는지, launchd 작업이 도는지 확인하세요.",
    )
    return True
