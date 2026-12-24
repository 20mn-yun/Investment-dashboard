# 부동산 매물 추적 — 운영 안내

국토부 아파트 매매 실거래로 단지·평형별 기준가를 만들고, 네이버 부동산 매물 최저가와 비교해 텔레그램으로 알린다.
KB부동산 시세(일반가·하한·상한)는 참고값으로 화면·시트·MCP 에만 보여 주고, 알림 판정에는 쓰지 않는다.
대시보드 '부동산 > 부동산 매물 추적' 탭, 구글 시트(REALESTATE_SHEET_ID), MCP 도구 `get_realestate_tracker` 로 본다.

## 구성

| 파일 | 하는 일 | 실행 파이썬 |
|---|---|---|
| `realestate_trades.py` | 국토부 실거래 수집(`--backfill`·`--update`·`--refresh-from`), 기준가 계산(`--summary`·`--show`) | 서비스 파이썬 |
| `realestate_listings.py` | 네이버 매물 수집·판정·알림(`--once`·`--dry-run`·`--test-alert`·`--complex-info`) | `.venv-realestate` |
| `realestate_kb.py` | KB시세 수집(`--once`·`--dry-run`·`--only`). KB 단지 번호 자동 찾기, 타입별 저장 | 서비스 파이썬 |
| `realestate_sheet.py` | 시트 3개 탭(기준가표·현재 매물·실거래) 통째 교체. 기본 시험 모드, `--apply`·`--tabs`·`--verify` | 서비스 파이썬 |
| `realestate_tracker.py` | 대시보드 API(`/api/realestate/*`) 로직. playwright 를 import 하지 않고 위 두 스크립트를 별도 프로세스로 부름 | 서비스 파이썬(app.py) |
| `scripts/realestate_trades_daily.sh` | 실거래 갱신(1일은 2021-01부터 다시) → 기준가 → 시트 기준가표·실거래 | launchd |
| `scripts/realestate_listings_daily.sh` | 매물 수집·알림 → 시트 현재 매물·기준가표 | launchd |
| `scripts/realestate_kb_weekly.sh` | KB시세 수집 → 시트 기준가표 | launchd |
| `scripts/realestate_scan.sh` | 후보 단지 스캔(KB 단계 → 네이버 단계). 예약은 `--new --with-profiles` 로 새 회차 뒤 `weekly_profiles` 프로필 스캔 | launchd·손 |
| `realestate_scan_profile.py` · `scripts/realestate_scan_profile.sh` | 프로필 후보 스캔(조건 묶음별, 기준가 대비 하락률 판정, 별도 시트) | launchd(`weekly_profiles`)·손 |

설정은 `realestate_config.json`(git 제외, 본보기 `realestate_config.example.json`). 단지는 대시보드에서 네이버 링크로 추가·수정·삭제한다.

## 예약 실행

| 라벨 | 시각 | 로그 |
|---|---|---|
| `com.yun.realestate-trades` | 매일 13:00 (매월 1일은 `--refresh-from=202101`, 그 밖은 `--update --months=12`) | `logs/realestate_trades.log` |
| `com.yun.realestate-listings` | 매일 18:00, `LimitLoadToSessionType=Aqua`(로그인한 화면 세션에서만) | `logs/realestate_listings.log` |
| `com.yun.realestate-kb` | 매주 금요일 14:00 | `logs/realestate_kb.log` |
| `com.yun.realestate-scan` | 매주 토요일 10:00, 후보 단지 스캔 새 회차(`scripts/realestate_scan.sh --new --with-profiles`) → 끝나면 이어서 `weekly_profiles` 의 프로필 스캔(지금은 형 프로필, 새 회차). 기본 스캔이 403·429 로 멈춘 주에는 프로필 스캔을 돌리지 않는다. `LimitLoadToSessionType=Aqua` | `logs/realestate_scan.log` |

- 매물 수집은 설치된 Google Chrome 을 깨끗한 임시 프로필로 띄운다. 맥이 로그인 화면이면 돌지 않는다.
- 시트 갱신이 실패해도 수집·알림 결과(`cache/realestate.db`, `cache/realestate_*summary.json`)는 남고, `[부동산] 시트 갱신 실패` 알림이 간다.
- 실거래 실패는 `[부동산] 실거래가 수집 실패`, 네이버 실패는 `[부동산] 매물 수집 실패`(같은 실패 6시간에 한 번). 네이버 차단·한도 응답(HTTP 403·429)이 오면 재시도·우회하지 않고 그 회차 전체를 멈춘다. 차단이 아닌 실패(페이지 상한, 그 밖의 오류 응답 등)는 그 단지만 건너뛰고 나머지 단지를 계속 받은 뒤, 건너뛴 단지를 알림 한 건으로 모아 보낸다.
- 매물은 설정한 평형에 드는 네이버 면적 타입만 요청한다(단지마다 면적 타입 조회 1회 추가). 평형을 새로 추가하면 그 평형의 기존 매물이 다음 회차에 신규로 알림될 수 있다.
- 단지 안의 평형은 설정 순서와 상관없이 전용면적 오름차순(59 → 84)으로 나온다(대시보드 표, 시트 '기준가표'·'현재 매물', `get_realestate_tracker`). 평형을 저장할 때도 같은 순서로 저장한다. 단지 순서는 추가한 순서 그대로다.
- 대시보드 [지금 수집]은 하루 3회. 예약 회차와 겹치면 잠금 파일(`cache/realestate_listings.lock`)로 뒤엣것을 건너뛴다.
- 작업끼리 겹치지 않게 잠금 파일을 나눠 쓴다: 실거래 예약(`--update`·`--refresh-from`)은 `cache/realestate_trades.lock`(최대 30분 기다린 뒤 못 잡으면 건너뜀, rc 4 → 예약은 성공으로 끝냄), KB시세는 `cache/realestate_kb.lock`, 매물은 `cache/realestate_listings.lock`. 후보 스캔은 KB 단계에 실거래·KB 잠금, 네이버 단계 전체에 실거래 잠금, 구마다 매물 잠금을 잡는다.

## KB시세

- 출처: kbland.kr 화면이 쓰는 `api.kbland.kr` 의 **비공식 주소**(공식 API 아님, 키·로그인 없이 일반 HTTP). 주소나 응답 모양이 예고 없이 바뀌거나 막힐 수 있다.
  - 단지 찾기 `/land-complex/complexComm/hscmList?법정동코드=`, 네이버 번호 확인 `/land-complex/complex/typInfo`, 시세 `/land-complex/complex/mpriByType`, 기준일 `/land-price/price/BasePrcInfoNew`
- KB 단지 번호(`kb_complex_no`)가 비어 있으면: 법정동 단지 목록에서 이름이 맞는 아파트 후보 → `typInfo` 의 네이버단지코드가 설정의 네이버 단지 번호와 같은 후보가 정확히 하나일 때만 설정에 넣는다. 아니면 비워 두고 '[부동산] KB시세 수집 실패'로 알린다. 대시보드 '단지 관리'에서 번호나 `kbland.kr/c/번호` 주소로 직접 넣을 수 있고, 새로 저장하면 그 단지를 바로 한 번 받는다(단지 추가 때도 바로 찾고 받는다).
- 같은 평형에 타입이 여럿이면 타입별로 모두 저장하고, 대표값(화면·시트·MCP)은 시세가 있는 타입 중 세대수가 가장 많은 타입.
- 저장: `cache/realestate.db` 의 `kb_prices`(단지·평형·타입·하한·일반·상한·시세기준일·기준일·수집 시각, 시세기준일마다 쌓음), 화면용 `cache/realestate_kb_summary.json`. 화면 표 위 '기준일'은 시세기준년월일.
- 요청은 순차로 1초 이상 쉬고, 한 회차에 단지당 3~5회(7개 단지 약 35회, 50초). 403·429·연결 강제 종료가 오면 재시도·우회하지 않고 회차를 멈추고 알린다. 그 밖의 실패는 그 단지만 건너뛰고 모아서 한 번 알린다(같은 실패 6시간에 한 번).
- 막혔을 때: 매물 알림·실거래 기준가는 영향이 없다. 화면·시트에는 마지막으로 받은 KB 값이 그대로 남는다(기준일로 확인). 수동 재시도는 하지 말고 다음 주 회차를 기다리거나, 계속 막히면 이 기능을 끈다(`launchctl bootout gui/$(id -u)/com.yun.realestate-kb`).

## 판정 규칙(요약)

- 알림 기준: `baselines.period`(2026년 1~9월) 고점 평균가. 🟡 -10% 이하, 🔴 -15% 이하. 거래 부족이면 '기준 없음'(알림 없음).
- 같은 집: 네이버 묶음 + 동·면적 타입·향·호가(묶음 최저가)가 같고 층 표기가 모순되지 않으면 합친다. 지난 회차에 같은 집으로 저장된 매물이 들어 있으면 합친다.
- 세 낀: `tenant_keywords`. 입주 표현(`movein_keywords`)이 함께 있으면 '확인 필요(입주 가능 표기 있음 — 임대차 확인 필요)'.
- 저층: `low_floor_max`(기본 3)층 이하 또는 '저'층 표기. 알림에서 빼지 않고 표시만.
- 알림: 신규 등록·가격 인하이면서 등급이 올라갈 때만 1건씩. 단지를 처음 수집하는 회차는 저장만 하고 요약 1건.

## 후보 단지 스캔(추적 단지와 별개)

여러 구의 대단지를 한 번 훑어, 조건에 맞는 네이버 매매 매물이 있는 단지·평형을 '부동산 매물 추적' 탭의 **후보 단지(스캔 결과)** 카드에 보여 준다. 기존 추적 단지·매물 표·알림과는 따로 돌고, 매주 토요일 10:00 에 새 회차로 돈다(`com.yun.realestate-scan`). 손으로도 실행할 수 있다.

- 실행(한 번에): `sh scripts/realestate_scan.sh` — KB 단계(대시보드 파이썬) → 네이버 단계(`.venv-realestate`). 멈췄던 회차는 그대로 다시 실행하면 못 받은 단지부터 이어받는다. 처음부터 새로 돌리려면 `sh scripts/realestate_scan.sh --new`.
- 매주 다시 받는 것: 9개 구 전체를 매번 다시 훑되, 저장된 단지 목록·세대수·현관구조·준공년·타입·네이버 번호는 다시 받지 않고 KB 평형 시세(20시간 넘은 것)와 네이버 매물만 받는다. 법정동별 단지 목록은 그달 첫 회차에만 다시 받는다(새 단지가 생기면 그때 기본정보를 받는다).
- 회차마다 KB·네이버 요청 수와 걸린 시간을 `scan_rounds` 에 적는다(`status` 로 확인). 네이버 단계 시작 전 예상 요청 수(지난 회차의 단지당 요청 수, 없으면 계산식 + 구마다 홈 1회)가 `max_naver_requests`(기본 600)를 넘으면 돌지 않고 '[부동산] 후보 스캔 건너뜀' 알림을 보낸다.
- 회차 비교: 끝난 회차는 지난 끝난 회차와 비교한다. 카드에서 새로 조건에 든 단지는 '신규' 표시, 빠진 단지는 표에서 사라지고, 평형별 최저 호가 아래에 지난 회차 대비 변동(오르면 빨강, 내리면 파랑)을 작게 보여 준다. 진행 중이거나 멈춘 새 회차가 있으면 조건 줄 아래에 따로 적고, 표는 마지막으로 끝난 회차를 보여 준다.
- 텔레그램 요약(회차마다 1건): 숨긴 단지를 뺀 조건 충족 단지 수, 신규·빠짐·최저 호가 내린 단지, 조회 단지 수·요청 수·걸린 시간.
- 조건 바꾸기: `realestate_scan_config.json`(개인 설정, git 제외. 본보기 `realestate_scan_config.example.json`)
  - `districts`: 법정동 시군구 코드 5자리 → 구 이름
  - `min_households`: 최소 세대수(KB 총세대수)
  - `areas`: 평형별 `label`(전용 ㎡ 정수, 그 값 이상 +1㎡ 이하를 같은 평형으로 봄), 호가 범위 `price_min_eok`·`price_max_eok`(억, 양 끝 포함), 네이버 조회 전 넉넉히 거를 KB 일반가 범위 `kb_min_eok`·`kb_max_eok`
  - `entrance`: 남길 현관구조(기본 `계단식`), `pause_between_complexes_sec`(단지 사이 쉬는 초, 3 이상), `max_naver_requests`(예상 요청이 넘으면 시작하지 않음), `quiet_window`(이 시각 사이에는 네이버 단계를 멈춤, 기본 17:40~18:40), `lock_wait_sec`
- KB 단계(`python3 realestate_scan.py kb`): 법정동 코드를 차례로 넣어 KB 단지 목록을 받고(구 코드로는 안 받아짐), 아파트마다 `/land-complex/complex/main` 으로 총세대수·현관구조·준공년, 대단지만 `mpriByType`(평형 시세)·`typInfo`(네이버 단지 번호)를 받는다. 기본정보·타입은 한 번 받으면 그대로 쓰고, 시세는 20시간 지나면 다시 받는다(`--refresh` 로 무시). 거르는 규칙: 세대수 미달·단지 전체 복도식(KB)·대상 평형 없음·대상 평형 KB 일반가가 모두 범위 밖이면 뺀다. KB시세가 없는 평형은 남긴다.
- 네이버 단계(`.venv-realestate/bin/python realestate_scan.py naver`): 구 단위로 Chrome 을 띄우고, 구마다 매일 매물 수집과 같은 잠금(`cache/realestate_listings.lock`)을 잡는다. 단지마다 평형 목록 → (KB 현관구조가 계단식이 아니면) 대상 타입별 평형 상세(`/front-api/v1/complex/pyeong`, `entranceType` 10=계단식·20=복도식, 그 밖의 값은 모름으로 보고 '구조 확인 필요') → 대상 타입만 매매 매물. 같은 집 합치기·세 낀·확인 필요·저층은 매물 추적과 같은 규칙(`realestate_config.json` 의 키워드·저층 기준)을 쓴다.
- 매물 판정: 전용면적이 대상 평형 안, 호가(묶음 최저가)가 범위 안, 그 매물 타입의 현관구조가 계단식. KB가 단지 전체를 계단식으로 적은 단지는 그 값을 쓴다. 타입별 현관구조를 알 수 없으면 빼지 않고 '구조 확인 필요'로 표시한다.
- 저장: `cache/realestate_scan.db`(git 제외) 에만 쓴다. 매물 추적의 `listings` 표·알림 이력·요약 파일은 건드리지 않는다.
- 막혔을 때: KB·네이버 모두 403·429(KB는 연결 강제 종료 포함)면 재시도·우회하지 않고 바로 멈추고 '[부동산] 후보 스캔 중단' 알림을 보낸다. 그때까지 받은 단지는 남고, 다음 실행은 못 받은 단지부터 이어받는다. 그 밖의 실패는 그 단지만 건너뛰고 회차 끝에 실패 수로 적는다. 18시 매물 수집 시간대에 걸리면 '멈춤'으로 끝나고 다음 실행 때 이어받는다.
- 텔레그램: 회차가 끝났을 때 요약 1건만(차단 때는 중단 알림 1건).
- 화면: 후보 표는 최저 호가 오름차순, 줄을 누르면 조건 충족 매물(동·층·향·호가·세 낀 여부·링크)이 펼쳐진다. 이미 추적 중인 단지는 '추적 중', 아니면 [추적에 추가] — 기존 단지 추가와 같은 절차(네이버 단지 정보 확인 → 추가 → 실거래 자료가 없는 구면 백필 시작 → KB시세 수집)로, 평형은 조건에 걸린 평형, KB 단지 번호는 스캔 값을 쓴다. 국토부 단지명은 자동 선택 규칙(이름이 정확히 같은 후보 하나)을 따르고, 안 되면 '단지 추가·관리'에서 고른다. 쓰기 보호는 다른 관리 버튼과 같다(사설·Tailscale 주소만).
- 후보 표는 단지별로 묶는다(평형은 59 → 84 순으로 붙이고, 단지 순서는 그 단지의 가장 낮은 최저 호가 오름차순). 평형 줄을 누르면 그 평형의 매물이 펼쳐진다.
- [후보에서 삭제]: 그 단지(평형 전체)를 숨김 목록 `realestate_scan_hidden.json`(git 제외)에 넣는다. 스캔을 다시 돌려도 계속 숨기고, 카드 맨 아래 '숨긴 단지 N곳 보기'에서 [되돌리기]로 꺼낸다. 스캔 결과 DB·추적 단지는 지우지 않는다. 쓰기 보호는 다른 관리 버튼과 같다.
- 후보 결과는 대시보드 API(`GET /api/realestate/scan`)로만 읽는다. MCP `get_realestate_tracker` 응답에는 넣지 않는다.
- 상태 보기: `python3 realestate_scan.py status`

## 프로필 후보 스캔(조건 묶음 여러 개)

기본 후보 스캔(설정 최상위 값)과 다른 조건을 `realestate_scan_config.json` 의 `profiles.<이름>` 에 두고 따로 돌린다. 매물을 기준가 대비 하락률로 판정하는 것이 기본 스캔과 다르다. 주간 예약(토요일 10:00 `com.yun.realestate-scan`)은 기본 스캔이 끝난 뒤 최상위 `weekly_profiles` 에 적은 프로필을 차례로 새 회차로 돌린다(같은 잠금 공유, 따로 예약 작업 없음). 기본 스캔이 차단 응답(KB 또는 네이버 rc 3)으로 멈춘 주에는 프로필 스캔을 돌리지 않고 실패 줄·실패 알림만 낸다. 손으로 `realestate_scan.sh` 를 돌릴 때는 `--with-profiles` 를 붙여야 이어서 돈다.

- 실행(한 번에): `sh scripts/realestate_scan_profile.sh <이름>` — KB 단계(대시보드 파이썬) → 네이버 단계(`.venv-realestate`) → 보고 단계(대시보드 파이썬: 기준가 다시 계산 → 시트 4개 탭 교체 → 텔레그램 요약 1건). 처음부터 새로 돌리려면 뒤에 `--new`. 멈췄던 회차는 그대로 다시 실행하면 못 받은 단지부터 이어받는다.
- 조건 바꾸기(`profiles.<이름>`): `districts`, `min_households`, `min_approval_date`(KB 준공년월일을 사용승인일로 봄, 이 날짜 이후만), `areas`(라벨·호가 범위·KB 일반가 범위, 기본 스캔과 같은 뜻), `basis_discount`(기준가 대비 이만큼 이상 낮아야 충족, 0.10 = -10%), `max_naver_requests`(기본 500, 넘으면 시작하지 않음), `title`(카드·알림 제목), `sheet_env`(시트 ID 를 둘 .env 이름), `sheet_title`(시트를 새로 만들 때 이름), `basis_fallback_top_n`(보조 기준에 쓸 상위 거래 수, 없으면 보조 기준 없음), `near_pct`(아깝게 미달 가의 하락률 하한, 기본 5), `near_over_eok`(아깝게 미달 나의 호가 상한 초과 허용 폭, 기본 0.5억), `basis_mode`(`peak_avg` 기본 = 고점 평균가 / `year_max` = 기간 최고가 1건), `basis_from`·`basis_to`(year_max 기간, `basis_to` 가 없으면 스캔 시점 = 가장 최근 회차를 시작한 날). 쉬는 시간·18시 멈춤 시간대·잠금 대기는 기본 설정 값을 물려받는다. 현관구조 조건은 없다.
- 고정 단지 목록(`fixed_list: true`, 형 프로필): 세대수·사용승인일 조건으로 한 번 고른 단지를 `profile_fixed` 표에 두고 매주 그대로 쓴다. 구 전체 훑기(KB 단지 목록·기본정보 요청)는 매주 하지 않고, 고정 단지마다 KB 평형 시세(20시간 지났을 때)와 없을 때만 타입 정보를 받는다. 목록을 다시 고르는 것은 직접 `python3 realestate_scan_profile.py kb <이름> --reselect` 를 실행할 때만이다(예약·`realestate_scan_profile.sh` 는 이 옵션을 넘기지 않는다). 목록이 비어 있으면 다시 고르지 않고 멈춘다. 형 프로필 목록은 2026-12-23 에 골랐다.
- KB 거르기 끄기(`kb_filter: false`, 형 프로필): KB 일반가로 미리 거르지 않고 고정 단지 전부의 대상 평형 매물을 받는다. KB 일반가는 표의 참고 값일 뿐 판정에 쓰지 않는다. 기본 프로필의 KB 거르기·판정은 그대로다.
- KB 단계(목록을 고를 때): 기본 스캔 DB 에 이번 달 받은 그 구의 단지 목록·기본정보가 있으면 복사해 쓰고(요청 없음), 없는 구만 KB 에서 받는다. 세대수를 넘은 단지는 KB 기본정보를 한 번 더 받아 사용승인일·지번·법정동을 저장한다. 거르는 순서: 세대수 → 사용승인일 → 대상 평형 KB 일반가(KB시세가 없으면 남김) → 네이버 단지 번호.
- 기준가: 남은 단지마다 국토부 단지명을 맞춘다. 같은 구·같은 법정동에서 지번이 같거나 이름이 정확히 같은 단지명이 하나일 때만 자동으로 정하고, 국토부가 한 단지를 여러 이름(같은 지번, 또는 'KB 이름+1단지·2단지')으로 나눈 경우는 모두 합친다. 그 밖에는 '매칭 확인 필요'. 기준가는 매물 추적과 같은 규칙(`baselines.period` 고점 평균가, 앞뒤 30일·3건 미만이면 60일, 해제·직거래 제외, 모자라면 '기준 없음')이다. `basis_fallback_top_n` 이 있는 프로필(형 프로필은 3)만, 그 규칙으로 '기준 없음'이면 같은 기간 거래 금액 상위 N건 평균을 보조 기준으로 쓰고 기준가 칸에 '보조' 딱지와 쓴 거래(계약일·층·금액)를 보여 준다. 기간 안 거래가 N건 미만이면 그대로 '기준 없음'. 기본 프로필·매물 추적의 기준가·알림은 이 설정과 관계없다. 기준 없음 원인 확인용으로 기간 안 건수·최고가 계약일·앞뒤 30일·60일 안 건수도 저장한다. 참고로 그해 최고가 1건과 가장 최근 실거래도 저장한다.
- 기준가 방식 `basis_mode: year_max`(형 프로필, `basis_from` 2026-01-01): 기준가 = 그 단지 대상 평형대(타입이 여럿이면 모두) `basis_from`~스캔 시점 실거래 중 최고가 1건(해제·직거래 제외). 보조 기준은 쓰지 않고, 그 기간 거래가 한 건도 없을 때만 '기준 없음'. 표·시트에 기준가 거래의 계약일·층을 함께 적고, 등기 전 거래면 '등기 전' 딱지(뒤늦게 해제될 수 있어 다음 회차에 기준가가 바뀔 수 있음). 지금까지 쓰던 고점 평균가(보조 기준 포함)와 그 대비 %는 참고 열로만 남기고 판정에 쓰지 않는다. 판정·아깝게 미달 규칙은 그대로이며 새 기준가로 계산한다. `basis_mode` 가 없으면 `peak_avg` 라서 다른 프로필·기본 후보 스캔·매물 추적은 바뀌지 않는다.
- 네이버 단계: 대상 평형 타입의 매매 매물을 모두 받아 저장한다(현관구조 조회 없음). 같은 집 합치기·세 낀·확인 필요·저층은 매물 추적과 같은 규칙. 잠금·쉬는 시간(3초 이상)·18시 수집 시간대 멈춤은 기본 스캔과 같다.
- 판정(반올림 전 값): 대상 평형, 호가가 범위 안, 호가 ≤ 기준가 × (1 − `basis_discount`) 이면 충족. 기준가가 '기준 없음'이거나 '매칭 확인 필요'인 단지는 빼지 않고, 호가 범위 안 매물이 있으면 '하락률 판정 불가'로 따로 보여 준다. 아깝게 미달(호가 범위는 그대로): 가) 호가 범위 안이고 기준가 대비 −`near_pct`% 이상 −`basis_discount` 미만, 나) 기준가 대비 −`basis_discount` 이상인데 호가가 상한 초과 `near_over_eok` 이하. 줄마다 미달 사유(하락률 부족 / 호가 범위 초과)와 모자란 정도(예: 하락률 4.5%p 부족, 호가 5천만원 초과)를 붙인다.
- 저장: `cache/realestate_scan_<이름>.db`(git 제외)에만 쓴다. 기본 후보 스캔 DB·매물 추적 표·알림 이력은 건드리지 않고, 매물 알림도 울리지 않는다.
- 화면: '부동산 매물 추적' 탭의 기본 후보 카드 아래 별도 카드(지금은 `brother`). 기준가 대비 % 오름차순, 줄을 누르면 충족 매물이 펼쳐지고, 아깝게 미달(가·나)·판정 불가 단지는 표 아래에 따로 묶는다. 매물 목록에는 네이버 타입(전용면적 소수점까지)과 층을 넣는다. [추적에 추가] 버튼은 없다. API `GET /api/realestate/scan/profile?name=<이름>`, MCP `get_realestate_scan(profile)`(읽기 전용, `get_realestate_tracker` 에는 넣지 않음).
- 시트: `.env` 의 `sheet_env` 이름(형 프로필은 `BROTHER_SHEET_ID`)의 시트에 '후보 단지'·'충족 매물'·'아깝게 미달'·'조건·기준' 4개 탭만 통째로 바꾸고, 내용 없는 기본 탭('시트1')은 지운다. '조건·기준' 탭에는 스캔 일시, 고정 단지 목록(구·단지명·세대수·준공연도·KB 일반가·대상 평형 최저 호가·기준가, 고른 날짜; 조건에 안 걸린 단지도 현재 최저 호가가 보임), 지난주 대비(지난 완료 회차와 비교해 새로 들어온·빠진·호가가 바뀐 매물, 두 회차 모두 정상 조회한 단지만)를 적는다. 지난주 대비는 매물 번호가 아니라 내용으로 맞춘다: 단지·동·타입·향·호가·층 표기가 모두 같으면 변화 없음, 층 표기만 다르면(예: 중/8 ↔ 저/8) 같은 매물로 보고 '재등록 추정'(줄 없이 건수 한 줄), 단지·동·타입·향·층이 같고 호가만 다르면 '호가 바뀜'(이전 → 현재), 나머지만 '새로 들어옴'·'빠짐'. 같은 조건 매물이 여러 건이면 건수로 맞춘다. 텔레그램 요약·대시보드 카드·MCP `vs_last_round`(`relisted` = 재등록 추정 건수)도 같은 기준이다. 회차가 완료가 아니거나(차단·멈춤) 단계가 실패한 주에는 시트를 지우지 않고 '조건·기준' 맨 위에 실패 일시·사유 한 줄만 넣는다. 공유 설정은 바꾸지 않는다. 서비스 계정은 저장 공간이 없어 새 시트를 만들 수 없으므로(403 storage quota), 빈 시트를 직접 만들어 서비스 계정에 편집 권한을 주고 그 ID 를 `.env` 에 적는다. 기존 `REALESTATE_SHEET_ID`·투자총괄표와 같은 ID 면 쓰지 않는다.
- 텔레그램: 프로필마다 기본 스캔 요약과 별도로 1건. 끝나면 요약(충족 단지 수, 아깝게 미달 수, 지난주 대비 매물 변화, 시트 갱신 여부), 실패·멈춘 주에는 실패 알림 1건(일시·사유·시트 처리).
- 막혔을 때: KB·네이버 403·429(KB 는 연결 강제 종료 포함)면 재시도·우회 없이 멈춘다. 받은 단지는 DB 에 남고(카드에는 멈춘 회차로 보임), 다음 실행은 못 받은 단지부터 이어받는다(예약은 새 회차). 보고 단계는 실패 처리(시트 실패 줄 + 실패 알림 1건)를 한다.
- 상태 보기: `python3 realestate_scan_profile.py status <이름>`

## 자주 쓰는 명령

```
.venv-realestate/bin/python realestate_listings.py --dry-run            # 저장·알림 없이 미리 보기
.venv-realestate/bin/python realestate_listings.py --once --only <단지번호>
python3 realestate_trades.py --show                                     # 기준가표를 터미널로
python3 realestate_trades.py --summary                                  # 기준가만 다시 계산
python3 realestate_sheet.py                                             # 시트에 쓸 내용 요약(시험)
python3 realestate_sheet.py --apply --verify                            # 시트 쓰기 후 다시 읽어 확인
python3 realestate_kb.py --dry-run --only <key 또는 네이버 단지 번호>       # KB시세 미리 보기(저장·알림 없음)
python3 realestate_kb.py --once                                         # KB시세 한 회차
sh scripts/realestate_scan.sh                                           # 후보 단지 스캔(이어받기), --new 면 새 회차
python3 realestate_scan.py status                                       # 후보 스캔 진행 상태
sh scripts/realestate_scan_profile.sh brother                           # 프로필(형) 후보 스캔, --new 면 새 회차
python3 realestate_scan_profile.py status brother                       # 프로필 스캔 진행 상태
```

`python3` 는 `/Library/Frameworks/Python.framework/Versions/3.14/bin/python3`.
