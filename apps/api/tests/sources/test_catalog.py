from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from news_insight.collect.presets import effective_config
from news_insight.sources.catalog import (
    DEFAULT_CATALOG_PATH,
    Catalog,
    load_catalog,
    seed_catalog,
)
from news_insight.sources.enums import (
    AccessMethod,
    Region,
    SourceStatus,
    Track,
    ValidationOutcome,
    ValidationStage,
)
from news_insight.sources.ladder import CheckResult, record_check
from news_insight.sources.models import Source

ENTRY = """
  - key: example-news
    name: Example News
    track: news
    category: independent_media
    access_method: feed
    endpoint_url: https://www.example.com/feed.xml
    official_domain: example.com
    operator: Example Media Inc.
    region: global_en
    language: en
    poll_class: news
    dx_relevance: 모바일·가전 제품 동향을 다루는 테크 미디어
    terms_url: https://www.example.com/terms
    storage_right: excerpt_allowed
"""


def write_catalog(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(f"version: 1\nsources:{body}", encoding="utf-8")
    return path


def test_load_valid_catalog(tmp_path: Path) -> None:
    catalog = load_catalog(write_catalog(tmp_path, ENTRY))

    assert [entry.key for entry in catalog.sources] == ["example-news"]
    assert catalog.sources[0].track is Track.NEWS


def test_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="duplicate source keys: example-news"):
        load_catalog(write_catalog(tmp_path, ENTRY + ENTRY))


def test_unknown_fields_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        load_catalog(write_catalog(tmp_path, ENTRY + "    surprise: true\n"))


def test_non_http_endpoint_is_rejected(tmp_path: Path) -> None:
    body = ENTRY.replace("https://www.example.com/feed.xml", "ftp://example.com/feed.xml")

    with pytest.raises(ValidationError, match="absolute http"):
        load_catalog(write_catalog(tmp_path, body))


def test_bundled_catalog_loads_and_covers_every_track() -> None:
    catalog = load_catalog(DEFAULT_CATALOG_PATH)

    assert {entry.track for entry in catalog.sources} == set(Track)


def test_english_fediverse_hashtags_are_global() -> None:
    """mastodon.social is hosted in Germany, but its English hashtag timelines are worldwide
    (2026-10-27 audit: Mastodon toots were 88 % of the "유럽·기타" items)."""
    entries = load_catalog(DEFAULT_CATALOG_PATH).sources
    fediverse = [e for e in entries if e.access_method is AccessMethod.ACTIVITYPUB]

    assert fediverse
    assert {
        e.key for e in fediverse if e.language == "en" and e.region is not Region.GLOBAL_EN
    } == set()


@pytest.mark.db
def test_seed_creates_candidates_and_is_idempotent(db_session: Session, tmp_path: Path) -> None:
    catalog = load_catalog(write_catalog(tmp_path, ENTRY))

    first = seed_catalog(db_session, catalog)
    second = seed_catalog(db_session, catalog)

    source = db_session.scalars(select(Source).where(Source.key == "example-news")).one()
    assert first.created == ["example-news"]
    assert (second.created, second.updated, second.reset) == ([], [], [])
    assert source.status is SourceStatus.CANDIDATE
    assert source.validation_stage is ValidationStage.UNVERIFIED


@pytest.mark.db
def test_seed_updates_descriptive_fields_without_reset(db_session: Session, tmp_path: Path) -> None:
    seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY)))
    source = db_session.scalars(select(Source).where(Source.key == "example-news")).one()
    record_check(db_session, source, ValidationStage.V0, CheckResult(passed=True))

    renamed = ENTRY.replace("name: Example News", "name: Example News Daily")
    result = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, renamed)))

    assert result.updated == ["example-news"]
    assert source.name == "Example News Daily"
    assert source.validation_stage is ValidationStage.V0


@pytest.mark.db
def test_seed_resets_validation_when_endpoint_changes(db_session: Session, tmp_path: Path) -> None:
    seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY)))
    source = db_session.scalars(select(Source).where(Source.key == "example-news")).one()
    record_check(db_session, source, ValidationStage.V0, CheckResult(passed=True))

    moved = ENTRY.replace("/feed.xml", "/rss.xml")
    result = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, moved)))

    assert result.reset == ["example-news"]
    assert source.validation_stage is ValidationStage.UNVERIFIED
    assert source.validation_events[-1].outcome is ValidationOutcome.RESET


def test_catalog_model_requires_version_1() -> None:
    with pytest.raises(ValidationError):
        Catalog.model_validate({"version": 2, "sources": []})


def test_unknown_preset_is_rejected(tmp_path: Path) -> None:
    body = ENTRY + "    config:\n      preset: nope\n"

    with pytest.raises(ValidationError, match="unknown preset 'nope'"):
        load_catalog(write_catalog(tmp_path, body))


def test_bundled_presets_resolve_and_github_declares_its_token() -> None:
    entries = {entry.key: entry for entry in load_catalog(DEFAULT_CATALOG_PATH).sources}

    for entry in entries.values():
        effective_config(entry.config)
    assert entries["github-advisories-pip"].config["auth"] == {"secret": "GITHUB_TOKEN"}
    assert entries["arxiv-cs-ai"].endpoint_url.startswith("https://export.arxiv.org/api/query")


def test_bundled_catalog_covers_track_targets() -> None:
    from collections import Counter

    from news_insight.sources.portfolio import TRACK_TARGETS

    counts = Counter(entry.track for entry in load_catalog(DEFAULT_CATALOG_PATH).sources)

    for track, target in TRACK_TARGETS.items():
        assert counts[track] >= target, f"{track.value}: {counts[track]}/{target}"


@pytest.mark.db
def test_prune_retires_removed_sources_and_reseed_revives(
    db_session: Session, tmp_path: Path
) -> None:
    other = ENTRY.replace("key: example-news", "key: other-news").replace(
        "www.example.com/feed.xml", "www.other.com/feed.xml"
    )
    seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY + other)))
    source = db_session.scalars(select(Source).where(Source.key == "other-news")).one()
    record_check(db_session, source, ValidationStage.V0, CheckResult(passed=True))

    kept = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY)))
    pruned = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY)), prune=True)
    again = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY)), prune=True)

    assert kept.retired == [] and pruned.retired == ["other-news"] and again.retired == []
    assert source.status is SourceStatus.RETIRED
    assert source.paused_reason == "removed from catalog"

    back = seed_catalog(db_session, load_catalog(write_catalog(tmp_path, ENTRY + other)))
    assert back.revived == ["other-news"]
    assert source.status is SourceStatus.CANDIDATE and source.paused_reason is None
    assert source.validation_stage is ValidationStage.UNVERIFIED


EGO_SLUGS = {
    "2nm-process", "advanced-packaging", "ai-accelerator", "ai-quantization", "ai-smartphone",
    "ai-wearable", "dexterous-robot", "euv-lithography", "fine-tuning", "foundation-model",
    "gpu-cluster", "matter-protocol", "multi-agent", "neuromorphic-computing", "on-device-ai",
    "reasoning-model", "retrieval-augmented-generation", "robot-foundation-model",
    "robotic-exoskeleton", "semiconductor-foundry", "small-language-model",
    "software-defined-vehicle", "solid-state-battery", "synthetic-data",
}  # fmt: skip


def test_the_ego_pilot_moves_only_the_zero_result_keywords() -> None:
    host = {
        entry.key: entry
        for entry in load_catalog().sources
        if entry.access_method is AccessMethod.HOST_BROWSER
    }

    assert set(host) == {f"threads-search-{slug}" for slug in EGO_SLUGS}
    for entry in host.values():
        assert entry.config["mode"] == "threads"
        assert entry.config["via"] == "ego"
        assert entry.config["min_interval_minutes"] == 360
        assert entry.endpoint_url.startswith("https://www.threads.com/search?q=")
