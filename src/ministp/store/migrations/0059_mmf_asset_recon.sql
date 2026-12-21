-- title: 단기금융 마무리: MMF(좌수·기준가 평가·환매), 증권사 자산현황 맞춰 보기, 계정 1210
-- erd: 2.59
-- changes-data: accounts_chart, asset_types, code_groups, common_codes
--
-- ERD v2.58 -> v2.59 (스펙 R-167 v1.126, 12/21 단기금융 마무리). MMF를 단기금융 계약으로 받는다: 좌수로 사고, 기준가
-- (1,000좌당)로 평가해 평가금액과 장부금액의 차이를 계정 1210 단기금융상품 평가조정에 두고, 환매하면 좌수 비율만큼
-- 원가와 평가조정을 지운다. 단기금융 보유 원장에 좌수·평가조정 칸과 변동 유형 PRICE(기준가 반영)를 더한다.
-- 증권사 투자계좌자산현황(KIS CTRP6548R, HTS 0891과 같은 숫자)을 자산 묶음별로 남기는 표 asset_recons(수정·삭제 금지)를
-- 더한다. 증권사 숫자는 API(실전 계좌)나 사람이 HTS에서 옮겨 적은 값이다. 기존 행은 바뀌지 않고, 새 칸은 0이다.

-- ERD v2.59 (R-167): MMF. 상품 유형 MMF를 받고, 보유 원장에 좌수·평가조정 칸을 더한다.
alter table term_products drop constraint term_products_asset_type_check;
alter table term_products add constraint term_products_asset_type_check
    check (asset_type in ('RP', 'NOTE', 'MMF', 'BILL'));

alter table term_position_ledger add column units_delta bigint not null default 0;
alter table term_position_ledger add column valuation_delta bigint not null default 0;
alter table term_position_ledger drop constraint term_position_ledger_kind_check;
alter table term_position_ledger add constraint term_position_ledger_kind_check
    check (kind in ('PLACE', 'RATE', 'ACCRUAL', 'REDEEM', 'PRICE'));
alter table term_position_ledger add constraint term_position_ledger_price_check
    check (kind <> 'PRICE' or (principal_delta = 0 and accrued_delta = 0 and units_delta = 0 and interest = 0 and tax = 0));
alter table term_position_ledger add constraint term_position_ledger_units_check
    check (kind in ('PLACE', 'REDEEM') or units_delta = 0);

-- ERD v2.59 (R-167): 계약 합계에 좌수와 평가조정. 칸은 끝에 더해 예전 칸 순서는 그대로다.
create or replace view term_holdings_v as
select l.account_id, l.holding_id, p.payload ->> 'product_id' as product_id, min(l.date) as opened_on,
       (p.payload ->> 'maturity')::date as maturity, sum(l.principal_delta) as principal,
       sum(l.accrued_delta) as accrued, sum(l.interest) as interest, sum(l.tax) as tax,
       case when sum(l.principal_delta) = 0 then max(l.date) filter (where l.kind = 'REDEEM') end as closed_on,
       sum(l.units_delta) as units, sum(l.valuation_delta) as valuation
  from term_position_ledger l
  join lateral (select e.payload from ledger_events e where e.account_id = l.account_id
                   and e.event_type = 'TermPlacementEvent' and e.payload ->> 'holding_id' = l.holding_id
                 order by e.seq limit 1) p on true
 group by l.account_id, l.holding_id, p.payload;

-- ERD v2.59 (R-167): 증권사 자산현황 맞춰 보기. 한 번 맞춰 볼 때마다(계좌·기준일·회차) 자산 묶음마다 한 줄. 원장 금액은
-- 그때 원장이 가진 값이고, 맞춰 보지 않는 묶음(주식·채권·예수금은 다른 대사가 맞춰요)은 비어 있다.
create table asset_recons (
    id             bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    base_date      date not null,
    round_no       integer not null check (round_no > 0),
    source         text not null check (source in ('BROKER', 'MANUAL')),
    group_code     text not null check (group_code in ('STOCK', 'BOND', 'FUND', 'ELS', 'RP_NOTE', 'BILL', 'OTHER',
                                                       'CASH', 'TOTAL')),
    broker_amount  bigint not null,
    ledger_amount  bigint,
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now(),
    unique (account_id, base_date, round_no, group_code)
);
create index asset_recons_account_idx on asset_recons (account_id, base_date, round_no);
create trigger asset_recons_append_only before update or delete on asset_recons
    for each row execute function ministp_forbid_change();
create trigger asset_recons_no_truncate before truncate on asset_recons
    for each statement execute function ministp_forbid_change();

insert into accounts_chart (code, name, normal_side) values ('1210', '단기금융상품 평가조정', 'D');

update asset_types set in_use = true, description = '머니마켓펀드. 좌수와 1,000좌당 기준가로 평가해요(R-167)'
 where asset_type = 'MMF';

update common_codes set description = '만기 상환·해지·일부 출금·이자 수령, MMF 환매 (R-164·R-167)'
 where group_id = 'EVENT_TYPE' and code = 'TermRedemptionEvent';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ASSET_RECON_GROUP', '자산현황 묶음', '증권사 투자계좌자산현황을 원장과 맞춰 보는 자산 묶음 (R-167).',
     'asset_recons.group_code', true),
    ('ASSET_RECON_SOURCE', '자산현황 출처', '증권사 자산현황 숫자를 어디서 받았는지 (R-167).', 'asset_recons.source', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('EVENT_TYPE', 'TermPriceEvent', 'MMF 기준가 반영', 'MMF 평가금액과 장부금액의 차이를 평가조정으로 (R-167)', 28),
    ('JOURNAL_KIND', 'TERM_VALUATION', 'MMF 평가', 'MMF 기준가로 평가조정과 평가손익 (R-167)', 28),
    ('TERM_MOVE_KIND', 'PRICE', '기준가 반영', 'MMF 기준가로 평가조정이 바뀌어요 (R-167)', 5),
    ('ASSET_RECON_GROUP', 'STOCK', '주식', '주식·ETF·ETN. 잔고 대사가 종목별로 맞춰요', 1),
    ('ASSET_RECON_GROUP', 'BOND', '채권', '채권 잔고 대사가 맞춰요', 2),
    ('ASSET_RECON_GROUP', 'FUND', '펀드·MMF', '원장의 MMF 평가금액과 맞춰 봐요', 3),
    ('ASSET_RECON_GROUP', 'ELS', 'ELS·DLS', '아직 원장에 없는 자산이라 증권사에 있으면 차이예요', 4),
    ('ASSET_RECON_GROUP', 'RP_NOTE', 'RP·발행어음', '원장의 원금 + 미수이자와 맞춰 봐요', 5),
    ('ASSET_RECON_GROUP', 'BILL', 'CD·CP·전단채', '원장의 매입금액 + 쌓인 할인액과 맞춰 봐요', 6),
    ('ASSET_RECON_GROUP', 'OTHER', '그 밖', 'IMA·랩·신탁·해외·금현물·외화 등 원장에 없는 자산', 7),
    ('ASSET_RECON_GROUP', 'CASH', '예수금', '예수금 대사가 맞춰요', 8),
    ('ASSET_RECON_GROUP', 'TOTAL', '합계', '증권사가 준 합계', 9),
    ('ASSET_RECON_SOURCE', 'BROKER', '증권사 조회', '증권사 투자계좌자산현황 조회로 받음 (실전 계좌만)', 1),
    ('ASSET_RECON_SOURCE', 'MANUAL', '직접 입력', '증권사 화면(HTS 0891 계좌 자산비중)의 숫자를 옮겨 적음', 2),
    ('AUDIT_ACTION', 'TERM_PRODUCT', '단기금융 상품 등록', 'RP·발행어음·MMF·CP 상품 하나를 등록함 (R-164)', 133),
    ('AUDIT_ACTION', 'TERM_RECORD', '단기금융 기록', '단기금융 가입·이율 변경·MMF 기준가·상환·환매를 원장에 기록함 (R-164, R-167)', 134),
    ('AUDIT_ACTION', 'ASSET_RECON', '자산현황 맞춰 보기', '증권사 자산현황 숫자를 받아 원장과 맞춰 본 회차를 남김 (R-167)', 135);

comment on table asset_recons is '증권사 자산현황 맞춰 보기 (회차마다 자산 묶음별 한 줄, 수정·삭제 불가)';
comment on column asset_recons.id is '행 번호';
comment on column asset_recons.account_id is '계좌 ID';
comment on column asset_recons.base_date is '기준일';
comment on column asset_recons.round_no is '회차';
comment on column asset_recons.source is '출처';
comment on column asset_recons.group_code is '자산 묶음';
comment on column asset_recons.broker_amount is '증권사 금액';
comment on column asset_recons.ledger_amount is '원장 금액';
comment on column asset_recons.created_by is '입력자';
comment on column asset_recons.created_at is '입력 시각';
comment on column term_position_ledger.units_delta is '좌수 증감';
comment on column term_position_ledger.valuation_delta is '평가조정 증감';
comment on column term_holdings_v.units is '남은 좌수 (MMF)';
comment on column term_holdings_v.valuation is '평가조정 (MMF)';
comment on table term_products is '단기금융 상품 (RP·발행어음·MMF·CP, 상품 ID는 M + 순번 4자리, 수정·삭제 불가)';
comment on column term_products.asset_type is '상품 유형 (RP·발행어음·MMF·CP·전단채·CD)';
