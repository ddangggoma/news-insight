# Threads 로그인 수집 시범(ego lite) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 로그아웃 검색이 늘 0건인 Threads 키워드 24곳을, 맥에서 도는 `host_browser` 수집기가 ego lite 전용 프로필(Threads 전용 계정)로 읽어 기존 수집·검증·화제 묶음 경로에 넣는다.

**Architecture:** 새 수집 방식 `AccessMethod.HOST_BROWSER`는 컨테이너의 수집 배정과 자동 검증에서 빠진다. 맥의 launchd가 10분마다 `news-insight collect host`를 실행하고, 이 명령이 `collect/host.py`의 `run_host`로 V3 미만은 `climb`, V3 이상은 `collect_source`에 ego 수집기를 끼워 돌린다. ego 수집기(`collect/ego.py`)는 `ego-browser nodejs`에 읽기 전용 고정 스크립트를 stdin으로 넘기고, 돌려받은 JSON 블록을 `threads.py`에서 떼어 낸 `parse_threads_blocks`로 파싱한다.

**Tech Stack:** Python 3.12, SQLAlchemy 2, Typer, Redis, pytest(`-m db`는 live Postgres 안의 작업트리 전용 테스트 DB), ego lite `ego-browser` CLI(Node 스크립트), macOS launchd.

**Spec:** [docs/superpowers/specs/2026-12-07-threads-ego-pilot-design.md](../specs/2026-12-07-threads-ego-pilot-design.md)

## Global Constraints

- 기본은 꺼짐: `THREADS_EGO_ENABLED=false`면 subprocess를 한 번도 실행하지 않는다.
- 스크립트는 `goto`·`waitForFunction`·`evaluate`·`finish`만 쓴다. 클릭·스크롤·입력·좋아요·팔로우·`page.fetch`는 넣지 않는다.
- 프로필 이름 `news-insight-threads`. 이름이 정확히 하나로 맞지 않으면 기본 프로필로 넘어가지 않고 멈춘다.
- 공급자 `ego:threads`: `per_day=100`, `burst=1`, `validate_per_batch=1`, `min_interval_seconds=21600`. 로그아웃 크롤 공급자 `www.threads.com`과 예산을 나누지 않는다.
- 한 번 실행에 최대 3번 방문, 방문 사이 60–120초 무작위 대기.
- 멈춤 장치: Redis 키 `ego:threads:tripped`, TTL 7일(604800초). `ProviderGate.back_off`는 24시간으로 잘리므로 쓰지 않는다. 해제는 `news-insight collect host --reset-trip`으로만.
- 대상: 계획 실행 시점에 live에서 V2에 멈춘 Threads 키워드(2026-12-07 기준 24곳, Task 8에서 다시 조회).
- 저장소 규칙: `git add -A` 금지(경로를 하나씩 지정), dev 트리에서 compose up/down 금지(배포는 `NEWS_INSIGHT-live`의 `scripts/deploy.sh`), stash 금지, 테스트 DB는 작업트리 전용(`news_insight_<name>_test`, Redis는 `/15`).
- 커밋 메시지 끝: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## 테스트 실행 준비 (모든 Task 공통)

작업트리 전용 테스트 DB를 한 번 만든다(live Postgres 안, 가벼운 DB라 안전):

```bash
docker exec news-insight-postgres-1 psql -U news -d postgres -c "CREATE DATABASE news_insight_egopilot_test"
docker exec news-insight-postgres-1 psql -U news -d news_insight_egopilot_test -c "CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS vector;"
```

이후 모든 pytest 명령은 `apps/api`에서 이 환경으로 실행한다:

```bash
export TEST_DATABASE_URL="postgresql+psycopg://news:$(grep ^POSTGRES_PASSWORD= /Users/ggoma/WorkSpace/NEWS_INSIGHT-live/.env | cut -d= -f2)@localhost:8720/news_insight_egopilot_test"
export TEST_REDIS_URL="redis://localhost:8721/15"
```

## 파일 구조

| 파일 | 책임 | Task |
|---|---|---|
| `apps/api/src/news_insight/sources/enums.py` | `AccessMethod.HOST_BROWSER` | 1 |
| `apps/api/src/news_insight/net/mime.py` | V2 네트워크 검사의 HTML MIME | 1 |
| `apps/api/src/news_insight/collect/registry.py` | `CollectorFactory`, `HOST_METHODS` | 1 |
| `apps/api/src/news_insight/collect/service.py` | `is_collectable`/`collect_source`의 허용 방식 인자, 공급자 키 | 1, 2 |
| `apps/api/src/news_insight/collect/dispatch.py` | 방식별 클레임 | 1 |
| `apps/api/src/news_insight/sources/autovalidate.py` | 컨테이너 검증에서 host 제외, `host=True` 조회 | 1, 2 |
| `apps/api/src/news_insight/scheduling/providers.py` | `EGO_THREADS` 예산, `source_provider`, `source_min_interval` | 2 |
| `apps/api/src/news_insight/collect/threads.py` | `parse_threads_blocks` 분리 | 3 |
| `apps/api/src/news_insight/sources/checks.py`, `sources/service.py` | 검증에 수집기 팩토리 전달 | 4 |
| `apps/api/src/news_insight/collect/ego.py` (신규) | ego CLI 실행, 결과 판정, 멈춤 장치, 수집기 | 5 |
| `apps/api/src/news_insight/collect/host.py` (신규) | 한 번의 맥 쪽 실행, 24시간 무수집 알림 | 6 |
| `apps/api/src/news_insight/config.py`, `cli.py`, `scripts/dev.sh`, `.env.example`, `ops/launchd/com.newsinsight.threads-ego.plist.template`, `docs/runbooks/threads-ego.md` (신규) | 설정·명령·운영 | 7 |
| `apps/api/catalog/sources.yaml` | 24곳 방식 변경 | 8 |

---

### Task 0: 0단계 확인 (코드 전, 실패하면 시범 중단)

**Files:** 없음(결과는 Task 7의 runbook 부록에 옮겨 적는다)

이 Task는 사용자가 스펙 §4(설치·전용 계정·전용 프로필·skill 제거)를 마친 뒤에만 시작한다. 어느 단계든 기대와 다르면 멈추고 사용자에게 보고한다.

- [ ] **Step 1: CLI와 사용법 출력 확인**

```bash
command -v ego-browser || export PATH="$HOME/.local/bin:$PATH"
command -v ego-browser
ego-browser skill > /private/tmp/claude-501/s/255030388958/scratchpad/ego-skill.md
tail -1 /private/tmp/claude-501/s/255030388958/scratchpad/ego-skill.md
```

Expected: 경로 한 줄, 마지막 줄이 `[ego-browser:skill] end of guide`로 시작.

- [ ] **Step 2: 이 계획이 쓰는 API 모양 확인**

```bash
ego-browser nodejs <<'EOF'
console.log("ego global:", typeof ego);
console.log("profiles:", JSON.stringify(await ego.listProfiles()));
console.log("spaces:", JSON.stringify(await listTaskSpaces()));
help("profiles");
EOF
```

Expected:
- `ego global: object`
- `profiles`가 `{"profiles":[{"id":…,"name":"news-insight-threads",…}, …]}` 모양이고 `news-insight-threads`가 정확히 하나
- `spaces` 항목에 `id`(숫자)와 `ownership`이 있음. 관찰한 `ownership` 값들을 적어 둔다(Task 5 스크립트의 `ownSpace`가 `"user"`, `"agentDelegatedToUser"`를 사람 소유로 본다)
- `help("profiles")` 출력에 `createTaskSpace(name, profileId)`가 있음

- [ ] **Step 3: 전용 프로필로 검색 페이지의 JSON 블록 확인 (읽기 전용)**

```bash
ego-browser nodejs <<'EOF'
const { profiles } = await ego.listProfiles();
const [profile] = profiles.filter((p) => p.name === "news-insight-threads");
const created = await ego.createTaskSpace("news-insight threads probe", profile.id);
console.log("created:", JSON.stringify(created));
const task = await taskSpace(created.id);
const page = (await task.pages())[0] ?? (await task.newPage());
const counts = {};
for (const q of ["AI chip", "AI accelerator", "EUV lithography", "retrieval augmented generation"]) {
  await page.goto("https://www.threads.com/search?q=" + encodeURIComponent(q) + "&serp_type=default", { timeout: 45000 });
  try {
    await page.waitForFunction(() => document.querySelector('script[type="application/json"]') !== null, undefined, { timeout: 15000 });
  } catch {}
  counts[q] = await page.evaluate(() => {
    const blocks = [...document.querySelectorAll('script[type="application/json"]')]
      .map((n) => n.textContent || "")
      .filter((t) => t.includes('"searchResults"'));
    const codes = new Set();
    for (const text of blocks) for (const m of text.matchAll(/"code":"([A-Za-z0-9_-]+)","taken_at":(\d+)/g)) codes.add(m[1] + ":" + m[2]);
    return { url: location.href, blocks: blocks.length, posts: codes.size };
  });
  await page.waitForTimeout(60000 + Math.floor(Math.random() * 60000));
}
console.log(JSON.stringify(counts, null, 2));
await task.finish({ keep: [] });
EOF
```

Expected: `created`에 숫자 `id`가 있고, 네 검색 모두 `url`이 `/search`에 머물며 `blocks ≥ 1`. 로그아웃에서 0건이던 세 키워드(`AI accelerator`, `EUV lithography`, `retrieval augmented generation`)에서 `posts ≥ 3`.

정규식은 확인용 대략치다. 숫자가 애매하면 블록 하나를 파일로 저장해 `parse_threads_blocks`(Task 3 이후)로 세어 본다.

- [ ] **Step 4: 실패 시 분기**

- Step 2의 API 이름·모양이 다르면: 실제 이름으로 Task 5의 `SCRIPT`만 고친다(나머지 Task는 그대로).
- Step 3에서 `blocks == 0`이면: `page.cdp("Network.enable")` 후 `Network.getResponseBody`로 `/graphql` 응답에서 `searchResults`를 찾는 방식을 **한 번만** 시험한다. 그것도 실패하면 시범을 중단하고 사용자에게 보고한다(Task 1 이후 진행 금지).
- Step 3에서 `/login`·`/challenge`로 이동하면: 즉시 중단하고 사용자에게 계정 상태 확인을 요청한다.

- [ ] **Step 5: 결과 기록**

관찰한 `ownership` 값, `createTaskSpace` 반환 모양, 네 검색의 `blocks`/`posts`를 메모로 남겨 Task 7 runbook 부록에 옮긴다. 이 Task는 커밋이 없다.

---

### Task 1: `host_browser` 방식과 컨테이너 경로에서의 분리

**Files:**
- Modify: `apps/api/src/news_insight/sources/enums.py:19-27`
- Modify: `apps/api/src/news_insight/net/mime.py:20-29`
- Modify: `apps/api/src/news_insight/collect/registry.py`
- Modify: `apps/api/src/news_insight/collect/service.py:31,43-51,119-146`
- Modify: `apps/api/src/news_insight/collect/dispatch.py:18-60`
- Modify: `apps/api/src/news_insight/sources/autovalidate.py:37-59`
- Test: `apps/api/tests/collect/test_dispatch.py`, `apps/api/tests/sources/test_autovalidate.py`, `apps/api/tests/collect/test_service.py`

**Interfaces:**
- Produces:
  - `AccessMethod.HOST_BROWSER` (`"host_browser"`)
  - `news_insight.collect.registry.HOST_METHODS: frozenset[AccessMethod]`
  - `news_insight.collect.registry.CollectorFactory = Callable[[AccessMethod, SafeFetcher], Collector]` (`collect.service.CollectorFactory`는 이것을 다시 내보냄)
  - `is_collectable(source: Source, methods: frozenset[AccessMethod] = SUPPORTED_METHODS) -> bool`
  - `collect_source(..., allow_methods: frozenset[AccessMethod] = SUPPORTED_METHODS)`
  - `bootstrap_runtimes(session, now, *, methods=SUPPORTED_METHODS) -> int`
  - `claim_due_sources(session, now, *, limit=50, methods=SUPPORTED_METHODS) -> list[int]`
  - `due_candidates(session, *, now, limit, host=False) -> list[int]`

- [ ] **Step 1: 실패하는 테스트 작성**

`apps/api/tests/collect/test_dispatch.py` 맨 위 import에 추가:

```python
from news_insight.collect.registry import HOST_METHODS
from news_insight.sources.enums import AccessMethod
```

파일 끝에 추가:

```python
THREADS = "https://www.threads.com/search?q=AI%20chip&serp_type=default"


def test_host_browser_sources_are_claimed_only_by_the_host(db_session: Session) -> None:
    crawler = add(db_session, "crawler")
    host = add(
        db_session,
        "host",
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url=THREADS,
        official_domain="threads.com",
        config={"mode": "threads"},
    )

    assert bootstrap_runtimes(db_session, NOW) == 1
    assert claim_due_sources(db_session, NOW) == [crawler.id]
    assert claim_due_sources(db_session, NOW, methods=HOST_METHODS) == [host.id]
```

`apps/api/tests/sources/test_autovalidate.py` import에 `from news_insight.sources.enums import AccessMethod`를 더하고(기존 enums import 줄에 합쳐도 됨) 파일 끝에 추가:

```python
def test_host_browser_candidates_are_left_to_the_host(db_session: Session) -> None:
    feed = build_source(key="feed")
    host = build_source(
        key="host",
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url="https://www.threads.com/search?q=AI%20chip&serp_type=default",
        official_domain="threads.com",
    )
    db_session.add_all([feed, host])
    db_session.flush()

    assert due_candidates(db_session, now=NOW, limit=10) == [feed.id]
    assert due_candidates(db_session, now=NOW, limit=10, host=True) == [host.id]
```

`apps/api/tests/collect/test_service.py` import에 `from news_insight.collect.registry import HOST_METHODS`를 더하고 파일 끝에 추가:

```python
THREADS = "https://www.threads.com/search?q=AI%20chip&serp_type=default"


def threads_raw(n: int) -> RawItem:
    return RawItem(
        stable_id=f"Df{n}",
        url=f"https://www.threads.com/@someone/post/Df{n}",
        title=f"Post {n}",
        published_at=NOW - timedelta(hours=1),
    )


def host_source(session: Session) -> Source:
    return collectable(
        session,
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url=THREADS,
        official_domain="threads.com",
        config={"mode": "threads"},
    )


def test_host_browser_sources_are_not_collectable_in_the_containers(
    db_session: Session, fetcher: SafeFetcher
) -> None:
    source = host_source(db_session)

    run = collect(db_session, source, StubCollector(ok(threads_raw(1))), fetcher)

    assert run.error_code == "not_collectable"


def test_the_host_collects_host_browser_sources(db_session: Session, fetcher: SafeFetcher) -> None:
    source = host_source(db_session)

    run = collect_source(
        db_session,
        source,
        fetcher=fetcher,
        limiter=Budget(),
        now=NOW,
        collector_factory=lambda method, _fetcher: StubCollector(ok(threads_raw(1))),
        allow_methods=HOST_METHODS,
    )

    assert run.outcome is FetchOutcome.SUCCESS and run.items_new == 1
```

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_dispatch.py tests/sources/test_autovalidate.py tests/collect/test_service.py -q -k "host"`
Expected: FAIL — `ImportError: cannot import name 'HOST_METHODS'` / `AttributeError: HOST_BROWSER`.

- [ ] **Step 3: 구현**

`sources/enums.py` — `AccessMethod`의 `RESEARCH_API` 줄 아래에:

```python
    # a logged-in browser on the host (ego lite, collect/ego.py): never claimed or validated by
    # the containers, only by `news-insight collect host` (2026-12-07 Threads pilot)
    HOST_BROWSER = "host_browser"
```

`net/mime.py` — `EXPECTED_MIME`의 `RESEARCH_API` 줄 아래에:

```python
    AccessMethod.HOST_BROWSER: HTML_MIME,
```

`collect/registry.py` — 파일 전체를 다음으로:

```python
"""Access method → collector. JSON-shaped APIs share JsonApiCollector via presets."""

from collections.abc import Callable

from news_insight.collect.contracts import Collector
from news_insight.collect.crawler import CrawlerCollector
from news_insight.collect.feed import FeedCollector
from news_insight.collect.json_api import JsonApiCollector
from news_insight.collect.sitemap import SitemapCollector
from news_insight.net.safe_fetch import SafeFetcher
from news_insight.sources.enums import AccessMethod

CollectorFactory = Callable[[AccessMethod, SafeFetcher], Collector]

JSON_METHODS = frozenset(
    {
        AccessMethod.JSON_API,
        AccessMethod.GITHUB,
        AccessMethod.ATPROTO,
        AccessMethod.ACTIVITYPUB,
        AccessMethod.RESEARCH_API,
    }
)
SUPPORTED_METHODS = frozenset(
    {AccessMethod.FEED, AccessMethod.CRAWLER, AccessMethod.SITEMAP} | JSON_METHODS
)
# collected and validated on the host only (collect/host.py), never by the containers
HOST_METHODS = frozenset({AccessMethod.HOST_BROWSER})


def collector_for(method: AccessMethod, fetcher: SafeFetcher) -> Collector:
    if method is AccessMethod.FEED:
        return FeedCollector(fetcher)
    if method is AccessMethod.CRAWLER:
        return CrawlerCollector(fetcher)
    if method is AccessMethod.SITEMAP:
        return SitemapCollector(fetcher)
    if method in JSON_METHODS:
        return JsonApiCollector(fetcher)
    raise ValueError(f"no collector for access method '{method.value}'")
```

`collect/service.py`:
- import 줄 `from news_insight.collect.registry import SUPPORTED_METHODS, collector_for`를 `from news_insight.collect.registry import SUPPORTED_METHODS, CollectorFactory, collector_for`로 바꾸고, `CollectorFactory = Callable[[AccessMethod, SafeFetcher], Collector]` 줄을 지운다. `Callable`·`Collector` import가 더 쓰이지 않으면 함께 지운다(ruff가 알려 줌).
- `is_collectable`:

```python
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
```

- `collect_source` 시그니처의 `gate: ProviderGate | None = None,` 다음 줄에 `allow_methods: frozenset[AccessMethod] = SUPPORTED_METHODS,`를 더하고, 본문의 `if not is_collectable(source):`를 `if not is_collectable(source, allow_methods):`로 바꾼다.

`collect/dispatch.py` — import에 `from news_insight.sources.enums import AccessMethod, SourceStatus`(기존 `SourceStatus` import를 대체), 세 함수를:

```python
def _collectable_filters(methods: frozenset[AccessMethod] = SUPPORTED_METHODS) -> tuple[Any, ...]:
    return (
        Source.access_method.in_(list(methods)),
        Source.validation_stage.in_(list(COLLECTABLE_STAGES)),
        Source.status.in_([SourceStatus.CANDIDATE, SourceStatus.ACTIVE]),
    )


def bootstrap_runtimes(
    session: Session, now: datetime, *, methods: frozenset[AccessMethod] = SUPPORTED_METHODS
) -> int:
    """Give newly collectable sources a runtime row that is due immediately."""
    missing = session.scalars(
        select(Source)
        .outerjoin(SourceRuntime, SourceRuntime.source_id == Source.id)
        .where(SourceRuntime.source_id.is_(None), *_collectable_filters(methods))
    )
    created = 0
    for source in missing:
        if is_collectable(source, methods):
            ensure_runtime(session, source, now)
            created += 1
    return created


def claim_due_sources(
    session: Session,
    now: datetime,
    *,
    limit: int = 50,
    methods: frozenset[AccessMethod] = SUPPORTED_METHODS,
) -> list[int]:
    bootstrap_runtimes(session, now, methods=methods)
    statement = (
        select(SourceRuntime)
        .join(Source, Source.id == SourceRuntime.source_id)
        .where(
            SourceRuntime.next_due_at <= now,
            or_(SourceRuntime.lease_until.is_(None), SourceRuntime.lease_until < now),
            *_collectable_filters(methods),
        )
        .order_by(SourceRuntime.next_due_at)
        .limit(limit)
        .with_for_update(of=SourceRuntime, skip_locked=True)
    )
    runtimes = list(session.scalars(statement))
    for runtime in runtimes:
        runtime.lease_until = now + DISPATCH_LEASE
    session.flush()
    return [runtime.source_id for runtime in runtimes]
```

`sources/autovalidate.py` — import에 `from news_insight.collect.registry import HOST_METHODS`, `due_candidates`를:

```python
def due_candidates(
    session: Session, *, now: datetime, limit: int, host: bool = False
) -> list[int]:
    """Candidates below V3 whose last failure (if any) is older than RETRY_AFTER. The containers
    never see host-browser sources; the host (collect/host.py) asks for them with host=True."""
    last_failure = (
        select(
            SourceValidationEvent.source_id,
            func.max(SourceValidationEvent.created_at).label("failed_at"),
        )
        .where(SourceValidationEvent.outcome == ValidationOutcome.FAILED)
        .group_by(SourceValidationEvent.source_id)
        .subquery()
    )
    on_host = Source.access_method.in_(list(HOST_METHODS))
    statement = (
        select(Source.id)
        .outerjoin(last_failure, last_failure.c.source_id == Source.id)
        .where(
            Source.status == SourceStatus.CANDIDATE,
            Source.validation_stage.in_(BELOW_V3),
            (last_failure.c.failed_at.is_(None)) | (last_failure.c.failed_at < now - RETRY_AFTER),
            on_host if host else ~on_host,
        )
        .order_by(last_failure.c.failed_at.asc().nulls_first(), Source.id)
        .limit(limit)
    )
    return list(session.scalars(statement))
```

- [ ] **Step 4: 통과 확인 (기존 테스트 포함)**

Run: `cd apps/api && uv run pytest tests/collect/test_dispatch.py tests/sources/test_autovalidate.py tests/collect/test_service.py tests/collect/test_registry.py tests/sources/test_checks_network.py -q`
Expected: 전부 PASS.

- [ ] **Step 5: 린트·타입**

Run: `cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy`
Expected: 오류 없음.

- [ ] **Step 6: 커밋**

```bash
git add apps/api/src/news_insight/sources/enums.py apps/api/src/news_insight/net/mime.py apps/api/src/news_insight/collect/registry.py apps/api/src/news_insight/collect/service.py apps/api/src/news_insight/collect/dispatch.py apps/api/src/news_insight/sources/autovalidate.py apps/api/tests/collect/test_dispatch.py apps/api/tests/sources/test_autovalidate.py apps/api/tests/collect/test_service.py
git commit -m "feat(collect): host_browser access method, kept out of container dispatch and validation

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: `ego:threads` 전용 예산

**Files:**
- Modify: `apps/api/src/news_insight/scheduling/providers.py:57-81`
- Modify: `apps/api/src/news_insight/collect/service.py:131-133,201-206`
- Modify: `apps/api/src/news_insight/sources/autovalidate.py:89`
- Test: `apps/api/tests/scheduling/test_providers.py`, `apps/api/tests/collect/test_service.py`

**Interfaces:**
- Consumes: `AccessMethod.HOST_BROWSER`, `HOST_METHODS`, `collect_source(..., allow_methods=…)` (Task 1)
- Produces:
  - `news_insight.scheduling.providers.EGO_THREADS = "ego:threads"`
  - `source_provider(method: AccessMethod, url: str) -> str | None`
  - `source_min_interval(method: AccessMethod, url: str) -> int`

- [ ] **Step 1: 실패하는 테스트 작성**

`apps/api/tests/scheduling/test_providers.py` 끝에 추가(import는 파일 위로):

```python
from news_insight.scheduling.providers import (
    EGO_THREADS,
    provider,
    source_min_interval,
    source_provider,
)
from news_insight.sources.enums import AccessMethod

THREADS = "https://www.threads.com/search?q=AI%20chip&serp_type=default"


def test_host_browser_threads_has_a_budget_of_its_own() -> None:
    assert source_provider(AccessMethod.HOST_BROWSER, THREADS) == EGO_THREADS
    assert source_provider(AccessMethod.CRAWLER, THREADS) == "www.threads.com"
    budget = provider(EGO_THREADS)
    assert (budget.per_day, budget.burst, budget.validate_per_batch) == (100, 1, 1)
    assert source_min_interval(AccessMethod.HOST_BROWSER, THREADS) == 6 * 3600
    assert source_min_interval(AccessMethod.FEED, "https://www.example.com/feed.xml") == 0
```

`apps/api/tests/collect/test_service.py` 끝에 추가:

```python
class RecordingGate(FakeGate):
    def __init__(self) -> None:
        super().__init__()
        self.acquired: list[str] = []

    def try_acquire(self, host: str) -> bool:
        self.acquired.append(host)
        return True


def test_host_browser_sources_draw_from_the_ego_budget(
    db_session: Session, fetcher: SafeFetcher
) -> None:
    from news_insight.scheduling.providers import EGO_THREADS

    source = host_source(db_session)
    gate = RecordingGate()

    collect_source(
        db_session,
        source,
        fetcher=fetcher,
        limiter=Budget(),
        now=NOW,
        collector_factory=lambda method, _fetcher: StubCollector(ok(threads_raw(1))),
        gate=gate,  # type: ignore[arg-type]
        allow_methods=HOST_METHODS,
    )

    assert gate.acquired == [EGO_THREADS]
    assert runtime_of(db_session, source).interval_seconds >= 6 * 3600
```

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/scheduling/test_providers.py tests/collect/test_service.py -q -k "ego or host_browser_threads"`
Expected: FAIL — `ImportError: cannot import name 'EGO_THREADS'`.

- [ ] **Step 3: 구현**

`scheduling/providers.py`:
- import에 `from news_insight.sources.enums import AccessMethod` 추가.
- `BUCKETS` 정의와 그 위 주석을 다음으로 바꾼다:

```python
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
```

- `min_interval` 함수 아래에 추가:

```python
def source_provider(method: AccessMethod, url: str) -> str | None:
    """The budget a source draws from: host-browser sources have one of their own."""
    if method is AccessMethod.HOST_BROWSER:
        return EGO_THREADS
    return provider_host(url)


def source_min_interval(method: AccessMethod, url: str) -> int:
    key = source_provider(method, url)
    return provider(key).min_interval_seconds if key else 0
```

`collect/service.py`:
- import `from news_insight.scheduling.providers import ProviderGate, min_interval, provider_host`를 `from news_insight.scheduling.providers import ProviderGate, source_min_interval, source_provider`로.
- `provider = provider_host(source.endpoint_url) if gate is not None else None`를:

```python
    provider = (
        source_provider(source.access_method, source.endpoint_url) if gate is not None else None
    )
```

- `min_interval(source.endpoint_url),  # a shared API's daily budget split over its sources`를:

```python
        # a shared API's daily budget split over its sources
        source_min_interval(source.access_method, source.endpoint_url),
```

`sources/autovalidate.py`:
- import `from news_insight.scheduling.providers import ProviderGate, provider, provider_host`를 `from news_insight.scheduling.providers import ProviderGate, provider, source_provider`로.
- `host = provider_host(source.endpoint_url) if gate is not None else None`를:

```python
                host = (
                    source_provider(source.access_method, source.endpoint_url)
                    if gate is not None
                    else None
                )
```

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/scheduling tests/collect/test_service.py tests/sources/test_autovalidate.py tests/research -q`
Expected: 전부 PASS(`min_interval`과 `provider_host`는 다른 곳에서 계속 쓰이므로 남겨 둔다).

- [ ] **Step 5: 린트·타입 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/scheduling/providers.py apps/api/src/news_insight/collect/service.py apps/api/src/news_insight/sources/autovalidate.py apps/api/tests/scheduling/test_providers.py apps/api/tests/collect/test_service.py
git commit -m "feat(scheduling): ego:threads budget, never shared with the logged-out Threads crawl

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: `parse_threads_blocks` 분리

**Files:**
- Modify: `apps/api/src/news_insight/collect/threads.py:135-169`
- Test: `apps/api/tests/collect/test_threads.py`

**Interfaces:**
- Produces: `parse_threads_blocks(texts: Iterable[str], context: CollectContext, *, where: str, status_code: int = 200, elapsed_ms: int = 0) -> CollectResult`. 블록에 `"searchResults"`나 `"mediaData"`가 하나도 없으면 `CollectorError("rate_limited", retryable=True, retry_after=3600)`.
- Produces(테스트 도우미): `tests.collect.test_threads.block(posts, *, container="searchResults") -> str`, `post(...)`, `NOW`, `SEARCH`.

- [ ] **Step 1: 테스트 도우미 분리와 실패하는 테스트**

`tests/collect/test_threads.py`의 `page` 함수를 다음 두 함수로 바꾼다:

```python
def block(posts, *, container="searchResults"):
    edges = [{"node": {"thread": {"thread_items": [{"post": item}]}}} for item in posts]
    data = {
        "require": [
            [
                "ScheduledServerJS",
                "handle",
                None,
                [{"__bbox": {"result": {"data": {container: {"edges": edges}}}}}],
            ]
        ]
    }
    return json.dumps(data)


def page(posts, *, container="searchResults"):
    return (
        '<html><script type="application/json" data-sjs>{"other": 1}</script>'
        f'<script type="application/json" data-sjs>{block(posts, container=container)}</script></html>'
    ).encode()
```

import에 `from news_insight.collect.threads import parse_threads_blocks` 추가, 파일 끝에:

```python
def context(**config):
    return CollectContext(endpoint_url=SEARCH, config={"mode": "threads", **config}, now=NOW)


def test_parses_json_blocks_handed_over_by_a_browser():
    result = parse_threads_blocks(['{"other": 1}', block([post()])], context(), where="ego")

    assert [item.stable_id for item in result.items] == ["DfAbc1"]
    assert result.status_code == 200


def test_blocks_without_post_data_back_off_like_a_login_wall():
    with pytest.raises(CollectorError) as caught:
        parse_threads_blocks(['{"other": 1}'], context(), where="ego:https://www.threads.com/")

    assert caught.value.code == "rate_limited" and caught.value.retry_after == 3600
    assert "ego:https://www.threads.com/" in str(caught.value)
```

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_threads.py -q`
Expected: FAIL — `ImportError: cannot import name 'parse_threads_blocks'`.

- [ ] **Step 3: 구현**

`collect/threads.py` — import에 `from collections.abc import Iterable`. `collect_threads`를 다음 두 함수로 바꾼다:

```python
def parse_threads_blocks(
    texts: Iterable[str],
    context: CollectContext,
    *,
    where: str,
    status_code: int = 200,
    elapsed_ms: int = 0,
) -> CollectResult:
    """Posts from the embedded JSON blocks of a search or profile page, wherever the blocks came
    from (our logged-out fetch, or the host browser in collect/ego.py)."""
    found = False
    posts: dict[str, dict[str, Any]] = {}
    for text in texts:
        if not any(container in text for container in CONTAINERS):
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        found = True
        for post in _posts(data):
            code = post.get("code")
            if isinstance(code, str) and code:
                posts.setdefault(code, post)
    if not found:
        raise CollectorError(
            "rate_limited",
            f"no Threads post data in {where} (login wall, block or layout change)",
            retryable=True,
            status_code=status_code,
            retry_after=BACKOFF_SECONDS,
        )
    cutoff = context.now - timedelta(days=float(context.config.get("max_age_days", 7)))
    items = [
        item
        for post in list(posts.values())[: context.item_limit]
        if (item := _item(post, cutoff=cutoff, now=context.now)) is not None
    ]
    return CollectResult(items, 200, elapsed_ms)


def collect_threads(fetcher: SafeFetcher, context: CollectContext) -> CollectResult:
    headers = {**NAVIGATION_HEADERS, **request_headers(context)}
    response = fetch_checked(fetcher, context.endpoint_url, allowed_mime=HTML_MIME, headers=headers)
    if response.status_code == 304:
        return CollectResult([], 304, response.elapsed_ms, not_modified=True)
    scripts = HTMLParser(response.content).css('script[type="application/json"]')
    return parse_threads_blocks(
        (script.text() for script in scripts),
        context,
        where=str(response.url),
        status_code=response.status_code,
        elapsed_ms=response.elapsed_ms,
    )
```

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_threads.py tests/collect/test_crawler.py -q`
Expected: 전부 PASS(기존 로그아웃 크롤 테스트 포함).

- [ ] **Step 5: 린트 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/collect/threads.py apps/api/tests/collect/test_threads.py
git commit -m "refactor(threads): parse_threads_blocks, shared by the logged-out crawl and the host browser

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: 검증에 수집기 팩토리 전달

**Files:**
- Modify: `apps/api/src/news_insight/sources/checks.py:11,168-186`
- Modify: `apps/api/src/news_insight/sources/service.py:53-112`
- Test: `apps/api/tests/sources/test_checks_parser.py`, `apps/api/tests/sources/test_service.py`

**Interfaces:**
- Consumes: `CollectorFactory`, `collector_for` (`collect/registry.py`, Task 1)
- Produces:
  - `check_parser(source, fetcher, *, now, collector_factory: CollectorFactory = collector_for) -> CheckResult`
  - `run_check(session, source, stage, *, fetcher, now, collector_factory=collector_for)`
  - `climb(session, source, *, fetcher, now, until=ValidationStage.V3, collector_factory=collector_for)`

- [ ] **Step 1: 실패하는 테스트 작성**

`tests/sources/test_checks_parser.py` 끝에(필요한 import는 파일 위로):

```python
from datetime import UTC, datetime, timedelta

from news_insight.collect.contracts import CollectContext, CollectResult, RawItem
from news_insight.sources.checks import check_parser
from news_insight.sources.enums import AccessMethod
from tests.factories import build_source

EGO_NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


class ThreePosts:
    def collect(self, context: CollectContext) -> CollectResult:
        items = [
            RawItem(
                stable_id=f"Df{n}",
                url=f"https://www.threads.com/@a/post/Df{n}",
                title=f"Post {n}",
                published_at=EGO_NOW - timedelta(hours=n),
            )
            for n in range(1, 4)
        ]
        return CollectResult(items, 200, 10)


def test_the_parser_check_uses_the_collector_it_is_given() -> None:
    source = build_source(
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url="https://www.threads.com/search?q=AI%20chip&serp_type=default",
        official_domain="threads.com",
        config={"mode": "threads", "probe_max_age_days": 14},
    )

    with SafeFetcher() as fetcher:
        result = check_parser(
            source, fetcher, now=EGO_NOW, collector_factory=lambda method, _f: ThreePosts()
        )

    assert result.passed
```

(`SafeFetcher`가 이 파일에 import되어 있지 않으면 `from news_insight.net.safe_fetch import SafeFetcher`도 추가.)

`tests/sources/test_service.py` 끝에:

```python
def test_climb_reaches_v3_through_the_given_collector(db_session: Session) -> None:
    from news_insight.sources.service import climb
    from tests.sources.test_checks_parser import EGO_NOW, ThreePosts

    source = build_source(
        key="threads-host",
        access_method=AccessMethod.HOST_BROWSER,
        endpoint_url="https://www.threads.com/search?q=AI%20chip&serp_type=default",
        official_domain="threads.com",
        validation_stage=ValidationStage.V2,
        config={"mode": "threads", "probe_max_age_days": 14},
    )
    db_session.add(source)
    db_session.flush()

    with SafeFetcher() as fetcher:
        climb(
            db_session,
            source,
            fetcher=fetcher,
            now=EGO_NOW,
            collector_factory=lambda method, _f: ThreePosts(),
        )

    assert source.validation_stage is ValidationStage.V3
```

(`AccessMethod`, `ValidationStage`, `SafeFetcher`, `build_source`, `Session` 중 없는 import를 추가.)

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/sources/test_checks_parser.py tests/sources/test_service.py -q -k "given"`
Expected: FAIL — `TypeError: check_parser() got an unexpected keyword argument 'collector_factory'`.

- [ ] **Step 3: 구현**

`sources/checks.py`:
- `from news_insight.collect.registry import collector_for` → `from news_insight.collect.registry import CollectorFactory, collector_for`
- `check_parser` 시그니처와 수집 호출:

```python
def check_parser(
    source: Source,
    fetcher: SafeFetcher,
    *,
    now: datetime,
    collector_factory: CollectorFactory = collector_for,
) -> CheckResult:
    """V3: one real collection must yield at least three recent, complete, dated items. The host
    passes its browser collector for host-browser sources (collect/host.py)."""
```

  그리고 `result = collector_for(source.access_method, fetcher).collect(context)`를 `result = collector_factory(source.access_method, fetcher).collect(context)`로.

`sources/service.py`:
- import에 `from news_insight.collect.registry import CollectorFactory, collector_for`
- `_evaluate`:

```python
def _evaluate(
    session: Session,
    source: Source,
    stage: ValidationStage,
    fetcher: SafeFetcher,
    now: datetime,
    collector_factory: CollectorFactory = collector_for,
) -> CheckResult:
```

  그 안의 `return check_parser(source, fetcher, now=now)`를 `return check_parser(source, fetcher, now=now, collector_factory=collector_factory)`로.
- `run_check` 시그니처의 `now: datetime,` 다음에 `collector_factory: CollectorFactory = collector_for,`를 더하고 `_evaluate(session, source, stage, fetcher, now)`를 `_evaluate(session, source, stage, fetcher, now, collector_factory)`로.
- `climb` 시그니처의 `until: ValidationStage = ValidationStage.V3,` 다음에 `collector_factory: CollectorFactory = collector_for,`를 더하고 `run_check(session, source, stage, fetcher=fetcher, now=now)`를 `run_check(session, source, stage, fetcher=fetcher, now=now, collector_factory=collector_factory)`로.

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/sources -q`
Expected: 전부 PASS.

- [ ] **Step 5: 린트 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/sources/checks.py apps/api/src/news_insight/sources/service.py apps/api/tests/sources/test_checks_parser.py apps/api/tests/sources/test_service.py
git commit -m "feat(sources): validation takes a collector factory, so the host can climb with its browser

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: ego 수집기 (`collect/ego.py`)

**Files:**
- Create: `apps/api/src/news_insight/collect/ego.py`
- Test: `apps/api/tests/collect/test_ego.py`

**Interfaces:**
- Consumes: `parse_threads_blocks`, `CONTAINERS` (Task 3)
- Produces:
  - `EgoPage(url: str, title: str, blocks: list[str], wall: bool)` (frozen dataclass)
  - `class PageReader(Protocol)`: `visit(url: str) -> EgoPage`, `finish() -> None`
  - `class EgoRunner(PageReader)`: `__init__(self, *, binary: Path, profile: str, state_path: Path, timeout: float = 90, run=subprocess.run)`
  - `class EgoNeedsHuman(Exception)`, `class EgoUnavailable(Exception)`
  - `Notify = Callable[[str, str], None]` (title, message)
  - `class EgoTrip`: `__init__(self, client: redis.Redis, notify: Notify)`, `active() -> str | None`, `trip(reason: str) -> None`, `reset() -> None`
  - `class EgoThreadsCollector`: `__init__(self, reader: PageReader, trip: EgoTrip)`, `collect(context) -> CollectResult`
  - 상수 `TRIP_KEY = "ego:threads:tripped"`, `TRIP_SECONDS = 604800`

- [ ] **Step 1: 실패하는 테스트 작성**

`apps/api/tests/collect/test_ego.py`:

```python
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
    context = CollectContext(endpoint_url=SEARCH, config={"mode": "threads", "max_age_days": 14}, now=NOW)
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
    assert sent(tmp_path)["space_id"] is None and sent(tmp_path)["profile"] == "news-insight-threads"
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
```

`hostile`이 그대로 스크립트에 안 나타나는지 보는 마지막 단언은, `json.dumps`가 `"`를 `\"`로 바꾸기 때문에 성립한다.

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_ego.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'news_insight.collect.ego'`.

- [ ] **Step 3: 구현**

`apps/api/src/news_insight/collect/ego.py`:

```python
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
```

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_ego.py -q`
Expected: 전부 PASS. 시간 초과 케이스 때문에 약 1–2초 걸린다.

- [ ] **Step 5: 린트 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/collect/ego.py apps/api/tests/collect/test_ego.py
git commit -m "feat(collect): ego lite Threads reader — read-only script, 7-day stop on anything needing a human

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: 한 번의 맥 쪽 실행 (`collect/host.py`)

**Files:**
- Create: `apps/api/src/news_insight/collect/host.py`
- Test: `apps/api/tests/collect/test_host.py`

**Interfaces:**
- Consumes: `HOST_METHODS`, `claim_due_sources(..., methods=)`, `collect_source(..., allow_methods=)`, `ensure_runtime` (Task 1); `EGO_THREADS`, `source_min_interval` (Task 2); `climb(..., collector_factory=)` (Task 4); `due_candidates(..., host=True)` (Task 1); `PageReader`, `EgoTrip`, `EgoThreadsCollector`, `Notify` (Task 5)
- Produces:
  - `HostStats(skipped: str | None, validated: int, collected: int, deferred: int, outcomes: dict[str, int], stale_alert: bool)`
  - `run_host(open_session, *, reader: PageReader, trip: EgoTrip, gate: ProviderGate, fetcher: SafeFetcher, limiter: RateLimiter, now: datetime, limit: int = 3, sleep=time.sleep, uniform=random.uniform) -> HostStats`
  - `stale_alert(session, *, now: datetime, client: redis.Redis, notify: Notify) -> bool`
  - 상수 `PAUSE_SECONDS = (60.0, 120.0)`, `STALE_AFTER = timedelta(hours=24)`, `STALE_KEY = "ego:threads:stale-alert"`

- [ ] **Step 1: 실패하는 테스트 작성**

`apps/api/tests/collect/test_host.py`:

```python
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest
import redis
from sqlalchemy.orm import Session

from news_insight.collect.ego import EgoPage, EgoTrip
from news_insight.collect.host import STALE_KEY, run_host, stale_alert
from news_insight.collect.models import SourceRuntime
from news_insight.sources.enums import AccessMethod, SourceStatus, ValidationStage
from news_insight.sources.models import Source
from tests.collect.test_service import Budget, FakeGate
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
```

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_host.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'news_insight.collect.host'`.

- [ ] **Step 3: 구현**

`apps/api/src/news_insight/collect/host.py`:

```python
"""One host run for host-browser sources (collect/ego.py), launchd every 10 minutes.

Candidates below V3 climb the ladder with the browser collector; due sources at V3+ are
collected. One browser visit at a time, at most `limit` per run, a random 60-120 s pause
between visits, inside the ego:threads budget. A trip (login wall, checkpoint) ends the run.
"""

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

PAUSE_SECONDS = (60.0, 120.0)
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
        remaining = limit - visits
        if remaining > 0 and trip.active() is None:
            with open_session() as session:
                due = claim_due_sources(session, now, limit=remaining, methods=HOST_METHODS)
            for source_id in due:
                if trip.active() is not None:
                    break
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
```

`collect_source`가 예산이 없으면 `provider_budget`으로 끝나므로, 예산 부족 때는 `pace()`가 불리지만 방문은 없다(`test_without_budget_nothing_is_visited`). 이 경우 대기 시간이 한 번 낭비될 수 있으나 무해하다.

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/collect/test_host.py -q`
Expected: 전부 PASS.

`test_without_budget_nothing_is_visited`에서 `stats.outcomes`가 `{"provider_budget": 1}`이 아니라면 `FakeGate(allow=False)`가 검증 단계에서 먼저 `break`했는지 확인한다(검증 1회 `deferred`, 수집 1회 `provider_budget`가 기대값).

- [ ] **Step 5: 린트 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/collect/host.py apps/api/tests/collect/test_host.py
git commit -m "feat(collect): host run for host-browser sources — climb, collect, pace, stale alert

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: 설정·CLI·launchd·운영 문서

**Files:**
- Modify: `apps/api/src/news_insight/config.py` (signal 설정 근처)
- Modify: `apps/api/src/news_insight/cli.py` (`collect_status` 아래)
- Modify: `scripts/dev.sh` (함수 + `COMMANDS`)
- Modify: `.env.example`
- Create: `ops/launchd/com.newsinsight.threads-ego.plist.template`
- Create: `docs/runbooks/threads-ego.md`
- Test: `apps/api/tests/test_cli_collect.py`, `apps/api/tests/test_config.py`

**Interfaces:**
- Consumes: `EgoRunner`, `EgoTrip` (Task 5); `run_host`, `stale_alert` (Task 6); `Notifier` (`buzz/push.py`)
- Produces: 설정 `threads_ego_enabled: bool = False`, `ego_browser_bin: str = "~/.local/bin/ego-browser"`, `ego_profile_name: str = "news-insight-threads"`, `ego_state_path: str = "~/.news-insight/ego-threads.json"`; 명령 `news-insight collect host [--limit N] [--reset-trip]`; `scripts/dev.sh threads-ego`

- [ ] **Step 1: 실패하는 테스트 작성**

`tests/test_config.py` 끝에:

```python
def test_the_threads_ego_pilot_is_off_by_default() -> None:
    settings = Settings(_env_file=None)
    assert settings.threads_ego_enabled is False
    assert settings.ego_profile_name == "news-insight-threads"
    assert settings.ego_browser_bin == "~/.local/bin/ego-browser"
```

(`Settings` import가 없으면 `from news_insight.config import Settings` 추가.)

`tests/test_cli_collect.py` 끝에:

```python
def test_collect_host_does_nothing_while_the_pilot_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from news_insight.config import Settings

    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli, "get_redis", lambda: pytest.fail("redis is not needed"))

    result = runner.invoke(cli.app, ["collect", "host"])

    assert result.exit_code == 0
    assert "skipped: THREADS_EGO_ENABLED is off" in result.output


def test_collect_host_reset_trip_lifts_the_stop(
    monkeypatch: pytest.MonkeyPatch, redis_client
) -> None:
    from news_insight.collect.ego import TRIP_KEY
    from news_insight.config import Settings

    redis_client.set(TRIP_KEY, "checkpoint seen")
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli, "get_redis", lambda: redis_client)

    result = runner.invoke(cli.app, ["collect", "host", "--reset-trip"])

    assert result.exit_code == 0 and "ego trip cleared" in result.output
    assert redis_client.get(TRIP_KEY) is None
```

- [ ] **Step 2: 실패 확인**

Run: `cd apps/api && uv run pytest tests/test_config.py tests/test_cli_collect.py -q -k "ego or host"`
Expected: FAIL — `AttributeError: 'Settings' object has no attribute 'threads_ego_enabled'`, `No such command 'host'`.

- [ ] **Step 3: 구현**

`config.py` — `signal_telegram_chat_id` 정의 바로 아래에:

```python
    # Threads keyword searches read through ego lite on the host (collect/ego.py, 2026-12-07
    # pilot). Off unless set in the live .env; the host run (`news-insight collect host`) reads
    # these, the containers never do.
    threads_ego_enabled: bool = False
    ego_browser_bin: str = "~/.local/bin/ego-browser"
    ego_profile_name: str = "news-insight-threads"
    ego_state_path: str = "~/.news-insight/ego-threads.json"
```

`cli.py` — `collect_status` 함수 아래에:

```python
@collect_app.command("host")
def collect_host(
    limit: Annotated[int, typer.Option(help="Browser visits at most in this run")] = 3,
    reset_trip: Annotated[
        bool, typer.Option("--reset-trip", help="Lift the 7-day stop after checking the account")
    ] = False,
) -> None:
    """Host-browser sources (Threads through ego lite): validate and collect a few.
    launchd runs it every 10 minutes (`scripts/dev.sh threads-ego`)."""
    settings = get_settings()
    if not reset_trip and not settings.threads_ego_enabled:
        typer.echo("skipped: THREADS_EGO_ENABLED is off")
        return

    from news_insight.buzz.push import Notifier
    from news_insight.collect.ego import EgoRunner, EgoTrip
    from news_insight.collect.host import run_host, stale_alert
    from news_insight.scheduling.providers import ProviderGate
    from news_insight.scheduling.redis_guards import SourceLock

    client = get_redis()
    notifier = Notifier(settings)

    def notify(title: str, message: str) -> None:
        if not notifier.send(title, message, settings.public_base_url):
            typer.echo(f"alert (no push channel): {title} — {message}", err=True)

    trip = EgoTrip(client, notify)
    if reset_trip:
        trip.reset()
        typer.echo("ego trip cleared")
        return
    reader = EgoRunner(
        binary=Path(settings.ego_browser_bin).expanduser(),
        profile=settings.ego_profile_name,
        state_path=Path(settings.ego_state_path).expanduser(),
    )
    with SourceLock(client, ttl_seconds=1800, prefix="lock:").hold("collect-host") as acquired:
        if not acquired:
            typer.echo("skipped: another host run is going")
            return
        with _fetcher() as fetcher:
            stats = run_host(
                session_scope,
                reader=reader,
                trip=trip,
                gate=ProviderGate(client),
                fetcher=fetcher,
                limiter=_limiter(),
                now=datetime.now(UTC),
                limit=limit,
            )
        if stats.skipped is None:
            with session_scope() as session:
                stats.stale_alert = stale_alert(
                    session, now=datetime.now(UTC), client=client, notify=notify
                )
    outcomes = ",".join(f"{key}:{count}" for key, count in sorted(stats.outcomes.items()))
    typer.echo(
        f"skipped={stats.skipped or '-'} validated={stats.validated} "
        f"collected={stats.collected} deferred={stats.deferred} "
        f"outcomes={outcomes or '-'} stale_alert={stats.stale_alert}"
    )
```

`scripts/dev.sh`:
- `reports()` 함수 바로 위에:

```bash
# 2026-12-07 pilot: Threads keyword searches the logged-out crawl finds empty, read through ego
# lite in a dedicated profile (collect/ego.py). Does nothing unless THREADS_EGO_ENABLED=true.
threads_ego()   {
  rotate threads-ego
  (cd "$API" && uv run --env-file "$ROOT/.env" news-insight collect host)
}
```

- `COMMANDS="… cards reports …"`의 `cards` 다음에 `threads-ego`를 넣는다.

`.env.example` — 맨 끝에:

```bash
# Threads logged-in pilot through ego lite on the host (docs/runbooks/threads-ego.md).
# Off by default; the containers never read these.
THREADS_EGO_ENABLED=false
# EGO_BROWSER_BIN=~/.local/bin/ego-browser
# EGO_PROFILE_NAME=news-insight-threads
# EGO_STATE_PATH=~/.news-insight/ego-threads.json
```

`ops/launchd/com.newsinsight.threads-ego.plist.template`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.newsinsight.threads-ego</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>-lc</string>
    <string>cd "__REPO__" &amp;&amp; scripts/dev.sh threads-ego</string>
  </array>
  <key>StartInterval</key>
  <integer>600</integer>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>__PATH__</string>
  </dict>
  <key>StandardOutPath</key>
  <string>__REPO__/ops/logs/threads-ego.log</string>
  <key>StandardErrorPath</key>
  <string>__REPO__/ops/logs/threads-ego.log</string>
</dict>
</plist>
```

`docs/runbooks/threads-ego.md` — 다음 절을 쓴다(스펙 §4·§7·§9를 운영 순서로):

```markdown
# Threads 로그인 수집 시범 (ego lite)

설계: docs/superpowers/specs/2026-12-07-threads-ego-pilot-design.md · 기본 꺼짐.

## 1. 설치 (사용자)
1. lite.ego.app에서 DMG를 직접 받는다. 저장소의 `install.sh`는 쓰지 않는다(체크섬 없음, quarantine 제거, sudo 재시도).
2. 열기 전: `codesign -dv --verbose=4 "/Applications/ego lite.app"`, `spctl -a -vv "/Applications/ego lite.app"` — 서명·공증 확인. quarantine은 지우지 않는다.
3. 첫 실행에서 다른 브라우저 데이터는 가져오지 않는다.
4. ego에서 프로필 `news-insight-threads`를 만들고 Threads 전용 계정으로만 로그인한다.
5. 자동 설치된 skill 제거: `ls -d ~/.agents/skills/ego-browser ~/.claude/skills/ego-browser 2>/dev/null` 로 확인 후 지운다.
6. ego lite를 로그인 항목에 넣는다. `ego-browser upgrade`는 손으로만, 올린 뒤 부록 A의 확인을 다시 한다.

## 2. 켜기
1. live `.env`에 `THREADS_EGO_ENABLED=true`.
2. launchd 등록:
   sed -e "s#__REPO__#/Users/ggoma/WorkSpace/NEWS_INSIGHT-live#g" -e "s#__PATH__#$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin#g" ops/launchd/com.newsinsight.threads-ego.plist.template > ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist
   launchctl load ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist
3. 첫 실행 확인: `scripts/dev.sh threads-ego` → `skipped=- validated=… collected=…`.
4. 로그: `ops/logs/threads-ego.log`.

## 3. 멈춤 장치
- 로그인 화면·checkpoint·정지 문구·사람 개입·프로필 없음 → 7일 정지(`ego:threads:tripped`) + ntfy/Telegram(채널 없으면 로그).
- 해제: ego 창에서 계정 상태를 확인한 뒤 `cd apps/api && uv run --env-file ../../.env news-insight collect host --reset-trip`.
- 24시간 무수집이면 하루 한 번 알림(ego lite 꺼짐, 맥 재부팅 등).

## 4. 평가 (2주)
- V3 통과 수: `select validation_stage, count(*) from sources where access_method='host_browser' group by 1;` → 24곳 중 16곳 이상
- 정지 0회: `ops/logs/threads-ego.log`에 `tripped` 없음
- Threads 화제 묶음: `select count(*) from buzz_clusters where platforms ? 'threads' and crossed_at > now() - interval '14 days';`를 시범 전 2주 값과 비교

## 5. 롤백
1. `launchctl unload ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist` 후 plist 삭제, `.env`에서 `THREADS_EGO_ENABLED=false`.
2. 카탈로그의 24곳 `access_method`를 `crawler`로 되돌리는 PR → 배포 → `scripts/dev.sh sources-seed`.
3. 실패로 끝나면 `collect/ego.py`·`collect/host.py`와 `HOST_BROWSER` 관련 코드를 지우는 PR.

## 부록 A. 0단계 확인 결과
(Task 0의 기록: ownership 값, createTaskSpace 반환 모양, 네 검색의 blocks/posts, 날짜)
```

부록 A에는 Task 0 Step 5의 실제 기록을 붙인다.

- [ ] **Step 4: 통과 확인**

Run: `cd apps/api && uv run pytest tests/test_config.py tests/test_cli_collect.py tests/test_compose.py -q`
Expected: 전부 PASS. `test_compose`가 `.env.example`의 새 키를 compose에도 요구하면, 그 테스트의 허용 목록에 host 전용 키로 `THREADS_EGO_ENABLED`를 추가한다(compose에는 넣지 않는다).

Run: `bash -n scripts/dev.sh && scripts/dev.sh 2>&1 | grep -c threads-ego`
Expected: 문법 오류 없음, `1`.

- [ ] **Step 5: 린트 후 커밋**

```bash
cd apps/api && uv run ruff check . && uv run ruff format --check . && uv run mypy && cd ../..
git add apps/api/src/news_insight/config.py apps/api/src/news_insight/cli.py scripts/dev.sh .env.example ops/launchd/com.newsinsight.threads-ego.plist.template docs/runbooks/threads-ego.md apps/api/tests/test_config.py apps/api/tests/test_cli_collect.py
git commit -m "feat(ops): collect host command, threads-ego launchd job and runbook (off by default)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

(`test_compose.py`를 고쳤다면 그 경로도 `git add`에 넣는다.)

---

### Task 8: 카탈로그 — 0건 키워드 24곳을 `host_browser`로

**Files:**
- Modify: `apps/api/catalog/sources.yaml`
- Test: `apps/api/tests/sources/test_catalog.py`

**Interfaces:**
- Consumes: `AccessMethod.HOST_BROWSER` (Task 1)

- [ ] **Step 1: 대상 다시 조회**

```bash
docker exec news-insight-postgres-1 psql -U news -d news_insight -At -c "select key from sources where key like 'threads-search-%' and validation_stage='V2' and access_method='crawler' order by key"
```

Expected: 2026-12-07 기준 24줄(아래 목록). 달라졌으면 실제 결과를 쓰고, 목록 변경을 PR 본문에 적는다.

```
threads-search-2nm-process
threads-search-advanced-packaging
threads-search-ai-accelerator
threads-search-ai-quantization
threads-search-ai-smartphone
threads-search-ai-wearable
threads-search-dexterous-robot
threads-search-euv-lithography
threads-search-fine-tuning
threads-search-foundation-model
threads-search-gpu-cluster
threads-search-matter-protocol
threads-search-multi-agent
threads-search-neuromorphic-computing
threads-search-on-device-ai
threads-search-reasoning-model
threads-search-retrieval-augmented-generation
threads-search-robot-foundation-model
threads-search-robotic-exoskeleton
threads-search-semiconductor-foundry
threads-search-small-language-model
threads-search-software-defined-vehicle
threads-search-solid-state-battery
threads-search-synthetic-data
```

- [ ] **Step 2: 실패하는 테스트 작성**

`tests/sources/test_catalog.py` 끝에(import는 위로):

```python
from news_insight.sources.catalog import load_catalog
from news_insight.sources.enums import AccessMethod

EGO_SLUGS = {
    "2nm-process", "advanced-packaging", "ai-accelerator", "ai-quantization", "ai-smartphone",
    "ai-wearable", "dexterous-robot", "euv-lithography", "fine-tuning", "foundation-model",
    "gpu-cluster", "matter-protocol", "multi-agent", "neuromorphic-computing", "on-device-ai",
    "reasoning-model", "retrieval-augmented-generation", "robot-foundation-model",
    "robotic-exoskeleton", "semiconductor-foundry", "small-language-model",
    "software-defined-vehicle", "solid-state-battery", "synthetic-data",
}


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
```

(Step 1 결과가 달랐다면 `EGO_SLUGS`를 그 결과에 맞춘다.)

- [ ] **Step 3: 실패 확인**

Run: `cd apps/api && uv run pytest tests/sources/test_catalog.py -q -k ego`
Expected: FAIL — `assert set() == {...}`.

- [ ] **Step 4: 카탈로그 수정**

`apps/api`에서 실행(대상 키만, 각 항목 블록 안에서만 바꾼다):

```bash
cd apps/api && python3 - <<'PY'
import pathlib, re
slugs = """2nm-process advanced-packaging ai-accelerator ai-quantization ai-smartphone ai-wearable
dexterous-robot euv-lithography fine-tuning foundation-model gpu-cluster matter-protocol
multi-agent neuromorphic-computing on-device-ai reasoning-model retrieval-augmented-generation
robot-foundation-model robotic-exoskeleton semiconductor-foundry small-language-model
software-defined-vehicle solid-state-battery synthetic-data""".split()
keys = {f"threads-search-{s}" for s in slugs}
path = pathlib.Path("catalog/sources.yaml")
text = path.read_text()
parts = re.split(r"(?m)^(?=  - key: )", text)
done = set()
for i, part in enumerate(parts):
    m = re.match(r"  - key: (\S+)\n", part)
    if not m or m.group(1) not in keys:
        continue
    assert part.count("    access_method: crawler\n") == 1, m.group(1)
    part = part.replace("    access_method: crawler\n", "    access_method: host_browser\n")
    part, n = re.subn(r"(?m)^      min_interval_minutes: \d+\n", "      min_interval_minutes: 360\n      via: ego\n", part)
    assert n == 1, m.group(1)
    parts[i] = part
    done.add(m.group(1))
assert done == keys, keys - done
path.write_text("".join(parts))
print(len(done), "entries moved to host_browser")
PY
```

Expected: `24 entries moved to host_browser`.

그다음 24곳의 `robots_note` 뒤에 한 줄 설명이 필요하면 손으로 덧붙이지 않는다(스펙 링크는 `via: ego`와 runbook이 대신한다).

- [ ] **Step 5: 통과 확인**

Run: `cd apps/api && uv run pytest tests/sources/test_catalog.py -q && uv run news-insight sources --help >/dev/null`
Expected: PASS. `git diff --stat apps/api/catalog/sources.yaml`이 `24`곳 × 3줄 변경(`access_method`, `min_interval_minutes`, `via`).

- [ ] **Step 6: 커밋**

```bash
git add apps/api/catalog/sources.yaml apps/api/tests/sources/test_catalog.py
git commit -m "feat(catalog): the 24 zero-result Threads keywords move to host_browser (ego pilot)

access_method is a catalog identity field: \`sources seed\` resets these 24 to V0, and the host run
climbs them again (V0-V2 logged out once each, V3 through the browser).

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: 전체 검증·PR·배포 (각 단계 사용자 승인)

**Files:** 없음

- [ ] **Step 1: 전체 검사**

```bash
cd apps/api && uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Expected: 전부 통과. 실패가 있으면 고치고 해당 Task 커밋에 덧붙인다.

- [ ] **Step 2: 마이그레이션 없음 확인**

```bash
cd apps/api && git diff origin/main --stat -- alembic/ | tail -1
```

Expected: 출력 없음(이 계획은 마이그레이션을 만들지 않는다). 그래도 병합 직전 `alembic heads`를 origin/main에서 확인한다(병렬 세션 규칙).

- [ ] **Step 3: PR (사용자 승인 후)**

push와 PR은 사용자가 승인한 뒤에만 한다. 본문에 Task 0 결과, Task 8의 대상 목록, 기본 꺼짐, 롤백 방법을 적고 끝에 `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

- [ ] **Step 4: 배포 (사용자 승인 후, live 트리에서만)**

```bash
cd /Users/ggoma/WorkSpace/NEWS_INSIGHT-live && scripts/deploy.sh
cd /Users/ggoma/WorkSpace/NEWS_INSIGHT-live && scripts/dev.sh sources-seed
```

Expected: seed 결과의 `reset`에 24곳. 이 시점까지 `THREADS_EGO_ENABLED`가 꺼져 있으므로 아무것도 방문하지 않는다. 컨테이너는 이 24곳을 수집·검증하지 않는다:

```bash
docker exec news-insight-postgres-1 psql -U news -d news_insight -At -c "select validation_stage, count(*) from sources where access_method='host_browser' group by 1"
```

Expected: `UNVERIFIED|24`(또는 `V0`), 10분 뒤에도 그대로.

- [ ] **Step 5: 켜기 (사용자 승인 후)**

runbook §2 순서대로. 첫 수동 실행 `scripts/dev.sh threads-ego`의 출력과 `ops/logs/threads-ego.log`를 사용자에게 보고한다. 2주 평가 일정을 사용자와 정한다.

---

## Self-Review

- 스펙 대조: §0·§3 범위 → Task 1·8 / §4 설치 → Task 0·7 runbook / §5 변경 지점 → Task 1–7 / §6 스크립트·판정표 → Task 5 / §7 한도·멈춤 → Task 2·5·6 / §8 0단계 → Task 0 / §9 평가·롤백 → runbook §4·§5 / §10 테스트 → Task 1–7 테스트 / §11 위험 → runbook.
- 이름 일관성: `HOST_METHODS`, `EGO_THREADS`, `source_provider`, `parse_threads_blocks(where=)`, `collector_factory`, `allow_methods`, `PageReader.visit/finish`, `EgoTrip.active/trip/reset`, `run_host(reader=…)`, `stale_alert` — 정의된 Task와 쓰는 Task에서 같다.
- 스펙과 다르게 정한 점(스펙에 반영함): `account_blocked`는 재시도 가능(24곳이 dead letter·일시정지되지 않게), 정지는 `ProviderGate`가 아닌 별도 Redis 키(24시간 상한 때문), `profile_missing`도 정지, 카탈로그 변경은 검증을 V0로 되돌림.
