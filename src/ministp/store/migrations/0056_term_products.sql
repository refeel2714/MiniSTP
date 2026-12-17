-- title: 단기금융: RP·발행어음·CP 상품과 계약 원장(가입·이자 발생·상환), 단기금융상품 계정
-- erd: 2.56
-- changes-data: accounts_chart, asset_types, code_groups, common_codes
--
-- ERD v2.55 -> v2.56 (스펙 R-164 v1.123, 12/17 도입 순서 3단계). 단기금융(묶음 8) 가운데 RP·발행어음·CP·전단채·CD를
-- 사용으로 바꾼다. 이 상품들은 종목이 아니라 계약이라 상품 마스터 term_products(수정·삭제 금지)에 한 번 등록하고, 가입·
-- 이율 변경·이자 발생·상환은 원장 이벤트로 남는다. 이벤트마다 계약별 한 줄을 남기는 단기금융 보유 원장
-- term_position_ledger(수정·삭제 금지)와 그 합계 뷰 term_holdings_v, 계정 1200 단기금융상품, 공통코드를 더한다.
-- 종목 등록 트리거는 단기금융 유형을 종목으로 받지 않는다. 기존 행은 바뀌지 않고, 적용 직후 계약은 없다.

-- ERD v2.56 (R-164): 단기금융. RP·발행어음·CP·전단채·CD는 종목이 아니라 계약이다. 상품(증권사가 파는 상품 하나)을 한 번
-- 등록하고, 계약은 원장 이벤트(TermPlacementEvent 등, 계약번호 holding_id)로 남는다. 보유 원장은 이벤트마다 계약별 한 줄이고
-- 합계가 보유다(term_holdings_v). 원장을 재생한 값과 같은지 무결성 점검이 확인한다.
create table term_products (
    product_id  text primary key check (product_id ~ '^M[0-9]{4}$'),
    asset_type  text not null references asset_types (asset_type) check (asset_type in ('RP', 'NOTE', 'BILL')),
    name        text not null check (btrim(name) <> ''),
    inst_id     text references institutions (inst_id),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table term_position_ledger (
    id              bigserial primary key,
    event_seq       bigint not null,
    account_id      text not null,
    date            date not null,
    holding_id      text not null check (holding_id <> ''),
    kind            text not null check (kind in ('PLACE', 'RATE', 'ACCRUAL', 'REDEEM')),
    principal_delta bigint not null,
    accrued_delta   bigint not null,
    interest        bigint not null default 0,
    tax             bigint not null default 0 check (tax >= 0),
    constraint term_position_ledger_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    unique (event_seq, holding_id),
    check (kind in ('PLACE', 'REDEEM') or principal_delta = 0),
    check (kind <> 'RATE' or (accrued_delta = 0 and interest = 0 and tax = 0))
);
create index term_position_ledger_account_idx on term_position_ledger (account_id, holding_id, id);
create trigger term_products_append_only before update or delete on term_products
    for each row execute function ministp_forbid_change();
create trigger term_products_no_truncate before truncate on term_products
    for each statement execute function ministp_forbid_change();
create trigger term_position_ledger_append_only before update or delete on term_position_ledger
    for each row execute function ministp_forbid_change();
create trigger term_position_ledger_no_truncate before truncate on term_position_ledger
    for each statement execute function ministp_forbid_change();

-- ERD v2.56 (R-164): 단기금융 계약 = 보유 원장의 합. 상환이 끝난 계약도 보인다(원금 0, 끝난 날). 가입 조건은 첫 가입 이벤트에서.
create view term_holdings_v as
select l.account_id, l.holding_id, p.payload ->> 'product_id' as product_id, min(l.date) as opened_on,
       (p.payload ->> 'maturity')::date as maturity, sum(l.principal_delta) as principal,
       sum(l.accrued_delta) as accrued, sum(l.interest) as interest, sum(l.tax) as tax,
       case when sum(l.principal_delta) = 0 then max(l.date) filter (where l.kind = 'REDEEM') end as closed_on
  from term_position_ledger l
  join lateral (select e.payload from ledger_events e where e.account_id = l.account_id
                   and e.event_type = 'TermPlacementEvent' and e.payload ->> 'holding_id' = l.holding_id
                 order by e.seq limit 1) p on true
 group by l.account_id, l.holding_id, p.payload;

create or replace function ministp_asset_type_in_use() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from asset_types where asset_type = new.asset_type and in_use) then
        raise exception '아직 사용 전인 상품 유형이에요: %. 처리 규칙을 만든 뒤 등록할 수 있어요 (R-162)', new.asset_type;
    end if;
    if exists (select 1 from asset_types where asset_type = new.asset_type and group_no = 8) then
        raise exception '단기금융(%)은 종목이 아니라 상품으로 등록해요 (R-164)', new.asset_type;
    end if;
    return new;
end $$;

insert into accounts_chart (code, name, normal_side) values ('1200', '단기금융상품', 'D');

update asset_types set in_use = true where asset_type in ('RP', 'NOTE', 'BILL');

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('TERM_MOVE_KIND', '단기금융 보유 변동 유형', '단기금융 보유 원장의 한 줄이 생긴 이유 (R-164).', 'term_position_ledger.kind', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('EVENT_TYPE', 'TermPlacementEvent', '단기금융 가입', 'RP·발행어음·CP 가입·추가 입금 (R-164)', 24),
    ('EVENT_TYPE', 'TermRateEvent', '약정 이율 변경', '수시 RP의 이율이 바뀐 날, 전표 없음 (R-164)', 25),
    ('EVENT_TYPE', 'TermAccrualEvent', '단기금융 이자 발생', '그날까지의 이자를 미수수익으로 인식 (R-164)', 26),
    ('EVENT_TYPE', 'TermRedemptionEvent', '단기금융 상환', '만기 상환·해지·일부 출금·이자 수령 (R-164)', 27),
    ('JOURNAL_KIND', 'TERM_PLACEMENT', '단기금융 가입', 'RP·발행어음·CP 원금을 단기금융상품으로 (R-164)', 25),
    ('JOURNAL_KIND', 'TERM_ACCRUAL', '단기금융 이자 발생', '그날까지의 이자를 미수수익과 이자수익으로 (R-164)', 26),
    ('JOURNAL_KIND', 'TERM_REDEMPTION', '단기금융 상환', '원금·미수수익을 증권예치금과 선납세금으로 정리 (R-164)', 27),
    ('CASH_REASON', 'TERM_PLACEMENT', '단기금융 가입', 'RP·발행어음·CP로 나간 돈 (R-164)', 11),
    ('CASH_REASON', 'TERM_REDEMPTION', '단기금융 상환', '원금과 세후 이자가 들어온 돈 (R-164)', 12),
    ('TERM_MOVE_KIND', 'PLACE', '가입', '원금이 늘어요 (추가 입금 포함)', 1),
    ('TERM_MOVE_KIND', 'RATE', '이율 변경', '금액은 그대로, 그날부터 이자가 새 이율로 쌓여요', 2),
    ('TERM_MOVE_KIND', 'ACCRUAL', '이자 발생', '그날까지의 이자를 미수수익으로 잡아요', 3),
    ('TERM_MOVE_KIND', 'REDEEM', '상환', '원금·이자를 받아 원금과 미수수익이 줄어요', 4);

comment on table term_products is '단기금융 상품 (RP·발행어음·CP, 상품 ID는 M + 순번 4자리, 수정·삭제 불가)';
comment on column term_products.product_id is '상품 ID';
comment on column term_products.asset_type is '상품 유형 (RP·발행어음·CP·전단채·CD)';
comment on column term_products.name is '상품명';
comment on column term_products.inst_id is '발행·판매 기관 ID';
comment on column term_products.created_by is '등록자';
comment on column term_products.created_at is '등록 시각';
comment on table term_position_ledger is '단기금융 보유 원장 (단기금융 이벤트마다 계약별 한 줄, 합계가 보유)';
comment on column term_position_ledger.id is '행 번호';
comment on column term_position_ledger.event_seq is '원장 이벤트 순번';
comment on column term_position_ledger.account_id is '계좌 ID';
comment on column term_position_ledger.date is '일자';
comment on column term_position_ledger.holding_id is '계약번호';
comment on column term_position_ledger.kind is '변동 유형 (공통코드 TERM_MOVE_KIND)';
comment on column term_position_ledger.principal_delta is '원금 증감';
comment on column term_position_ledger.accrued_delta is '미수수익 증감';
comment on column term_position_ledger.interest is '이자수익';
comment on column term_position_ledger.tax is '원천징수세액';
comment on view term_holdings_v is '단기금융 계약 (단기금융 보유 원장의 합, 끝난 계약 포함)';
comment on column term_holdings_v.account_id is '계좌 ID';
comment on column term_holdings_v.holding_id is '계약번호';
comment on column term_holdings_v.product_id is '상품 ID';
comment on column term_holdings_v.opened_on is '가입일';
comment on column term_holdings_v.maturity is '만기일 (수시 상품은 비어 있음)';
comment on column term_holdings_v.principal is '남은 원금';
comment on column term_holdings_v.accrued is '미수수익';
comment on column term_holdings_v.interest is '이자수익 누계';
comment on column term_holdings_v.tax is '원천징수세액 누계';
comment on column term_holdings_v.closed_on is '끝난 날 (원금을 다 돌려받은 날)';
