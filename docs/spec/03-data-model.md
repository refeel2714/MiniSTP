# 03. 데이터 모델


> 실제 구현된 테이블·컬럼과 한글 명칭은 [ERD와 데이터 사전](../erd/ERD.md)이 기준이에요. 이 문서는 설계 의도를 설명해요.

공통 규칙
- 모든 테이블은 `id`(bigserial), `created_at`(timestamptz)을 가진다.
- `*_ledger`, `*_events`, `journal_*`, `recon_results`, `broker_snapshots`와 법인(v2.14 전 고객)·계좌 테이블(v1.12)은 append-only다. UPDATE와 DELETE를 막는 트리거를 둔다.
- 금액 컬럼은 `bigint`(원), 단가 표시값만 `numeric(18,2)`.

## 기준 정보

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| instruments | symbol, name, market(KOSPI/KOSDAQ), asset_type(STOCK/ETF), listed_at, delisted_at | 종목 마스터 |
| market_calendar | date, is_business_day, note | R-10 |
| fee_schedule | effective_from, item(COMMISSION/TX_TAX/RURAL_TAX/DIV_TAX), market, asset_type, side, rate | R-20~23 |
| accounts_chart | code, name, category, normal_side | D4 계정과목 |

## 주문과 체결

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| orders | order_id, client_order_id, broker_order_no, orig_order_id, symbol, side, order_type, qty, limit_price, strategy_id, mode(BACKTEST/PAPER/LIVE) | 생성 정보만, 상태는 이벤트로 |
| order_events | order_id, event_type, status_after, payload(jsonb), occurred_at | R-40~43 |
| executions | exec_id, order_id, broker_exec_no, symbol, side, qty, price, gross_amount, executed_at, trade_date | 증권사 체결번호 unique |

Phase 2 구현(v1.4)은 위 설계를 단순화했다. 주문 생성 정보는 `oms_orders`(client_id, trade_date, symbol, side, qty, limit_price), 증권사 접수 결과는 `oms_order_acks`(client_id, outcome, order_no, org_no, detail)에 저장한다(R-44). 체결은 `ledger_events`의 ExecutionEvent(exec_id = `YYYYMMDD-주문번호-순번`, 증권사 주문번호가 영업일마다 다시 시작될 수 있어 날짜를 붙임)와 `position_ledger`로 남는다. 종목 정보는 `instruments`(symbol, name, market, asset_type)에 있다. v1.59부터 사람이 등록하지 않고, 주문·원장 시작 때 종목 마스터에서 읽어 넣는다(R-115).

## 원장

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| settlements | exec_id, trade_date, settle_date, gross_amount, commission, tx_tax, rural_tax, net_amount, direction(PAY/RECEIVE) | 예정 행과 완료 이벤트(`settlement_events`)를 분리 |
| settlement_events | settlement_id, status(SETTLED/FAILED), occurred_at | |
| cash_ledger | date, reason(SETTLEMENT/DEPOSIT/WITHDRAWAL/DIVIDEND/ADJUSTMENT), amount, ref_type, ref_id | 예수금 변동만 |
| position_ledger | trade_date, symbol, qty_delta, cost_delta, realized_pnl, ref_exec_id | R-30~34 |
| corporate_actions | action_id, symbol, action_type(CASH_DIVIDEND/SPLIT/BONUS/CANCEL), record_date, pay_date, amount_per_share, cancels_id, shares_from, shares_to | v1.17에서 구현, v1.82에 수량이 바뀌는 권리. 아래 "권리처리" 절 |

현재 잔고는 뷰로 계산한다: `positions_v`(종목별 Σqty_delta, Σcost_delta), `cash_balance_v`(Σamount).

## 회계와 성과

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| journal_entries | entry_id, date, description, source_type, source_id, reverses_entry_id | 분개 헤더 |
| journal_lines | entry_id, account_code, debit, credit | entry별 Σdebit = Σcredit (지연 제약 트리거) |
| daily_prices | date, symbol, close | 평가용 종가 |
| daily_nav | date, cash, receivables, payables, market_value, net_assets, units, nav_per_1000 | R-60~62 |
| unit_events | date, reason, units_delta, nav_used | 좌수 변동 |

## 대사

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| broker_snapshots | snapshot_id, date, kind(OPENING_BALANCE/DAILY_RECON), payload(jsonb), taken_at | 증권사 응답 원본. 대사 실행 1회 = 1행 |
| recon_results | run_id(→broker_snapshots), date, item, key(종목 등), internal_value, broker_value, diff, status(MATCH/BREAK/RESOLVED), cause_code, note, supersedes_id | R-70~74 |

## 불변 조건 (게이트 테스트로 상시 검증)

1. `cash_balance_v` = 예수금(1010) 계정 잔액
2. 종목별 `positions_v.cost` 합계 = FVPL 주식(1100) 계정 잔액
3. 미결제 settlements 합계 = 매도미수금(1020) − 매수미지급금(2010) 잔액
4. 모든 journal_entries는 차대변이 일치한다
5. 원장 전체를 이벤트에서 다시 재생하면 현재 잔고와 같다

## 스키마 변경 규칙 (v1.9)

새 DB는 `schema.sql`로 만들고(`db-init`), 이미 운영 중인 DB는 마이그레이션 파일(`src/ministp/store/migrations/NNNN_이름.sql`)로 다음 ERD 버전에 올린다(`db-migrate`).

1. 마이그레이션 하나는 트랜잭션 하나다. 실패하면 아무것도 남지 않는다.
2. 적용 전후로 모든 테이블의 지문(행 수, 기존 컬럼 기준 행 해시)을 비교한다. 기존 행이 하나라도 바뀌면 되돌린다. 의도한 변경은 파일 머리에 `-- changes-data: 테이블`로 적어야만 통과한다. 테이블이나 컬럼의 이름을 바꾸면 `-- renames: 옛테이블 -> 새테이블, 옛테이블.옛컬럼 -> 새컬럼`으로 적는다(v2.14). 그러면 바뀐 이름으로 다시 지문을 떠서 같은 행이 그대로 있는지 확인한다.
3. append-only 테이블의 기존 행은 적어 두어도 고칠 수 없다(R-04 트리거가 그대로 적용된다).
4. `--dry-run`은 적용과 검증을 모두 한 뒤 되돌린다. 운영 DB에 적용하기 전에 백업을 복원한 복사본에서 먼저 돌린다.
5. 적용된 마이그레이션은 번호·이름·해시로 `schema_migrations`에 기록한다. 적용된 파일을 고치면 거부한다.
6. ERD v1.1이 기준(0번)이다. `schema_migrations` 테이블은 첫 마이그레이션을 적용할 때 만들어지며, 그 전에는 상태를 조회해도 DB가 바뀌지 않는다.
7. (v1.12) `db-init`은 새 DB만 만든다. 새 DB는 `schema.sql`로 최신 ERD 버전에 바로 만들어지고, 그동안의 마이그레이션은 적용된 것으로 기록된다. 이미 원장이 있는 DB에서는 아무것도 하지 않으며, 남은 마이그레이션이 있으면 `db-migrate`를 안내하고 끝난다.
8. (v1.12) 코드가 DB보다 앞서 있으면(남은 마이그레이션이 있으면) 원장을 읽거나 쓰는 모든 명령은 시작하지 않는다. 모양이 다른 원장을 짐작해서 다루지 않는다.
9. (v1.12) `schema.sql`로 만든 새 DB와 마이그레이션으로 올린 기존 DB는 스키마가 같아야 한다(컬럼 순서, 제약 이름, 인덱스, 트리거, 뷰, 한글 주석까지). v1.1 DB의 덤프(`tests/db/fixtures/sample_v1_1.sql`)에 마이그레이션을 적용해 새 DB와 비교하는 테스트가 이를 강제한다.
10. (v1.12) 리허설은 지문 비교에 더해, 적용한 상태에서 원장 무결성 점검(아래)을 실행한다. 하나라도 어긋나면 실패다. `--apply`는 항상 리허설을 먼저 하고, 통과하지 못하면 아무것도 적용하지 않는다.
11. (v1.49) 4의 복사본 리허설은 `db-rehearse`로 한 번에 한다. 운영 DB는 pg_dump로 읽기만 하고, 이름에 `rehearsal`이 들어간 복사본 DB에만 복원·적용한다. 복원 뒤 모든 테이블의 행 수가 원본과 같은지 대조하고, `db-migrate` 상태 → `--dry-run` → `--apply` → `verify`(→ `--then` 명령)를 차례로 돌려 단계별 결과·걸린 시간·행 수를 보고서로 남긴다. 단계가 실패하면 거기서 멈춘다. 증권사에 닿는 명령(buy, sell, run, cancel, daily)은 복사본으로도 돌리지 않는다. 덤프와 보고서에는 실제 데이터가 있으므로 저장소 밖 `rehearsal/`에 둔다.
12. (v1.83, 12/5 리뷰) `db-migrate --apply`는 리허설이 통과하면 적용 직전의 DB를 pg_dump(custom 형식)로 `--backup-dir`(기본 `backup`)에 `DB이름_날짜_시각_before_번호.dump`로 뜬 뒤에 적용한다. 서버와 같은 버전의 pg_dump를 찾고(`--pg-bin`으로 지정 가능), 덤프를 만들지 못하면 적용하지 않는다. 이미 따로 백업했을 때만 `--no-backup`. 샘플 DB(`--sample`)와 `db-rehearse`의 복사본은 뜨지 않는다. 되돌리기는 지금처럼 덤프 복원(pg_restore)이고, 덤프에는 실제 데이터가 있으므로 저장소 밖에 둔다(`backup/`은 .gitignore).
13. (v1.95, 12/10 사고) 모든 명령은 시작할 때 연결된 DB와 코드의 스키마 버전을 맞춰 보고, 다르면 아무것도 읽거나 쓰지 않고 연결된 DB 이름과 양쪽 버전을 대어 알린다. DB가 코드보다 오래됐으면 `db-migrate`를, DB가 코드보다 새 버전이면 다른 DB에 연결한 게 아닌지(그 창에 남은 `MINISTP_DATABASE_URL`)부터 확인하고 맞다면 코드를 최신으로 받으라고 안내한다. 코드가 모르는 이벤트 유형이나 모양이 다른 이벤트가 DB에 있으면 같은 뜻의 문구로 멈춘다. 증권사와 통신하는 명령(open, order, cancel, confirm, run, daily)은 이름에 `sample`이 들어간 DB에서 실행하지 않는다: 증권사의 실제 체결·잔고가 샘플 장부에 들어가고 운영 DB에는 그날이 빠진다. 12/10에 옛 코드의 `daily`가 남아 있던 주소로 새 스키마의 샘플 DB를 읽다 `KeyError: 'DayClosedEvent'`로 멈춘 일의 재발 방지다(그때의 옛 코드에는 이 확인이 없었다).

## 다계좌 (v1.12, ERD v2.0, 스펙 D7)

원장은 하나이고 이벤트 순번도 하나다. 모든 이벤트와 거기서 나온 행은 계좌 하나에 속한다.

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| companies (v2.14, 예전 customers) | company_id(`C0001` 형식, C는 Company), alias | 법인 1 : 계좌 N. 장부를 가진 회사(계열사마다 하나) |
| company_profiles (v2.15) | company_id, legal_name, biz_reg_no, fiscal_end_month, effective_from, reason | 법인 정보(법인명, 사업자등록번호 숫자 10자리, 결산월). 법인 행은 별칭만 두고 고치지 않으므로, 바뀌는 정보는 여기에 새 행으로 쌓는다. 행마다 그날의 전체 정보를 담고(넣지 않은 값은 앞 행 그대로), 화면과 명령은 그날 적용되는 법인명을, 없으면 별칭을 쓴다 |
| company_erp_codes (v2.14) | company_id, erp_company_code, effective_from, reason | 법인의 ERP 회사코드. 바꿀 때는 새 행을 더하고, 날짜마다 그날 적용되는 코드를 쓴다. 두 법인이 같은 날 같은 코드를 쓰지 않는다 |
| trading_accounts | account_id(`A0001` 형식), company_id, alias, broker(KIS), env(PAPER/LIVE), account_type(GENERAL), credential_ref, opened_on | 계좌번호와 인증키는 두지 않는다. `credential_ref`는 PC 환경변수 묶음의 이름표일 뿐이고, 같은 증권사·환경에서 한 계좌만 쓸 수 있다. 행은 고치지 않지만 법인(company_id)은 거래 전에만 바꾸거나 비울 수 있다(v2.33, R-125, 이력 `account_company_history`) |
| account_status_history | account_id, status(OPEN/SUSPENDED/CLOSED), effective_from, reason | 상태는 행을 고치지 않고 이력을 쌓는다. 현재 상태는 `account_status_v` |

1. `ledger_events`, `journal_entries`, `position_ledger`, `cash_ledger`, `oms_orders`, `broker_snapshots`, `recon_results`에 `account_id`가 있다.
2. 분개·보유·현금 행은 `(event_seq, account_id)`로 이벤트를 참조한다. 그래서 다른 계좌의 이벤트에 매달린 행은 DB가 받지 않는다. 대사 결과도 `(run_id, account_id)`로 같은 계좌의 증권사 응답만 참조한다.
3. 순번(`seq`)은 계좌와 상관없이 1부터 빈 번호 없이 이어진다. 계좌 하나의 원장은 그 계좌의 이벤트만 순서대로 재생한 결과다.
4. 저장 계층은 계좌 하나에 묶여 열린다. 이벤트를 쓰기 전에 그 계좌의 저장된 이벤트 수가 메모리의 원장과 같은지 확인하고, 다르면 쓰지 않고 원장을 멈춘다.
5. 체결 ID는 계좌 안에서만 유일하다(`(account_id, exec_id)`). 증권사 주문번호는 계좌마다 따로 매겨지기 때문이다.
6. 뷰 `account_balances_v`, `positions_v`, `cash_balance_v`는 계좌별이다. `company_positions_v`(v2.14, 예전 `customer_positions_v`)는 한 법인의 계좌들을 종목별로 합친다.
7. 기존 DB의 원장은 마이그레이션 `0001_multi_account`가 기본 고객(v2.14부터 법인) `C0001`의 기본 계좌 `A0001`로 옮긴다. 개설일은 첫 이벤트의 날짜다. 기존 행의 기존 컬럼 값은 바뀌지 않는다.
8. 명령은 계좌 하나를 골라 실행한다(`--account`, 기본은 `A0001`). 화면도 계좌 하나를 골라 본다: 계좌는 화면 정의의 조회조건이 아니라 플랫폼이 조회 트랜잭션마다 함께 전달하고, 서버는 형식과 등록 여부를 확인한다.

### 계좌 운영 (v1.13)

1. 법인과 계좌는 명령으로 등록한다(`company add`, `account add`). 법인의 ERP 회사코드는 `company add --erp-code` 또는 `company erp-code`로 정한다(v2.14). 법인 정보는 `company add --name` 또는 `company profile`로 정한다(v2.15). 계좌를 등록하면 `OPEN` 상태 행이 함께 생긴다. Phase 4 전에는 모의투자(PAPER) 계좌만 등록한다.
2. 계좌의 인증정보는 `credential_ref`를 머리말로 하는 환경변수에서만 읽는다. `KIS_2`이면 `MINISTP_KIS_2_APP_KEY`, `MINISTP_KIS_2_APP_SECRET`, `MINISTP_KIS_2_ACCOUNT`, `MINISTP_KIS_2_HTS_ID`. 값이 없으면 실행할 때 물어보고 저장하지 않는다. 다른 계좌의 값으로 대신하지 않는다.
3. `credential_ref`는 계좌마다 달라야 한다(DB 유일 제약). 두 계좌의 환경변수가 같은 증권사 계좌번호를 가리키면 명령을 시작하지 않는다. 접근 토큰 캐시 파일도 계좌마다 따로 둔다(토큰은 앱키 하나에 속한다).
4. `open`, `run`, `order`, `daily`, `status`는 고른 계좌의 원장만 읽고 쓴다. 마감, 대사, 무오류 연속 영업일(R-74)도 계좌별이다.
5. 주문 ID(`oms_orders.client_id`)는 DB 전체에서 유일하다. 기본 계좌는 `S날짜-순번`, 다른 계좌는 `계좌ID-S날짜-순번`이다.
6. 원장을 쓰는 명령은 계좌와 상관없이 한 번에 하나만 실행된다(쓰기 잠금은 DB 하나에 하나). 여러 계좌의 `run`을 동시에 띄우는 것은 아직 지원하지 않는다.
7. 계좌 상태에 따른 주문 거부는 R-39를 따른다.

## 공통코드 (v1.14, ERD v2.1)

스키마 제약과 프로그램에 흩어져 있던 코드(`SUSPENDED`, `BREAK`, `FEE_DIFF`, `VALUATION_REVERSAL` 등)에 코드명을 붙여 한곳에서 관리한다.

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| code_groups | group_id, name, description, used_by(쓰는 테이블.컬럼), fixed | 코드 그룹. `fixed`는 프로그램이 정한 코드라는 뜻 |
| common_codes | group_id, code, name, description, sort_order, in_use, updated_at | 코드와 코드명. 키는 (group_id, code) |

1. **전용 테이블과 공통코드의 경계**: 원장이 직접 참조하는 코드는 전용 테이블에 두고 FK로 묶는다. 계정과목(`accounts_chart`)이 그렇다. 이름이 바뀌어도 아무것도 깨지지 않는 코드, 곧 이름표는 공통코드에 둔다.
2. **공통코드는 FK로 묶지 않는다**: 코드 컬럼이 공통코드를 FK로 참조하지 않는다. 허용 값은 지금처럼 컬럼의 CHECK 제약과 프로그램이 정한다. 대신 `code check`가 세 가지를 대조한다. (가) CHECK 목록이 있는 컬럼의 허용 값과 그 그룹의 코드가 같다. (나) 프로그램이 정의한 코드(이벤트 유형, 대사 원인, 주문 상태, 거부 사유 등)에 모두 행이 있다. (다) 그룹의 `used_by` 컬럼에 실제로 저장된 값에 모두 코드명이 있다.
3. **코드는 지우지 않는다**: 이미 저장된 행이 그 코드를 들고 있기 때문이다. 코드명과 설명을 바꾸거나 사용 여부를 끌 수만 있다. 코드와 그룹 ID의 변경, 삭제, 비우기는 DB 트리거가 막는다.
4. **고정 그룹과 운영자 그룹**: 시드로 들어가는 그룹(v2.1의 18개, v2.3부터 감사 로그 3개를 더해 21개)은 모두 고정(`fixed`)이다. 코드명만 바꿀 수 있고, 코드를 늘리거나 끄는 것은 프로그램·스키마 변경(마이그레이션)과 함께 한다. 운영자가 만든 그룹(`code group-add`)은 `code add`, `code use`로 코드를 늘리고 끌 수 있다.
5. **시드는 한 벌**: 새 DB는 `ministp.codes.SEED`에서, 기존 DB는 마이그레이션 `0002_common_codes`(v2.2의 코드 세 개는 `0003_day_close`)에서 같은 행을 받는다. 테스트가 두 결과를 비교한다.
6. **변경은 한 벌의 명령 함수로**: `code list [그룹]`, `code rename 그룹 코드 코드명`, `code group-add`, `code add`, `code use 그룹 코드 on|off`, `code check`. 화면(STP-4600 코드 관리)은 계정과목과 공통코드 그룹을 한 목록에서 보여 주고, 그리드 오른쪽 위 버튼(그룹 추가, 코드 추가, 코드명 변경, 사용 여부)이 같은 명령 함수를 부른다. 그래서 위 3·4번 규칙은 화면에서도 그대로다. 계정과목은 화면에서 바꾸지 않는다.

## 일 마감 (v1.15, ERD v2.2, 스펙 D6)

| 테이블·뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| day_closes | account_id, date, event_seq, net_assets, units, nav_per_1000, closed_at | 마감 이벤트마다 한 행. 키는 (account_id, date). 그날의 확정 기준가 |
| last_close_v | account_id, date, event_seq, ... | 계좌별 마지막 마감 |
| abor_positions_v | account_id, closed_date, symbol, qty, book_cost | 마지막 마감 시점의 보유 (그 뒤 이벤트 제외) |
| unclosed_events_v | account_id, seq, event_type, recorded_at | 마지막 마감 뒤의 이벤트. IBOR와 ABOR의 차이 |

1. **마감은 이벤트다**: 원장 이벤트 `DayClosedEvent(date)`가 원천이고 `day_closes`는 그 투영이다(다른 파생 행처럼 재생 결과와 비교한다). 계좌마다 따로 마감한다.
2. **마감일 잠금은 DB에도 있다**: `journal_entries`, `cash_ledger`, `day_closes`에 넣는 행의 날짜가 같은 계좌의 마감일 이전이면 트리거 `ministp_forbid_closed_day`가 거부한다(R-78). 프로그램을 거치지 않은 입력도 마감한 날을 바꾸지 못한다. `position_ledger`의 매매일은 실제 매매일이라 잠그지 않는다(정정 이벤트가 마감한 날의 매매일을 가진다).
3. **이벤트 유형 두 개, 전표 유형 한 개 추가**: `DayClosedEvent`, `LateExecutionEvent`, `LATE_EXECUTION`. 공통코드에 코드명이 함께 들어간다(마이그레이션 `0003_day_close`, `common_codes`에 세 행 추가).
4. **마이그레이션 직후에는 아무것도 잠기지 않는다**: 마감한 날이 없기 때문이다. 적용 뒤 첫 `daily`가 그날을 마감하면서 그 이전 날짜가 모두 닫힌다.
5. **명령**: `daily`(깨끗한 날은 마감까지), `close [--date]`(불일치를 판단한 날을 직접 마감), `status`(어디까지 마감했는지와 그 뒤 이벤트 수).

## 감사 로그 (v1.16, ERD v2.3)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| audit_log | id, at, channel, actor, action, outcome, account_id, target, detail, message, prev_hash, hash | 요청마다 한 행. 번호·시각·해시는 DB가 채움. 수정·삭제 불가 |

1. **원장과 다른 것을 기록한다**: `ledger_events`는 장부에 일어난 일이고 `audit_log`는 운영자가 시스템에 한 일이다. 거부된 요청은 원장에 아무 흔적이 없으므로 여기에만 남는다(R-85).
2. **코드 컬럼 세 개**: `channel`(CLI, UI, SYSTEM), `outcome`(DONE, REFUSED, FAILED), `action`(ORDER, DAILY, CLOSE 등 14개). 공통코드 그룹 `AUDIT_CHANNEL`, `AUDIT_OUTCOME`, `AUDIT_ACTION`에 코드명이 있다. `action`은 CHECK 목록 대신 프로그램과 공통코드 대조(`code check`)로 지킨다. 행위가 늘 때마다 테이블 제약을 바꾸지 않기 위해서다.
3. **계좌와 대상**: `account_id`는 계좌에 대한 일일 때만 채운다(등록된 계좌만 참조하므로, 없는 계좌에 대한 거부는 `detail.account`에 적는다). `target`은 주문번호, 대사 행 번호, `그룹.코드`, 날짜처럼 그 일이 가리키는 것이다. 거부된 주문은 주문번호가 없어 비운다.
4. **해시 사슬**: 트리거 `ministp_audit_chain`이 넣는 순간 번호, 시각, 앞 줄의 해시(`prev_hash`), 자기 해시(`hash`)를 채운다. 호출하는 쪽이 넣은 값은 덮어쓴다. 해시 계산은 DB 함수 `ministp_audit_hash` 하나뿐이라, 점검도 같은 함수로 다시 계산해 비교한다(R-87).
5. **명령**: `audit [--limit N] [--account 계좌ID] [--action 코드] [--outcome 코드]`는 최근 줄부터 보여주고 마지막 줄 번호와 해시를 알려준다. 읽기만 하고, 보는 일 자체는 남기지 않는다.
6. **마이그레이션**: `0004_audit_log`는 테이블, 트리거, 함수, 공통코드 그룹 세 개를 만든다. 기존 행은 건드리지 않는다. 적용 뒤 첫 줄은 그 적용(`DB_MIGRATE`)이다. 감사 로그 조회 화면은 다음 PR.

## 권리처리: 현금배당 (v1.17, ERD v2.4)

| 테이블·뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| corporate_actions | action_id, symbol, action_type, record_date, pay_date, amount_per_share, cancels_id, note, registered_at | 권리 원장. 종목 단위, 모든 계좌가 함께 읽음. 수정·삭제 불가, 취소는 취소 행 |
| corporate_actions_v | action_id, symbol, ..., canceled_at, cancel_reason | 권리 목록과 취소 여부 |
| dividends_v | account_id, action_id, symbol, qty, accrued_gross, accrued_on, paid_gross, tax, paid_on, canceled_on, status | 계좌별 배당 현황. 원장 이벤트에서 바로 읽음 |

1. **권리는 기준정보, 배당은 원장 이벤트**: 권리 원장은 종목에 생긴 일(누구에게나 같은 사실)이고, 계좌가 받은 배당은 그 계좌의 원장 이벤트 `DividendAccrualEvent`(인식), `DividendPaymentEvent`(입금), `DividendCancelEvent`(인식 취소)다. 이벤트가 권리 번호·수량·금액을 담고 있어서 재생에는 권리 원장이 필요 없다.
2. **계좌별 프로젝션 테이블은 만들지 않았다**: 분개와 예수금 행은 기존 `journal_entries`·`journal_lines`·`cash_ledger`에 들어가고(전표 유형 `DIVIDEND_ACCRUAL`, `DIVIDEND`, `DIVIDEND_CANCEL`, 원천 참조 `CA-권리번호`), 현황은 뷰 `dividends_v`가 이벤트에서 계산한다.
3. **취소는 행을 더한다**: `action_type = 'CANCEL'`, `cancels_id`가 대상 권리를 가리킨다(권리 하나에 취소 하나, 유일 제약). 배당 행과 취소 행의 모양은 CHECK 제약이 지킨다.
4. **daily의 순서** (R-75의 ②와 ③ 사이): 권리 원장을 번호 순으로 읽어 ① 취소된 권리의 인식 되돌리기 ② 인식일이 된 권리의 인식(기준일 보유가 있을 때만) ③ 지급일이 된 권리의 입금(R-23 세금). 그 뒤에 평가와 기준가를 산출하므로 미수배당금이 그날 순자산에 들어간다(R-60).
5. **명령**: `dividend add 종목 --record 기준일 --pay 지급일 --per-share 주당배당금`, `dividend cancel 권리번호 사유`, `dividend list`, `dividend pay 권리번호 [--gross 세전] [--tax 세금] [--date 날짜] [--account 계좌]`(증권사가 실제로 준 금액이 예상과 다르거나 원장 시작 전 보유분일 때). 모두 감사 로그에 남는다.
6. **한계**: 인식한 뒤에 기준일 이전 매매일의 체결이 뒤늦게 들어오면(R-78) 권리 수량이 달라질 수 있다. 자동으로 고치지 않으므로 취소 후 다시 등록해 인식을 새로 한다. 증권사 권리 내역 조회로 자동 등록하는 것과 권리 화면은 다음 PR.
7. **수량이 바뀌는 권리 (v1.82, ERD v2.28, R-126)**: 권리 원장에 유형 둘(`SPLIT` 분할·병합, `BONUS` 무상증자·주식배당)과 비율 열 둘(`shares_from`, `shares_to`, 소수 여덟째 자리까지)을 더했다. 분할·병합은 `pay_date`가 효력일이고 `record_date`는 비운다. 무상증자·주식배당은 `record_date`가 기준일, `pay_date`가 신주 상장일이다. 유형마다 채울 열은 CHECK 제약이 지킨다. 계좌의 반영은 원장 이벤트 `ShareChangeEvent`이고 분개가 없어서 `position_ledger`에 수량 증감 한 행(`exec_id = CA-권리번호`, 장부금액 증감 0)만 는다. 계좌마다 권리 하나에 이벤트 하나(부분 유일 인덱스 `ledger_events_share_change_key`). 뷰 `share_changes_v`(계좌, 권리 번호, 종목, 유형, 효력일, 반영한 날, 대상 수량, 수량 증감)가 이벤트에서 바로 읽는다. 무결성 점검 '권리'가 이 뷰를 권리 원장과 대조한다. 명령 `share-change split 종목 --date 효력일 --from 1 --to 5`, `share-change bonus 종목 --record 기준일 --listing 신주상장일 --per-share 0.2`, `share-change cancel 권리번호 사유`, `share-change list`.
8. **입출금 장부 지정 (v1.84, ERD v2.29, R-120)**: `cash_allocations` 신설(`0029_cash_allocations`). 기존 행은 바뀌지 않고 원장 이벤트·전표도 그대로다. 이미 기록된 입출금·대체·조정은 계좌의 기본 장부로 채운다(chosen = false, 금액은 그 이벤트의 1010 증감). 그 이벤트들에는 장부 전표가 없었으므로 확정 저장한 장부 전표의 번호·내용은 그대로이고, 마감한 날에 새로 생긴 장부 전표는 다음 마감 때 저장된다.
9. **장부 간 자금 대체 (v1.85, ERD v2.30, R-120)**: `0030_book_cash_moves`. 테이블 변경 없음. 원장 이벤트 유형 `BookCashMoveEvent`(payload: date, move_id, from_book, to_book, amount, memo), 대체 번호 부분 유일 인덱스, 두 장부 확인 트리거, 공통코드 셋. 기존 행은 바뀌지 않는다.
10. **장부 간 자금 대체 승인 (v1.87, ERD v2.31, R-120)**: `0031_book_cash_move_requests`. 요청 `book_cash_move_requests`(PK 대체일 + 대체 요청 번호)와 결정 `book_cash_move_decisions`(승인이면 원장 대체 번호 `move_id`, 유일), 뷰 `book_cash_move_requests_v`, 두 장부 확인과 요청자 승인 금지 트리거, 둘 다 수정·삭제 금지. 공통코드 그룹 BOOK_MOVE_STATUS와 감사 행위 둘. 기존 행은 바뀌지 않는다.
11. **그룹 공동 매수 (v1.88, ERD v2.32, R-127)**: `0032_group_orders`. 그룹 주문 `group_orders`와 계좌별 요청 `group_order_requests`(바스켓 요청만, 트리거), 뷰 `group_orders_v`(그룹 상태), 둘 다 수정·삭제 금지. 공통코드 그룹 GROUP_ORDER_STATUS와 감사 행위 하나. 기존 행은 바뀌지 않는다.

## 입출금·대체 (v1.18, ERD v2.5)

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| cash_movements_v | account_id, event_seq, date, kind, amount, transfer_id, counter_account | 계좌에 넣거나 뺀 돈. 들어오면 +, 나가면 -. 원장 이벤트에서 바로 읽음 |
| transfers_v | transfer_id, date, from_account, to_account, amount, out_seq, in_seq | 계좌 간 대체. 보낸 쪽과 받은 쪽을 한 행으로 |

1. **테이블은 늘지 않았다**: 출금은 `WithdrawalEvent`, 대체는 보낸 계좌의 `TransferOutEvent`와 받은 계좌의 `TransferInEvent`다. 분개와 예수금 행은 기존 `journal_entries`·`journal_lines`·`cash_ledger`에 들어가고(전표 유형과 예수금 사유 `WITHDRAWAL`, `TRANSFER_OUT`, `TRANSFER_IN`, 대체의 원천 참조는 `TR-번호`), 내역은 뷰가 이벤트에서 계산한다.
2. **대체는 이벤트 두 개, 트랜잭션 하나**: 이벤트는 계좌 하나에 속하므로(ERD v2.0) 대체는 계좌마다 하나씩 두 이벤트로 남는다. 둘은 같은 대체 번호를 담고 서로의 계좌를 가리킨다. 부분 유일 인덱스 `ledger_events_transfer_key`가 대체 번호 하나에 보낸 쪽 이벤트 하나, 받은 쪽 이벤트 하나만 허용한다.
3. **좌수는 이벤트에 담지 않는다**: 발행·환매 좌수는 그 계좌의 직전 기준가로 재생할 때 계산된다(R-61). `cash list`와 감사 로그의 `detail`(금액, 좌수, 적용 기준가, 메모)에서 볼 수 있다. 마감 행(`day_closes.units`)은 재생 결과와 대조된다.
4. **명령**: `cash list [--account 계좌]`(내역, 예수금, 출금가능금액, 좌수), `cash deposit 금액`, `cash withdraw 금액`, `cash transfer 금액 --to 받는계좌`(`--account`가 보내는 계좌). 셋 다 `[--date 날짜] [--memo 메모]`를 받고 감사 로그에 남는다(`CASH_DEPOSIT`, `CASH_WITHDRAW`, `CASH_TRANSFER`, 거부된 요청 포함). `status`에도 출금가능금액이 나온다.
5. **한계**: 화면은 다음 PR. 증권사 입출금 내역 조회로 자동 기록하지 않는다(리필이 기록하고 대사가 확인한다). 장부의 마지막 기록보다 앞선 날짜의 입출금은 그날로 넣지 못하고 열려 있는 날짜로 기록한다.

## 수동 조정 (v1.19, ERD v2.6)

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| adjustments_v | account_id, adjustment_id, event_seq, date, reason, amount, tax, cash_amount, memo, recon_result_id, canceled_on, cancel_reason | 조정과 그 취소를 한 행으로. 원장 이벤트에서 바로 읽음 |

1. **테이블은 늘지 않았다**: 조정은 `AdjustmentEvent`, 취소는 `AdjustmentCancelEvent`다. 분개와 예수금 행은 기존 테이블에 들어간다(전표 유형과 예수금 사유 `ADJUSTMENT`, `ADJUSTMENT_CANCEL`, 원천 참조 `ADJ-번호`). 취소 전표는 `reverses_entry_id`로 조정 전표를 가리킨다.
2. **계정과목 세 개 추가, 계정코드 형식 제약**: 이자수익(4040), 잡이익(4090), 잡손실(5090). `accounts_chart`에 행이 늘어난다(마이그레이션 `0007_adjustments`의 `changes-data`에 적음). 기존 계정은 그대로다. 채번 규칙(스펙 D4)을 제약으로 걸었다: `accounts_chart.code`는 첫째 자리가 1~5인 숫자 4자리(`accounts_chart_code_check`).
3. **사유가 계정을 정한다**: 사유 코드와 상대 계정의 짝은 프로그램에 있고(`ledger.ADJUSTMENT_ACCOUNTS`), 공통코드 그룹 `ADJUSTMENT_REASON`이 코드명을 준다. 계정을 직접 고르는 입력은 없다.
4. **번호와 유일성**: 조정 번호는 DB 전체에서 하나의 순번이고, 부분 유일 인덱스 `ledger_events_adjustment_key`가 번호 하나에 조정 이벤트 하나, 취소 이벤트 하나만 허용한다. 취소는 조정이 있는 계좌의 원장에서만 할 수 있다.
5. **불일치 행과의 연결**: `recon_result_id`는 이 조정이 정리하는 대사 불일치 행이다(없어도 된다). 판단(`resolve`)과 반영(`adjust`)은 독립이라, 조정이 그 행의 상태를 바꾸지 않는다. FK는 걸지 않았고(이벤트 payload 안의 값이다), 무결성 점검이 그 행이 같은 계좌의 불일치인지 확인한다.
6. **명령**: `adjust list [--account 계좌]`, `adjust add 사유 금액 --memo 메모 [--tax 세금] [--break 불일치행] [--confirm] [--date 날짜]`, `adjust cancel 조정번호 사유 [--date 날짜]`. 모두 감사 로그에 남는다(`ADJUSTMENT_ADD`, `ADJUSTMENT_CANCEL`, 거부된 요청 포함).
7. **한계**: 화면은 다음 PR. 조정 금액에 상한은 두지 않았다(사유 목록, 메모, 감사 로그, 취소 전표로 통제하고, 차이 사유의 1,000원 초과는 `--confirm`을 요구한다). 증권사 거래내역 조회로 자동 기록하지 않는다.

## 종목 마스터 이력 (v1.28, ERD v2.7)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| master_loads | load_id, base_date, fetched_at, kospi_sha256, kosdaq_sha256, rows_total, rows_new, rows_changed, rows_delisted, loaded_at | 적재 한 번에 한 행. 기준일 하나에 한 번, 같은 두 파일은 한 번 |
| master_volumes | load_id, symbol, prev_volume | 적재마다 마스터 파일의 종목별 전일 거래량(v2.17). `(load_id, symbol)` 유일. 수정·삭제 금지 |
| instrument_master | master_id, symbol, valid_from, load_id, listed, isin, name, market, sec_group, lot, par_value, listed_on, listed_shares_k, preferred, spac, halted, liquidation, managed, warning | 속성이 바뀐 날에만 한 행. `(symbol, valid_from)` 유일 |

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| instrument_master_current_v | symbol, listed, name, market, sec_group, … , valid_from, load_id | 종목마다 가장 최근 이력 행 |
| instrument_master_match_v | symbol, name, market, asset_type, master_name, master_market, master_group, listed, halted, liquidation, managed, warning, valid_from, status | 등록 종목마다 한 행, 대조 결과(R-95) |

1. **적용 시작일 이력**: 어떤 날의 종목 상태는 `valid_from`이 그날 이하인 가장 최근 행이다. 행을 고치지 않으므로 "그날 시장이 이 코드를 무엇이라고 했나"가 파일이 지워진 뒤에도 남는다.
2. **원장과의 경계**: 이력은 기준정보다. 원장 이벤트를 만들지 않고, 등록 종목과 FK로 묶지 않는다(시장 전 종목 중 원장이 쓰는 것은 몇 개뿐이다). 대조 뷰가 둘의 차이를 보여 준다.
3. **공통코드**: 증권그룹 구분(`SECURITY_GROUP`, 코드는 `master.GROUPS`)과 대조 결과(`MASTER_MATCH`). KIS가 새 그룹을 더하면 이력에는 들어가고 `code check`가 코드명 없는 값으로 알려 준다. 시장 컬럼은 등록 종목과 같은 `MARKET` 코드라 `codes.SAME_CODES`로 함께 점검한다.
4. **명령**: `master load [--date 날짜]`. 쓰기 잠금을 잡고, 감사 로그에 남는다(`MASTER_LOAD`, 거부된 요청 포함).
5. **한계**: 첫 적재는 그날 파일의 전 종목(약 4천 행)이 신규로 들어간다. 그보다 앞선 날의 상태는 알 수 없다. 화면은 다음 PR.


## 주문 결재 (v1.36, ERD v2.9, 초안)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| app_users | user_id, name, created_by, created_at | 사용자. 지금은 PC 로그인 이름이 ID(ID 체계 보류), 추가만 |
| user_rights | right_row_id, user_id, account_id, right_code, granted, max_order_value, self_approve, effective_from, granted_by, reason | 결재 권한 이력(R-99). 부여·회수마다 한 행, 계좌가 비면 모든 계좌 |
| app_user_profiles | row_id, user_id, name, dept, status, effective_from, changed_by, reason | 사용자 정보 이력(R-155). 상태 ACTIVE·LOCKED·RETIRED, 행이 없으면 등록 때 이름·사용 |
| screen_roles · screen_role_versions | role_id · row_id, role_id, name, description, in_use | 권한 그룹(R-155). ID P + 2자리, 이름·설명·사용 여부는 버전 행 |
| role_screens | row_id, role_id, screen_id, access, changed_by, reason | 그룹별 화면 권한 이력(R-155). 대표 화면마다 NONE·READ·WRITE, 마지막 행이 지금 |
| user_roles | row_id, user_id, role_id, granted, changed_by, reason | 사용자 그룹 배정 이력(R-155). 한 행이라도 있으면 화면 권한 검사 |
| app_user_credentials | row_id, user_id, pw_hash, must_change, changed_by, reason | 비밀번호 이력(R-156). scrypt 해시만(평문·감사 로그에 남기지 않음), 사용자마다 마지막 행이 지금 값, 관리자가 정하면 첫 로그인 때 변경 필요. 한 행이라도 있으면 화면이 로그인을 요구 |
| login_events | row_id, user_id, kind, detail | 로그인 기록(R-156). LOGIN_OK·LOGIN_FAIL·LOGOUT·UNLOCK, 마지막 성공·잠금 해제·새 비밀번호 뒤 실패 5번이면 잠김(뷰 `login_status_v`) |
| order_requests | **trade_date, request_no**, account_id, order_type, created_by | 주문 요청 = 결재 한 건. 요청 번호는 주문일마다 1부터(계좌와 무관). 주문 유형 SINGLE 단건 / BASKET 바스켓 |
| order_request_lines | **trade_date, request_no, line_no**, symbol, side, qty, limit_price | 요청의 종목 줄. 단건은 한 줄, 바스켓은 여러 줄. 요청한 뒤에는 더하지 못함(트리거 `ministp_order_lines_fixed`) |
| order_approvals | id, trade_date, request_no, action, actor, self_approved, reason, set_check, at | 결재 이력(R-100, 요청 단위): 요청·승인·반려·취소·만료. 순서는 트리거 `ministp_order_approval_flow`가 지킴 |
| order_sends | id, trade_date, request_no, line_no, outcome, client_id, reason, set_check, at | 전송 이력(R-101, 줄 단위): 승인된 요청의 줄마다 한 번 전송·전송 실패. 주문 ID 유일, 승인 다음에만(트리거 `ministp_order_send_flow`) |

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| user_rights_v | user_id, user_name, account_id, right_code, max_order_value, self_approve, effective_from | 오늘 적용되는 권한(부여된 것만) |
| order_requests_v | trade_date, request_no, order_type, line_count, amount, status, approved_by, self_approved, sent_lines, failed_lines, accepted_lines, rejected_lines, unknown_lines, last_reason | 요청마다 상태(결재 이력의 마지막 행과 줄별 전송·접수 결과). v2.10: 결과를 기다리는 줄이 있으면 SEND_UNKNOWN, 전송은 한 줄 이상 접수(R-103) |
| order_request_lines_v | trade_date, request_no, line_no, symbol, side, qty, limit_price, amount, send_outcome, client_id, send_reason, ack_outcome, order_no, ack_detail | 줄마다 전송 결과와 증권사 답(`oms_order_acks`, 주문 ID로 연결). 전송했는데 답이 없으면 결과 미확인(R-103) |

1. **여섯 다 추가만 한다**: 고치거나 지우지 않는다. 권한 변경은 새 행, 요청의 상태 변화는 결재 이력이나 전송 이력의 새 행이다.
2. **이중 전송 방지**: 전송 행은 주문 의도(`oms_orders`)와 같은 트랜잭션에 증권사 호출 전에 들어간다. 줄 하나에 전송 행 하나, 주문 ID 하나에 전송 행 하나, 승인 다음에만 전송(트리거).
3. **v2.8 → v2.9 (11/24)**: 운영 적용 전에 요청 키를 `Q날짜-순번` 글자에서 주문일 + 요청 번호로, 바스켓을 종목마다 요청에서 요청 한 건 + 줄 여러 개로 바꿨다. 마이그레이션은 `0009_order_approval` 하나다.
4. **v2.10 (11/24, 초안)**: 주문 결과 미확인(R-103). 테이블은 그대로이고 두 뷰와 공통코드(REQUEST_STATUS SEND_UNKNOWN, AUDIT_ACTION ORDER_CONFIRM)만 바뀐다. 마이그레이션 `0010_send_unknown`.
## ERP 전송 이력 (v1.43, ERD v2.11, 초안)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| erp_exports | export_id, account_id, date_from, date_to, unit, company_code, document_type, mapping_sha256, documents, lines, debit_total, credit_total, file_name, file_sha256, created_by, created_at | ERP 전송 이력(R-104): `erp export`가 만든 파일마다 한 행. 계좌가 비면 모든 계좌, 단위 ENTRY 건별 / DAY 일별 합계, 차변 합계 = 대변 합계 |
| erp_export_docs | **export_id, doc_no**, account_id, doc_date | 파일에 든 전표(증빙번호)마다 한 행. 무효가 아닌 내보내기에 같은 증빙번호, 또는 같은 계좌·날의 다른 단위가 있으면 거부(트리거 `ministp_erp_doc_once`) |
| erp_export_voids | **export_id**, reason, voided_by, voided_at | ERP가 받지 않은 파일. 그 전표를 다시 낼 수 있음. 내보내기 하나에 한 번 |

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| erp_exports_v | erp_exports의 컬럼, status, void_reason, voided_by, voided_at | 내보내기마다 상태 EXPORTED 내보냄 / VOIDED 무효 |

1. **셋 다 추가만 한다**: 잘못 낸 파일은 지우지 않고 무효 행을 더한다.
2. **파일과 이력은 함께**: 이력 행과 파일은 한 트랜잭션 안에서 만들고, 파일을 쓰지 못하면 이력도 남지 않는다. 파일은 `.tmp`로 쓴 뒤 이름을 바꾸고(덮어쓰지 않음), 그다음 통제 파일(`.ctl`)을 쓴다.
3. **적용 전에 손으로 올린 전표는 모른다**: 적용 직후 이력은 비어 있다. 첫 내보내기는 아직 ERP에 없는 날부터 한다.

## 마감 점검 단계 기준과 점검 이력 (v1.44, ERD v2.12, 초안)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| close_steps | **step_code**, name, sort_order, in_use, required, screen, asset_type, description, updated_at | 마감 점검 단계 기준(R-105). 고칠 수 있지만 지우거나 코드를 바꾸지 못함(트리거 `ministp_guard_close_steps`). 코드마다 프로그램의 점검 로직이 짝 |
| close_checks | check_id, account_id, check_date, day_state, done, steps, command, checked_by, checked_at | 점검 결과: 점검할 때마다 계좌·영업일마다 한 행. 그날 상태 DONE 필수 완료 / OPEN 진행 중 / ATTENTION 확인 필요, 필수 단계 기준 |
| close_check_steps | **check_id, step_no**, step_code, name, required, state, detail | 그 점검의 단계마다 한 행. 그때의 이름·필수 여부를 함께 남김. 상태 DONE / NONE / WAIT / WARN / BAD / MISSING |

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| close_checks_last_v | account_id, check_date, check_id, day_state, done, steps, command, checked_by, checked_at | 계좌·영업일마다 마지막 점검 |

## 투자 지침 (v1.50, ERD v2.16, 초안)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| limit_kinds | kind_code, name, measure, breach_value, breach_basis, in_use, sort_order, description, created_by, created_at, updated_at | 한도 종류(R-107). 사용자가 만들고 이름·위반 기준·근거·사용·순서·설명을 고친다. 종류마다 계산 방식(measure) 하나: 내부 SYMBOL_WEIGHT(%) / TOTAL_STOCK / DAILY_BUY / ORDER_VALUE(원, 정수), 외부 OWNERSHIP(%, 지분율) / PRICE_DEVIATION(%, 가격 괴리) / FLAGGED_BUY(켬·끔, 위반 기준 없음) / VOLUME_SHARE(%, 거래량 비율, v2.17). 위반 기준은 법규·거래소·내규의 선으로 한도와 같은 단위. 종류 코드와 계산 방식은 바꾸지 않고 지우지 않는다(트리거). 0016이 계산 방식과 같은 코드의 종류 일곱을 넣는다(지분율 위반 기준 5% 대량보유 보고, 가격 괴리 30% 가격제한폭) |
| investment_guides | guide_id, name, description, created_by, created_at | 지침(이름 붙은 한도 묶음, R-107). ID는 G와 숫자 2자리. 수정·삭제 금지. 0016이 G00 지침 없음(한도를 넣지 않음)과 기본 지침 G01을 만든다 |
| guide_limits | id, guide_id, limit_kind, limit_value, effective_from, reason, set_by, created_at | 지침의 한도 이력. limit_kind는 limit_kinds의 종류, 값의 단위는 그 종류의 계산 방식(%는 100 이하, 금액은 원 단위, 주의 종목은 1=켬, 트리거). 위반 기준보다 큰 값은 프로그램이 받지 않는다. 같은 계산 방식의 종류가 여럿이면 검증은 가장 엄한 값을 건다. G00 행은 넣을 수 없다(CHECK). 값이 비면 그날부터 한도 없음. 종류마다 그날 적용되는 행은 적용 시작일이 가장 늦은 행(같으면 나중 행). 수정·삭제 금지 |
| account_guides | id, account_id, guide_id, effective_from, reason, set_by, created_at | 계좌의 지침 매핑 이력. guide_id는 비지 않고 G00이면 그날부터 지침 없음(지침 한도를 걸지 않음). 계좌 등록 때 G00 행이 함께 생긴다. 0016이 있던 계좌를 개설일부터 G01에 매핑. 수정·삭제 금지 |

## 일괄 업로드 (v1.52, ERD v2.18, 초안)

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| upload_batches | batch_id, file_name, file_sha256, kinds, outcome, rows_total, rows_new, rows_changed, rows_same, rows_error, uploaded_by, uploaded_at | 일괄 업로드(R-108)마다 한 행. 결과는 APPLIED(오류 0) 또는 REFUSED(오류가 있어 아무것도 넣지 않음). 행 수 = 새로 + 바뀜 + 같음 + 오류. 미리보기는 남기지 않음. 수정·삭제 금지 |
| upload_rows | batch_id, row_no, kind, sheet_row, row_key, action, changes, message, warning | 업로드의 행별 결과. 종류(공통코드 UPLOAD_KIND), 파일의 행 번호(0이면 시트 전체), 키, 처리(NEW·CHANGE·SAME·ERROR), 바뀌는 값(항목마다 [전, 후]), 오류 사유(오류일 때만), 경고(v2.19, 적용은 됨). 수정·삭제 금지 |

## 법인 계정과목표·매핑 (v1.53, ERD v2.19, 초안)

R-109. 원장은 MiniSTP 계정으로 분개하고, ERP 전표·3자 대사·화면의 계정은 이 표로 정한다. 넷 다 적용시작일 이력이고 날짜마다 그날 적용되는 행을 쓴다. 수정·삭제 금지.

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| company_accounts | id, company_id, code, name, normal_side, in_use, effective_from, reason, created_by, created_at | 법인 ERP의 계정과목표. 계정코드는 영문·숫자·-·. 20자 이내. 이름·정상잔액·사용이 바뀌면 새 행. 사용 안 함이면 그날부터 새 매핑이 가리킬 수 없음 |
| company_account_maps | id, company_id, ministp_account, company_account, effective_from, reason, created_by, created_at | 계정 매핑(기본): MiniSTP 계정 → 법인 계정. 여러 MiniSTP 계정을 한 법인 계정으로 모아도 됨 |
| company_template_maps | id, company_id, template_code, side, ministp_account, asset_type, company_account, memo, effective_from, reason, created_by, created_at | 모형 줄 매핑: (모형, 차대, MiniSTP 계정, 자산유형 조건) → 법인 계정. 계정 매핑보다 먼저. 법인 계정이 비면 그날부터 예외를 끔. 적요는 비면 MiniSTP 적요. 평가 환입·조정 취소는 받지 않음 |
| company_erp_settings | id, company_id, document_type, currency, effective_from, reason, created_by, created_at | ERP 전표유형·통화(기본 KRW). 회사코드는 company_erp_codes |

## 기초 잔고 (v1.55, ERD v2.20, 초안)

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| account_openings | account_id, opening_date, cash, positions, first_seq, last_seq, created_by, created_at | R-110. 법인 장부가로 올린 계좌의 원장 첫날, 계좌마다 한 행. 원장에는 입금·기초 보유 이벤트(증권사 매입금액이 다르면 payload `broker_cost`)로 들어가고, 이 이벤트 범위의 전표는 ERP로 내보내지 않음. 수정·삭제 금지 |
| account_fee_rates | id, account_id, effective_from, commission_rate, commission_unit, reason, created_by, created_at | R-111. 계좌별 위탁수수료율·절사 단위 이력. 원장은 체결일에 적용 중인 행으로 수수료 계산, 같은 계좌·같은 날은 나중 행이 이김, 이미 체결이 있는 날에는 더하지 못함. 행이 없으면 시스템 기본값. 수정·삭제 금지 |
| disclosure_rules | rule_code, method, sort_order, created_by, created_at | R-123. 공시 기준선. 사용자가 만들고 계산 방식(CROSS_STEP·CROSS_ANY·CROSS_UP)은 바꾸지 않음. 수정·삭제 금지 |
| disclosure_rule_versions | id, rule_code, effective_from, name, threshold_pct, step_pct, basis, in_use, reason, set_by, created_at | R-123. 기준선 이력(적용시작일 = 제도 시행일). 변동폭은 CROSS_STEP에만(트리거). 수정·삭제 금지 |
| disclosure_dues | id, rule_code, purpose, effective_from, due_kind, due_n, reason, set_by, created_at | R-123. 기준선·보유 목적별 보고 기한 이력(ANY = 목적 무관 기본). 수정·삭제 금지 |
| company_hold_purposes | id, company_id, symbol, purpose, effective_from, reason, set_by, created_at | R-123. 법인(또는 법인·종목) 보유 목적 이력. 종목 행이 먼저. 수정·삭제 금지 |
| related_holdings | id, company_id, symbol, holder, qty, effective_from, reason, set_by, created_at | R-123. MiniSTP 밖 특별관계자 보유 이력(관계자마다 마지막 행, 0이면 없음). 수정·삭제 금지 |
| disclosure_events | event_id, company_id, symbol, rule_code, version_id, due_id, purpose, kind, event_date, before_qty, after_qty, related_qty, listed_shares, before_pct, after_pct, base_pct, due_date, supersedes_id, detected_by, detected_at | R-123. 보고 사건(체결일 기준). 계산한 기준선·기한 행을 가리킴. 같은 날을 다시 찾으면 앞 행을 대체하는 새 행(NONE = 사유 없어짐). 수정·삭제 금지 |
| disclosure_filings | id, event_id, status, filed_on, dart_no, note, recorded_by, recorded_at | R-123. 처리 기록(보고함 + DART 접수번호·제출일 / 보고 불필요 + 까닭), 마지막 행이 이김. 수정·삭제 금지 |
## 기관 마스터 (v1.58, ERD v2.23, 초안)

| 테이블 | 주요 컬럼 | 비고 |
|---|---|---|
| institutions | inst_id, inst_type, inst_class, created_at | 기관(R-113). ID는 구분 글자(F 금융회사, B 일반기업, P 공공기관, X 외국) + 상세 분류 글자(FS 증권사, 일반기업은 KSIC 대분류 BC 제조업 ..., 모르면 BZ) + 순번 5자리. ID 앞 두 글자 = 상세 분류, 상세 분류 첫 글자 = 구분은 DB 제약. 수정·삭제 금지 |
| institution_industries | id, inst_id, ksic_code, industry_name, business_type, source, load_id, effective_from, reason, created_at | 업종 이력(KSIC 코드·업종명, 업태는 선택, DART 기업개황 행은 업종명 없이 코드만) |
| institution_listings | id, inst_id, market, stock_code, event, source, load_id, effective_from, reason, created_at | 상장 이력: 시장(KOSPI·KOSDAQ·KONEX)·거래코드·이벤트(LISTED·TRANSFER·DELISTED). 거래코드 = `instruments.symbol` |
| institution_profiles | id, inst_id, name, effective_from, reason, created_at | 기관명 이력 |
| institution_roles | id, inst_id, role, active, effective_from, reason, created_at | 역할 이력. 역할마다 마지막 행이 그날의 켬·끔 |
| institution_ids | id, inst_id, scheme, value, source, load_id, effective_from, reason, created_at | 식별자 이력. 종류마다 마지막 행이 그날의 값. 외부 적재(DART·FSC)로 들어온 값은 적재 번호가 있음 |
| instrument_issuers | id, symbol, inst_id, effective_from, reason, created_at | 종목의 발행사(ETF는 운용사) 이력 |
| company_institutions | id, company_id, inst_id, effective_from, reason, created_at | 우리 법인과 그 기관 |
| institution_loads | load_id, source, as_of, fetched_at, sha256, file_rows, created_at | 외부 적재(R-114). 받은 파일 하나에 한 행 |
| institution_load_items | load_id, item_no, kind, inst_id, subject, field, before, after, note, payload | 적재의 차이 줄. payload는 적용할 내용 |
| institution_load_ends | load_id, outcome, reason, ended_by, ended_at | 적재의 끝(적용 또는 버림), 적재마다 한 번 |

| 뷰 | 주요 컬럼 | 비고 |
|---|---|---|
| institution_loads_v | load_id, source, as_of, status, new_count, change_count, unmatched_count, … | 상태는 끝 행이 없으면 PREVIEW |
| ledger_books | book_id, company_id, account_id, purpose, fund_source, name, is_default, opened_on, created_by, created_at | R-120, R-125. 배분 장부(법인 × 보유 목적 FVPL·FVOCI × 자금 출처). 법인 아래 만들고 같은 법인 계좌에 매핑(`account_book_maps`), account_id는 처음 매핑한 계좌(법인 아래 만든 장부는 비움). 기본 장부는 계좌·법인마다 하나(FVPL). 수정·삭제 금지. 뷰 `ledger_books_v`가 지금 매핑 계좌를 보여 줌 |
| account_book_maps | id, account_id, book_id, mapped, reason, actor, at | R-125. 장부 계좌 매핑 이력(매핑·해제, 장부마다 마지막 행이 지금 상태, 한 번에 계좌 하나, 같은 법인 계좌만, 기록이 생기면 해제 거부, DB 트리거). 수정·삭제 금지 |
| account_company_history | id, account_id, company_id, reason, actor, at | R-125. 계좌 법인 매핑 이력(마지막 행이 지금 법인, 비면 법인 미지정). 계좌의 법인 칸은 거래 전에만 바뀜(`trading_accounts_guard`). 수정·삭제 금지 |
| account_allocation_history | id, account_id, uses_books, reason, actor, at | R-120. 계좌 배분 여부 이력(행이 없으면 N, 마지막 행이 지금 값). Y 계좌만 기본 장부가 아닌 장부와 비율표를 둠(DB 트리거). 수정·삭제 금지. 뷰 `account_allocation_v` |
| allocation_ratios | ratio_id, account_id, name, created_by, created_at | R-120. 배분 비율표(계좌마다 여러 개). 수정·삭제 금지. 뷰 `allocation_ratios_v`가 구성·사용 여부·계좌 기본 여부를 보여 줌 |
| allocation_ratio_books | ratio_id, book_id, pct | R-120. 비율표의 장부별 비율. 비율표 계좌의 장부만, 합계 100%(트랜잭션 끝에 확인). 수정·삭제 금지 |
| allocation_ratio_events | id, account_id, ratio_id, event, actor, at | R-120. 비율표 이력: DEFAULT 기본으로 · NO_DEFAULT 기본 없앰(비율표 비움) · STOP 사용 중지. 수정·삭제 금지 |
| order_request_allocations | trade_date, request_no, line_no, book_id, qty, ratio_id | R-120. 장부 배분(요청 줄마다 장부별 수량). 요청 계좌의 장부만, 결재 요청 때 합계 = 줄 수량, 요청 뒤에는 더하지 못함. 비율표로 나눈 줄은 근거 비율표. 수정·삭제 금지. 뷰 `order_line_books_v`는 장부 배분이 없으면 기본 장부에 전부 |
| execution_allocations | event_seq, account_id, exec_id, book_id, qty, commission, taxes, trade_date, request_no, line_no, assigned_by, assign_reason | R-120. 체결 배분(체결 × 장부). 원장이 체결 이벤트를 기록하는 같은 트랜잭션에서 누적 목표 방식으로. 요청 없이 낸 주문은 요청 줄이 비고, 배분 여부 N 계좌는 기본 장부, Y 계좌는 미배분 체결로 남았다가 승인 권한자가 지정한 행(지정자·사유)으로 들어옴. 수정·삭제 금지 |
| unallocated_executions | event_seq, account_id, exec_id, trade_date, symbol, side, qty, created_at | R-120 (12/2). 미배분 체결: 배분 계좌에서 결재 요청 줄을 찾지 못한 체결. 지정되면 체결 배분에 행이 생기고, 지정 전엔 그날 마감이 막힘. 수정·삭제 금지 |
| cash_allocations | event_seq, account_id, book_id, amount, chosen, recorded_at | R-120 (v1.84, ERD v2.29). 입출금 장부 지정: 입금·출금·대체·조정 이벤트마다 장부 하나(PK event_seq). 원장이 이벤트를 기록하는 트랜잭션에서, 고르지 않으면 기본 장부. amount는 예수금 증감(+ 들어옴). 수정·삭제 불가, 트리거가 계좌의 장부인지·입출금 이벤트인지 확인 |
| instrument_asset_classes | id, symbol, class_code, subclass_code, effective_from, reason, set_by, created_at | R-122. 종목별 자산군 이력. 상세분류는 자산군 코드로 시작(CHECK), 정하지 않은 주권은 국내주식. 수정·삭제 금지 |
| allocation_target_sets | set_id, guide_id, effective_from, reason, set_by, created_at | R-122. 지침의 목표 한 벌(적용 시작일). G00 금지. 수정·삭제 금지 |
| allocation_targets | set_id, class_code, target_pct, lower_pct, upper_pct, over_buy, rep_symbol | R-122. 자산군별 목표·하한·상한, 상한 초과 매수, 대표 종목. 한 벌 합계 100(트랜잭션 끝 트리거). 수정·삭제 금지 |
| allocation_symbol_targets | set_id, class_code, symbol, weight_pct | R-152. 종목 목표(목표 한 벌 안에서 자산군 안 종목 비중 %). (set_id, class_code)는 allocation_targets 행, 자산군마다 합계 100(트랜잭션 끝 트리거), 현금성 금지. 수정·삭제 금지 |
| rebalance_schedules | schedule_id, account_id, frequency, month_day, scope, effective_from, reason, set_by, created_at | R-152. 계좌의 정기 리밸런싱 일정 이력: OFF·MONTH_END·QUARTER_END·HALF_END·YEAR_END·MONTH_DAY(이때만 month_day 1~31), 대상 OUT_OF_RANGE·ALL. 수정·삭제 금지 |
| rebalance_runs | run_id, account_id, base_date, kind, schedule_id, scope, status, guide_id, target_set_id, total_assets, drift_pct, trade_date, request_no, lines, note, inputs, run_by, created_at | R-152. 리밸런싱 실행(SCHEDULED·MANUAL) 한 번의 결과 REQUESTED·IN_RANGE·NO_LINES·FAILED. 결재 요청이면 (trade_date, request_no)가 order_requests 행. 정기는 계좌·기준일마다 한 번(FAILED 빼고, 부분 유일 인덱스). 수정·삭제 금지 |
| announcement_rules | rule_id, version, title, body, scope, account_id, method, on_date, until_date, repeat, source, filters, shift_days, level, in_use, set_by, created_at | R-157. 공지 규칙(판). scope COMMON·ACCOUNT(계좌면 account_id), method DATE(on_date, until_date 31일 안, repeat NONE·MONTHLY·YEARLY)·RULE(source 열 가지, filters JSON, shift_days ±20). 삭제는 in_use=false 판. 마지막 판은 announcement_rules_v. 수정·삭제 금지 |

## 전략 운용 (v1.91, ERD v2.35, 초안)

R-128, D11. 넷 다 수정·삭제 금지(이력으로만 쌓음).

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| strategies | strategy_id, account_id, name, created_by, created_at | 전략. ID는 T + 숫자 3자리(저장할 때 다음 번호), 계좌 하나에 딸림, 이름 60자 이내 |
| strategy_versions | strategy_id, version, kind, source_text, spec, spec_hash, note, written_by, written_at | 버전. 번호는 전략마다 1부터 다음 번호(트리거). 종류(공통코드 STRATEGY_KIND: MAX_WEIGHT 최대 편입 · TARGET_WEIGHTS 목표 비중) = 명세의 kind(CHECK). 원문 2,000자 이내, 명세는 JSON 객체, 해시는 소문자 16진 64자 |
| strategy_events | id, strategy_id, version, action, reason, acted_by, acted_at | 승인 이력(공통코드 STRATEGY_EVENT: REQUEST · APPROVE · REJECT · STOP). 순서(요청은 처음이나 중지 뒤, 승인·반려는 요청 뒤, 중지는 승인 뒤)와 승인·반려자 ≠ 버전 작성자는 트리거. 반려·중지는 사유 필수(CHECK). 상태(STRATEGY_STATUS)는 저장하지 않고 이력에서 계산 |
| strategy_orders | trade_date, request_no, strategy_id, version, spec_hash, signal_date, inputs | 전략 주문 근거: 결재 요청(`order_requests`) 하나에 한 행. 해시 = 그 버전의 해시, 요청 계좌 = 전략 계좌(트리거), 신호일 ≤ 주문일(CHECK). inputs는 계산에 쓴 가격·보유·총자산·한도·결과 |

## AI 지원 (v1.92, ERD v2.36, 초안)

R-129~R-132, D11. 열일곱 다 수정·삭제 금지(이력으로만 쌓음). 상태는 저장하지 않고 이력의 마지막 행에서 계산한다.

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| ai_jobs | job_date, job_no, kind, screen_id, account_id, strategy_id, prompt, parent_date, parent_no, requested_by, requested_at | AI 작업(R-129). 번호는 요청일마다 1부터(J + 4자리). 종류 공통코드 AI_JOB_KIND(TRANSLATE · ASK · CHECK · ACTION). 실행 요청의 주문안은 작업 결과(`ai_job_events.result`)에만 남음. 회귀 시험만 계좌 없음(CHECK). 내용 4,000자 이내. 질문에 단 답은 앞 작업(parent)을 가리킴 |
| ai_job_events | id, job_date, job_no, status, message, result, acted_by, acted_at | 작업 이력(AI_JOB_STATUS, 행이 없으면 대기). 순서는 트리거(처리 중은 대기에서, 끝은 처리 중에서, 취소는 대기에서). result는 명세·대응표·질문·블록 요청·답 |
| ai_calls | id, job_date, job_no, model, prompt_name, effort, rounds, tools, sent, masked, input_tokens, output_tokens, cache_read_tokens, cost_usd, cost_won, elapsed_ms, outcome, error, worker_id, called_at | 모델 호출 기록. 결과 AI_CALL_OUTCOME(OK · ERROR · REFUSED · BLOCKED). sent는 마스킹한 뒤 밖으로 나간 내용 |
| mcp_calls | id, session_id, client, called_by, account_id, tool, args, rows_out, masked, sent, elapsed_ms, outcome, error, called_at | MCP 도구 호출 기록(R-116·R-130). 결과 AI_CALL_OUTCOME 중 OK · ERROR · BLOCKED. sent는 마스킹한 뒤 클라이언트에 넘긴 결과. 읽기 역할 ministp_reader가 있으면 insert 권한을 줌 |
| ai_job_reviews | id, job_date, job_no, verdict, note, reviewed_by, reviewed_at | 질문·실행 요청 검토(AI_REVIEW: ADOPT · HOLD · DISMISS, 기각은 사유 CHECK) |
| ai_company_settings | id, company_id, ai_enabled, external_llm, mask_accounts, mask_names, attach_files, mandates_allowed, reason, set_by, set_at | 법인 AI 설정(R-130). AI를 끄면 외부 반출도 끔(CHECK). 행이 없으면 꺼짐 |
| ai_kill_switch | id, active, reason, set_by, set_at | 킬 스위치 이력 |
| ai_model_settings | id, job_kind, model, effort, max_tokens, reason, set_by, set_at | 작업 종류별 모델·노력 수준(AI_EFFORT)·출력 한도(1,024~64,000) |
| ai_limits | id, scope, scope_key, daily_calls, daily_cost_won, reason, set_by, set_at | 하루 한도(AI_LIMIT_SCOPE: ALL · COMPANY · USER · KIND). 전체는 대상 빈 글자(CHECK), 둘 다 비면 한도를 푼 행 |
| ai_worker_events | id, worker_id, host, event, note, at | 작업자 시작·살아 있음·멈춤(AI_WORKER_EVENT) |
| block_requests | request_id, block_code, block_kind, summary, created_by, created_at | 블록 요청서(R-131). ID K + 3자리, 블록 코드 하나에 한 장(UNIQUE), 종류 BLOCK_KIND |
| block_request_links | id, request_id, strategy_id, job_date, job_no, quote, linked_by, linked_at | 요청서에 모인 문장(전략·작업) |
| block_request_events | id, request_id, status, note, acted_by, acted_at | 처리 이력(BLOCK_REQUEST_STATUS, 없으면 접수). 범위 밖·데이터 필요는 사유(CHECK) |
| strategy_mandates | mandate_id, strategy_id, version, account_id, daily_value, daily_orders, valid_from, valid_to, note, requested_by, requested_at | 자동 실행 위임(R-132). ID M + 3자리. 계좌 = 전략 계좌(트리거), 기간 1년 이내, 하루 주문 1~50 |
| strategy_mandate_events | id, mandate_id, action, reason, acted_by, acted_at | 위임 이력(MANDATE_EVENT: APPROVE · REJECT · REVOKE). 순서와 승인자 ≠ 요청자·버전 작성자는 트리거, 반려·해제는 사유 |
| mandate_orders | trade_date, request_no, mandate_id, amount, approved_by, created_at | 위임으로 승인까지 간 주문지. 전략 주문이 있어야 하고 위임 승인자와 같은 이름(트리거) |
| mandate_confirmations | trade_date, request_no, note, confirmed_by, confirmed_at | 위임 주문 사후 확인(주문지 하나에 한 번) |
| strategy_backtests | run_id, strategy_id, version, spec_hash, date_from, date_to, capital, result, run_by, run_at | 실험(R-131). ID L + 4자리, 해시 = 그 버전 해시(트리거), 결과 JSON |

## 개발 요청 (v1.116, ERD v2.51, 초안)

R-158. 일곱 다 수정·삭제 금지(이력으로만 쌓음). 요청의 상태는 저장하지 않고 단계 이력의 마지막 행이다.

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| dev_requests | request_no, requested_on, requested_by, requested_at | 개발 요청. 번호는 1부터 차례로(DR- + 네 자리, 9999까지) |
| dev_request_texts | id, request_no, version, title, category, body, related, due_date, written_by, written_at | 요청서 판(1부터 차례로, 트리거). 구분 DEV_CATEGORY. 고치는 사람은 요청자, 2판부터는 요청·보완 요청 상태에서만(트리거) |
| dev_request_events | id, request_no, status, message, assignee, tester, job_date, job_no, text_version, same_person, acted_by, acted_at | 단계 이력(DEV_STATUS). 순서·사유·요청자·검수자·배포 승인자 ≠ 개발자·회의록 필수는 트리거. AI 해석을 맡기면 작업(ai_jobs)과 요청서 판 |
| dev_interpretations | id, request_no, version, job_date, job_no, text_version, status, summary, body, result, source_commit, spec_version, erd_version, created_at | AI 해석서(판은 요청마다 1부터, 트리거). 상태 DEV_INTERPRETATION(DRAFT · QUESTIONS), 본문은 다섯 절 마크다운, result는 근거·대안·영향·질문 JSON, 읽은 소스 커밋·스펙·ERD 판 |
| dev_evidence | id, request_no, kind, title, body, url, file_name, file_size, file_sha256, file_data, written_by, written_at | 증적(DEV_EVIDENCE: MEETING · COMMENT · MAIL · LINK · FILE). 링크는 http(s), 파일은 10MB까지와 sha256(CHECK) |
| dev_records | id, request_no, kind, interpretation_version, option_no, body, pr_no, branch, commit_sha, migrations, spec_version, erd_version, verify, written_by, written_at | 개발 기록(DEV_RECORD: DESIGN · PR · TEST · DEPLOY). 설계는 요지, PR은 번호나 브랜치, 배포는 커밋이 있어야 함(CHECK). 채택한 해석서 판은 그 요청의 해석서(FK) |
| ai_source_settings | id, allowed, reason, set_by, set_at | 소스 반출 이력(R-158 (5)). 행이 없으면 꺼짐 |

바뀐 것: `user_rights.right_code`에 DEV_REQUEST · DEV_IT · DEV_RELEASE(계좌 없이), `ai_jobs.kind`·`ai_model_settings.job_kind`에 DEV, `ai_jobs`의 계좌 없는 작업에 DEV(CHECK).

## 저장 바스켓 (v1.118, ERD v2.52, 초안)

R-159. 둘 다 수정·삭제 금지(판으로만 쌓음).

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| saved_baskets | basket_id, version, name, note, in_use, set_by, created_at | 저장 바스켓 판. ID는 S + 네 자리, 판은 1부터. 삭제는 in_use = false 판 |
| saved_basket_lines | basket_id, version, symbol, weight_pct | 판의 종목 줄. 쓰는 판은 합계 100, 사용 안 함 판은 줄 없음(지연 제약 트리거) |
| saved_baskets_v (뷰) | basket_id, version, name, note, in_use, set_by, created_at, line_count | 바스켓마다 마지막 판 |

## 날짜별 거래시간 (v1.120, ERD v2.53, 초안)

R-160. 수정·삭제 금지(판으로만 쌓음). 행이 없는 날은 평소 09:00~15:30(새해 첫 거래일 10:00 개장).

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| market_hours | trade_date, version, open_time, close_time, note, in_use, set_by, created_at | 날짜마다 판. 개장 07:00~12:00, 마감 12:00~18:00, 평일만. 지우면 in_use = false 판 |
| market_hours_v (뷰) | trade_date, version, open_time, close_time, note, in_use, set_by, created_at | 날짜마다 마지막 판 |

## 상품 유형과 묶음 (v1.121, ERD v2.54, 초안)

R-162. 원본은 코드(`asset_catalog`)이고 표는 같은 값을 싣는다. 사용 전 유형은 종목 등록 불가(트리거 `ministp_asset_type_in_use`).

| 테이블 | 컬럼 | 설명 |
|---|---|---|
| asset_groups | group_no, name, description | 묶음 1~9 (화면 번호의 자산 자리) |
| asset_types | asset_type, group_no, name, order_route, account_type, in_use, description, master_groups | 상품 유형 열다섯. 주문 경로 API·BOOKED, 계좌 종류 GENERAL·FUTOPT·GOLD. `instruments.asset_type`이 참조 |

## 단기금융 (v1.123, ERD v2.56, 초안)

R-164. RP·발행어음·CP·전단채·CD는 종목이 아니라 계약이다. 상품을 한 번 등록하고, 가입·이율 변경·이자 발생·상환은 원장 이벤트(`TermPlacementEvent`·`TermRateEvent`·`TermAccrualEvent`·`TermRedemptionEvent`, 계약번호 `holding_id`)로 남는다. 종목 등록 트리거는 묶음 8을 받지 않는다.

| 테이블·뷰 | 컬럼 | 설명 |
|---|---|---|
| term_products | product_id(M+4자리), asset_type(RP·NOTE·BILL), name, inst_id, created_by, created_at | 상품. 수정·삭제 금지 |
| term_position_ledger | event_seq, account_id, date, holding_id, kind(PLACE·RATE·ACCRUAL·REDEEM), principal_delta, accrued_delta, interest, tax | 단기금융 이벤트마다 계약별 한 줄. 수정·삭제 금지. 무결성 점검 `terms`가 재생과 비교 |
| term_holdings_v (뷰) | account_id, holding_id, product_id, opened_on, maturity, principal, accrued, interest, tax, closed_on | 계약별 합계. 가입 조건은 첫 가입 이벤트에서 |

## 원장 무결성 점검 (v1.11)

`python -m ministp verify`는 저장된 원장이 이벤트를 처음부터 다시 계산한 결과와 같은지 읽기 전용으로 확인한다. 쓰기 잠금을 잡지 않으므로 `run`이 떠 있어도 실행할 수 있다. 하나라도 어긋나면 종료 코드 1을 돌려준다.

| 점검 | 확인하는 것 |
|---|---|
| 이벤트 순번 | `ledger_events.seq`가 1부터 빈 번호 없이 이어진다 |
| 수정·삭제 방지 | append-only 테이블 16개의 수정·삭제·비우기 금지 트리거, 분개 대차 트리거, 마감일 잠금 트리거(v1.15), 감사 로그 사슬 트리거(v1.16)가 켜져 있다 (R-04, R-50, R-78, R-87) |
| 분개 대차 | 모든 분개의 차변 합 = 대변 합 |
| 감사 로그 (v1.16) | `audit_log`의 번호가 1부터 빈 번호 없이 이어지고, 각 줄의 해시가 앞 줄의 해시와 자기 내용으로 다시 계산한 값과 같다 (R-87) |
| 권리 (v1.17) | 계좌에 기록된 배당이 모두 권리 원장에 있고, 종목이 같고, 인식 금액 = 수량 × 주당 배당금이며, 취소된 권리가 입금으로 기록된 계좌가 없다 (R-59) |
| 대체 (v1.18) | 대체마다 보낸 쪽 이벤트와 받은 쪽 이벤트가 하나씩 있고, 서로의 계좌를 가리키며, 금액과 날짜가 같고, 두 계좌가 같은 법인의 것이다 (R-65) |
| 분개 재생 | 저장된 분개가 이벤트 재생 결과와 건별로 같다 |
| 계정 잔액 | 계정과목별 잔액이 재생 결과와 같다 |
| 보유 | `position_ledger`의 행과 종목별 수량·장부금액이 재생 결과와 같다 |
| 현금 | `cash_ledger`의 행과 예수금이 재생 결과와 같다 |
| 일 마감 (v1.15) | `day_closes`의 행이 마감 이벤트를 가리키고 확정 기준가가 재생 결과와 같다. `abor_positions_v`가 마감까지의 재생 결과와 같다 |
| 배당 (v1.17) | `dividends_v`가 재생 결과와 같고, 미수배당금 잔액이 입금 전 인식 금액의 합과 같다 (R-57) |
| 입출금 (v1.18) | `cash_movements_v`가 재생 결과와 같고, 투자원금 잔액이 입금·대체 입금·시작 보유의 합에서 출금·대체 출금을 뺀 값과 같다 (R-56) |
| 조정 (v1.19) | `adjustments_v`가 재생 결과와 같고, 조정이 가리키는 대사 불일치 행이 같은 계좌의 불일치다 (R-66) |
| 계정과 원장 맞물림 (v1.71) | 1100 FVPL 주식 = 보유 종목 장부금액 합계(`positions_v`), 1010 예수금 = 현금 원장 합계(`cash_balance_v`), 2010 매수미지급금·1020 매도미수금 = 결제 전 매수·매도의 정산금액 합계, 1110 평가조정 = 마지막 평가 전표 금액(앞 평가는 모두 되돌림) v1.84: 입출금에 장부를 남긴 계좌는 1010 = 장부별 예치금 합 + 장부 미지정, 남긴 금액 합 = 그 이벤트들이 움직인 예수금 합 |
| 매도원가 규칙 R-32 v2 (v1.71) | 보유 종목마다 장부금액이 R-32 v2를 처음부터 적용한 결과와 같다. 다르면 `cost-fix` 대상이다. 장부의 마지막 기록이 v2 적용일(2026-12-02) 전이면 그때 규칙대로라 맞는 것으로 보고 차이는 설명에만 적는다 |
| 장부 전표 확정 (v1.79) | 일 마감 때 확정 저장한 장부 전표(`book_journal_entries`·`book_journal_lines`)가 장부별 원장을 처음부터 다시 계산한 값과 전표마다 같다 (R-120). 장부 배분 계좌가 아니면 계좌 전표가 공식 전표라 볼 것이 없고, 마감한 날의 전표 중 아직 저장 전인 것은 설명에만 적는다(다음 마감 때 저장). 어긋나도 명령은 막지 않고 다음 마감과 ERP 장부 전표가 멈춘다 |

위 표에서 v1.71의 두 가지(계정과 원장 맞물림, 매도원가 규칙)를 뺀 나머지는 저장이 이벤트와 같은지, 그 두 가지는 이벤트로 만든 장부가 스스로 맞물리는지 본다. 저장이 맞아도 규칙 코드가 계정과 원장을 따로 움직이면 뒤의 두 가지에서 드러난다. 뒤의 두 가지는 보여 주기만 하고 명령을 막지 않는다(STP-2110 원장 내부 대사, STP-2400 마감 점검의 원장 내부 대사 단계).

분개 재생부터 아래 여덟 가지(재생 비교)는 계좌마다 따로 확인한다(v1.12). 모든 명령이 시작할 때도 확인하며, 어긋나면 그 명령은 실행되지 않는다. 코드가 DB보다 앞서 있을 때는 `verify`도 시작하지 않는다. 대신 `db-migrate --dry-run`이 마이그레이션을 적용한 상태에서 같은 점검을 한 뒤 되돌리고, `--apply`는 그 리허설이 통과해야만 적용한 다음 한 번 더 점검한다(v1.12).

## 간편 AI (v1.124, ERD v2.57, 초안)

R-165. 표는 늘지 않는다. `ai_jobs.kind`·`ai_model_settings.job_kind` CHECK에 QUICK(간편 질문), 공통코드 AI_JOB_KIND에 QUICK 한 줄. 간편 질문의 답 결과(`ai_job_events.result`)에 `links`(화면·이름·조건, 최대 3개)가 더해진다. 모델 기본값은 질문과 같은 모델, 노력 low, 출력 4,096.

## 전략 번역 써 보기 (v1.125, ERD v2.58, 초안)

R-166. 표는 늘지 않는다. `strategy_versions.kind` CHECK에 PAIR_SWITCH(페어 전환), 공통코드 STRATEGY_KIND(페어 전환)·STRATEGY_STATUS(블록 대기)에 한 줄씩. 페어 전환 명세(`spec`)는 `symbol_a`, `symbol_b`, `lookback_days`(정수), `threshold_pct`, `weight_pct`, `band_pp`, `side`, `basis`, `execute`. 전략 주문 근거(`strategy_orders.inputs`)에 `pair`(기간·평균 비율·오늘 비율·괴리·판단)가 더해진다. 블록 대기는 `block_request_links`와 `block_request_events`의 마지막 상태로 계산한다(완료·범위 밖이 아닌 요청서).

## 단기금융 마무리 (v1.126, ERD v2.59, 초안)

R-167. 표 하나가 는다: `asset_recons`(증권사 자산현황 맞춰 보기, 계좌·기준일·회차·자산 묶음마다 한 줄, 출처 BROKER·MANUAL, 증권사 금액과 그때의 원장 금액(맞춰 보는 묶음만), 수정·삭제 금지). `term_products.asset_type` CHECK에 MMF, `term_position_ledger`에 `units_delta`(좌수 증감)·`valuation_delta`(평가조정 증감)와 변동 유형 PRICE(기준가 반영), 뷰 `term_holdings_v` 끝에 `units`·`valuation`. 계정 1210 단기금융상품 평가조정. 이벤트 `TermPriceEvent`(기준가, 평가손익 금액)가 더해지고 `TermPlacementEvent`·`TermRedemptionEvent`에 `units`(MMF만, 없으면 이전 모양 그대로). 공통코드 그룹 ASSET_RECON_GROUP·ASSET_RECON_SOURCE, 이벤트 유형·분개 종류·보유 변동 유형에 한 줄씩, 감사 행위 TERM_PRODUCT·TERM_RECORD·ASSET_RECON.
