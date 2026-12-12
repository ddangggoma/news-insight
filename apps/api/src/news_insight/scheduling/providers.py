"""Shared API providers: one budget and one back-off for every source on the same API.

Seventy-odd OpenAlex search sources and nine Crossref ones were polled and validated as if
each had the API to itself (2026-10-05): OpenAlex now meters an unauthenticated client at
1,000 credits a day (a search costs 10) and Crossref's public pool allows one request a
second, so 47 candidates failed validation with HTTP 429. Collection and validation now draw
from one token bucket per provider, and a 429 with Retry-After pauses the whole provider.
"""

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import redis

from news_insight.scheduling.redis_guards import TOKEN_BUCKET
from news_insight.sources.enums import AccessMethod


@dataclass(frozen=True)
class Provider:
    per_day: float  # sustained requests per day
    burst: int  # requests allowed back to back
    validate_per_batch: int  # candidates per auto-validation batch
    min_interval_seconds: int = 0  # floor on each source's poll interval


PROVIDERS: dict[str, Provider] = {
    # 1,000 credits a day without a key, 10 per search: about 90 searches, a tenth kept back
    # and each search source polls once a day (76 sources on 2026-10-05)
    "api.openalex.org": Provider(
        per_day=90, burst=3, validate_per_batch=2, min_interval_seconds=24 * 3600
    ),
    # public pool 1 request/s (polite pool with mailto is more); stay well under it
    "api.crossref.org": Provider(per_day=30 * 60 * 24, burst=1, validate_per_batch=5),
    # arXiv asks for one request every 3 s on one connection; 41 category searches polled
    # back to back drew 429s and timeouts until 38 of them paused (2026-10-29). New listings
    # appear once a day, so each category polls every 6 hours, one request a minute at most.
    "export.arxiv.org": Provider(
        per_day=24 * 60, burst=1, validate_per_batch=3, min_interval_seconds=6 * 3600
    ),
    # Threads logged-out pages (collect/threads.py): about 1,200 requests a day are planned
    # (2026-11-18), so one a minute on average, two back to back, no source more than hourly;
    # a login wall or 429 backs off every Threads source together.
    "www.threads.com": Provider(
        per_day=24 * 60, burst=2, validate_per_batch=2, min_interval_seconds=3600
    ),
}
# with a free OpenAlex key ($1 a day, 10x): about 900 searches, so sources poll every 6 hours
OPENALEX_WITH_KEY = Provider(
    per_day=900, burst=5, validate_per_batch=10, min_interval_seconds=6 * 3600
)


# Buckets that are not hostnames, so no source maps to them by URL:
# - OpenAlex single-work lookups (research.enrich, plan 19): a singleton costs no credits, so
#   they draw from a bucket of their own (2000 an hour) and never from the search budget above;
#   a 429 still pauses the whole host ("api.openalex.org").
# - Threads read through a logged-in browser on the host (collect/ego.py, 2026-12-07 pilot):
#   never shared with the logged-out crawl ("www.threads.com"); each keyword every 6 hours.
OPENALEX_WORKS = "api.openalex.org/works"
EGO_THREADS = "ego:threads"
BUCKETS: dict[str, Provider] = {
    OPENALEX_WORKS: Provider(per_day=2000 * 24, burst=2000, validate_per_batch=0),
    EGO_THREADS: Provider(
        per_day=100, burst=1, validate_per_batch=1, min_interval_seconds=6 * 3600
    ),
}


def provider(host: str) -> Provider:
    from news_insight.config import get_settings

    if host == "api.openalex.org" and get_settings().openalex_api_key:
        return OPENALEX_WITH_KEY
    return BUCKETS.get(host) or PROVIDERS[host]


MAX_BACKOFF_SECONDS = 24 * 3600


def provider_host(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return host if host in PROVIDERS else None


def min_interval(url: str) -> int:
    host = provider_host(url)
    return provider(host).min_interval_seconds if host else 0


def source_provider(method: AccessMethod, url: str) -> str | None:
    """The budget a source draws from: host-browser sources have one of their own.

    The pilot is Threads-only, so every HOST_BROWSER source lands in `ego:threads`; a second
    host-browser site needs its own bucket (for example `ego:<host>`).
    """
    if method is AccessMethod.HOST_BROWSER:
        return EGO_THREADS
    return provider_host(url)


def source_min_interval(method: AccessMethod, url: str) -> int:
    key = source_provider(method, url)
    return provider(key).min_interval_seconds if key else 0


class ProviderGate:
    """Token bucket and back-off flag per provider host, in Redis."""

    def __init__(
        self,
        client: redis.Redis,
        *,
        clock: Callable[[], float] | None = None,
        prefix: str = "provider:",
    ) -> None:
        import time

        self._client = client
        self._clock = clock or time.time
        self._prefix = prefix
        self._bucket = client.register_script(TOKEN_BUCKET)

    def backoff_seconds(self, host: str) -> int:
        ttl = self._client.ttl(f"{self._prefix}backoff:{host}")
        return int(ttl) if isinstance(ttl, int) and ttl > 0 else 0

    def back_off(self, host: str, seconds: int) -> None:
        seconds = max(1, min(int(seconds), MAX_BACKOFF_SECONDS))
        key = f"{self._prefix}backoff:{host}"
        current = self.backoff_seconds(host)
        if seconds > current:
            self._client.set(key, "1", ex=seconds)

    def try_acquire(self, host: str) -> bool:
        budget = provider(host)
        allowed = self._bucket(
            keys=[f"{self._prefix}bucket:{host}"],
            args=[budget.burst, budget.per_day / 86400, self._clock()],
        )
        return bool(allowed == 1)

    def wait_seconds(self, host: str) -> int:
        """Time until the next token at the sustained rate."""
        return max(60, int(86400 / provider(host).per_day))
