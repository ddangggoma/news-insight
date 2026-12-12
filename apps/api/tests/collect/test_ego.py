import json
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import redis

from news_insight.collect.contracts import CollectContext, CollectorError
from news_insight.collect.ego import (
    SCRIPT,
    TRIP_KEY,
    TRIP_SECONDS,
    EgoPageFailed,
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


class Untripped:
    def active(self) -> None:
        return None


def runner(tmp_path: Path, binary: Path, *, timeout: float = 10) -> EgoRunner:
    return EgoRunner(
        trip=Untripped(),  # type: ignore[arg-type]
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
        page_answer("https://www.threads.com/checkpoint/"),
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
        (page_answer(), 1, 0, 10),  # clean result but non-zero exit: the exit code decides
        (page_answer(), 0, 3, 1),  # timeout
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
    assert trip.active() is None


def test_a_binary_that_cannot_start_is_unavailable_not_a_trip(
    tmp_path: Path, trip: EgoTrip
) -> None:
    binary = tmp_path / "ego-browser"
    binary.write_text("#!/bin/sh\n")  # not executable: PermissionError

    with pytest.raises(CollectorError) as caught:
        collect(runner(tmp_path, binary), trip)

    assert caught.value.code == "unavailable" and trip.active() is None


def test_a_human_needed_result_trips_even_when_the_exit_code_is_bad(
    tmp_path: Path, trip: EgoTrip
) -> None:
    binary = fake_ego(tmp_path, page_answer("https://www.threads.com/login"), exit_code=1)

    with pytest.raises(CollectorError) as caught:
        collect(runner(tmp_path, binary), trip)

    assert caught.value.code == "account_blocked" and trip.active() is not None


def test_the_script_error_code_is_in_the_message(tmp_path: Path) -> None:
    answer = {"error": "script_failed", "code": "EGO_PAGE_UNRESPONSIVE", "message": "boom"}
    reader = runner(tmp_path, fake_ego(tmp_path, answer))

    with pytest.raises(EgoPageFailed, match="EGO_PAGE_UNRESPONSIVE"):
        reader.visit(SEARCH)


def test_a_string_space_id_is_saved_and_sent_back(tmp_path: Path) -> None:
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer(space_id="sp-9")))  # type: ignore[arg-type]

    reader.visit(SEARCH)
    reader.visit(SEARCH)

    assert sent(tmp_path)["space_id"] == "sp-9"


def test_a_corrupt_state_file_means_a_fresh_space(tmp_path: Path) -> None:
    state = tmp_path / "state" / "ego-threads.json"
    state.parent.mkdir()
    state.write_text("{not json")
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer()))

    reader.visit(SEARCH)

    assert sent(tmp_path)["space_id"] is None
    assert json.loads(state.read_text()) == {"space_id": 7}  # rewritten, no crash


def test_a_state_file_that_cannot_be_written_keeps_the_visit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "state").write_text("a file where the directory should be")
    reader = runner(tmp_path, fake_ego(tmp_path, page_answer()))

    with caplog.at_level(logging.WARNING):
        page = reader.visit(SEARCH)

    assert page.blocks and "not saved" in caplog.text


def test_a_failing_alert_does_not_undo_the_trip(redis_client: redis.Redis) -> None:
    def boom(title: str, message: str) -> None:
        raise RuntimeError("ntfy down")

    broken = EgoTrip(redis_client, boom)

    broken.trip("checkpoint")

    assert broken.active() == "checkpoint"


def test_finish_does_not_start_the_browser_while_tripped(tmp_path: Path, trip: EgoTrip) -> None:
    trip.trip("checkpoint")
    reader = EgoRunner(
        binary=fake_ego(tmp_path, {"finished": True}),
        profile="news-insight-threads",
        state_path=tmp_path / "state.json",
        trip=trip,
    )

    reader.finish()

    assert not (tmp_path / "stdin.js").exists()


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


# --- the script itself, run in real node against a fake ego (skipped without node) -----------

NODE = shutil.which("node") or str(Path.home() / ".nvm/versions/node/v22.16.0/bin/node")
needs_node = pytest.mark.skipif(not os.path.exists(NODE), reason="node not installed")

HARNESS = """
const calls = [];
const state = JSON.parse(process.env.NI_FAKE);
const page = {
  async goto(url) {
    calls.push(["goto", url]);
    if (state.gotoFails) throw new Error("net::ERR_FAILED");
  },
  async waitForFunction() {},
  async evaluate(fn, arg) {
    globalThis.location = { href: state.url };
    globalThis.document = {
      title: "t",
      body: { innerText: state.text },
      querySelectorAll: () => [],
    };
    return fn(arg);
  },
};
const task = (id) => ({
  spaceId: state.noSpaceId ? undefined : id,
  pages: async () => [page],
  newPage: async () => page,
  finish: async () => { calls.push(["finish", id]); },
});
globalThis.ego = {
  listProfiles: async () => (state.bareProfiles ? state.profiles : { profiles: state.profiles }),
  createTaskSpace: async (name, profileId) => {
    calls.push(["create", name, profileId]);
    if (state.createdOwner !== null && state.createdOwner !== undefined) {
      created.push({ id: 99, name, ownership: state.createdOwner, profileId });
    }
    return { id: 99 };
  },
};
const created = [];
globalThis.listTaskSpaces = async () =>
  Array.isArray(state.spaces) ? [...state.spaces, ...created] : state.spaces;
globalThis.taskSpace = async (id) => { calls.push(["open", id]); return task(id); };
"""

EPILOGUE = 'console.log("NI_CALLS " + JSON.stringify(calls));\n'
PROFILE = {"id": "p1", "name": "news-insight-threads"}
OURS = {"id": 7, "name": "news-insight threads", "ownership": "agent", "profileId": "p1"}


def run_script(
    action: str = "visit",
    *,
    spaces: list | None = None,
    profiles: list | None = None,
    space_id: int | str | None = 7,
    text: str = "hello",
    no_space_id: bool = False,
    goto_fails: bool = False,
    bare_profiles: bool = False,
    created_owner: str | None = "agent",
) -> tuple[dict, list]:
    payload = {
        "action": action,
        "url": SEARCH,
        "profile": "news-insight-threads",
        "space_name": "news-insight threads",
        "space_id": space_id,
        "containers": ["searchResults"],
        "markers": ["confirm it's you"],
        "max_blocks": 20,
        "max_chars": 1000,
    }
    fake = {
        "profiles": [PROFILE] if profiles is None else profiles,
        "spaces": [OURS] if spaces is None else spaces,
        "url": SEARCH,
        "text": text,
        "noSpaceId": no_space_id,
        "gotoFails": goto_fails,
        "bareProfiles": bare_profiles,
        "createdOwner": created_owner,
    }
    code = HARNESS + SCRIPT.replace("__INPUT__", json.dumps(payload)) + EPILOGUE
    out = subprocess.run(
        [NODE, "--input-type=module", "-"],
        input=code,
        capture_output=True,
        text=True,
        env={**os.environ, "NI_FAKE": json.dumps(fake)},
        timeout=30,
        check=True,
    )
    lines = out.stdout.splitlines()
    result = next(json.loads(x[10:]) for x in lines if x.startswith("NI_RESULT "))
    calls = next(json.loads(x[9:]) for x in lines if x.startswith("NI_CALLS "))
    return result, calls


@needs_node
def test_script_reuses_a_saved_space_that_is_ours() -> None:
    result, calls = run_script()

    assert result["space_id"] == 7 and not any(c[0] == "create" for c in calls)


@needs_node
def test_script_matches_numeric_and_string_ids_alike() -> None:
    result, calls = run_script(space_id="7")

    assert result["space_id"] == 7  # the entry's own id, found through the string "7"
    assert not any(c[0] == "create" for c in calls)


@needs_node
@pytest.mark.parametrize("profiles", [[], [PROFILE, dict(PROFILE, id="p2")]])
def test_script_checks_the_profile_even_with_a_saved_space(profiles: list) -> None:
    result, calls = run_script(profiles=profiles)

    assert result["error"] == "profile_missing"
    assert not any(c[0] in ("open", "create", "goto") for c in calls)


@needs_node
@pytest.mark.parametrize("owner", ["user", "agentDelegatedToUser"])
def test_script_reports_a_human_owned_saved_space(owner: str) -> None:
    result, calls = run_script(spaces=[dict(OURS, ownership=owner)])

    assert result == {"error": "needs_user"}
    assert not any(c[0] in ("open", "create", "goto") for c in calls)


@needs_node
@pytest.mark.parametrize(
    "entry",
    [
        dict(OURS, name="someone else's"),
        dict(OURS, profileId="p2"),
        dict(OURS, profileId=None, profile_id="p2"),
        dict(OURS, profileId=None, profile={"id": "p2"}),
    ],
)
def test_script_makes_a_fresh_space_instead_of_touching_a_foreign_one(entry: dict) -> None:
    result, calls = run_script(spaces=[entry])

    assert ["create", "news-insight threads", "p1"] in calls
    assert not any(c == ["open", 7] for c in calls)
    assert result["space_id"] == 99


@needs_node
def test_script_makes_a_fresh_space_when_the_saved_one_is_gone() -> None:
    result, calls = run_script(spaces=[], space_id=None)

    assert result["space_id"] == 99


@needs_node
@pytest.mark.parametrize("entry", [dict(OURS, name="other"), dict(OURS, profileId="p2")])
def test_script_finish_closes_only_our_own_space(entry: dict) -> None:
    result, calls = run_script("finish", spaces=[entry])
    assert result == {"finished": False} and not any(c[0] == "finish" for c in calls)

    result, calls = run_script("finish")
    assert result == {"finished": True} and ["finish", 7] in calls


@needs_node
def test_script_sees_a_wall_written_with_a_typographic_apostrophe() -> None:
    result, _ = run_script(text="Please confirm it\u2019s you to go on")

    assert result["wall"] is True
    assert run_script(text="all good")[0]["wall"] is False


@needs_node
def test_script_treats_a_profile_without_an_id_as_missing() -> None:
    for space_id in (7, None):
        result, calls = run_script(profiles=[{"name": "news-insight-threads"}], space_id=space_id)

        assert result["error"] == "profile_missing"
        assert not any(c[0] in ("open", "create", "goto") for c in calls)


@needs_node
def test_script_accepts_a_wrapped_space_list() -> None:
    result, calls = run_script(spaces={"spaces": [OURS]})  # type: ignore[arg-type]

    assert result["space_id"] == 7 and not any(c[0] == "create" for c in calls)


@needs_node
@pytest.mark.parametrize("listed", ["nope", {}, {"spaces": "x"}, 0])
def test_script_makes_a_fresh_space_when_the_space_list_is_unreadable(listed) -> None:
    result, calls = run_script(spaces=listed)

    assert result["space_id"] == 99 and ["create", "news-insight threads", "p1"] in calls


@needs_node
def test_script_keeps_the_created_id_when_the_task_has_no_space_id() -> None:
    result, _ = run_script(spaces=[], no_space_id=True)

    assert result["space_id"] == 99


@needs_node
def test_script_makes_a_fresh_space_when_the_saved_one_is_not_listed() -> None:
    result, calls = run_script(spaces=[dict(OURS, id=8)])

    assert result["space_id"] == 99 and ["create", "news-insight threads", "p1"] in calls
    assert not any(c[0] in ("open", "finish") and c[1] == 7 for c in calls)


@needs_node
def test_script_finish_closes_nothing_when_unsure() -> None:
    cases = [
        {"spaces": [dict(OURS, ownership="user")]},
        {"spaces": [dict(OURS, ownership="agentDelegatedToUser")]},
        {"spaces": [dict(OURS, id=8)]},  # saved id not listed
        {"profiles": []},  # profile_missing
        {"profiles": [{"name": "news-insight-threads"}]},  # profile without an id
    ]
    for case in cases:
        result, calls = run_script("finish", **case)

        assert result == {"finished": False}, case
        assert not any(c[0] in ("finish", "open") for c in calls), case


def test_finish_never_raises_even_if_redis_does(tmp_path: Path) -> None:
    class Broken:
        def active(self) -> str:
            raise redis.ConnectionError("down")

    reader = EgoRunner(
        binary=fake_ego(tmp_path, {"finished": True}),
        profile="news-insight-threads",
        state_path=tmp_path / "state.json",
        trip=Broken(),  # type: ignore[arg-type]
    )

    reader.finish()


@needs_node
def test_script_finishes_a_space_it_created_when_the_visit_then_fails() -> None:
    result, calls = run_script(spaces=[], goto_fails=True)

    assert result["error"] == "script_failed" and result["space_id"] == 99
    assert ["create", "news-insight threads", "p1"] in calls
    assert ["finish", 99] in calls


@needs_node
def test_script_leaves_a_saved_space_alone_when_the_visit_fails() -> None:
    result, calls = run_script(goto_fails=True)  # reuses saved space 7, created nothing

    assert result["error"] == "script_failed"
    assert not any(c[0] == "finish" for c in calls)


@needs_node
def test_script_accepts_a_bare_profile_array() -> None:
    result, calls = run_script(spaces=[], bare_profiles=True)

    assert result["space_id"] == 99 and ["create", "news-insight threads", "p1"] in calls


def test_a_space_id_in_an_error_result_is_saved(tmp_path: Path) -> None:
    answer = {"error": "script_failed", "message": "boom", "space_id": 99}
    reader = runner(tmp_path, fake_ego(tmp_path, answer))

    with pytest.raises(EgoPageFailed):
        reader.visit(SEARCH)

    assert json.loads((tmp_path / "state" / "ego-threads.json").read_text()) == {"space_id": 99}


def test_a_bad_space_id_in_an_error_result_is_not_saved(tmp_path: Path) -> None:
    answer = {"error": "script_failed", "message": "boom", "space_id": True}
    reader = runner(tmp_path, fake_ego(tmp_path, answer))

    with pytest.raises(EgoPageFailed):
        reader.visit(SEARCH)

    assert not (tmp_path / "state" / "ego-threads.json").exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/search?q=x",
        "https://www.threads.com.evil.example/search?q=x",
        "https://threads.net/search?q=x",
        "http://localhost/search",
    ],
)
def test_a_foreign_endpoint_is_refused_without_a_visit(
    tmp_path: Path, trip: EgoTrip, url: str
) -> None:
    binary = fake_ego(tmp_path, page_answer())
    context = CollectContext(endpoint_url=url, config={"mode": "threads"}, now=NOW)

    with pytest.raises(CollectorError) as caught:
        EgoThreadsCollector(runner(tmp_path, binary), trip).collect(context)

    assert caught.value.code == "config_error" and not caught.value.retryable
    assert not (tmp_path / "stdin.js").exists()


def test_a_page_level_failure_is_a_normal_retryable_failure(tmp_path: Path, trip: EgoTrip) -> None:
    answer = {"error": "script_failed", "message": "EGO_PAGE_UNRESPONSIVE"}

    with pytest.raises(CollectorError) as caught:
        collect(runner(tmp_path, fake_ego(tmp_path, answer)), trip)

    assert caught.value.code == "page_failed" and caught.value.retryable
    assert trip.active() is None


@needs_node
@pytest.mark.parametrize("owner", ["user", "agentDelegatedToUser", None])
def test_script_leaves_a_created_space_alone_when_it_is_human_owned_or_gone(
    owner: str | None,
) -> None:
    result, calls = run_script(spaces=[], goto_fails=True, created_owner=owner)

    assert result["error"] == "script_failed" and result["space_id"] == 99
    assert not any(c[0] == "finish" for c in calls)
