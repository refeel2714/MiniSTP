-- title: 상품 유형과 묶음: 증권 계좌가 담을 수 있는 자산 전부(아홉 묶음), 선물옵션·금현물 계좌 종류
-- erd: 2.54
-- changes-data: code_groups, common_codes
--
-- ERD v2.53 -> v2.54 (스펙 R-162 v1.121, 12/17 사용자 결정 '9묶음 그대로 확정'). 표 둘(asset_groups 묶음,
-- asset_types 상품 유형)을 만들고 묶음 아홉과 상품 유형 열다섯을 넣는다. 지금 처리 규칙이 있는 STOCK·ETF·BOND만
-- 사용이고, 나머지는 사용 전이라 종목으로 등록할 수 없다(트리거). 상품 유형 CHECK 넷과 계좌 유형 CHECK를 넓히고,
-- 종목의 상품 유형을 asset_types에 묶고, 마스터 대조 뷰가 상품 유형 표의 증권그룹으로 구분을 맞춰 보게 하고, 공통코드 그룹 하나(주문 경로)와 코드 열여섯(주문 경로 둘, 상품 유형 열둘, 계좌 유형 둘)을 더한다. 기존 행은 그대로이고
-- 적용 직후 동작은 전과 같다.

create table asset_groups (
    group_no    smallint primary key check (group_no between 1 and 9),
    name        text not null check (name <> ''),
    description text not null default ''
);

create table asset_types (
    asset_type   text primary key check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD')),
    group_no     smallint not null references asset_groups (group_no),
    name         text not null check (name <> ''),
    order_route  text not null check (order_route in ('API', 'BOOKED')),
    account_type text not null check (account_type in ('GENERAL', 'FUTOPT', 'GOLD')),
    in_use       boolean not null default false,
    description  text not null default '',
    master_groups text[] not null default '{}'
);

insert into asset_groups (group_no, name, description) values
    (1, '주식', '국내 상장 주식(보통주·우선주)과 리츠·인프라 같은 상장 투자회사'),
    (2, 'ETF·ETN', '국내 상장 ETF와 ETN'),
    (3, '채권', '장내·장외·해외 채권 (거래 방식과 통화는 종목 속성)'),
    (4, '펀드', '공모펀드 수익증권'),
    (5, '파생상품', '선물·옵션 (선물옵션 계좌)'),
    (6, '파생결합증권', 'ELS·DLS·ELB·DLB와 ELW'),
    (7, '해외주식', '해외 상장 주식과 해외 ETF (외화)'),
    (8, '단기금융', 'RP·발행어음·MMF·CP·전단채·CD (예금처럼 쓰는 상품)'),
    (9, '금현물', 'KRX 금현물 (금현물 계좌)')
on conflict (group_no) do nothing;

insert into asset_types (asset_type, group_no, name, order_route, account_type, in_use, description, master_groups) values
    ('STOCK', 1, '주식', 'API', 'GENERAL', true, '보통주·우선주·리츠. 매도할 때 증권거래세가 붙어요', '{ST}'),
    ('ETF', 2, 'ETF', 'API', 'GENERAL', true, '상장지수펀드. 매도할 때 거래세가 없어요', '{EF}'),
    ('ETN', 2, 'ETN', 'API', 'GENERAL', false, '상장지수증권. 증권사가 발행한 채무증권이라 FVPL만', '{EN}'),
    ('BOND', 3, '채권', 'API', 'GENERAL', true, '장내 채권은 증권사 주문, 장외·해외 채권은 등록', '{}'),
    ('FUND', 4, '펀드', 'BOOKED', 'GENERAL', false, '수량은 좌, 가격은 1,000좌당 기준가. 환매 대금은 펀드마다 T+2~T+8', '{}'),
    ('FUTURE', 5, '선물', 'API', 'FUTOPT', false, '계약 수 × 승수. 증거금과 매일 정산', '{}'),
    ('OPTION', 5, '옵션', 'API', 'FUTOPT', false, '계약 수 × 승수. 프리미엄을 주고받아요', '{}'),
    ('ELS', 6, 'ELS·DLS', 'BOOKED', 'GENERAL', false, '청약하고 발행일에 확정. 평가가격은 증권사 제공가', '{}'),
    ('ELW', 6, 'ELW', 'API', 'GENERAL', false, '주식워런트증권. 거래소에서 주식처럼 사고팔아요', '{EW}'),
    ('GSTOCK', 7, '해외주식', 'API', 'GENERAL', false, '외화 예수금·환전·환율 평가가 함께 필요해요', '{}'),
    ('RP', 8, 'RP', 'BOOKED', 'GENERAL', false, '환매조건부채권. 약정 이율로 이자가 쌓여요', '{}'),
    ('NOTE', 8, '발행어음', 'BOOKED', 'GENERAL', false, '증권사가 발행한 어음. 약정 이율로 이자가 쌓여요', '{}'),
    ('MMF', 8, 'MMF', 'BOOKED', 'GENERAL', false, '머니마켓펀드. 법인은 다음 날 기준가로 환매해요', '{}'),
    ('BILL', 8, 'CP·전단채·CD', 'BOOKED', 'GENERAL', false, '할인해서 사고 만기에 액면을 받아요', '{}'),
    ('GOLD', 9, '금현물', 'BOOKED', 'GOLD', false, '1g 단위, 당일 결제. 금융상품이 아니라 원가 기준', '{}')
on conflict (asset_type) do nothing;

alter table instruments drop constraint instruments_asset_type_check;
alter table instruments add constraint instruments_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD'));
alter table instruments add constraint instruments_asset_type_fkey foreign key (asset_type) references asset_types (asset_type);
alter table asset_rules drop constraint asset_rules_asset_type_check;
alter table asset_rules add constraint asset_rules_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD'));
alter table company_template_maps drop constraint company_template_maps_asset_type_check;
alter table company_template_maps add constraint company_template_maps_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD'));
alter table journal_template_versions drop constraint journal_template_versions_asset_type_check;
alter table journal_template_versions add constraint journal_template_versions_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD'));
alter table trading_accounts drop constraint trading_accounts_account_type_check;
alter table trading_accounts add constraint trading_accounts_account_type_check check (account_type in ('GENERAL', 'FUTOPT', 'GOLD'));

-- 등록 종목과 시장 마스터 대조 (R-91): 구분이 같은지는 상품 유형 표의 증권그룹으로 본다(전과 같은 결과).
create or replace view instrument_master_match_v as
select i.symbol, i.name, i.market, i.asset_type,
       c.name as master_name, c.market as master_market, c.sec_group as master_group, c.listed,
       c.halted, c.liquidation, c.managed, c.warning, c.valid_from,
       case when c.symbol is null then 'MISSING'
            when not c.listed then 'DELISTED'
            when c.market <> i.market
              or c.sec_group <> all (coalesce((select t.master_groups from asset_types t where t.asset_type = i.asset_type), '{}'))
                 then 'DIFFERENT'                                                  -- v2.54: 상품 유형 표의 증권그룹
            when replace(c.name, ' ', '') <> replace(i.name, ' ', '') then 'RENAMED'
            else 'MATCH' end as status
  from instruments i left join instrument_master_current_v c using (symbol);

comment on column instruments.asset_type is '상품 유형 (사용 중인 유형만)';
comment on column trading_accounts.account_type is '계좌 유형 (GENERAL 위탁종합 / FUTOPT 선물옵션 / GOLD 금현물)';
comment on column asset_rules.asset_type is '상품 유형';
comment on column company_template_maps.asset_type is '상품 유형 조건 (비어 있으면 모두)';

-- 상품 유형과 묶음 (ERD v2.54, R-162)
comment on table asset_groups is '자산 묶음 (화면 번호의 자산 자리, 1~9)';
comment on column asset_groups.group_no is '묶음 번호';
comment on column asset_groups.name is '묶음 이름';
comment on column asset_groups.description is '설명';
comment on table asset_types is '상품 유형 (처리 규칙이 갈리는 단위, 사용 전 유형은 종목 등록 불가)';
comment on column asset_types.asset_type is '상품 유형 코드';
comment on column asset_types.group_no is '묶음 번호';
comment on column asset_types.name is '상품 유형 이름';
comment on column asset_types.order_route is '주문 경로 (API 증권사 주문 / BOOKED 거래 등록)';
comment on column asset_types.account_type is '거래 계좌 종류';
comment on column asset_types.in_use is '사용 (처리 규칙을 만든 유형)';
comment on column asset_types.description is '설명';
comment on column asset_types.master_groups is '종목 마스터 증권그룹 구분 (이 유형인 것)';

-- 사용 전 상품 유형은 종목으로 등록하지 못한다 (R-162): 처리 규칙(수량·결제·세금·분개)이 아직 없다.
create or replace function ministp_asset_type_in_use() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from asset_types where asset_type = new.asset_type and in_use) then
        raise exception '아직 사용 전인 상품 유형이에요: %. 처리 규칙을 만든 뒤 등록할 수 있어요 (R-162)', new.asset_type;
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'instruments_asset_type_in_use') then
        create trigger instruments_asset_type_in_use before insert on instruments
            for each row execute function ministp_asset_type_in_use();
    end if;
end $$;

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ORDER_ROUTE', '주문 경로', '상품 유형마다 거래가 원장에 들어오는 길 (R-162).', 'asset_types.order_route', true);

insert into common_codes (group_id, code, name, description, sort_order) values
    ('ORDER_ROUTE', 'API', '증권사 주문', '증권사 Open API로 주문하고 체결을 받아요', 1),
    ('ORDER_ROUTE', 'BOOKED', '거래 등록', '증권사 화면·지점에서 거래한 것을 원장에 등록해요 (Open API에 주문이 없는 상품)', 2),
    ('ASSET_TYPE', 'ETN', 'ETN', '상장지수증권. 묶음 2 ETF·ETN (R-162)', 4),
    ('ASSET_TYPE', 'FUND', '펀드', '공모펀드 수익증권. 묶음 4 (R-162)', 5),
    ('ASSET_TYPE', 'FUTURE', '선물', '선물옵션 계좌. 묶음 5 파생상품 (R-162)', 6),
    ('ASSET_TYPE', 'OPTION', '옵션', '선물옵션 계좌. 묶음 5 파생상품 (R-162)', 7),
    ('ASSET_TYPE', 'ELS', 'ELS·DLS', 'ELS·DLS·ELB·DLB. 묶음 6 파생결합증권 (R-162)', 8),
    ('ASSET_TYPE', 'ELW', 'ELW', '주식워런트증권. 묶음 6 파생결합증권 (R-162)', 9),
    ('ASSET_TYPE', 'GSTOCK', '해외주식', '해외주식·해외 ETF. 묶음 7 (R-162)', 10),
    ('ASSET_TYPE', 'RP', 'RP', '환매조건부채권. 묶음 8 단기금융 (R-162)', 11),
    ('ASSET_TYPE', 'NOTE', '발행어음', '묶음 8 단기금융 (R-162)', 12),
    ('ASSET_TYPE', 'MMF', 'MMF', '머니마켓펀드. 묶음 8 단기금융 (R-162)', 13),
    ('ASSET_TYPE', 'BILL', 'CP·전단채·CD', '묶음 8 단기금융 (R-162)', 14),
    ('ASSET_TYPE', 'GOLD', '금현물', 'KRX 금현물, 금현물 계좌. 묶음 9 (R-162)', 15),
    ('ACCOUNT_TYPE', 'FUTOPT', '선물옵션', '선물·옵션을 거래하는 계좌. 위탁종합과 따로 열어요 (R-162)', 2),
    ('ACCOUNT_TYPE', 'GOLD', '금현물', 'KRX 금현물을 거래하는 계좌. 위탁종합과 따로 열어요 (R-162)', 3);
