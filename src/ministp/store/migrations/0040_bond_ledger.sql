-- title: 채권 원장(FVPL): 채권 보유 원장, 채무증권·미수수익 계정, 채권 이벤트·전표 유형
-- erd: 2.40
-- changes-data: accounts_chart, code_groups, common_codes
--
-- ERD v2.39 -> v2.40 (스펙 R-135~R-139 v1.100). 채권 원장의 둘째 단계다. 원장이 채권 체결(경과이자 분리, 당일 결제),
-- 이자 발생, 이자 지급, 만기 상환, 평가를 이벤트로 받는다. 채권 이벤트마다 한 줄을 남기는 채권 보유 원장
-- bond_position_ledger(수정·삭제 금지)와 그 합계 뷰 bond_positions_v를 만들고, 계정과목 5개(1050 미수수익,
-- 1300 FVPL 채무증권, 1310 FVPL 채무증권 평가조정, 4060 채무증권 처분이익, 5060 채무증권 처분손실)와 공통코드를 더한다.
-- 기존 행은 바뀌지 않고 주식·ETF의 계산과 저장 형식은 그대로다. 적용 직후 채권 보유는 없다.

-- ERD v2.40 (R-135~R-138): 채권 보유 원장. 채권 이벤트(체결·이자 발생·이자 지급·만기 상환)마다 한 줄이고 고치지 않는다.
-- 주식의 position_ledger와 따로 둔다: 수량이 주식 수가 아니라 액면 금액이고, 장부금액(경과이자 제외) 말고도 미수수익이
-- 함께 움직이기 때문이다. 합계가 보유다(bond_positions_v). 원장을 재생한 값과 같은지 무결성 점검이 확인한다.
create table bond_position_ledger (
    id            bigserial primary key,
    event_seq     bigint not null unique,
    account_id    text not null,
    date          date not null,
    symbol        text not null references instruments (symbol),
    kind          text not null check (kind in ('BUY', 'SELL', 'ACCRUAL', 'COUPON', 'REDEMPTION')),
    ref_id        text not null,
    face_delta    bigint not null,
    cost_delta    bigint not null,
    accrued_delta bigint not null,
    realized_pnl  bigint,
    interest      bigint not null default 0,
    tax           bigint not null default 0 check (tax >= 0),
    constraint bond_position_ledger_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    check ((kind in ('SELL', 'REDEMPTION')) = (realized_pnl is not null)),
    check (kind in ('BUY', 'SELL', 'REDEMPTION') or (face_delta = 0 and cost_delta = 0))
);
create index bond_position_ledger_account_idx on bond_position_ledger (account_id, symbol, id);
create trigger bond_position_ledger_append_only before update or delete on bond_position_ledger
    for each row execute function ministp_forbid_change();
create trigger bond_position_ledger_no_truncate before truncate on bond_position_ledger
    for each statement execute function ministp_forbid_change();

-- ERD v2.40 (R-135): 채권 보유 = 채권 보유 원장의 합. 다 팔았어도 받을 이표(미수수익)가 남아 있으면 보인다.
create view bond_positions_v as
select account_id, symbol, sum(face_delta) as face, sum(cost_delta) as book_cost, sum(accrued_delta) as accrued,
       coalesce(sum(realized_pnl), 0) as realized_pnl, sum(interest) as interest, sum(tax) as tax
  from bond_position_ledger group by account_id, symbol
having sum(face_delta) <> 0 or sum(accrued_delta) <> 0;

insert into accounts_chart (code, name, normal_side) values
    ('1050', '미수수익', 'D'), ('1300', 'FVPL 채무증권', 'D'), ('1310', 'FVPL 채무증권 평가조정', 'D'),
    ('4060', '채무증권 처분이익', 'C'), ('5060', '채무증권 처분손실', 'D');

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('BOND_MOVE_KIND', '채권 보유 변동 유형', '채권 보유 원장의 한 줄이 생긴 이유 (R-135~R-138).', 'bond_position_ledger.kind', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('EVENT_TYPE', 'BondExecutionEvent', '채권 체결', '채권 매수·매도 체결. 수량은 액면, 체결금액에 경과이자 포함 (R-135)', 20),
    ('EVENT_TYPE', 'BondAccrualEvent', '채권 이자 발생', '그날까지의 이자를 미수수익으로 인식 (R-136)', 21),
    ('EVENT_TYPE', 'BondCouponEvent', '채권 이자 지급', '이표 이자가 세금을 떼고 예치금으로 들어옴 (R-137)', 22),
    ('EVENT_TYPE', 'BondRedemptionEvent', '채권 만기 상환', '만기에 원금을 받고 보유가 끝남 (R-138)', 23),
    ('JOURNAL_KIND', 'INTEREST_ACCRUAL', '이자 발생', '채권 이자를 미수수익과 이자수익으로 인식 (R-136)', 19),
    ('JOURNAL_KIND', 'COUPON', '이자 지급', '이표 이자를 증권예치금과 선납세금(원천징수)으로 정리 (R-137)', 20),
    ('JOURNAL_KIND', 'REDEMPTION', '만기 상환', '원금을 받고 채무증권 장부금액을 없앰 (R-138)', 21),
    ('JOURNAL_KIND', 'BOND_VALUATION', '채권 평가', '채권 평가손익. 가격에서 미수수익을 뺀 금액과 장부금액의 차이 (R-139)', 22),
    ('JOURNAL_KIND', 'BOND_VALUATION_REVERSAL', '채권 평가 환입', '전일 채권 평가분을 되돌림', 23),
    ('CASH_REASON', 'COUPON', '이자 지급', '세금을 뗀 채권 이표 이자 수령 (R-137)', 9),
    ('CASH_REASON', 'REDEMPTION', '만기 상환', '채권 만기 원금 수령 (R-138)', 10),
    ('BOND_MOVE_KIND', 'BUY', '매수', '액면과 장부금액이 늘고, 치른 경과이자가 미수수익에 더해져요', 1),
    ('BOND_MOVE_KIND', 'SELL', '매도', '액면과 장부금액(이동평균)이 줄고 처분손익이 생겨요', 2),
    ('BOND_MOVE_KIND', 'ACCRUAL', '이자 발생', '그날까지의 이자를 미수수익으로 잡아요', 3),
    ('BOND_MOVE_KIND', 'COUPON', '이자 지급', '이표를 받아 미수수익이 줄어요', 4),
    ('BOND_MOVE_KIND', 'REDEMPTION', '만기 상환', '원금을 받고 보유가 끝나요', 5);

comment on table bond_position_ledger is '채권 보유 원장 (채권 이벤트마다 한 줄, 합계가 보유)';
comment on column bond_position_ledger.id is '행 번호';
comment on column bond_position_ledger.event_seq is '원장 이벤트 순번';
comment on column bond_position_ledger.account_id is '계좌 ID';
comment on column bond_position_ledger.date is '일자 (체결은 매매일)';
comment on column bond_position_ledger.symbol is '종목번호';
comment on column bond_position_ledger.kind is '변동 유형 (공통코드 BOND_MOVE_KIND)';
comment on column bond_position_ledger.ref_id is '참조 번호 (체결 ID, 이표는 종목-지급일)';
comment on column bond_position_ledger.face_delta is '액면 증감';
comment on column bond_position_ledger.cost_delta is '장부금액 증감 (경과이자 제외)';
comment on column bond_position_ledger.accrued_delta is '미수수익 증감';
comment on column bond_position_ledger.realized_pnl is '처분손익 (매도·상환)';
comment on column bond_position_ledger.interest is '이자수익';
comment on column bond_position_ledger.tax is '원천징수세액';
comment on view bond_positions_v is '채권 보유 (채권 보유 원장의 합)';
comment on column bond_positions_v.account_id is '계좌 ID';
comment on column bond_positions_v.symbol is '종목번호';
comment on column bond_positions_v.face is '보유 액면';
comment on column bond_positions_v.book_cost is '장부금액 (경과이자 제외)';
comment on column bond_positions_v.accrued is '미수수익';
comment on column bond_positions_v.realized_pnl is '처분손익 누계';
comment on column bond_positions_v.interest is '이자수익 누계';
comment on column bond_positions_v.tax is '원천징수세액 누계';
