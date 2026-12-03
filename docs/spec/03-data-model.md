# 03. 데이터 모델


> 실제 구현된 테이블·컬럼과 한글 명칭은 [ERD와 데이터 사전](../erd/ERD.md)이 기준이에요. 이 문서는 설계 의도를 설명해요.

공통 규칙
- 모든 테이블은 `id`(bigserial), `created_at`(timestamptz)을 가진다.
- `*_ledger`, `*_events`, `journal_*`, `recon_results`, `broker_snapshots`는 append-only다. UPDATE와 DELETE를 막는 트리거를 둔다.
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
| corporate_actions | symbol, type(CASH_DIVIDEND/MANUAL_ADJ), record_date, pay_date, amount_per_share | |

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
2. 적용 전후로 모든 테이블의 지문(행 수, 기존 컬럼 기준 행 해시)을 비교한다. 기존 행이 하나라도 바뀌면 되돌린다. 의도한 변경은 파일 머리에 `-- changes-data: 테이블`로 적어야만 통과한다.
3. append-only 테이블의 기존 행은 적어 두어도 고칠 수 없다(R-04 트리거가 그대로 적용된다).
4. `--dry-run`은 적용과 검증을 모두 한 뒤 되돌린다. 운영 DB에 적용하기 전에 백업을 복원한 복사본에서 먼저 돌린다.
5. 적용된 마이그레이션은 번호·이름·해시로 `schema_migrations`에 기록한다. 적용된 파일을 고치면 거부한다.
6. ERD v1.1이 기준(0번)이다. `schema_migrations` 테이블은 첫 마이그레이션을 적용할 때 만들어지며, 그 전에는 상태를 조회해도 DB가 바뀌지 않는다.
7. 4의 복사본 리허설은 `db-rehearse`로 한 번에 한다(v1.49). 운영 DB는 pg_dump로 읽기만 하고, 이름에 `rehearsal`이 들어간 복사본 DB에만 복원·적용한다. 복원 뒤 모든 테이블의 행 수가 원본과 같은지 대조하고, `db-migrate` 상태 → `--dry-run` → `--apply` → `verify`(→ `--then` 명령)를 차례로 돌려 단계별 결과·걸린 시간·행 수를 보고서로 남긴다. 단계가 실패하면 거기서 멈춘다. 증권사에 닿는 명령(buy, sell, run, cancel, daily)은 복사본으로도 돌리지 않는다. 덤프와 보고서에는 실제 데이터가 있으므로 저장소 밖 `rehearsal/`에 둔다.

## 원장 무결성 점검 (v1.11)

`python -m ministp verify`는 저장된 원장이 이벤트를 처음부터 다시 계산한 결과와 같은지 읽기 전용으로 확인한다. 쓰기 잠금을 잡지 않으므로 `run`이 떠 있어도 실행할 수 있다. 하나라도 어긋나면 종료 코드 1을 돌려준다.

| 점검 | 확인하는 것 |
|---|---|
| 이벤트 순번 | `ledger_events.seq`가 1부터 빈 번호 없이 이어진다 |
| 수정·삭제 방지 | append-only 테이블 10개의 수정·삭제·비우기 금지 트리거와 분개 대차 트리거가 켜져 있다 (R-04, R-50) |
| 분개 대차 | 모든 분개의 차변 합 = 대변 합 |
| 분개 재생 | 저장된 분개가 이벤트 재생 결과와 건별로 같다 |
| 계정 잔액 | 계정과목별 잔액이 재생 결과와 같다 |
| 보유 | `position_ledger`의 행과 종목별 수량·장부금액이 재생 결과와 같다 |
| 현금 | `cash_ledger`의 행과 예수금이 재생 결과와 같다 |
| 계정과 원장 맞물림 (v1.71) | 1100 FVPL 주식 = 보유 종목 장부금액 합계(`positions_v`), 1010 예수금 = 현금 원장 합계(`cash_balance_v`), 2010 매수미지급금·1020 매도미수금 = 결제 전 매수·매도의 정산금액 합계, 1110 평가조정 = 마지막 평가 전표 금액(앞 평가는 모두 되돌림) |
| 매도원가 규칙 R-32 v2 (v1.71) | 보유 종목마다 장부금액이 R-32 v2를 처음부터 적용한 결과와 같다. 다르면 `cost-fix` 대상이다. 장부의 마지막 기록이 v2 적용일(2026-12-02) 전이면 그때 규칙대로라 맞는 것으로 보고 차이는 설명에만 적는다 |

위 표의 처음 일곱 가지는 저장이 이벤트와 같은지, 마지막 두 가지(v1.71)는 이벤트로 만든 장부가 스스로 맞물리는지 본다. 저장이 맞아도 규칙 코드가 계정과 원장을 따로 움직이면 뒤의 두 가지에서 드러난다. 뒤의 두 가지는 보여 주기만 하고 명령을 막지 않는다(STP-2110 원장 내부 대사, STP-2400 마감 점검의 원장 내부 대사 단계).

아래 네 가지(재생 비교)는 모든 명령이 시작할 때도 확인하며, 어긋나면 그 명령은 실행되지 않는다. 마이그레이션은 적용 전후에 `verify`를 실행해 결과가 같은지 본다.

