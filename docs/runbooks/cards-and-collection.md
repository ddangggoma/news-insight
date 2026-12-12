# 수집 자동화 · 한국어 카드 뉴스 런북 (Phase 3.6)

공개 RSS·API 소스가 사람 손을 거치지 않고 수집되기 시작하는 과정과, 모든 수집 항목이 한국어 카드로 정리되는 과정을 설명합니다.

## 1. 전체 흐름

```
카탈로그(sources.yaml, 1,000+) ──seed──▶ 운영 DB(후보)
   │
   ▼  sources.auto_validate (Celery, 10분마다 100개)
V0 정체성 → V1 자동 승인(robots.txt·자격 증명) → V2 네트워크 → V3 실제 수집 3건 이상
   │
   ▼  collect.dispatch_due (1분마다)            sources.run_canaries (1시간마다)
V3 이상 소스를 주기적으로 수집(Canary) ─────────▶ 24시간 관찰 후 V4 판정
   │
   ▼  호스트 launchd (10분마다) scripts/dev.sh cards
신규·변경 항목 → Antigravity CLI(Gemini Flash, 100건 배치) ─ 한도 소진 ─▶ 다음 실행까지 대기
(2026-10-05부터 Antigravity만 사용. 로컬 Qwen은 `CARD_QWEN_FALLBACK=true` 또는 `--qwen-only`일 때만)
   │
   ▼
item_cards (한국어 제목·요약 1~3문장·키워드) → 콘솔 "카드 뉴스"
```

**로컬 모델(LM Studio) 사용 중단 (2026-12-07):** 카드 우선순위(triage), 카드 임베딩, 질문하기, 의미 기반 스토리 병합, Qwen 카드 레인은 모두 LM Studio를 부르지 않고 건너뜁니다. 야간 딜 추출은 Qwen 대신 Antigravity(카드와 같은 Gemini 모델, 36건씩 한 번에, 카드와 같은 한도 예비분)로 돕니다. 설정 `LOCAL_MODELS`(기본 `false`)가 API와 `scripts/dev.sh cards`를 함께 제어합니다. 다시 쓰려면 `.env`에 `LOCAL_MODELS=true`를 넣고 재배포한 뒤, `~/.local/share/news-insight/disabled/`에 옮겨 둔 `com.newsinsight.qwen-context.plist`를 `~/Library/LaunchAgents/`로 되돌려 `launchctl bootstrap gui/$(id -u)`로 등록합니다.

## 2. 처음 한 번 할 일

### 2-1. 카탈로그를 운영 DB에 등록

```bash
scripts/dev.sh sources-seed
```

- 출력 예: `created=1093 updated=0 reset=0`
- 이미 있는 소스는 설명 필드만 갱신합니다. 엔드포인트가 바뀐 소스만 검증을 처음부터 다시 합니다.

### 2-2. 최신 코드로 컨테이너 재시작

```bash
docker compose up -d --build
```

자동 검증 잡(`sources.auto_validate`)은 scheduler·worker 컨테이너에서 돕니다. 첫 바퀴(1,000개 이상)를 도는 데 약 2시간이 걸립니다. 바로 시작하려면 아래 명령을 실행합니다.

```bash
cd apps/api && uv run --env-file ../../.env news-insight sources auto-validate --limit 200
```

### 2-3. 카드 자동 생성 등록 (호스트 launchd, 10분마다)

```bash
scripts/install-card-schedule.sh
```

- Mac 로그인 상태에서 `agy`(Antigravity CLI)와 LM Studio를 사용합니다.
- 해제:

```bash
launchctl bootout gui/$(id -u)/com.newsinsight.cards
```

### 2-4. GitHub 소스 활성화 (선택)

`.env`에 `SOURCE_SECRET_GITHUB_TOKEN=`을 직접 채우고 `docker compose up -d`를 실행합니다. 다음 자동 검증 때 GitHub 소스들이 V1을 통과합니다.

## 3. V1 자동 승인 규칙 (D17)

| 조건 | 결과 |
|---|---|
| `terms_url`이 있는 소스 | 기존 수동 검토 규칙(check_policy) 적용 |
| 크롤러(HTML) 소스, `config.manual_review: true` | 자동 승인 안 함 — 약관 검토 필요 |
| robots.txt가 엔드포인트를 막음 | 실패 (이유가 검증 이력에 남음) |
| robots.txt 없음(4xx) | 허용 |
| robots.txt 서버 오류·접속 불가 | 실패, 24시간 뒤 재시도 |
| 필요한 자격 증명(`SOURCE_SECRET_*`)이 없음 | 실패 |
| 통과 | 저장 등급을 `excerpt_allowed`(발췌 500자)로 설정 |

검증 이력(콘솔 → 소스 → 상세 → 검증 이력)에서 `auto_approved`와 robots 판단 근거를 확인할 수 있습니다.

## 4. 한국어 카드 규칙 (D18)

- **대상:** 수집된 모든 항목. 항목 내용이 바뀌면(content_hash) 카드를 다시 만듭니다.
- **카드 내용:** 한국어 제목, 발췌가 있을 때만 요약 1~3문장, 키워드 2~4개, 출처와 원문 링크.
  - 발췌가 없는 항목에 엔진이 요약을 써 오면 버립니다(지어낸 내용 방지).
- **엔진 선택:**
  1. Antigravity CLI(`gemini-4-hydrogen-low`, 2026-12-07부터. 그 전에는 `gemini-3.8-flash-low`)로 100건씩 처리합니다.
  2. 배치마다 `agy /usage`로 Gemini 한도를 확인합니다. 주간 남은 한도가 10% 이하이거나 5시간 남은 한도가 2% 이하이면 그 실행을 끝내고 다음 실행(10분 뒤)에 다시 확인합니다. 주간 한도의 90%까지만 카드에 쓰는 셈입니다.
  3. Antigravity가 한도 초과를 내면 실행을 끝냅니다. 일시 오류(구조화 출력 없음 등)는 그 배치만 실패로 두고 같은 실행에서 다시 시도하며, 모든 호출이 실패한 라운드가 두 번 이어지면 실행을 끝냅니다.
  4. (Qwen 대체를 켠 경우) Qwen(LM Studio)이 꺼져 있으면 항목을 대기 상태로 두고, 다음 실행에서 다시 시도합니다.
- **실패:** 엔진 출력에서 빠진 항목은 최대 3회 다시 시도하고, 그래도 실패하면 원래 제목으로 표시합니다.
- **안전:** 도구 권한 없이(헤드리스 모드에서 자동 거부) 빈 임시 폴더에서 실행합니다. 비밀 환경 변수는 넘기지 않고 슬래시 명령도 끕니다. 엔진에는 공개 제목·출처·발췌만 보냅니다.

## 5. 처리량 (2026-10-04 실측)

| 엔진 | 속도 | 하루 최대 |
|---|---|---|
| Antigravity (Gemini 3.8 Flash Low) | 100건 약 60초 | 한도에 따라 약 8,000~16,000건(추정). 100건마다 5시간 한도 약 1%p 사용 |
| 로컬 Qwen 3.8 27B (추론 끔) | 카드당 약 20초 | 약 4,000건 |

10분 실행마다 시간 예산은 540초입니다(`CARD_TIME_BUDGET_SECONDS`). 겹치는 실행은 잠금 파일로 건너뜁니다.

## 6. 점검 명령

```bash
cd apps/api
uv run --env-file ../../.env news-insight cards status                   # 대기·완료·실패·마지막 실행
LM_STUDIO_URL=http://127.0.0.1:1234 uv run --env-file ../../.env news-insight cards run --budget 120
uv run --env-file ../../.env news-insight cards run --qwen-only          # Antigravity 없이 시험
uv run --env-file ../../.env news-insight sources report                 # 단계별 소스 수
```

- 카드 실행 로그: `ops/logs/cards.log`
- 콘솔: 카드 뉴스 화면 상단에 오늘 만든 카드, 대기, 엔진별 수, Antigravity 남은 한도(주간·5시간)가 표시됩니다.

## 7. 문제 해결

| 증상 | 조치 |
|---|---|
| 카드 대기가 줄지 않음 | `ops/logs/cards.log` 확인. `agy -p /usage`로 로그인·한도 확인. LM Studio 서버 실행 여부 확인 |
| 카드·재분류가 멈춤("agy quota reserved … waiting for the next run") | Antigravity 한도가 기준 아래. 5시간 한도는 몇 시간 안에, 주간 한도는 주간 재설정 때 다시 참. Qwen을 쓰려면 `.env`에 `CARD_QWEN_FALLBACK=true` |
| 소스가 V1에서 계속 실패 | 검증 이력의 이유 확인. robots.txt가 막으면 수동 검토(`terms_url`)로 전환하거나 제외 |
| GitHub 소스가 모두 V1 실패 | `SOURCE_SECRET_GITHUB_TOKEN` 미설정 (2-4 참고) |

## 8. RSS가 없는 사이트 수집 (Phase 3.7)

대상 사이트를 먼저 정하고, 아래 순서로 수집 방법을 정합니다.

1. **RSS/Atom:** 홈페이지의 `<link rel="alternate">`과 흔한 경로(`/feed`, `/rss` 등)를 찾아봅니다.
2. **사이트맵(`access_method: sitemap`):** robots.txt의 `Sitemap:` 줄과 `/sitemap_news.xml` 같은 흔한 경로를 확인합니다. 뉴스 사이트맵은 제목·날짜가 들어 있어 가장 정확합니다.
3. **자동 크롤러(`access_method: crawler`, `config.mode: auto`):** 목록 페이지(`endpoint_url` 또는 `config.list_url`)에서 기사 링크를 찾아 새 기사만 엽니다.

| 설정 | 의미 |
|---|---|
| `timezone` | 시간대 표기가 없는 날짜의 기준 시간대 (한국 사이트는 `Asia/Seoul`) |
| `enrich_limit` | 한 번 수집할 때 열어 볼 새 기사 수 (기본 15) |
| `link_pattern` | 기사 URL 정규식 (공지·메뉴 링크가 섞이는 사이트용). 맞는 URL만 수집 (사이트맵·자동 크롤러) |
| `exclude_pattern` | 기사가 아닌 URL 정규식(문자열 또는 목록). 맞는 URL은 페이지를 열기 전에 버림 (사이트맵·자동 크롤러·선택자 크롤러) |
| `drop_query` | 링크의 쿼리스트링 제거 (정렬 파라미터가 붙는 게시판) |
| `date_fallback: now` | 날짜 메타가 없는 게시판: 수집 시각을 날짜로 사용 |
| `list_urls` | 목록 페이지 여러 개 (최대 3개) |

- 사이트맵은 사이트의 모든 페이지를 내놓습니다. 게시판 규칙·공지, CMS 샘플, 제품·인물·디렉터리, 언어별 사본이 섞이면 `link_pattern`(남길 것) 또는 `exclude_pattern`(버릴 것)을 둡니다 (2026-11-04 점검: 클리앙 규칙·공지, CEA 샘플 페이지, 미스트랄 3개 언어 사본, 콘티넨탈 투자자 일정 등).
- 규칙을 추가한 뒤 이미 저장된 항목은 `news-insight items hide-junk --source <key>`로 숨깁니다 (기본은 점검만, `--apply --backup <csv>`로 반영). 행은 지우지 않고 카드를 `failed`(오류 `hidden: …`)로 바꿔, 목록·레이더·브리핑·스토리·카드 대기열에서 모두 빠집니다. 되돌리기는 백업 CSV의 `old_status`·`old_attempts`·`old_input_hash`·`old_error`로 카드를 복원합니다(`had_card=False`면 카드 삭제). 이미 보관(archive) 날짜인 항목은 목록에서 이미 빠져 있어 건드리지 않습니다.
- robots.txt가 막는 경로는 열지 않습니다. 목록 페이지는 V1에서, 기사 페이지는 수집 때마다 확인합니다.
- 기사 페이지에 날짜가 없으면 기사가 아닌 것으로 보고 버립니다(카테고리·목록 페이지 걸러내기).
- 여러 페이지에 똑같이 붙는 og:title(사이트 이름)과 제목 끝의 " | 사이트명"은 자동으로 지웁니다.

## 9. 공식 API 대안 (키 등록 필요)

| 서비스 | `.env` 변수 | 발급처 | 용도 |
|---|---|---|---|
| YouTube Data API v3 | `SOURCE_SECRET_YOUTUBE_API_KEY` | Google Cloud Console → API 및 서비스 → YouTube Data API v3 사용 설정 → 사용자 인증 정보 → API 키 | 채널 업로드 영상 (하루 무료 할당량 10,000 단위, 채널 1회 조회 = 1 단위) |
| 네이버 검색 API | `SOURCE_SECRET_NAVER_CLIENT_ID`, `SOURCE_SECRET_NAVER_CLIENT_SECRET` | developers.naver.com → Application 등록 → 검색 API 선택 | 국내 뉴스·블로그 키워드 검색 (하루 25,000회) |
| GitHub | `SOURCE_SECRET_GITHUB_TOKEN` | GitHub → Settings → Developer settings → Fine-grained token (공개 저장소 읽기) | 오픈소스 트렌드·릴리스·보안 권고 |

키를 넣은 뒤 `docker compose up -d`를 실행합니다. 24시간 안에 자동 검증이 해당 소스들을 다시 확인해 수집을 시작합니다. 바로 시작하려면 아래 명령을 실행합니다.

```bash
cd apps/api && uv run --env-file ../../.env news-insight sources auto-validate --limit 300
```

Reddit과 네이버 뉴스 웹페이지는 robots.txt가 전체를 막고 있어 수집하지 않습니다.

## 10. 관련성 검토 (랜덤 샘플링)

콘솔 → 관련성 검토에서 진행합니다.

1. 화면을 열면 무작위 샘플 번호(seed)로 카드 30건(20/50/100건 선택 가능)이 표시됩니다. 같은 번호는 언제 열어도 같은 표본입니다.
2. 카드마다 **관련 / 무관 / 애매**를 누릅니다. 바로 저장되고, 메모는 입력 후 다른 곳을 누르면 저장됩니다.
3. 아래쪽에서 트랙별·범주별 관련 비율과 무관 판정이 많은 소스를 확인합니다.
4. **CSV 내보내기**로 모든 판정을 엑셀에서 열 수 있습니다(한글 깨짐 방지 BOM 포함).

이 판정은 P4 관련성 분류기의 평가 기준(정답 데이터)으로 쓰입니다.

## 11. 품질 관리 (Phase 5)

- **보존 검증:** 원제의 모델명·버전(S30, H100, GPT-5, 5G 등)과 10 이상의 수치·백분율이 한국어 제목이나 요약에 남아야 합니다(`cards/preserve.py`).
  - 수치는 값으로 비교합니다: "02" = "2", "81,000" = "8만 1천", "100 million" = "1억", "800K" = "80만". 한국어 표현도 인정합니다: "8-bit" → "8비트", "3rd" → "3주년", "1H26" → "2026년 상반기", "COVID-19" → "코로나19".
  - 링크(띄어쓰기로 잘린 경로 포함), 저장소 제목의 사용자 이름, 한중일 문자, 날짜·시각, 도메인, 긴 무작위 ID는 검사하지 않습니다.
  - 빠지면 그 시도는 실패(`preservation: lost …`)로 기록되고, 다음 시도에는 빠진 표기를 `keep`으로 모델에 알려 줍니다. 마지막(3번째) 시도에서도 빠지면 카드를 버리지 않고 저장하고 `preservation (kept on last attempt): lost …`를 남깁니다.
  - 2026-10-05 점검: 실패 카드 4,638장이 거의 모두 이 검사의 오탐(링크 조각, 한중일 문자를 식별자로 읽음, 단위 변환)이었고, 실패 카드는 독자 화면에서 빠져 있었습니다. 실패한 60건을 다시 돌린 결과 예전 검사 11건 → 새 프롬프트·검사 41건 → `keep` 재시도 후 59건 통과.
  - 예전 실패 카드 다시 시도: `news-insight cards retry-failed --days 7`(한 번만 더, 그 시도가 마지막)
- **소스 품질 (V5·V6):** 매일 03:30 최근 7일 카드로 소스별 DX 관련 비율(`dx`·`dx_dependency` 비중)과 카드 성공률을 계산합니다.
  - 분류된 카드가 20건 이상이고 관련 비율이 15% 미만이면 일시정지합니다. 사유가 남고, 콘솔에서 재개할 수 있습니다.
  - V4 소스 중 관련 비율 35% 이상·카드 성공률 95% 이상은 V5를 통과하고, 관련 비율이 높은 순으로 트랙 정원(뉴스 100·커뮤니티 100·논문 35·오픈소스 25) 안에서 정식(V6, active)이 됩니다.
  - 미리 보기:

```bash
cd apps/api && uv run --env-file ../../.env news-insight sources quality --dry-run
```

  - 콘솔 → 소스 품질에서 소스별 수치를 확인합니다.

## 12. 수집처 퇴역과 키가 필요한 소스 (2026-10-04)

**퇴역.** 카탈로그(`apps/api/catalog/sources.yaml`)에서 항목을 지우고 `--prune`으로 시드하면 DB에 남은 소스가 `retired`가 되어 수집이 멈춥니다(항목·이력은 보존). 같은 키를 다시 넣고 시드하면 미검증부터 다시 시작합니다.

```bash
cd apps/api && uv run --env-file ../../.env news-insight sources seed --prune
uv run --env-file ../../.env news-insight sources retire <key> --reason "사유"   # 카탈로그와 별개로 즉시 퇴역
```

**GitHub·YouTube 키.** `.env`의 `SOURCE_SECRET_GITHUB_TOKEN`, `SOURCE_SECRET_YOUTUBE_API_KEY`를 쓰는 소스는 키가 없으면 V1에서 멈추고 24시간 뒤 자동 재시도합니다. 키를 넣은 직후에는 `docker compose up -d`로 컨테이너에 반영한 뒤 `news-insight sources validate <key>`로 바로 올릴 수 있습니다.

| 프리셋 | 소스 | 비고 |
|---|---:|---|
| `github_search` (트렌드) | 57 | 검색 API 2차 한도(분당 30) 때문에 `rate_per_minute: 20` |
| `github_releases` | 16 | 같은 저장소의 `releases.atom` 피드가 있으면 API 소스는 두지 않음(중복 카드 방지). 릴리스가 드물어 V3 기준 기간을 365일로(`probe_max_age_days`) |
| `github_advisories` | 10 | 같은 이유로 365일 |
| `youtube_playlist` | 38 | 업로드 재생목록 1회 조회 = 할당량 1 단위 |

`news-insight sources probe <key>`는 이제 실제 승격과 같은 V1 규칙(약관 URL이 없으면 자동 정책)으로 판정합니다.

## 13. 재분류 레인과 미분류 신호 (점검표 CLS-1·CLS-2)

- 카드 텍스트(한국어 제목·요약·키워드)와 분류를 분리했습니다.
  - `TAXONOMY_REVISION`을 올려도 텍스트는 다시 만들지 않습니다. 분류만 다시 합니다.
  - 분류 전용 호출의 입력은 원제, 한국어 제목, 요약, 키워드뿐입니다. Antigravity는 한 번에 200건, Qwen은 20건씩 처리합니다.
- **레인 배분:** Antigravity 병렬 레인 3개 중 1개를 재분류에 씁니다. 새 기사 카드는 계속 만들어집니다. Qwen으로 내려가면 새 기사를 먼저 처리하고, 재분류는 그 뒤에 합니다.
- **실패 처리:** 재분류가 3번 실패한 카드는 분류를 비우고 현재 리비전으로 표시해 대기열에서 빠집니다(`error`에 "classification gave up" 기록).
- **상태 확인:** `news-insight cards status`의 `reclassify=`, 콘솔 카드 화면의 "재분류 대기"에서 남은 건수를 봅니다.
- **미분류 신호:** 분류기가 테마 목록에 맞지 않는 핵심 기술을 `topic_candidates`(0~2개)로 남깁니다. 콘솔 → **미분류 신호**에서 후보별 건수, 최근 7일 건수, 분야 분포, 예시 기사를 보고 월 1회 기술 레지스트리나 테마 개정에 반영합니다.

## 14. 기술 레지스트리 (분류 3단계, 점검표 KW-1)

- **원본:** 시드는 `apps/api/catalog/technologies.yaml`(274개)에 있고, 운영 중 편집은 DB(`technologies`, `technology_aliases`)에서 합니다. 콘솔 → **기술 레지스트리**에서 이름·테마·종류(기술/표준/규제/제품군)·상태(활성/감시/무시)·별칭을 고칩니다. 콘솔에서 고친 항목은 다시 시드해도 덮어쓰지 않습니다.
- **정규화:** 카드 키워드는 DB 트리거(`canonical_keyword_keys`)가 저장 시점에 기술 키로 바꿔 `item_cards.technology_keys`(GIN)에 넣습니다. 규칙은 소문자로 바꾸고 공백·하이픈·밑줄·가운뎃점을 지운 뒤 별칭을 적용하는 것입니다. 레이더·인사이트는 이 배열을 그대로 집계합니다. 요청마다 정규식을 돌리지 않습니다.
- **후보 대기열:** 최근 30일 DX 관련 카드에서 10건 이상 나왔는데 레지스트리에 없는 키를 보여 줍니다. 각 후보를 "기술로", "별칭으로"(기존 키에 합침), "무시" 중 하나로 처리합니다. 처리하면 해당 카드 키를 그 자리에서 다시 계산합니다.
- **표시 이름:** 레지스트리 이름 → `keyword_labels`(가장 흔한 표기, 매일 03:45 갱신) → 키 순서로 고릅니다.
- **명령:**
  ```bash
  uv run --env-file ../../.env news-insight technologies seed        # YAML 반영 + 카드 키·이름 재계산
  uv run --env-file ../../.env news-insight technologies recompute   # 재계산만
  uv run --env-file ../../.env news-insight technologies candidates  # 후보 목록
  ```
- 배포 직후 한 번 `technologies seed`를 실행해야 별칭이 적용됩니다(마이그레이션은 표만 만듭니다).

## 15. 테마 v2 소스 보강 (2026-10-05, plan 08 B5)

수요는 크지만 소스가 없거나 적던 영역에 8곳을 추가했습니다(모두 `probe-catalog`로 V0·V2·V3 통과 확인).

| 영역 (v2 테마) | 추가 소스 |
|---|---|
| AI 데이터센터 (`cloud_data__ai_datacenter`) | DatacenterDynamics, Data Center Knowledge |
| 출처증명·AI 보안 (`security__ai_security_provenance`) | C2PA, OWASP GenAI Security Project |
| AI 코딩 (`ai__ai_coding`) | GitHub Changelog, JetBrains AI Blog |
| SDV (`robotics_mobility__sdv_cockpit`) | Automotive World |
| PQC (`security__privacy_crypto`) | PQShield |

갱신이 드문 단체(C2PA 365일, OWASP 180일, JetBrains AI 90일)는 V3 판정 기간(`probe_max_age_days`)을 늘렸습니다.

제외한 후보와 이유:
- Healthcare IT News, MobiHealthNews, IEA: 봇 차단(403)이라 우회하지 않습니다.
- The Register 데이터센터: robots.txt가 막습니다.
- Canary Media: 피드 주소가 HTML을 돌려줍니다.
- NIST CSRC: 공개 피드가 비어 있거나 없습니다.
- 식약처: RSS가 없습니다. 크롤러 후보로 남겨 둡니다.

## 16. 수집·카드 범위 (2026-10-05 점검 후)

점검에서 최근 7일 수집의 97%가 검증 전 후보 소스였고, 사이트맵 소스 71곳이 사이트 전체 페이지를 매번 새 기사로 가져와 전체 카드의 약 83%를 차지했습니다(평균 264일 된 페이지). 다음 네 가지로 막습니다.

| 장치 | 규칙 | 조정 |
|---|---|---|
| 수집 신선도 | 사이트맵·크롤러가 찾은 페이지 중 발행 14일 넘은 것은 저장하지 않음. 목록에 날짜가 있으면 가져오지도 않고, 없으면 페이지의 날짜로 판단. 실행당 페이지 요청은 `enrich_limit`의 2배까지 | 소스 `config.max_age_days`(0이면 끔) |
| 아카이브 제외 | 처음 본 시각보다 30일 넘게 먼저 발행된 기사는 카드를 만들지 않고 재분류도 하지 않으며 독자 화면·레이더·브리핑 후보에서 빠짐(`content/freshness.py`) | `ARCHIVE_AFTER` |
| 미검증 소스 상한 | active가 아닌 소스는 24시간에 카드 40장까지. 넘치면 다음 날로 미룸. 트리아지 DX 확률이 0.5 이상이면 상한을 넘어서도 처리(2026-10-10, 0.8에서 낮춤) | `CARD_UNVALIDATED_DAILY_CAP`(0이면 끔), `CARD_CAP_BYPASS_DX` |
| 중복 제거(카드 생성 전) | 수집할 때 기사마다 중복 키를 만들고 앞선 같은 기사(루트)를 정함(`item_dedup`, `content/dedup.py`). 키 순서: 정규화 URL → 정규화 본문 해시(40자 이상) → 소셜 글이 공유한 기사 링크 → 같은 제목(30자 이상, 본문이 어긋나지 않을 때). 반복 기사는 대기열에 들어가지 않고 루트 카드를 복사(`engine=reuse`, `model=item:<원본 id>`). 루트가 일시정지·퇴역 소스이거나 카드를 포기했으면 반복 기사가 직접 카드를 받음 | `news-insight cards dedup`(기존 기사 키 채우기) |

- 카드 실행 요약에 `reused=` 수가, `cards status`에 `repeats=`(키별) 수가 나옵니다.
- 키 선정 근거(2026-10-10, 257,866건 무작위 표본 검토): 원래 본문 해시는 짧은 페이지를 잘못 묶었고(JEDEC·ICO의 "Home" 등 4,109건), 같은 제목만으로는 Android·iOS 앱 순위 페이지처럼 다른 글이 묶여 본문 일치 조건을 둠. Mastodon 글이 공유한 링크는 미리보기 카드(`card.url`), Bluesky는 `embed.external.uri`에서 받고, 그 전 저장분은 본문에서 잘린 링크를 다시 이어 붙여 우리가 가진 기사 URL과 맞을 때만 씀.
- 이미 만들어진 아카이브 카드는 지우지 않고 독자 화면에서만 숨깁니다.

