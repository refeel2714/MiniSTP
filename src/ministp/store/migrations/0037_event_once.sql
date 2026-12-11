-- title: 결제와 배당 이벤트는 계좌마다 한 번: 원장 이벤트의 부분 유일 인덱스 둘
-- erd: 2.37
--
-- ERD v2.36 -> v2.37 (스펙 R-04 v1.94, 12/11 코어 로직 점검). 체결 하나의 결제, 권리 하나의 배당 인식·입금·취소가
-- 한 번뿐이라는 규칙은 지금까지 메모리 원장(`Ledger`)만 지켰다. 대체·조정·수량 변경·장부 간 대체가 이미 그렇듯
-- DB도 같은 규칙을 갖게 한다: 원장 밖에서 들어온 중복 이벤트를 DB가 거부한다. 테이블과 컬럼은 그대로이고 기존 행은
-- 바뀌지 않는다. 운영 원장은 이 규칙대로 기록돼 있어(재생이 통과) 인덱스가 그대로 만들어진다.

-- 체결 하나에 결제 이벤트 하나 (R-12).
create unique index ledger_events_settlement_key on ledger_events (account_id, (payload ->> 'exec_id'))
    where event_type = 'SettlementEvent';
-- 권리 하나에 배당 인식 하나, 입금 하나, 인식 취소 하나 (R-57).
create unique index ledger_events_dividend_key on ledger_events (account_id, (payload ->> 'action_id'), event_type)
    where event_type in ('DividendAccrualEvent', 'DividendPaymentEvent', 'DividendCancelEvent');
