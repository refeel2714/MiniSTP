-- title: 수량이 바뀌는 권리: 권리 원장에 분할·병합과 무상증자·주식배당, 계좌별 반영 내역 뷰
-- erd: 2.28
-- changes-data: common_codes
--
-- ERD v2.27 -> v2.28 (스펙 R-126, 12/5 전체 리뷰 결함 9와 12/5 사용자 결정 '수량만 바뀌는 권리 먼저').
-- 권리 원장(corporate_actions)은 현금배당만 담았다. 돈이 오가지 않고 보유 수량만 바뀌는 권리 둘을 더한다.
--   SPLIT 액면분할·병합: 효력일(pay_date)이 시작될 때 가진 주식 shares_from주가 shares_to주가 된다.
--   BONUS 무상증자·주식배당: 기준일(record_date)에 결제된 보유 shares_from주마다 shares_to주를 신주 상장일(pay_date)에 더 받는다.
-- 한 주에 못 미치는 끝수는 버린다(단주대금은 수동 조정으로 기록). 각 계좌의 반영은 원장 이벤트 ShareChangeEvent로
-- 남는다: 수량만 바뀌고 장부금액은 그대로라 분개가 없고, position_ledger에 수량 증감 한 행(exec_id = CA-권리번호)이
-- 는다. 같은 권리는 계좌마다 한 번만 반영한다(부분 유일 인덱스). 뷰 share_changes_v가 그 이벤트를 계좌별로 보여 준다.
-- 기존 행은 바뀌지 않는다: corporate_actions에는 빈 열 둘이 늘고, common_codes에는 권리 유형 둘과 이벤트 유형
-- 하나가 는다. 적용 직후에는 수량 변경 권리가 없어서 동작은 전과 같다.

alter table corporate_actions
    add column shares_from numeric(18,8) check (shares_from > 0),
    add column shares_to   numeric(18,8) check (shares_to > 0);
alter table corporate_actions drop constraint corporate_actions_action_type_check;
alter table corporate_actions
    add constraint corporate_actions_action_type_check check (action_type in ('CASH_DIVIDEND', 'SPLIT', 'BONUS', 'CANCEL')),
    add constraint corporate_actions_shares_check check ((action_type in ('SPLIT', 'BONUS'))
        = (shares_from is not null and shares_to is not null) and (shares_from is null) = (shares_to is null)),
    add constraint corporate_actions_split_check check (action_type <> 'SPLIT'
        or (pay_date is not null and record_date is null and shares_from <> shares_to)),
    add constraint corporate_actions_bonus_check check (action_type <> 'BONUS'
        or (pay_date is not null and record_date is not null));

create unique index ledger_events_share_change_key on ledger_events (account_id, (payload ->> 'action_id'))
    where event_type = 'ShareChangeEvent';

create or replace view corporate_actions_v as
select a.action_id, a.symbol, a.action_type, a.record_date, a.pay_date, a.amount_per_share, a.note,
       a.registered_at, c.registered_at as canceled_at, c.note as cancel_reason, a.shares_from, a.shares_to
  from corporate_actions a left join corporate_actions c on c.cancels_id = a.action_id
 where a.action_type <> 'CANCEL';

create or replace view share_changes_v as
select e.account_id, (e.payload ->> 'action_id')::bigint as action_id, e.payload ->> 'symbol' as symbol,
       e.payload ->> 'kind' as kind, (e.payload ->> 'effective')::date as effective,
       (e.payload ->> 'date')::date as booked_on, (e.payload ->> 'base_qty')::bigint as base_qty,
       (e.payload ->> 'qty_delta')::bigint as qty_delta, e.seq as event_seq
  from ledger_events e
 where e.event_type = 'ShareChangeEvent';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('CORPORATE_ACTION_TYPE', 'SPLIT', '분할·병합', '액면분할과 병합. 효력일에 가진 주식 수가 비율대로 바뀜', 3),
    ('CORPORATE_ACTION_TYPE', 'BONUS', '무상증자·주식배당', '기준일 보유에 비례해 신주를 더 받음', 4),
    ('EVENT_TYPE', 'ShareChangeEvent', '수량 변경 권리', '분할·병합, 무상증자·주식배당으로 보유 수량만 바뀜 (R-126)', 18);

comment on table corporate_actions is '권리 원장 (종목에 생긴 현금배당, 수량이 바뀌는 권리, 그 취소. 수정·삭제 불가)';
comment on column corporate_actions.action_type is '권리 유형 (CASH_DIVIDEND 현금배당 / SPLIT 분할·병합 / BONUS 무상증자·주식배당 / CANCEL 취소)';
comment on column corporate_actions.record_date is '기준일 (배당기준일, 신주배정기준일. 분할·병합은 비움)';
comment on column corporate_actions.pay_date is '지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일)';
comment on column corporate_actions.shares_from is '기존 주식 수 (분할·병합: 이만큼이 shares_to주가 됨 / 무상증자·주식배당: 이만큼마다 shares_to주를 더 받음)';
comment on column corporate_actions.shares_to is '새 주식 수 (shares_from 참고)';
comment on column corporate_actions_v.record_date is '기준일 (분할·병합은 비움)';
comment on column corporate_actions_v.pay_date is '지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일)';
comment on column corporate_actions_v.shares_from is '기존 주식 수';
comment on column corporate_actions_v.shares_to is '새 주식 수';
comment on view share_changes_v is '계좌별 수량 변경 권리 반영 내역 (분할·병합, 무상증자·주식배당)';
comment on column share_changes_v.account_id is '계좌 ID';
comment on column share_changes_v.action_id is '권리 번호';
comment on column share_changes_v.symbol is '종목코드';
comment on column share_changes_v.kind is '권리 유형 (SPLIT 분할·병합 / BONUS 무상증자·주식배당)';
comment on column share_changes_v.effective is '효력일 (새 수량으로 거래되기 시작한 날)';
comment on column share_changes_v.booked_on is '원장에 반영한 날';
comment on column share_changes_v.base_qty is '권리 대상 수량 (분할·병합: 효력일 시작 때 보유 / 무상증자·주식배당: 기준일에 결제된 보유)';
comment on column share_changes_v.qty_delta is '수량 증감';
comment on column share_changes_v.event_seq is '원장 이벤트 순번';
comment on column position_ledger.exec_id is '체결 ID (계좌 안에서 유일, 기초 보유는 OPEN-종목코드, 수량 변경 권리는 CA-권리번호)';
