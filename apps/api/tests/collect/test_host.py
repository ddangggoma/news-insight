from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest
import redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from news_insight.collect.contracts import CollectorError
from news_insight.collect.ego import (
    UNAVAILABLE_RETRY,
    EgoPage,
    EgoPageFailed,
    EgoTrip,
    EgoUnavailable,
)
from news_insight.collect.host import STALE_KEY, run_host, stale_alert
from news_insight.collect.models import DeadLetter, FetchOutcome, FetchRun, SourceRuntime
from news_insight.collect.registry import HOST_METHODS
from news_insight.collect.service import collect_source
from news_insight.scheduling.providers import EGO_THREADS
from news_insight.sources.enums import (
    AccessMethod,
    SourceStatus,
    ValidationOutcome,
    ValidationStage,
)
from news_insight.sources.models import Source, SourceValidationEvent
from tests.collect.test_service import Budget, FakeGate, StubCollector
from tests.collect.test_threads import NOW, block, post
from tests.factories import build_source
from tests.helpers import mock_fetcher

pytestmark = pytest.mark.db


class FakeReader:
    def __init__(self, *pages: EgoPage) -> None:
        self.pages = list(pages)
        self.visited: list[str] = []
        self.finished = 0

    def visit(self, url: str) -> EgoPage:
        self.visited.append(url)
        page = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        return EgoPage(url=page.url or url, title=page.title, blocks=page.blocks, wall=page.wall)

    def finish(self) -> None:
        self.finished += 1


GOOD = EgoPage(
    url="",
    title="Threads",
    blocks=[block([post(f"Df{n}", hours_ago=n) for n in range(1, 4)])],
    wall=False,
)
LOGIN = EgoPage(url="https://www.threads.com/login?next=%2F", title="Log in", blocks=[], wall=False)


def scope_for(db_session: Session):
    @contextmanager
    def scope() -> Iterator[Session]:
        with db_session.begin_nested():
            yield db_session

    return scope


def add_host(session: Session, slug: str, **overrides: Any) -> Source:
    source = build_source(
        key=f"threads-search-{slug}",
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url=f"https://www.threads.com/search?q={slug}&serp_type=default",
        official_domain="threads.com",
        config={"mode": "threads", "max_age_days": 14, "probe_max_age_days": 14},
        **{"validation_stage": ValidationStage.V3, **overrides},
    )
    session.add(source)
    session.flush()
    return source


def html_fetcher():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html></html>")

    return mock_fetcher(handler)


@pytest.fixture
def alerts() -> list[tuple[str, str]]:
    return []


@pytest.fixture
def trip(redis_client: redis.Redis, alerts: list) -> EgoTrip:
    return EgoTrip(redis_client, lambda title, message: alerts.append((title, message)))


def run(db_session: Session, reader: FakeReader, trip: EgoTrip, **overrides: Any):
    pauses: list[float] = []
    values: dict[str, Any] = {
        "reader": reader,
        "trip": trip,
        "gate": FakeGate(),
        "fetcher": html_fetcher(),
        "limiter": Budget(),
        "now": NOW,
        "sleep": pauses.append,
        "uniform": lambda low, high: 90.0,
        **overrides,
    }
    return run_host(scope_for(db_session), **values), pauses


def test_validates_a_new_host_candidate_through_the_browser(
    db_session: Session, trip: EgoTrip
) -> None:
    source = add_host(db_session, "ai-chip", validation_stage=ValidationStage.UNVERIFIED)
    reader = FakeReader(GOOD)

    stats, pauses = run(db_session, reader, trip)

    assert stats.validated == 1
    assert source.validation_stage is ValidationStage.V3
    # validated, then not collected again in the same run: its first collection waits 6 hours
    assert reader.visited == [source.endpoint_url] and reader.finished == 1
    runtime = db_session.get(SourceRuntime, source.id)
    assert runtime is not None and runtime.next_due_at == NOW + timedelta(hours=6)


def test_collects_due_sources_one_visit_at_a_time(db_session: Session, trip: EgoTrip) -> None:
    first, second = add_host(db_session, "a"), add_host(db_session, "b")
    reader = FakeReader(GOOD)

    stats, pauses = run(db_session, reader, trip)

    assert stats.collected == 2 and stats.outcomes == {"success": 2}
    assert sorted(reader.visited) == sorted([first.endpoint_url, second.endpoint_url])
    assert pauses == [90.0]  # a pause between visits, none before the first
    assert reader.finished == 1


def test_never_visits_more_than_the_limit(db_session: Session, trip: EgoTrip) -> None:
    for slug in ("a", "b", "c", "d"):
        add_host(db_session, slug)
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip, limit=3)

    assert len(reader.visited) == 3 and stats.collected == 3


def test_a_tripped_account_skips_the_whole_run(db_session: Session, trip: EgoTrip) -> None:
    add_host(db_session, "a")
    trip.trip("checkpoint seen")
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip)

    assert stats.skipped == "tripped: checkpoint seen"
    assert reader.visited == [] and reader.finished == 0


def test_a_login_wall_stops_the_rest_of_the_run(db_session: Session, trip: EgoTrip) -> None:
    add_host(db_session, "a")
    add_host(db_session, "b")
    reader = FakeReader(LOGIN)

    stats, _ = run(db_session, reader, trip)

    assert len(reader.visited) == 1
    assert trip.active() is not None
    assert stats.outcomes == {"account_blocked": 1}


def test_without_budget_nothing_is_visited(db_session: Session, trip: EgoTrip) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    add_host(db_session, "due")
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip, gate=FakeGate(allow=False))

    assert reader.visited == []
    assert stats.deferred == 1 and stats.outcomes == {"provider_budget": 1}


def test_container_sources_are_never_touched(db_session: Session, trip: EgoTrip) -> None:
    feed = build_source(key="feed", validation_stage=ValidationStage.V3)
    db_session.add(feed)
    db_session.flush()
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip)

    assert reader.visited == [] and stats.collected == 0
    assert db_session.get(SourceRuntime, feed.id) is None


def test_alerts_once_a_day_when_nothing_succeeded_for_a_day(
    db_session: Session, redis_client: redis.Redis, alerts: list
) -> None:
    source = add_host(db_session, "a", status=SourceStatus.CANDIDATE)
    db_session.add(
        SourceRuntime(
            source_id=source.id,
            next_due_at=NOW,
            interval_seconds=21600,
            last_success_at=NOW - timedelta(hours=25),
        )
    )
    db_session.flush()
    notify = lambda title, message: alerts.append((title, message))  # noqa: E731

    assert stale_alert(db_session, now=NOW, client=redis_client, notify=notify)
    assert not stale_alert(db_session, now=NOW, client=redis_client, notify=notify)
    assert len(alerts) == 1 and redis_client.ttl(STALE_KEY) > 0


def test_no_alert_while_collection_is_recent(
    db_session: Session, redis_client: redis.Redis, alerts: list
) -> None:
    source = add_host(db_session, "a")
    db_session.add(
        SourceRuntime(
            source_id=source.id,
            next_due_at=NOW,
            interval_seconds=21600,
            last_success_at=NOW - timedelta(hours=2),
        )
    )
    db_session.flush()

    assert not stale_alert(
        db_session, now=NOW, client=redis_client, notify=lambda t, m: alerts.append((t, m))
    )


def test_climbs_at_most_one_candidate_per_run(db_session: Session, trip: EgoTrip) -> None:
    first = add_host(db_session, "n1", validation_stage=ValidationStage.UNVERIFIED)
    second = add_host(db_session, "n2", validation_stage=ValidationStage.UNVERIFIED)
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip)

    assert stats.validated == 1
    assert len(reader.visited) == 1
    stages = {first.validation_stage, second.validation_stage}
    assert ValidationStage.UNVERIFIED in stages


class TokenGate(FakeGate):
    """A budget with a fixed number of tokens, like the ego:threads bucket (burst=1)."""

    def __init__(self, tokens: int) -> None:
        super().__init__()
        self.tokens = tokens

    def try_acquire(self, host: str) -> bool:
        if self.tokens <= 0:
            return False
        self.tokens -= 1
        return True


class FailingReader(FakeReader):
    """Raises an unexpected error on the first visit, reads normally afterwards."""

    def visit(self, url: str) -> EgoPage:
        if not self.visited:
            self.visited.append(url)
            raise RuntimeError("browser exploded")
        return super().visit(url)


def budget_runs(db_session: Session) -> list[str | None]:
    return [r.error_code for r in db_session.scalars(select(FetchRun))]


def test_an_empty_budget_ends_the_collect_loop(db_session: Session, trip: EgoTrip) -> None:
    for slug in ("a", "b", "c"):
        add_host(db_session, slug)
    reader = FakeReader(GOOD)

    stats, pauses = run(db_session, reader, trip, gate=TokenGate(1))

    assert len(reader.visited) == 1
    assert len(pauses) <= 1
    assert budget_runs(db_session).count("provider_budget") <= 1


def test_the_validation_visit_counts_toward_the_limit(db_session: Session, trip: EgoTrip) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    for slug in ("a", "b", "c"):
        add_host(db_session, slug)
    reader = FakeReader(GOOD)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10), limit=3)

    assert stats.validated == 1
    assert len(reader.visited) <= 3
    assert stats.collected == 2


def test_a_trip_during_validation_stops_the_collect_phase(
    db_session: Session, trip: EgoTrip
) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    for slug in ("a", "b", "c"):
        add_host(db_session, slug)
    reader = FakeReader(LOGIN)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10))

    assert trip.active() is not None
    assert len(reader.visited) == 1
    assert stats.collected == 0


def test_an_unexpected_error_in_one_source_does_not_stop_the_next(
    db_session: Session, trip: EgoTrip
) -> None:
    add_host(db_session, "a")
    add_host(db_session, "b")
    reader = FailingReader(GOOD)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10))

    assert stats.errors == 1
    assert len(reader.visited) == 2
    assert stats.collected == 1


def test_an_unexpected_error_in_a_climb_does_not_block_collection(
    db_session: Session, trip: EgoTrip
) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    add_host(db_session, "due")
    reader = FailingReader(GOOD)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10))

    assert stats.errors == 1 and stats.validated == 0
    assert stats.collected == 1


class UnavailableReader(FakeReader):
    """ego lite is down: every visit ends `unavailable`."""

    def visit(self, url: str) -> EgoPage:
        self.visited.append(url)
        raise EgoUnavailable("ego-browser not found")


def test_unavailable_stops_the_collect_run_and_backs_off_the_browser(
    db_session: Session, trip: EgoTrip
) -> None:
    for slug in ("a", "b", "c"):
        add_host(db_session, slug)
    reader = UnavailableReader(GOOD)
    gate = FakeGate()

    stats, _ = run(db_session, reader, trip, gate=gate)

    assert len(reader.visited) == 1
    assert stats.outcomes == {"unavailable": 1}
    assert stats.skipped is None and stats.browser_down  # stale_alert still runs
    assert gate.backed_off == [(EGO_THREADS, UNAVAILABLE_RETRY)]
    assert trip.active() is None


def test_unavailable_during_a_climb_stops_the_run_and_backs_off(
    db_session: Session, trip: EgoTrip
) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    add_host(db_session, "due")
    reader = UnavailableReader(GOOD)
    gate = FakeGate()

    stats, _ = run(db_session, reader, trip, gate=gate)

    assert len(reader.visited) == 1
    assert stats.collected == 0
    assert gate.backed_off == [(EGO_THREADS, UNAVAILABLE_RETRY)]


def failing_collect(session: Session, source: Source, code: str, now: Any, **extra: Any):
    stub = StubCollector(CollectorError(code, "browser trouble", retryable=True, retry_after=600))
    return collect_source(
        session,
        source,
        fetcher=html_fetcher(),
        limiter=Budget(),
        now=now,
        collector_factory=lambda method, _fetcher: stub,
        **extra,
    )


def test_a_host_source_never_dead_letters_or_pauses_on_browser_failures(
    db_session: Session,
) -> None:
    source = add_host(db_session, "a")
    codes = ["unavailable"] * 6 + ["account_blocked", "unavailable", "account_blocked"]
    for step, code in enumerate(codes):
        done = failing_collect(
            db_session, source, code, NOW + timedelta(days=step), allow_methods=HOST_METHODS
        )
        assert done.error_code == code and done.outcome is FetchOutcome.FAILED
    assert db_session.scalar(select(func.count()).select_from(DeadLetter)) == 0
    assert source.status is SourceStatus.CANDIDATE
    runtime = db_session.get(SourceRuntime, source.id)
    assert runtime is not None and runtime.consecutive_failures == 0
    assert runtime.next_due_at > NOW + timedelta(days=len(codes) - 1)


def test_a_container_source_still_dead_letters_after_repeated_unavailable(
    db_session: Session,
) -> None:
    source = build_source(key="feed-x", validation_stage=ValidationStage.V3)
    db_session.add(source)
    db_session.flush()
    for step in range(8):
        failing_collect(db_session, source, "unavailable", NOW + timedelta(days=step))
    assert db_session.scalar(select(func.count()).select_from(DeadLetter)) >= 1


def break_trip(trip: EgoTrip, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(reason: str) -> None:
        raise redis.ConnectionError("down")

    monkeypatch.setattr(trip, "trip", broken)


def test_a_failing_trip_write_stops_the_collect_run(
    db_session: Session, trip: EgoTrip, monkeypatch: pytest.MonkeyPatch
) -> None:
    for slug in ("a", "b", "c"):
        add_host(db_session, slug)
    reader = FakeReader(LOGIN)
    break_trip(trip, monkeypatch)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10))

    assert len(reader.visited) == 1 and stats.errors == 1


def test_a_failing_trip_write_during_a_climb_stops_the_run(
    db_session: Session, trip: EgoTrip, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    add_host(db_session, "due")
    reader = FakeReader(LOGIN)
    break_trip(trip, monkeypatch)

    stats, _ = run(db_session, reader, trip, gate=TokenGate(10))

    assert len(reader.visited) == 1 and stats.collected == 0


def test_finish_is_skipped_when_the_browser_was_never_used(
    db_session: Session, trip: EgoTrip
) -> None:
    # a climb takes a visit slot, but stops at V1 (no page read) when the terms check fails
    add_host(db_session, "new", validation_stage=ValidationStage.UNVERIFIED)
    reader = FakeReader(GOOD)

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    stats, _ = run(db_session, reader, trip, fetcher=mock_fetcher(refuse))

    assert stats.validated == 1
    assert reader.visited == [] and reader.finished == 0


class PageFailsReader(FakeReader):
    def visit(self, url: str) -> EgoPage:
        self.visited.append(url)
        raise EgoPageFailed("script_failed: timeout")


def test_a_page_level_failure_goes_through_the_normal_path_and_the_run_goes_on(
    db_session: Session, trip: EgoTrip
) -> None:
    for slug in ("a", "b"):
        add_host(db_session, slug)
    reader = PageFailsReader(GOOD)
    gate = FakeGate()

    stats, _ = run(db_session, reader, trip, gate=gate)

    assert len(reader.visited) == 2
    assert stats.outcomes == {"page_failed": 2} and not stats.browser_down
    assert gate.backed_off == []
    runtimes = db_session.scalars(select(SourceRuntime)).all()
    assert [r.consecutive_failures for r in runtimes] == [1, 1]


def test_a_source_that_keeps_failing_on_its_page_reaches_the_dead_letters(
    db_session: Session,
) -> None:
    source = add_host(db_session, "a")
    for step in range(8):
        failing_collect(
            db_session,
            source,
            "page_failed",
            NOW + timedelta(days=step),
            allow_methods=HOST_METHODS,
        )
    assert db_session.scalar(select(func.count()).select_from(DeadLetter)) >= 1


def add_validation(session: Session, source: Source, at: Any) -> None:
    session.add(
        SourceValidationEvent(
            source_id=source.id,
            stage=ValidationStage.V3,
            outcome=ValidationOutcome.PASSED,
            created_at=at,
        )
    )
    session.flush()


def test_alerts_when_host_sources_passed_v3_a_day_ago_but_never_collected(
    db_session: Session, redis_client: redis.Redis, alerts: list
) -> None:
    source = add_host(db_session, "a", status=SourceStatus.CANDIDATE)
    add_validation(db_session, source, NOW - timedelta(hours=25))
    notify = lambda title, message: alerts.append((title, message))  # noqa: E731

    assert stale_alert(db_session, now=NOW, client=redis_client, notify=notify)
    assert not stale_alert(db_session, now=NOW, client=redis_client, notify=notify)
    assert len(alerts) == 1


def test_no_alert_for_a_host_source_that_passed_v3_recently(
    db_session: Session, redis_client: redis.Redis, alerts: list
) -> None:
    source = add_host(db_session, "a", status=SourceStatus.CANDIDATE)
    add_validation(db_session, source, NOW - timedelta(hours=2))

    assert not stale_alert(
        db_session, now=NOW, client=redis_client, notify=lambda t, m: alerts.append((t, m))
    )
