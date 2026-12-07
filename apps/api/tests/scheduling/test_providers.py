import pytest
import redis

from news_insight.scheduling.providers import (
    EGO_THREADS,
    PROVIDERS,
    ProviderGate,
    min_interval,
    provider,
    provider_host,
    source_min_interval,
    source_provider,
)
from news_insight.sources.enums import AccessMethod

pytestmark = pytest.mark.redis


def test_shared_api_hosts_are_recognised() -> None:
    assert provider_host("https://api.openalex.org/works?search=x") == "api.openalex.org"
    assert provider_host("https://API.crossref.org/works") == "api.crossref.org"
    assert provider_host("https://www.example.com/feed") is None
    assert min_interval("https://api.openalex.org/works") == 86_400
    assert min_interval("https://www.example.com/feed") == 0
    assert provider_host("https://export.arxiv.org/api/query?search_query=cat:cs.LG") == (
        "export.arxiv.org"
    )
    assert min_interval("https://export.arxiv.org/api/query") == 6 * 3600


def test_one_budget_for_every_source_on_a_provider(redis_client: redis.Redis) -> None:
    now = [1000.0]
    gate = ProviderGate(redis_client, clock=lambda: now[0])
    burst = PROVIDERS["api.openalex.org"].burst

    assert [gate.try_acquire("api.openalex.org") for _ in range(burst + 1)] == [True] * burst + [
        False
    ]
    assert gate.try_acquire("api.crossref.org")  # another provider, another bucket
    now[0] += gate.wait_seconds("api.openalex.org")
    assert gate.try_acquire("api.openalex.org")


def test_back_off_keeps_the_longest_wait(redis_client: redis.Redis) -> None:
    gate = ProviderGate(redis_client)

    gate.back_off("api.openalex.org", 44_947)  # OpenAlex Retry-After until its daily reset
    gate.back_off("api.openalex.org", 60)

    assert 44_900 < gate.backoff_seconds("api.openalex.org") <= 44_947
    assert gate.backoff_seconds("api.crossref.org") == 0


def test_an_openalex_key_raises_the_budget_and_travels_as_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from news_insight.collect.context import provider_headers
    from news_insight.config import get_settings
    from news_insight.scheduling.providers import OPENALEX_WITH_KEY, provider

    settings = get_settings()
    monkeypatch.setattr(settings, "openalex_api_key", "")
    assert provider("api.openalex.org") is PROVIDERS["api.openalex.org"]
    assert provider_headers("https://api.openalex.org/works?search=x") == {}

    monkeypatch.setattr(settings, "openalex_api_key", "test-key")
    assert provider("api.openalex.org") is OPENALEX_WITH_KEY
    assert min_interval("https://api.openalex.org/works") == 6 * 3600
    assert provider_headers("https://api.openalex.org/works?search=x") == {
        "Authorization": "Bearer test-key"
    }
    assert provider_headers("https://api.crossref.org/works") == {}
    assert provider("api.crossref.org") is PROVIDERS["api.crossref.org"]


THREADS = "https://www.threads.com/search?q=AI%20chip&serp_type=default"


def test_host_browser_threads_has_a_budget_of_its_own() -> None:
    assert source_provider(AccessMethod.HOST_BROWSER, THREADS) == EGO_THREADS
    assert source_provider(AccessMethod.CRAWLER, THREADS) == "www.threads.com"
    budget = provider(EGO_THREADS)
    assert (budget.per_day, budget.burst, budget.validate_per_batch) == (100, 1, 1)
    assert source_min_interval(AccessMethod.HOST_BROWSER, THREADS) == 6 * 3600
    assert source_min_interval(AccessMethod.FEED, "https://www.example.com/feed.xml") == 0
