-- title: 법인 자금 운용: 단기금융상품·수익증권 상품 마스터, 결제일 규칙, 기준가, 계정 넷
-- erd: 2.39
-- changes-data: accounts_chart, common_codes
--
-- ERD v2.38 -> v2.39 (스펙 R-133 v1.97, 12/11 사용자 '유동자산·수익증권 같이 착수'). 예금·CMA·RP·발행어음(원리금형,
-- 상각후원가)과 MMF·채권형 펀드(좌수형, FVPL)를 주식과 같은 계좌 원장에 넣는다. 약정서·확인서를 보고 넣는 사후처리이고
-- 넣는 순간 전표가 된다(D10). 계약과 거래는 원장 이벤트로 남고 새 프로젝션 테이블은 없다. 테이블 셋(상품, 결제일 규칙,
-- 기준가, 모두 수정·삭제 금지), 수익증권 거래번호 유일 인덱스, 계정 넷(1050 미수수익, 1140 FVPL 수익증권, 1150 FVPL
-- 수익증권 평가조정, 1200 단기금융상품), 공통코드 열여섯(이벤트 유형 여섯, 전표 유형 여덟, 예수금 변동 사유 둘)을 더한다.
-- 기존 테이블의 행은 바뀌지 않는다. 적용 직후에는 상품이 없어 동작은 전과 같다.

insert into accounts_chart (code, name, normal_side) values
    ('1050', '미수수익', 'D'), ('1140', 'FVPL 수익증권', 'D'), ('1150', 'FVPL 수익증권 평가조정', 'D'),
    ('1200', '단기금융상품', 'D');

insert into common_codes (group_id, code, name, description, sort_order) values
    ('EVENT_TYPE', 'TermPlacementEvent', '단기금융 가입', '예금·CMA·RP·발행어음 가입·추가 입금 (R-133)', 20),
    ('EVENT_TYPE', 'TermRateEvent', '약정 이율 변경', 'CMA·수시 RP의 이율이 바뀐 날, 전표 없음 (R-133)', 21),
    ('EVENT_TYPE', 'TermAccrualEvent', '이자 발생', '단기금융상품의 그날까지 이자를 미수수익으로 (R-133)', 22),
    ('EVENT_TYPE', 'TermRedemptionEvent', '단기금융 상환', '만기 상환·해지·일부 출금·이자 수령 (R-133)', 23),
    ('EVENT_TYPE', 'FundTradeEvent', '수익증권 거래', 'MMF·펀드 설정·환매 확정, 대금은 결제일에 (R-133)', 24),
    ('EVENT_TYPE', 'FundReinvestEvent', '결산 재투자', '분배금이 좌수로 늘어남 (R-133)', 25),
    ('JOURNAL_KIND', 'TERM_PLACEMENT', '단기금융 가입', '단기금융상품 원금으로 (R-133)', 19),
    ('JOURNAL_KIND', 'TERM_ACCRUAL', '이자 발생', '그날까지의 이자를 미수수익으로 (R-133)', 20),
    ('JOURNAL_KIND', 'TERM_REDEMPTION', '단기금융 상환', '원금·미수수익을 증권예치금과 선납세금으로 정리 (R-133)', 21),
    ('JOURNAL_KIND', 'FUND_SUBSCRIPTION', '수익증권 설정', '설정 확정일에 매수미지급금으로 (R-133)', 22),
    ('JOURNAL_KIND', 'FUND_REDEMPTION', '수익증권 환매', '환매 확정일에 매도미수금과 선납세금으로 (R-133)', 23),
    ('JOURNAL_KIND', 'FUND_REINVEST', '결산 재투자', '분배금이 좌수로 늘어남 (R-133)', 24),
    ('JOURNAL_KIND', 'FUND_VALUATION', '수익증권 평가', '기준가 평가손익, 계약마다 (R-133)', 25),
    ('JOURNAL_KIND', 'FUND_VALUATION_REVERSAL', '수익증권 평가 환입', '전일 수익증권 평가를 되돌림 (R-133)', 26),
    ('CASH_REASON', 'TERM_PLACEMENT', '단기금융 가입', '예금·CMA·RP·발행어음으로 나간 돈 (R-133)', 9),
    ('CASH_REASON', 'TERM_REDEMPTION', '단기금융 상환', '원금과 세후 이자가 들어온 돈 (R-133)', 10);

-- 법인 자금 운용 (ERD v2.39, R-133): 단기금융상품(예금·CMA·RP·발행어음)과 수익증권(MMF·펀드)의 상품 마스터,
-- 수익증권 결제일 규칙 이력, 기준가. 계약과 거래는 원장 이벤트(TermPlacementEvent 등)이고 프로젝션 테이블은 없다.
create table if not exists cash_products (
    product_id  text primary key check (product_id ~ '^M[0-9]{4}$'),
    family      text not null check (family in ('TERM', 'FUND')),
    kind        text not null check (kind in ('DEPOSIT', 'CMA', 'RP', 'ISSUED_NOTE', 'MMF', 'BOND_FUND', 'OTHER_FUND')),
    name        text not null check (btrim(name) <> ''),
    inst_id     text references institutions (inst_id),
    fund_code   text not null default '' check (fund_code ~ '^[A-Z0-9]{0,12}$'),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now(),
    constraint cash_products_kind_family check ((family = 'TERM') = (kind in ('DEPOSIT', 'CMA', 'RP', 'ISSUED_NOTE')))
);

create table if not exists cash_product_rules (
    product_id       text not null references cash_products (product_id),
    effective_from   date not null,
    sub_nav_days     integer not null check (sub_nav_days between 0 and 10),
    sub_settle_days  integer not null check (sub_settle_days between 0 and 10),
    red_nav_days     integer not null check (red_nav_days between 0 and 10),
    red_settle_days  integer not null check (red_settle_days between 0 and 10),
    reason           text not null check (btrim(reason) <> ''),
    set_by           text not null check (set_by <> ''),
    set_at           timestamptz not null default now(),
    primary key (product_id, effective_from),
    check (sub_nav_days <= sub_settle_days and red_nav_days <= red_settle_days)
);

create table if not exists fund_navs (
    product_id  text not null references cash_products (product_id),
    nav_date    date not null,
    nav         numeric(14, 2) not null check (nav > 0),
    source      text not null check (source in ('MANUAL', 'CSV', 'KOFIA')),
    loaded_by   text not null check (loaded_by <> ''),
    loaded_at   timestamptz not null default now(),
    primary key (product_id, nav_date)
);

-- 수익증권 거래번호는 계좌마다 한 번 (R-133). 결제 이벤트는 이 번호를 exec_id로 써요(ledger_events_settlement_key).
create unique index if not exists ledger_events_fund_trade_key on ledger_events (account_id, (payload ->> 'trade_id'))
    where event_type = 'FundTradeEvent';

do $$
declare t text;
begin
    foreach t in array array['cash_products', 'cash_product_rules', 'fund_navs'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table cash_products is '자금 운용 상품 (단기금융상품·수익증권, 상품 ID는 M + 순번 4자리, 수정·삭제 불가)';
comment on column cash_products.product_id is '상품 ID';
comment on column cash_products.family is '상품군';
comment on column cash_products.kind is '상품 유형';
comment on column cash_products.name is '상품명';
comment on column cash_products.inst_id is '기관 ID';
comment on column cash_products.fund_code is '표준코드';
comment on column cash_products.created_by is '등록자';
comment on column cash_products.created_at is '등록 시각';
comment on table cash_product_rules is '수익증권 결제일 규칙 이력 (적용시작일마다 한 행, 수정·삭제 불가)';
comment on column cash_product_rules.product_id is '상품 ID';
comment on column cash_product_rules.effective_from is '적용시작일';
comment on column cash_product_rules.sub_nav_days is '설정 기준가 영업일';
comment on column cash_product_rules.sub_settle_days is '설정 결제 영업일';
comment on column cash_product_rules.red_nav_days is '환매 기준가 영업일';
comment on column cash_product_rules.red_settle_days is '환매 지급 영업일';
comment on column cash_product_rules.reason is '사유';
comment on column cash_product_rules.set_by is '등록자';
comment on column cash_product_rules.set_at is '등록 시각';
comment on table fund_navs is '수익증권 기준가 (1,000좌당, 상품·기준일마다 한 행, 수정·삭제 불가)';
comment on column fund_navs.product_id is '상품 ID';
comment on column fund_navs.nav_date is '기준일';
comment on column fund_navs.nav is '기준가';
comment on column fund_navs.source is '출처';
comment on column fund_navs.loaded_by is '등록자';
comment on column fund_navs.loaded_at is '등록 시각';
