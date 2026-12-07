# Threads 로그인 수집 시범(ego lite) — 설계

> 요청(2026-11-26, 브레인스토밍 세션에서 결정): 로그아웃 검색이 늘 0건인 Threads 키워드를, ego lite 브라우저와 **Threads 전용 계정**으로 읽어 보는 시범. 본 수집 경로가 아니라 2주짜리 시험이다.
> 상태: **설계 승인, 구현 전.** 0단계(§8) 확인을 통과해야 구현에 들어간다.
> 관련: Threads 수집 ddangggoma/news-insight#156(로그아웃 크롤), 공식 API 수집기 ddangggoma/news-insight#157(미병합), 화제·속보 레이어 [2026-11-19-community-signal-layer-design](2026-11-19-community-signal-layer-design.md), 운영 문서 `docs/runbooks/threads-api.md`.

---

## 0. 한 장 요약

- **대상은 0건 키워드만.** 로그아웃 검색이 늘 0건이라 V2에서 멈춘 Threads 수집원(2026-12-07 기준 24곳)만 새 방식으로 바꾼다. 정상 수집 중인 70곳은 그대로 로그아웃 크롤.
- **맥에서 도는 수집기.** 새 수집 방식 `host_browser`. 컨테이너는 이 방식을 건너뛰고, 맥의 launchd가 10분마다 `news-insight collect host`를 실행한다. 이 명령이 `ego-browser nodejs`에 고정 스크립트를 넘겨 페이지를 읽고, 기존 `collect_source`·검증(`climb`)·저장·화제 묶음 경로를 그대로 탄다.
- **읽기만 한다.** 스크립트는 `goto`와 `evaluate`만 쓴다. 클릭·스크롤·입력·좋아요·팔로우·`page.fetch`는 넣지 않는다.
- **분리된 신원.** ego 안의 전용 프로필 `news-insight-threads`에 Threads 전용 계정만 로그인. Chrome 데이터는 가져오지 않는다. 프로필이 없으면 기본 프로필로 넘어가지 않고 실패한다.
- **절제된 빈도.** 키워드마다 6시간, 하루 100회 상한, 동시 1건, 요청 사이 60초 이상(무작위 지연).
- **한 번이라도 걸리면 멈춤.** 로그인 화면·checkpoint·정지 문구·사람 개입 요구 중 하나라도 나오면 7일간 전체 정지 + 알림. 다시 켜는 건 손으로.
- **기본은 꺼짐.** `THREADS_EGO_ENABLED=false`면 아무것도 하지 않는다.

---

## 1. 현재 상태 (2026-12-07 라이브 실측)

| 항목 | 값 |
|---|---|
| Threads 수집원 | 108곳: V6 수집 중 70 · V4 14 · V2 24 |
| V2 24곳 | 모두 키워드 검색. 마지막 검증 사유가 거의 전부 `only 0 recent complete items (need 3)` |
| V2 키워드 | 2nm-process, advanced-packaging, ai-accelerator, ai-quantization, ai-smartphone, ai-wearable, dexterous-robot, euv-lithography, fine-tuning, foundation-model, gpu-cluster, matter-protocol, multi-agent, neuromorphic-computing, on-device-ai, reasoning-model, retrieval-augmented-generation, robot-foundation-model, robotic-exoskeleton, semiconductor-foundry, small-language-model, software-defined-vehicle, solid-state-battery, synthetic-data |
| 로그아웃 크롤 (11-23, 24시간) | 성공 905회 · 한도로 건너뜀 1,158회 · 시간 초과 1회 · 차단 응답 0회 |

두 단어 키워드도 64곳 중 51곳은 정상 수집되므로 띄어쓰기 문제가 아니다. 로그아웃 검색은 인기 글이 적은 주제에서 빈 결과를 주는 것으로 본다. 로그인 검색은 「최근」 결과까지 주므로 채워질 가능성이 높다(0단계에서 확인).

---

## 2. ego lite 검토 결과 (2026-11-26, `citrolabs/ego-lite@56589ea`, 실행 없이 소스·문서만 읽음)

**동작 방식**

- 공개 저장소(MIT)는 skill 문서와 CLI SDK(TypeScript)뿐이다. 브라우저 본체와 앱 안의 `ego-browser` 실행 파일은 비공개 바이너리.
- 작업은 `ego-browser nodejs`에 Node 스크립트를 stdin으로 넘겨 실행한다. API는 `taskSpace`/`Page`(`goto`, `evaluate`, `cdp`, `snapshot` …)이며 Playwright가 아니다.
- 스크립트는 호출한 쪽의 환경변수를 받지 못한다(`process.env` 비어 있음). 입력은 스크립트 본문에 직접 쓰고, 결과는 stdout으로 받는다. 상대 경로는 쓸 수 없다.
- **프로필 분리 가능.** `ego.listProfiles()`로 id를 찾아 작업 공간을 만들 때 넘기면 그 프로필의 쿠키·로그인만 쓴다.
- 로그인·CAPTCHA·2단계 인증은 `task.handOff()`로 사람에게 넘기는 구조.
- 사이트가 CDP 흔적을 못 보게 숨기는 기능(`egoAutomated`)이 기본으로 켜져 있다. 탐지는 줄지만 약관상 위치는 그대로다.

**보안**

- `skills/ego-browser/scripts/install.sh`: DMG를 체크섬·서명 확인 없이 받고, quarantine 표시를 지워 Gatekeeper를 건너뛰며, 실패하면 `sudo`로 재시도한다. 스크립트 안 DMG 주소가 README와 달라 오래된 것으로 보인다. Tessl 목록의 Snyk 「Critical」 경고의 원인으로 추정.
- 앱은 설치 때 `ego-browser` skill을 이 맥의 에이전트 skill 폴더(`~/.agents/skills` 등)에 넣는다. 이 skill은 「다른 브라우저 도구보다 ego-browser를 우선 쓰라」고 적혀 있어, 이 프로젝트의 다른 Claude 세션 동작까지 바꿀 수 있다.
- CLI는 브라우저 버전(업데이트 여부)을 묻고, 앱은 「기본 브라우저 설정 여부」 같은 사용 신호를 보낸다고 밝힌다.

---

## 3. 범위

**포함**

- 새 수집 방식 `host_browser`와 맥 쪽 명령 `news-insight collect host`(수집 + V0→V3 검증)
- `EgoThreadsCollector`(ego CLI 어댑터)와 `threads.py`에서 떼어 낸 공통 파서
- 전용 호출 한도, 멈춤 장치, 알림, launchd 작업, 운영 문서
- V2 24곳의 `access_method`를 `host_browser`로 바꾸는 카탈로그 변경

**제외**

- 정상 수집 중인 70곳·V4 14곳의 방식 변경
- 공식 API 수집기(#157) — 별도로 진행
- 스크롤로 더 많은 글 읽기, 답글·프로필 상세 읽기, 다른 사이트(X 등)

---

## 4. 설치와 계정 준비 (사용자가 직접)

1. `install.sh`는 쓰지 않는다. lite.ego.app에서 DMG를 직접 받는다.
2. 열기 전에 서명·공증을 확인한다: `codesign -dv --verbose=4 "/Applications/ego lite.app"`, `spctl -a -vv "/Applications/ego lite.app"`. quarantine 표시는 지우지 않는다.
3. 처음 실행할 때 Chrome 등 다른 브라우저 데이터는 **가져오지 않는다.**
4. ego 안에 프로필 `news-insight-threads`를 새로 만들고, 그 프로필에서만 Threads 전용 계정으로 로그인한다. 개인 Instagram·Threads 계정은 어떤 프로필에도 로그인하지 않는다.
5. 자동 설치된 `ego-browser` skill을 각 에이전트 skill 폴더(`~/.agents/skills/ego-browser`, `~/.claude/skills/ego-browser` 등 실제로 생긴 곳)에서 지운다. 수집기는 CLI를 직접 부르므로 skill이 필요 없다.
6. ego lite를 로그인 항목에 넣어 맥 로그인 때 켜지게 한다.
7. `ego-browser upgrade`는 손으로만 실행한다. 올린 뒤에는 0단계 확인(§8)의 1–2번을 다시 돌린다.

계정 생성, 비밀번호, 인증 코드는 사용자가 처리한다. 수집기는 비밀번호를 보지도 저장하지도 않는다.

---

## 5. 구조

```
launchd(10분) → scripts/dev.sh threads_ego
  → news-insight collect host          (맥, uv run, live .env)
      ├─ due host_browser 수집원 클레임 (최대 3곳/회)
      ├─ V3 미만 수집원 → climb(…, collector_factory=ego)   검증
      └─ V3+ 수집원 → collect_source(…, collector_factory=ego, allow_methods={HOST_BROWSER})
            └─ EgoThreadsCollector.collect(context)
                  └─ subprocess: ego-browser nodejs  (stdin = 고정 스크립트)
                        └─ 결과 JSON(stdout) → parse_threads_blocks() → RawItem
```

**변경 지점**

| 파일 | 변경 |
|---|---|
| `sources/enums.py` | `AccessMethod.HOST_BROWSER = "host_browser"`. VARCHAR(32) 저장이라 마이그레이션 없음 |
| `collect/registry.py` | `SUPPORTED_METHODS`에 넣지 않는다 → 컨테이너 디스패치(`dispatch._collectable_filters`)는 자동으로 건너뜀. `HOST_METHODS = {HOST_BROWSER}` 추가 |
| `collect/service.py` | `is_collectable(source, methods=SUPPORTED_METHODS)`로 허용 방식을 넘길 수 있게. `collect_source`에 `allow_methods` 인자 |
| `collect/dispatch.py` | `claim_due_sources(…, methods=SUPPORTED_METHODS)` 인자화 — 맥 쪽은 `HOST_METHODS`로 클레임 |
| `sources/autovalidate.py` | `due_candidates`가 `HOST_METHODS`를 제외(지금은 방식 필터가 없어 컨테이너가 검증을 시도하게 됨) |
| `sources/service.py`·`sources/checks.py` | `climb`/`run_check`에 `collector_factory` 인자(기본 `collector_for`)를 통과시킴 |
| `collect/threads.py` | `parse_threads_blocks(texts, context) -> CollectResult`를 떼어 냄. `collect_threads`는 HTML에서 블록을 뽑아 이 함수를 부름 |
| `collect/ego.py` (신규) | `EgoThreadsCollector`, 스크립트 템플릿, 결과 판정, 멈춤 장치 |
| `scheduling/providers.py` | 별도 공급자 `ego:threads`(§7). `provider_host`는 `host_browser` 수집원에 이 키를 돌려줌 |
| `cli.py` | `news-insight collect host [--limit 3] [--reset-trip]` |
| `config.py` | `THREADS_EGO_ENABLED`(기본 false), `EGO_BROWSER_BIN`(기본 `~/.local/bin/ego-browser`), `EGO_PROFILE_NAME`(기본 `news-insight-threads`) |
| `scripts/dev.sh` | `threads_ego()` 함수(로그 회전 + 위 명령) |
| `catalog/sources.yaml` | V2 24곳: `access_method: host_browser`, `config.min_interval_minutes: 360`, `config.via: ego`. `access_method`는 카탈로그의 신원 필드라 `sources seed` 때 검증이 처음(V0)으로 돌아간다. 맥 쪽 명령이 V0–V2(로그아웃 GET 1회 포함)와 V3(ego)를 오른다 |
| `docs/runbooks/threads-ego.md` (신규) | §4 설치, launchd 등록, 멈춤 해제, 롤백 |

launchd plist는 저장소 밖(`~/Library/LaunchAgents/com.newsinsight.threads-ego.plist`)에 두고 live 트리의 `scripts/dev.sh threads_ego`를 부른다. 기존 카드 작업과 같은 방식이며 배포는 `scripts/deploy.sh`로만 한다.

---

## 6. 수집기 (`collect/ego.py`)

**호출**

- `subprocess.run([EGO_BROWSER_BIN, "nodejs"], input=script, capture_output=True, timeout=90)`
- 스크립트는 Python이 템플릿에 `json.dumps({"url": …, "profile": …, "space_id": …})` 한 덩어리만 넣어 만든다. 다른 문자열 치환은 하지 않는다(주입 방지).
- 결과는 stdout에서 `NI_RESULT ` 접두어가 붙은 마지막 한 줄의 JSON만 읽는다. 다른 출력은 무시하되 `[ego-browser:notice]`(업데이트 안내)는 로그에 남긴다.

**스크립트가 하는 일**

1. `ego.listProfiles()`에서 `name == profile`인 프로필을 찾는다. 없거나 둘 이상이면 `{"error": "profile_missing"}`.
2. 저장된 `space_id`가 살아 있으면 그 작업 공간을, 아니면 `createTaskSpace("news-insight threads", profileId)`로 새로 만든다. 새 id는 결과에 담아 돌려주고, Python이 `~/.news-insight/ego-threads.json`에 저장한다.
3. `page.goto(url, { timeout: 45000 })` 후 `waitForSelector('script[type="application/json"]', { timeout: 15000 })`.
4. `page.evaluate`로 `script[type="application/json"]` 중 `"searchResults"` 또는 `"mediaData"`를 품은 블록의 텍스트만 배열로 돌려준다(블록 최대 20개, 합계 5 MB).
5. 함께 돌려주는 것: 최종 URL, 문서 제목, `document.body.innerText` 앞 2,000자 중 정지·확인 문구 탐지 결과(불리언만, 본문은 보내지 않음).
6. 한 명령 실행이 끝날 때(`collect host` 종료 시) 별도 호출로 `task.finish({ keep: [] })`.

**결과 판정**

| 상황 | 처리 |
|---|---|
| 블록 있음 | `parse_threads_blocks` → `CollectResult`(로그아웃 크롤과 같은 `RawItem`, `max_age_days` 14) |
| 최종 URL이 `/login`·`/accounts/`·`/challenge`·`/checkpoint`, 또는 정지·확인 문구 탐지, 또는 ego가 사람 개입을 요구 | **멈춤 장치 작동**(§7) + `CollectorError("account_blocked", retryable=True, retry_after=7일)` — 재시도 가능으로 두어 계정 문제로 24곳이 dead letter나 일시정지에 빠지지 않게 한다(실제 재시도는 멈춤 장치가 막음) |
| 블록 없음(위 신호도 없음) | `CollectorError("rate_limited", retryable=True, retry_after=3600)` — 로그아웃 크롤과 같은 처리 |
| `profile_missing` | 사람이 고쳐야 하므로 **멈춤 장치 작동** + `account_blocked`(`config_error`는 수집원을 일시정지시키므로 쓰지 않음) |
| 실행 파일 없음, 앱 꺼짐, 시간 초과, 종료 코드 ≠ 0 | `CollectorError("unavailable", retryable=True, retry_after=600)` |

---

## 7. 빈도·한도·멈춤 장치

**한도**

- 공급자 `ego:threads`: `per_day=100`, `burst=1`, `validate_per_batch=1`, `min_interval_seconds=21600`(6시간).
- 한 번 실행에서 최대 3곳, 곳 사이에 60–120초 무작위 대기. 10분 주기 × 3곳이면 하루 상한(100)이 먼저 걸린다.
- 24곳 × 하루 4회 = 96회.
- 로그아웃 크롤 공급자 `www.threads.com`과 예산을 나누지 않는다.

**멈춤 장치**

- 작동 조건: §6의 「멈춤 장치 작동」 한 번.
- 작동하면 Redis 키 `ego:threads:tripped`(TTL 7일)로 전체를 멈추고(`ProviderGate.back_off`는 24시간으로 잘리므로 쓰지 않음), `buzz/push.py`의 `Notifier`(ntfy/Telegram)로 알린다. 채널이 없으면 경고 로그와 운영 콘솔의 수집원 오류로 남는다.
- 해제는 사람이 ego 창에서 계정 상태를 확인한 뒤 `news-insight collect host --reset-trip`.
- `THREADS_EGO_ENABLED=false`면 클레임도 하지 않는다. 마지막 성공이 24시간을 넘으면(앱이 꺼져 있는 경우 등) 하루 한 번 알린다.

---

## 8. 0단계 확인 (구현 전, 하나라도 실패하면 시범 중단)

사용자가 §4를 마치면 손으로 확인한다:

1. `ego-browser skill`과 `help("profiles")` 출력이 §6에서 쓰는 API(`listProfiles`, `createTaskSpace(name, profileId)`, `goto`, `evaluate`, `finish`)와 맞는다.
2. 전용 프로필로 로그인한 검색 페이지(`/search?q=AI%20chip&serp_type=default`)에 `searchResults`를 품은 `script[type="application/json"]`이 있다.
3. 로그아웃에서 0건이던 키워드 3개(`AI accelerator`, `EUV lithography`, `retrieval augmented generation`)에서 각각 14일 안의 글이 3건 이상 나온다.

2번이 실패하면(로그인 페이지가 데이터를 JSON 블록 대신 따로 불러옴) `page.cdp("Network.*")`로 응답 본문을 읽는 방식을 한 번만 시험한다. 그것도 안 되면 중단한다.

---

## 9. 평가와 롤백

**기간**: 활성화 후 2주.

**성공 기준(모두 충족)**

- 24곳 중 16곳 이상이 V3를 통과해 수집된다.
- 멈춤 장치가 한 번도 작동하지 않는다.
- Threads 글이 들어간 화제 묶음(`buzz_clusters.platforms ? 'threads'`, 기준 통과)이 시범 전 2주보다 늘어난다.

**롤백**: 24곳의 `access_method`를 `crawler`로 되돌리고 `THREADS_EGO_ENABLED=false`, launchd 작업 제거. 성공하지 못하면 `host_browser` 코드를 지운다. 이미 들어온 글은 남긴다(다른 커뮤니티 글과 같은 보존 정책).

---

## 10. 테스트

- **파서**: 저장해 둔 JSON 블록(로그아웃·로그인 각 1개)으로 `parse_threads_blocks` — 답글 제외, 나이 컷, 지표, 링크 추출이 로그아웃 크롤과 같다.
- **수집기**(가짜 `ego-browser` 실행 파일 — 테스트가 임시 폴더에 셸 스크립트로 만듦):
  - 정상 결과 → `RawItem`들
  - 로그인 화면·checkpoint URL·정지 문구 → `account_blocked` + 7일 정지 + 알림
  - 블록 없음 → `rate_limited`
  - 실행 파일 없음·시간 초과·비정상 종료 → `unavailable`
  - `profile_missing` → `account_blocked` + 정지
  - 스크립트 입력에 URL의 따옴표·백틱이 그대로 JSON으로만 들어간다
- **경로 분리**: 컨테이너 `claim_due_sources`와 `auto_validate`가 `host_browser`를 건너뛴다. 맥 쪽 클레임은 `host_browser`만 가져온다.
- **한도**: `ego:threads` 예산이 바닥나면 `provider_budget`로 건너뛰고, `www.threads.com` 예산은 줄지 않는다.
- **꺼짐**: `THREADS_EGO_ENABLED=false`면 subprocess가 한 번도 실행되지 않는다.

---

## 11. 위험과 가정

- **계정**: 로그인 계정으로 자동 수집하므로 Meta 약관 위반이 계정에 바로 걸린다. 전용 계정만 쓰고, 정지되면 시범을 끝낸다. 개인 계정과 연결된 흔적(같은 전화번호·이메일)을 만들지 않는 것은 사용자 몫이다.
- **비공개 바이너리**: 브라우저 본체는 검토할 수 없다. 전용 프로필에 Threads 전용 계정 외 다른 로그인을 두지 않는 것으로 피해 범위를 줄인다.
- **맥 의존**: 맥이 꺼지거나 재부팅되면 수집이 멈춘다(Docker 자동 시작이 꺼져 있는 것과 같은 성격). 24시간 알림으로만 드러난다.
- **가정**: 로그인 검색 결과의 JSON 구조는 로그아웃과 같다(`code`·`taken_at`·`user`를 가진 글 객체). 0단계 2–3번이 이를 확인한다.
- **가정**: 6시간 주기는 V3 조건(14일 안 완전한 글 3건)을 채우기에 충분하다. 부족하면 주기를 줄이지 않고 그 키워드를 뺀다.
