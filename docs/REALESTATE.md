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

설정은 `realestate_config.json`(git 제외, 본보기 `realestate_config.example.json`). 단지는 대시보드에서 네이버 링크로 추가·수정·삭제한다.

## 예약 실행

| 라벨 | 시각 | 로그 |
|---|---|---|
| `com.yun.realestate-trades` | 매일 13:00 (매월 1일은 `--refresh-from=202101`, 그 밖은 `--update --months=12`) | `logs/realestate_trades.log` |
| `com.yun.realestate-listings` | 매일 18:00, `LimitLoadToSessionType=Aqua`(로그인한 화면 세션에서만) | `logs/realestate_listings.log` |
| `com.yun.realestate-kb` | 매주 금요일 14:00 | `logs/realestate_kb.log` |

- 매물 수집은 설치된 Google Chrome 을 깨끗한 임시 프로필로 띄운다. 맥이 로그인 화면이면 돌지 않는다.
- 시트 갱신이 실패해도 수집·알림 결과(`cache/realestate.db`, `cache/realestate_*summary.json`)는 남고, `[부동산] 시트 갱신 실패` 알림이 간다.
- 실거래 실패는 `[부동산] 실거래가 수집 실패`, 네이버 실패는 `[부동산] 매물 수집 실패`(같은 실패 6시간에 한 번). 네이버 차단·한도 응답(HTTP 403·429)이 오면 재시도·우회하지 않고 그 회차 전체를 멈춘다. 차단이 아닌 실패(페이지 상한, 그 밖의 오류 응답 등)는 그 단지만 건너뛰고 나머지 단지를 계속 받은 뒤, 건너뛴 단지를 알림 한 건으로 모아 보낸다.
- 매물은 설정한 평형에 드는 네이버 면적 타입만 요청한다(단지마다 면적 타입 조회 1회 추가). 평형을 새로 추가하면 그 평형의 기존 매물이 다음 회차에 신규로 알림될 수 있다.
- 단지 안의 평형은 설정 순서와 상관없이 전용면적 오름차순(59 → 84)으로 나온다(대시보드 표, 시트 '기준가표'·'현재 매물', `get_realestate_tracker`). 평형을 저장할 때도 같은 순서로 저장한다. 단지 순서는 추가한 순서 그대로다.
- 대시보드 [지금 수집]은 하루 3회. 예약 회차와 겹치면 잠금 파일(`cache/realestate_listings.lock`)로 뒤엣것을 건너뛴다.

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
```

`python3` 는 `/Library/Frameworks/Python.framework/Versions/3.14/bin/python3`.
