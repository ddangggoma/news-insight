import json
import shlex
from pathlib import Path

import pytest
import redis

from news_insight.collect.contracts import CollectContext, CollectorError
from news_insight.collect.ego import (
    TRIP_KEY,
    TRIP_SECONDS,
    EgoRunner,
    EgoThreadsCollector,
    EgoTrip,
)
from tests.collect.test_threads import NOW, SEARCH, block, post


def fake_ego(tmp_path: Path, answer: dict | None, *, exit_code: int = 0, sleep: int = 0) -> Path:
    """A stand-in `ego-browser`: saves the script it is given and prints a canned result."""
    script = tmp_path / "ego-browser"
    lines = ["#!/bin/sh", f"cat > {shlex.quote(str(tmp_path / 'stdin.js'))}"]
    if sleep:
        lines.append(f"sleep {sleep}")
    lines.append("echo '[ego-browser:notice] Ego Lite update is available (current 2.2.1).'")
    if answer is not None:
        lines.append(f"printf '%s\\n' {shlex.quote('NI_RESULT ' + json.dumps(answer))}")
    lines.append(f"exit {exit_code}")
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    return script


def page_answer(url: str = SEARCH, *, blocks=None, wall: bool = False, space_id: int = 7) -> dict:
    return {
        "space_id": space_id,
        "url": url,
        "title": "Threads",
        "blocks": [block([post()])] if blocks is None else blocks,
        "wall": wall,
    }


@pytest.fixture
def alerts() -> list[tuple[str, str]]:
    return []


@pytest.fixture
def trip(redis_client: redis.Redis, alerts: list[tuple[str, str]]) -> EgoTrip:
    return EgoTrip(redis_client, lambda title, message: alerts.append((title, message)))


def runner(tmp_path: Path, binary: Path, *, timeout: float = 10) -> EgoRunner:
    return EgoRunner(
        binary=binary,
        profile="news-insight-threads",
        state_path=tmp_path / "state" / "ego-threads.json",
        timeout=timeout,
    )


def collect(reader, trip: EgoTrip):
    context = CollectContext(
        endpoint_url=SEARCH, config={"mode": "threads", "max_age_days": 14}, now=NOW
    )
    return EgoThreadsCollector(reader, trip).collect(context)


def sent(tmp_path: Path) -> dict:
    """The JSON input baked into the script the fake binary received."""
    text = (tmp_path / "stdin.js").read_text()
    start = text.index("const INPUT = ") + len("const INPUT = ")
    return json.loads(text[start : text.index(";\n", start)])


def test_reads_posts_from_the_blocks_the_browser_returns(tmp_path: Path, trip: EgoTrip) -> None:
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer()))

    result = collect(reader, trip)

    assert [item.stable_id for item in result.items] == ["DfAbc1"]
    assert sent(tmp_path)["url"] == SEARCH
    assert (
        sent(tmp_path)["space_id"] is None and sent(tmp_path)["profile"] == "news-insight-threads"
    )
    collect(reader, trip)
    assert sent(tmp_path)["space_id"] == 7  # the space is kept between runs
    assert trip.active() is None


@pytest.mark.parametrize(
    "answer",
    [
        page_answer("https://www.threads.com/login?next=%2Fsearch"),
        page_answer("https://www.threads.com/accounts/suspended/"),
        page_answer("https://www.threads.com/challenge/"),
        page_answer(wall=True),
        {"error": "needs_user"},
        {"error": "profile_missing", "matches": 0},
    ],
)
def test_anything_needing_a_human_stops_every_source_for_a_week(
    tmp_path: Path, trip: EgoTrip, alerts: list, redis_client: redis.Redis, answer: dict
) -> None:
    reader = runner(tmp_path, fake_ego(tmp_path, answer))

    with pytest.raises(CollectorError) as caught:
        collect(reader, trip)

    assert caught.value.code == "account_blocked" and caught.value.retryable
    assert trip.active() is not None
    assert 0 < redis_client.ttl(TRIP_KEY) <= TRIP_SECONDS
    assert len(alerts) == 1


def test_a_tripped_account_never_starts_the_browser(tmp_path: Path, trip: EgoTrip) -> None:
    trip.trip("checkpoint seen")
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer()))

    with pytest.raises(CollectorError) as caught:
        collect(reader, trip)

    assert caught.value.code == "account_blocked"
    assert not (tmp_path / "stdin.js").exists()


def test_a_page_without_post_data_backs_off_without_tripping(tmp_path: Path, trip: EgoTrip) -> None:
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer(blocks=['{"other": 1}'])))

    with pytest.raises(CollectorError) as caught:
        collect(reader, trip)

    assert caught.value.code == "rate_limited"
    assert trip.active() is None


@pytest.mark.parametrize(
    ("answer", "exit_code", "sleep", "timeout"),
    [
        (None, 0, 0, 10),  # no result line
        (page_answer(), 1, 0, 10),  # non-zero exit
        (page_answer(), 0, 3, 1),  # timeout
        ({"error": "script_failed", "message": "EGO_PAGE_UNRESPONSIVE"}, 0, 0, 10),
    ],
)
def test_an_unreachable_browser_is_retried_later(
    tmp_path: Path, trip: EgoTrip, answer, exit_code: int, sleep: int, timeout: float
) -> None:
    binary = fake_ego(tmp_path, answer, exit_code=exit_code, sleep=sleep)

    with pytest.raises(CollectorError) as caught:
        collect(runner(tmp_path, binary, timeout=timeout), trip)

    assert caught.value.code == "unavailable" and caught.value.retry_after == 600
    assert trip.active() is None


def test_a_missing_binary_is_unavailable(tmp_path: Path, trip: EgoTrip) -> None:
    with pytest.raises(CollectorError) as caught:
        collect(runner(tmp_path, tmp_path / "nowhere" / "ego-browser"), trip)

    assert caught.value.code == "unavailable"


def test_urls_reach_the_script_only_as_json(tmp_path: Path, trip: EgoTrip) -> None:
    hostile = 'https://www.threads.com/search?q=a"b`c</script>${x}'
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer()))

    reader.visit(hostile)

    script = (tmp_path / "stdin.js").read_text()
    assert "__INPUT__" not in script
    assert sent(tmp_path)["url"] == hostile
    assert hostile not in script  # never pasted raw, only inside the JSON literal


def test_finish_closes_the_space_and_never_raises(tmp_path: Path) -> None:
    reader = runner(tmp_path, fake_ego(tmp_path, {"finished": True}))

    reader.finish()

    assert sent(tmp_path)["action"] == "finish"
    runner(tmp_path, tmp_path / "nowhere").finish()  # unavailable: swallowed


def test_trip_alerts_once_and_reset_clears_it(trip: EgoTrip, alerts: list) -> None:
    trip.trip("first")
    trip.trip("second")

    assert trip.active() == "first" and len(alerts) == 1
    trip.reset()
    assert trip.active() is None
