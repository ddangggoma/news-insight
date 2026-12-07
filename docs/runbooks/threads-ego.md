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
2. launchd 등록 (`NEWS_INSIGHT-live`에서 실행, dev 트리 경로를 넣지 않는다. 다시 해도 된다):
   ```bash
   cd /Users/ggoma/WorkSpace/NEWS_INSIGHT-live
   command -v uv ego-browser   # 둘 다 아래 __PATH__ 안에 있어야 한다
   mkdir -p ops/logs           # launchd는 로그 폴더를 만들지 않는다
   launchctl unload ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist 2>/dev/null || true
   sed -e "s#__REPO__#/Users/ggoma/WorkSpace/NEWS_INSIGHT-live#g" \
       -e "s#__PATH__#$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin#g" \
       ops/launchd/com.newsinsight.threads-ego.plist.template > ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist
   launchctl load ~/Library/LaunchAgents/com.newsinsight.threads-ego.plist
   ```
3. 첫 실행 확인: `scripts/dev.sh threads-ego` → `skipped=- validated=… collected=… deferred=… errors=…`.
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

설치 후 기록 (미실행). ego lite를 설치하기 전이라 Task 0의 실측은 아직 하지 않았다. 아래 칸은 설치 후 직접 확인해 채운다. 추정값을 적지 않는다.

기록일: ____ · ego lite 버전: ____

### A-1. 계정·검색 (Task 0 Step 5)
- [ ] `ownership` 값 (관찰된 값 전부): ____
- [ ] `createTaskSpace` 반환 모양: ____
- [ ] 네 검색의 blocks / posts 수와 날짜: ____

### A-2. 스크립트 가정 확인
- [ ] `listTaskSpaces()` 반환 모양 (배열인지 `{spaces:[…]}`인지): ____
- [ ] space 항목이 `name`, `ownership`, 프로필 id(`profileId` / `profile_id` / `profile.id`)를 노출하는지: ____
- [ ] `ego.listProfiles()`가 프로필 id에 쓰는 키: ____
- [ ] `taskSpace(id)` 뒤에 `task.spaceId`가 있는지: ____
- [ ] `page.waitForFunction(fn, arg, {timeout})`이 timeout을 지키는지 (Playwright 인자 순서): ____

### A-3. 로그아웃 상태
- [ ] /login으로 리다이렉트 없이 로그아웃된 세션이 어떻게 보이는지: ____
  - 현재 이 경우는 정지(trip)가 아니라 `rate_limited`로 끝난다. 관찰 결과에 따라 신호를 추가할지 판단한다.
