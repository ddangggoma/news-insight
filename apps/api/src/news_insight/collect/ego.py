"""Threads read through ego lite, a logged-in Chromium on the host (pilot, 2026-12-07).

Only for the keyword searches the logged-out crawl (collect/threads.py) always finds empty.
`ego-browser nodejs` runs a fixed, read-only script in a dedicated ego profile that holds a
Threads-only account: it opens the page and hands back the same embedded JSON blocks a
logged-out page carries. No clicks, scrolls, typing, likes, follows or in-page fetches.

Anything that needs a human (a login wall, a checkpoint or suspension notice, ego handing the
space to the user, the profile gone) trips a 7-day stop for every host-browser source and
alerts. Lifting it is manual: `news-insight collect host --reset-trip`.
Design: docs/superpowers/specs/2026-12-07-threads-ego-pilot-design.md.
"""

import json
import logging
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeGuard
from urllib.parse import urlsplit

import redis

from news_insight.collect.contracts import CollectContext, CollectorError, CollectResult
from news_insight.collect.threads import CONTAINERS, parse_threads_blocks

logger = logging.getLogger(__name__)

RESULT_PREFIX = "NI_RESULT "
NOTICE_PREFIX = "[ego-browser:notice]"
TIMEOUT_SECONDS = 90.0
UNAVAILABLE_RETRY = 600
TRIP_KEY = "ego:threads:tripped"
TRIP_SECONDS = 7 * 24 * 3600
SPACE_NAME = "news-insight threads"
BLOCKED_PATHS = ("/login", "/accounts/", "/challenge", "/checkpoint")
# lower-cased phrases in the first 2,000 characters of the page text
WALL_MARKERS = (
    "we suspended your account",
    "your account has been suspended",
    "confirm it's you",
    "confirm your identity",
    "log in to continue",
    "계정이 정지",
    "본인 확인",
    "로그인하여 계속",
)
HUMAN_ERRORS = frozenset({"needs_user", "profile_missing"})
ALLOWED_HOSTS = frozenset({"www.threads.com", "threads.com"})
MAX_BLOCKS = 20
MAX_CHARS = 5_000_000

# The only browser code we run. Python fills in __INPUT__ with one JSON literal (json.dumps):
# no other text ever reaches the script, so a URL cannot break out of its string.
SCRIPT = r"""
const INPUT = __INPUT__;
const report = (value) => console.log("NI_RESULT " + JSON.stringify(value));

const HUMAN_OWNERS = ["user", "agentDelegatedToUser"];

// The one dedicated profile, or null when it is gone or ambiguous.
async function pilotProfile() {
  const listed = await ego.listProfiles();
  // listProfiles() may return {profiles: [...]} or a bare array: accept both
  const profiles = Array.isArray(listed) ? listed : (listed && listed.profiles) || [];
  const matches = (Array.isArray(profiles) ? profiles : []).filter(
    (p) => p?.name === INPUT.profile,
  );
  // a profile without an id cannot be pinned: createTaskSpace(name, undefined) might fall back
  // to the default profile, so it counts as missing
  const found = matches.length === 1 && matches[0].id != null ? matches[0] : null;
  return { profile: found, matches: matches.length };
}

// The saved space, only if it is still ours: "user" when a person owns it, null when it is
// missing or is not the pilot's space (wrong name or profile): never touched, never closed.
async function ownSpace(profile) {
  if (INPUT.space_id === null) return null;
  const listed = await listTaskSpaces();
  const wrapped = Array.isArray(listed?.spaces) ? listed.spaces : [];
  const spaces = Array.isArray(listed) ? listed : wrapped;
  const entry = spaces.find((space) => String(space?.id) === String(INPUT.space_id));
  if (!entry) return null;
  if (HUMAN_OWNERS.includes(entry.ownership)) return "user";
  if (entry.name !== INPUT.space_name) return null;
  const owner = entry.profileId ?? entry.profile_id ?? entry.profile?.id;
  if (owner !== undefined && owner !== null && String(owner) !== String(profile.id)) return null;
  return await taskSpace(entry.id);
}

// The space this run created, if any: ours by construction, so a failing visit closes it
// instead of leaving an orphan with a Threads tab open.
let createdId = null;
let createdTask = null;

async function visit() {
  const { profile, matches } = await pilotProfile();
  if (profile === null) return { error: "profile_missing", matches };
  let task = await ownSpace(profile);
  if (task === "user") return { error: "needs_user" };
  if (task === null) {
    const created = await ego.createTaskSpace(INPUT.space_name, profile.id);
    createdId = created.id;
    task = await taskSpace(created.id);
    createdTask = task;
  }
  const page = (await task.pages())[0] ?? (await task.newPage());
  await page.goto(INPUT.url, { timeout: 45000 });
  try {
    await page.waitForFunction(
      () => document.querySelector('script[type="application/json"]') !== null,
      undefined,
      { timeout: 15000 },
    );
  } catch {}
  const seen = await page.evaluate(({ containers, markers, maxBlocks, maxChars }) => {
    const blocks = [];
    let total = 0;
    for (const node of document.querySelectorAll('script[type="application/json"]')) {
      const text = node.textContent || "";
      if (!containers.some((container) => text.includes(container))) continue;
      if (blocks.length >= maxBlocks || total + text.length > maxChars) break;
      blocks.push(text);
      total += text.length;
    }
    const head = (document.body ? document.body.innerText : "")
      .slice(0, 2000)
      .toLowerCase()
      .replace(/[\u2018\u2019]/g, "'");
    return {
      url: location.href,
      title: document.title,
      blocks,
      wall: markers.some((marker) => head.includes(marker)),
    };
  }, {
    containers: INPUT.containers,
    markers: INPUT.markers,
    maxBlocks: INPUT.max_blocks,
    maxChars: INPUT.max_chars,
  });
  return { space_id: task.spaceId ?? createdId ?? INPUT.space_id, ...seen };
}

async function finish() {
  const { profile } = await pilotProfile();
  if (profile === null) return { finished: false };
  const task = await ownSpace(profile);
  if (task === null || task === "user") return { finished: false };
  await task.finish({ keep: [] });
  return { finished: true };
}

try {
  report(INPUT.action === "finish" ? await finish() : await visit());
} catch (error) {
  if (createdId !== null) {
    try {
      // ours by construction, but a person may have taken it over since: re-check
      const listed = await listTaskSpaces();
      const wrapped = Array.isArray(listed?.spaces) ? listed.spaces : [];
      const spaces = Array.isArray(listed) ? listed : wrapped;
      const entry = spaces.find((space) => String(space?.id) === String(createdId));
      if (entry && !HUMAN_OWNERS.includes(entry.ownership)) {
        const task = createdTask ?? (await taskSpace(createdId));
        await task.finish({ keep: [] });
      }
    } catch {}
  }
  report({
    error: "script_failed",
    code: error && error.code ? String(error.code) : null,
    message: String((error && error.message) || error).slice(0, 300),
    ...(createdId !== null ? { space_id: createdId } : {}),
  });
}
"""

Notify = Callable[[str, str], None]
Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class EgoPage:
    url: str
    title: str
    blocks: list[str]
    wall: bool


class EgoNeedsHuman(Exception):
    """The account or the browser needs a person: trip and stop."""


class EgoUnavailable(Exception):
    """The browser could not be reached this time: retry later."""


class TripSwitch(Protocol):
    def active(self) -> str | None: ...

    def trip(self, reason: str) -> None: ...


class EgoPageFailed(Exception):
    """The browser answered, but the script failed on this page (a goto timeout, a throw):
    the failure belongs to this source, not to the browser."""


class PageReader(Protocol):
    def visit(self, url: str) -> EgoPage: ...

    def finish(self) -> None: ...


def _valid_space(value: object) -> TypeGuard[int | str]:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, str) and value != "")


def human_signal(answer: dict[str, Any]) -> str | None:
    """Why this result needs a person (a wall, a blocked path, ego's own error), else None."""
    error = answer.get("error")
    if error in HUMAN_ERRORS:
        return str(error)
    path = urlsplit(str(answer.get("url") or "")).path
    if any(path.startswith(prefix) for prefix in BLOCKED_PATHS):
        return f"redirected to {path}"
    if answer.get("wall") is True:
        return "login, checkpoint or suspension notice on the page"
    return None


class EgoRunner:
    """Runs the fixed script through `ego-browser nodejs`, one page per call."""

    def __init__(
        self,
        *,
        binary: Path,
        profile: str,
        state_path: Path,
        timeout: float = TIMEOUT_SECONDS,
        run: Run = subprocess.run,
        trip: "EgoTrip",
    ) -> None:
        self._binary, self._profile, self._state = binary, profile, state_path
        self._timeout, self._run, self._trip = timeout, run, trip

    def visit(self, url: str) -> EgoPage:
        answer = self._call({"action": "visit", "url": url})
        # a failing visit still reports the space it created: save it, so it is reused or closed
        space = answer.get("space_id")
        if _valid_space(space):
            try:
                self._save_space(space)
            except OSError as exc:
                logger.warning("ego space id not saved, the next run makes a new space: %s", exc)
        error = answer.get("error")
        if error:
            code = answer.get("code")
            label = f"{error} ({code})" if code else str(error)
            raise EgoPageFailed(f"{label}: {answer.get('message') or ''}".strip())
        blocks = [text for text in answer.get("blocks") or [] if isinstance(text, str)]
        return EgoPage(
            url=str(answer.get("url") or ""),
            title=str(answer.get("title") or ""),
            blocks=blocks,
            wall=answer.get("wall") is True,
        )

    def finish(self) -> None:
        """Close the space's tabs at the end of a run; never fails the run."""
        try:
            if self._trip.active() is not None:
                return
            self._call({"action": "finish"})
        except Exception as exc:  # a Redis error or a bad result must not fail the run
            logger.warning("ego finish skipped: %s", exc)

    def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "profile": self._profile,
            "space_name": SPACE_NAME,
            "space_id": self._space(),
            "containers": list(CONTAINERS),
            "markers": list(WALL_MARKERS),
            "max_blocks": MAX_BLOCKS,
            "max_chars": MAX_CHARS,
            **request,
        }
        script = SCRIPT.replace("__INPUT__", json.dumps(payload))
        try:
            done = self._run(
                [str(self._binary), "nodejs"],
                input=script,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise EgoUnavailable(f"{self._binary} not found") from exc
        except OSError as exc:  # not executable, bad interpreter, ...: a host problem, not a trip
            raise EgoUnavailable(f"cannot start {self._binary}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise EgoUnavailable(f"ego-browser timed out after {self._timeout:.0f}s") from exc
        lines = (done.stdout or "").splitlines()
        for line in lines:
            if line.startswith(NOTICE_PREFIX):
                logger.warning("%s", line)
        results = [line[len(RESULT_PREFIX) :] for line in lines if line.startswith(RESULT_PREFIX)]
        answer = self._parse(results[-1]) if results else None
        if answer is not None:
            # a human-needed signal wins over the exit code: never visit again on a bad exit
            signal = human_signal(answer)
            if signal is not None:
                raise EgoNeedsHuman(signal)
        if done.returncode != 0 or answer is None:
            tail = (done.stderr or done.stdout or "")[-300:]
            raise EgoUnavailable(f"ego-browser exited {done.returncode}: {tail}")
        return answer

    @staticmethod
    def _parse(text: str) -> dict[str, Any] | None:
        try:
            answer = json.loads(text)
        except ValueError:
            return None
        return answer if isinstance(answer, dict) else None

    def _space(self) -> int | str | None:
        try:
            value = json.loads(self._state.read_text()).get("space_id")
        except (OSError, ValueError, AttributeError):
            return None
        return value if _valid_space(value) else None

    def _save_space(self, space: int | str) -> None:
        self._state.parent.mkdir(parents=True, exist_ok=True)
        self._state.write_text(json.dumps({"space_id": space}))


class EgoTrip:
    """The 7-day stop for every host-browser source, in Redis (ProviderGate caps at 24 h)."""

    def __init__(self, client: redis.Redis, notify: Notify) -> None:
        self._client, self._notify = client, notify

    def active(self) -> str | None:
        value = self._client.get(TRIP_KEY)
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    def trip(self, reason: str) -> None:
        if self._client.set(TRIP_KEY, reason[:300], nx=True, ex=TRIP_SECONDS):
            logger.error("ego threads tripped: %s", reason)
            try:
                self._notify(
                    "Threads 로그인 수집 7일 정지",
                    f"{reason}. ego lite 창에서 전용 계정 상태를 확인한 뒤 "
                    "`news-insight collect host --reset-trip`으로 해제하세요.",
                )
            except Exception:
                logger.exception("ego trip alert failed; the trip stays")

    def reset(self) -> None:
        self._client.delete(TRIP_KEY)


def blocked_reason(page: EgoPage) -> str | None:
    path = urlsplit(page.url).path
    if any(path.startswith(prefix) for prefix in BLOCKED_PATHS):
        return f"redirected to {path}"
    if page.wall:
        return "login, checkpoint or suspension notice on the page"
    return None


class EgoThreadsCollector:
    def __init__(self, reader: PageReader, trip: TripSwitch) -> None:
        self._reader, self._trip = reader, trip

    def collect(self, context: CollectContext) -> CollectResult:
        host = (urlsplit(context.endpoint_url).hostname or "").lower()
        if host not in ALLOWED_HOSTS:
            # the logged-in browser only ever opens Threads: never a URL from anywhere else
            raise CollectorError(
                "config_error",
                f"ego only reads threads.com, not {host or 'no host'}",
                retryable=False,
            )
        stopped = self._trip.active()
        if stopped is not None:
            raise self._blocked(f"stopped: {stopped}")
        started = time.monotonic()
        try:
            page = self._reader.visit(context.endpoint_url)
        except EgoNeedsHuman as exc:
            self._trip.trip(str(exc))
            raise self._blocked(str(exc)) from exc
        except EgoPageFailed as exc:
            # a normal retryable failure: counted, retried, dead-lettered if it keeps happening
            raise CollectorError("page_failed", str(exc), retryable=True) from exc
        except EgoUnavailable as exc:
            raise CollectorError(
                "unavailable", str(exc), retryable=True, retry_after=UNAVAILABLE_RETRY
            ) from exc
        reason = blocked_reason(page)
        if reason is not None:
            self._trip.trip(reason)
            raise self._blocked(reason)
        elapsed = int((time.monotonic() - started) * 1000)
        return parse_threads_blocks(
            page.blocks, context, where=f"ego:{page.url}", elapsed_ms=elapsed
        )

    @staticmethod
    def _blocked(reason: str) -> CollectorError:
        # retryable, and collect_source (collect/service.py) never dead-letters or pauses a
        # host-browser source for this code; the trip itself keeps every host run from
        # visiting again for 7 days
        return CollectorError("account_blocked", reason, retryable=True, retry_after=TRIP_SECONDS)
