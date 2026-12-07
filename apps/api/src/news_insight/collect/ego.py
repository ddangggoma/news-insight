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
from typing import Any, Protocol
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
MAX_BLOCKS = 20
MAX_CHARS = 5_000_000

# The only browser code we run. Python fills in __INPUT__ with one JSON literal (json.dumps):
# no other text ever reaches the script, so a URL cannot break out of its string.
SCRIPT = r"""
const INPUT = __INPUT__;
const report = (value) => console.log("NI_RESULT " + JSON.stringify(value));

async function ownSpace() {
  if (INPUT.space_id === null) return null;
  const entry = (await listTaskSpaces()).find((space) => space.id === INPUT.space_id);
  if (!entry) return null;
  if (entry.ownership === "user" || entry.ownership === "agentDelegatedToUser") return "user";
  return await taskSpace(INPUT.space_id);
}

async function visit() {
  let task = await ownSpace();
  if (task === "user") return { error: "needs_user" };
  if (task === null) {
    const { profiles } = await ego.listProfiles();
    const matches = profiles.filter((profile) => profile.name === INPUT.profile);
    if (matches.length !== 1) return { error: "profile_missing", matches: matches.length };
    const created = await ego.createTaskSpace(INPUT.space_name, matches[0].id);
    task = await taskSpace(created.id);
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
    const head = (document.body ? document.body.innerText : "").slice(0, 2000).toLowerCase();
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
  return { space_id: task.spaceId, ...seen };
}

async function finish() {
  const task = await ownSpace();
  if (task === null || task === "user") return { finished: false };
  await task.finish({ keep: [] });
  return { finished: true };
}

try {
  report(INPUT.action === "finish" ? await finish() : await visit());
} catch (error) {
  report({
    error: "script_failed",
    code: error && error.code ? String(error.code) : null,
    message: String((error && error.message) || error).slice(0, 300),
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


class PageReader(Protocol):
    def visit(self, url: str) -> EgoPage: ...

    def finish(self) -> None: ...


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
    ) -> None:
        self._binary, self._profile, self._state = binary, profile, state_path
        self._timeout, self._run = timeout, run

    def visit(self, url: str) -> EgoPage:
        answer = self._call({"action": "visit", "url": url})
        error = answer.get("error")
        if error in HUMAN_ERRORS:
            raise EgoNeedsHuman(str(error))
        if error:
            raise EgoUnavailable(f"{error}: {answer.get('message') or ''}".strip())
        space = answer.get("space_id")
        if isinstance(space, int) and not isinstance(space, bool):
            self._save_space(space)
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
            self._call({"action": "finish"})
        except (EgoNeedsHuman, EgoUnavailable) as exc:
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
        except subprocess.TimeoutExpired as exc:
            raise EgoUnavailable(f"ego-browser timed out after {self._timeout:.0f}s") from exc
        lines = (done.stdout or "").splitlines()
        for line in lines:
            if line.startswith(NOTICE_PREFIX):
                logger.warning("%s", line)
        results = [line[len(RESULT_PREFIX) :] for line in lines if line.startswith(RESULT_PREFIX)]
        if done.returncode != 0 or not results:
            tail = (done.stderr or done.stdout or "")[-300:]
            raise EgoUnavailable(f"ego-browser exited {done.returncode}: {tail}")
        try:
            answer = json.loads(results[-1])
        except ValueError as exc:
            raise EgoUnavailable("unreadable ego-browser result") from exc
        if not isinstance(answer, dict):
            raise EgoUnavailable("ego-browser result is not an object")
        return answer

    def _space(self) -> int | None:
        try:
            value = json.loads(self._state.read_text()).get("space_id")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _save_space(self, space: int) -> None:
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
            self._notify(
                "Threads 로그인 수집 7일 정지",
                f"{reason}. ego lite 창에서 전용 계정 상태를 확인한 뒤 "
                "`news-insight collect host --reset-trip`으로 해제하세요.",
            )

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
    def __init__(self, reader: PageReader, trip: EgoTrip) -> None:
        self._reader, self._trip = reader, trip

    def collect(self, context: CollectContext) -> CollectResult:
        stopped = self._trip.active()
        if stopped is not None:
            raise self._blocked(f"stopped: {stopped}")
        started = time.monotonic()
        try:
            page = self._reader.visit(context.endpoint_url)
        except EgoNeedsHuman as exc:
            self._trip.trip(str(exc))
            raise self._blocked(str(exc)) from exc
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
        # retryable so a tripped account never dead-letters or pauses the sources; the trip
        # itself keeps every host run from trying again for 7 days
        return CollectorError("account_blocked", reason, retryable=True, retry_after=TRIP_SECONDS)
