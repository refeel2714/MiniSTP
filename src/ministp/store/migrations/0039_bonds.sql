-- title: 채권 종목과 자산별 거래 규칙: 자산 유형 BOND, 채권 종목·현금흐름표, 자산별 수량 단위·결제 주기
-- erd: 2.39
-- changes-data: code_groups, common_codes
--
-- ERD v2.38 -> v2.39 (스펙 R-133·R-134 v1.99, 12/11 사용자 결정 '다음 자산은 장내 국고채, 보유 목적 FVPL·FVOCI·AC 모두').
-- 채권 원장의 첫 단계다. 종목 테이블이 자산 유형 BOND와 시장 KRX_BOND(KRX 일반채권시장)를 받고, 채권 종목
-- bond_issues(발행 조건, 버전)와 현금흐름표 bond_cashflows, 자산별 거래 규칙 asset_rules(수량 단위·가격 기준 수량·
-- 결제 주기)를 만든다. 셋 다 수정·삭제 금지다. 기존 행은 바뀌지 않고 주식·ETF의 계산은 그대로다(주식·ETF 규칙 행은
-- 지금 동작을 적은 것). 적용 직후 채권 종목은 없다.

alter table instruments drop constraint instruments_market_check;
alter table instruments add constraint instruments_market_check check (market in ('KOSPI', 'KOSDAQ', 'KRX_BOND'));
alter table instruments drop constraint instruments_asset_type_check;
alter table instruments add constraint instruments_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND'));
alter table company_template_maps drop constraint company_template_maps_asset_type_check;
alter table company_template_maps add constraint company_template_maps_asset_type_check check (asset_type in ('STOCK', 'ETF', 'BOND'));
alter table instruments add constraint instruments_bond_market_check check ((asset_type = 'BOND') = (market = 'KRX_BOND'));

-- ERD v2.39 (R-133): 자산별 거래 규칙. 수량 단위·가격 기준 수량·결제 주기를 자산 유형마다 적용시작일과 함께 둔다.
-- 원본은 코드(asset_rules.RULES)이고 이 표는 같은 값을 화면·조회용으로 싣는다(시험이 둘이 같은지 확인).
-- 행은 고치지 않는다. 규칙이 바뀌면 새 적용시작일로 행을 더하고, 매매일에 적용 중인 행으로 계산한다.
create table asset_rules (
    asset_type     text not null check (asset_type in ('STOCK', 'ETF', 'BOND')),
    effective_from date not null,
    qty_unit       integer not null check (qty_unit > 0),
    price_base     integer not null check (price_base > 0),
    settle_days    integer not null check (settle_days between 0 and 5),
    qty_name       text not null check (qty_name <> ''),
    note           text not null default '',
    created_at     timestamptz not null default now(),
    primary key (asset_type, effective_from)
);

-- ERD v2.39 (R-134): 채권 종목. 발행 조건 한 벌이 한 행이고 고치지 않는다. 잘못 넣은 조건은 사유와 함께 다음 버전을
-- 더하고 가장 나중 버전을 쓴다. 지금은 국고채 고정금리 이표채(만기 일시 상환, 물가연동 아님)만 받는다.
create table bond_issues (
    isin             text not null references instruments (symbol) check (isin ~ '^[A-Z0-9]{12}$'),
    version          integer not null check (version > 0),
    name             text not null check (name <> ''),
    bond_class       text not null check (bond_class in ('KTB')),
    issue_date       date not null,
    maturity_date    date not null,
    coupon_rate      numeric(7, 4) not null check (coupon_rate > 0 and coupon_rate < 30),
    interest_months  integer not null check (interest_months in (1, 3, 6, 12)),
    interest_type    text not null check (interest_type in ('COUPON')),
    day_count        text not null check (day_count in ('ACT_ACT')),
    inflation_linked boolean not null default false check (not inflation_linked),
    source           text not null check (source <> ''),
    reason           text not null default '',
    created_by       text not null check (created_by <> ''),
    created_at       timestamptz not null default now(),
    primary key (isin, version),
    check (maturity_date > issue_date),
    check (version = 1 or reason <> '')
);

-- ERD v2.39 (R-134): 채권 현금흐름표. 종목 버전마다 회차별 이자 기간과 액면 10,000원당 이자·원금.
-- 발행 조건에서 만든 값이고(bonds.build_cashflows), 읽을 때 조건에서 다시 만든 값과 같은지 확인한다.
create table bond_cashflows (
    isin          text not null,
    version       integer not null,
    seq           integer not null check (seq > 0),
    period_start  date not null,
    period_end    date not null,
    interest      numeric(18, 10) not null check (interest > 0),
    principal     numeric(18, 10) not null check (principal >= 0),
    primary key (isin, version, seq),
    foreign key (isin, version) references bond_issues (isin, version),
    check (period_end > period_start)
);

create trigger asset_rules_append_only before update or delete on asset_rules
    for each row execute function ministp_forbid_change();
create trigger asset_rules_no_truncate before truncate on asset_rules
    for each statement execute function ministp_forbid_change();
create trigger bond_issues_append_only before update or delete on bond_issues
    for each row execute function ministp_forbid_change();
create trigger bond_issues_no_truncate before truncate on bond_issues
    for each statement execute function ministp_forbid_change();
create trigger bond_cashflows_append_only before update or delete on bond_cashflows
    for each row execute function ministp_forbid_change();
create trigger bond_cashflows_no_truncate before truncate on bond_cashflows
    for each statement execute function ministp_forbid_change();

insert into asset_rules (asset_type, effective_from, qty_unit, price_base, settle_days, qty_name, note) values
    ('STOCK', '1900-01-01', 1, 1, 2, '주식 수', '국내 주식 현물: 1주 단위, T+2 결제 (R-11)'),
    ('ETF', '1900-01-01', 1, 1, 2, '주식 수', 'ETF: 1주 단위, T+2 결제 (R-11)'),
    ('BOND', '1900-01-01', 1000, 10000, 0, '액면', 'KRX 일반채권시장: 액면 1,000원 단위, 가격은 액면 10,000원당 원, 당일 결제 (R-133)');

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('BOND_CLASS', '채권 분류', '채권 종목의 종류 (R-134). 지금은 국고채만 받아요.', 'bond_issues.bond_class', true),
    ('BOND_INTEREST_TYPE', '채권 이자 유형', '이자를 주는 방식 (R-134).', 'bond_issues.interest_type', true),
    ('BOND_DAY_COUNT', '채권 일수 계산', '경과이자와 이자 발생의 일수 기준 (R-134).', 'bond_issues.day_count', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('MARKET', 'KRX_BOND', '일반채권시장', 'KRX 장내 채권시장. 당일 결제예요 (R-133)', 3),
    ('ASSET_TYPE', 'BOND', '채권', '수량은 액면 금액, 가격은 액면 10,000원당 원이에요. 거래세가 없어요 (R-133)', 3),
    ('BOND_CLASS', 'KTB', '국고채권', '정부가 발행한 국채. 신용손실을 0으로 봐요', 1),
    ('BOND_INTEREST_TYPE', 'COUPON', '이표채', '이자 주기마다 표면이자를 지급하고 만기에 원금을 한 번에 상환해요', 1),
    ('BOND_DAY_COUNT', 'ACT_ACT', '실제일수/실제일수', '실제 경과 일수 ÷ 그 이자 기간의 실제 일수 (국고채 관행)', 1),
    ('AUDIT_ACTION', 'BOND_ISSUE', '채권 종목 등록', '채권 종목의 발행 조건과 현금흐름표를 넣음 (조건을 바로잡으면 다음 버전)', 106);

comment on table asset_rules is '자산별 거래 규칙 (자산 유형마다 수량 단위·가격 기준 수량·결제 주기, 매매일에 적용 중인 행으로 계산)';
comment on column asset_rules.asset_type is '자산 유형 (STOCK / ETF / BOND)';
comment on column asset_rules.effective_from is '적용시작일 (매매일 기준, 1900-01-01은 처음부터)';
comment on column asset_rules.qty_unit is '수량 단위 (주식 1주, 채권 액면 1,000원)';
comment on column asset_rules.price_base is '가격 기준 수량 (주식 1주당, 채권 액면 10,000원당)';
comment on column asset_rules.settle_days is '결제 주기 (매매일 + n영업일)';
comment on column asset_rules.qty_name is '수량 이름';
comment on column asset_rules.note is '설명';
comment on column asset_rules.created_at is '기록 시각';
comment on table bond_issues is '채권 종목 (발행 조건 한 벌이 한 행, 고치지 않고 다음 버전을 더함)';
comment on column bond_issues.isin is '종목번호 (ISIN 12자리, 종목 테이블의 종목코드)';
comment on column bond_issues.version is '버전 (1부터, 가장 나중 버전을 씀)';
comment on column bond_issues.name is '종목명';
comment on column bond_issues.bond_class is '채권 분류 (KTB 국고채권)';
comment on column bond_issues.issue_date is '발행일';
comment on column bond_issues.maturity_date is '만기일';
comment on column bond_issues.coupon_rate is '표면이율 (연 %)';
comment on column bond_issues.interest_months is '이자 지급 주기 (개월)';
comment on column bond_issues.interest_type is '이자 유형 (COUPON 이표채)';
comment on column bond_issues.day_count is '일수 계산 기준 (ACT_ACT 실제일수 ÷ 이자 기간 실제일수)';
comment on column bond_issues.inflation_linked is '물가연동 여부';
comment on column bond_issues.source is '출처';
comment on column bond_issues.reason is '버전을 더한 사유 (첫 버전은 비움)';
comment on column bond_issues.created_by is '등록한 사람';
comment on column bond_issues.created_at is '기록 시각';
comment on table bond_cashflows is '채권 현금흐름표 (종목 버전의 회차별 이자 기간과 액면 10,000원당 이자·원금)';
comment on column bond_cashflows.isin is '종목번호';
comment on column bond_cashflows.version is '종목 버전';
comment on column bond_cashflows.seq is '회차';
comment on column bond_cashflows.period_start is '이자 기간 시작일 (포함)';
comment on column bond_cashflows.period_end is '이자 기간 끝일 (약정 지급일, 불포함)';
comment on column bond_cashflows.interest is '이자 (액면 10,000원당 원)';
comment on column bond_cashflows.principal is '원금 (액면 10,000원당 원, 마지막 회차만)';
comment on column instruments.market is '시장 (KOSPI / KOSDAQ / KRX_BOND 일반채권시장)';
comment on column company_template_maps.asset_type is '자산 유형 조건 (STOCK / ETF / BOND, 비어 있으면 모두)';
comment on column instruments.asset_type is '자산 유형 (STOCK / ETF / BOND)';
