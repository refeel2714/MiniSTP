-- MiniSTP ledger schema (spec 03).
-- ERD version: 2.59  (bump on every schema change, then run scripts/gen_erd.py) Append-only tables are enforced in the DB,
-- not just in application code.

create table if not exists accounts_chart (
    code        text primary key check (code ~ '^[1-5][0-9]{3}$'),   -- 채번 규칙 (스펙 D4): 대분류, 중분류, 순번, 세목
    name        text not null,
    normal_side char(1) not null check (normal_side in ('D', 'C')),
    in_use      boolean not null default true,             -- v2.13: 사용 중지한 계정은 지난 전표만 가리킴
    parent_code text references accounts_chart (code),     -- v2.46: 세목의 상위 계정 (기본 계정은 빈칸, R-153)
    constraint accounts_chart_parent_check check (
        parent_code is null or (left(code, 3) = left(parent_code, 3) and right(code, 1) <> '0' and right(parent_code, 1) = '0'))
);

-- v2.0 다계좌 (스펙 D7): 법인 -> 위탁계좌 (v2.14: 고객이 법인으로). 계좌번호와 인증키는 DB에 넣지 않는다.
create table if not exists companies (
    company_id  text primary key check (company_id ~ '^C[0-9]{4}$'),
    alias       text not null,
    created_at  timestamptz not null default now()
);

create table if not exists trading_accounts (
    account_id     text primary key check (account_id ~ '^A[0-9]{4}$'),
    company_id     text references companies (company_id),
    alias          text not null,
    broker         text not null check (broker in ('KIS')),
    env            text not null check (env in ('PAPER', 'LIVE')),
    account_type   text not null check (account_type in ('GENERAL', 'FUTOPT', 'GOLD')),   -- v2.54: 선물옵션·금현물 계좌 (R-162)
    credential_ref text not null,
    opened_on      date not null,
    created_at     timestamptz not null default now(),
    constraint trading_accounts_credential_key unique (broker, env, credential_ref)
);

create table if not exists account_status_history (
    id             bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    status         text not null check (status in ('OPEN', 'SUSPENDED', 'CLOSED')),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);

-- v2.14: 법인의 ERP 회사코드. 바꿀 때는 새 행을 더하고, 날짜마다 그날 적용되는 코드를 쓴다.
create table if not exists company_erp_codes (
    id               bigserial primary key,
    company_id       text not null references companies (company_id),
    erp_company_code text not null check (erp_company_code ~ '^[A-Za-z0-9_-]{1,20}$'),
    effective_from   date not null,
    reason           text,
    created_at       timestamptz not null default now()
);
create index if not exists company_erp_codes_company_idx on company_erp_codes (company_id, effective_from);

-- v2.15: 법인 정보(법인명·사업자등록번호·결산월). 법인 테이블은 별칭만 두고 추가 전용이라, 바뀌는 정보는 여기에 새 행으로 쌓는다.
create table if not exists company_profiles (
    id               bigserial primary key,
    company_id       text not null references companies (company_id),
    legal_name       text not null check (length(btrim(legal_name)) between 1 and 100),
    biz_reg_no       text check (biz_reg_no ~ '^[0-9]{10}$'),
    fiscal_end_month smallint not null default 12 check (fiscal_end_month between 1 and 12),
    effective_from   date not null,
    reason           text,
    created_at       timestamptz not null default now()
);
create index if not exists company_profiles_company_idx on company_profiles (company_id, effective_from);

-- 원장은 하나, 순번도 하나. 모든 이벤트와 그 파생 행은 계좌 하나에 속한다 (account_id).
create table if not exists ledger_events (
    seq         bigint primary key check (seq > 0),
    event_type  text not null,
    payload     jsonb not null,
    recorded_at timestamptz not null default now(),
    account_id  text not null references trading_accounts (account_id),
    constraint ledger_events_seq_account_key unique (seq, account_id)
);
create index if not exists ledger_events_account_idx on ledger_events (account_id, seq);
-- v2.5: 대체 번호 하나에 보낸 쪽 이벤트 하나, 받은 쪽 이벤트 하나 (R-65).
create unique index if not exists ledger_events_transfer_key on ledger_events ((payload ->> 'transfer_id'), event_type)
    where event_type in ('TransferOutEvent', 'TransferInEvent');
-- v2.6: 조정 번호 하나에 조정 이벤트 하나, 취소 이벤트 하나 (R-66).
create unique index if not exists ledger_events_adjustment_key on ledger_events ((payload ->> 'adjustment_id'), event_type)
    where event_type in ('AdjustmentEvent', 'AdjustmentCancelEvent');
-- 수량이 바뀌는 권리(ERD v2.28, R-126)는 계좌마다 한 번만 반영한다.
create unique index if not exists ledger_events_share_change_key on ledger_events (account_id, (payload ->> 'action_id'))
    where event_type = 'ShareChangeEvent';
-- 장부 간 자금 대체(ERD v2.30, R-120 v1.85): 대체 번호 하나에 이벤트 하나.
create unique index if not exists ledger_events_book_cash_move_key on ledger_events ((payload ->> 'move_id'))
    where event_type = 'BookCashMoveEvent';

-- 결제와 배당 이벤트는 계좌마다 한 번 (ERD v2.37, R-04 v1.94): 체결 하나에 결제 하나, 권리 하나에 인식·입금·취소 하나씩.
create unique index if not exists ledger_events_settlement_key on ledger_events (account_id, (payload ->> 'exec_id'))
    where event_type = 'SettlementEvent';
create unique index if not exists ledger_events_dividend_key on ledger_events (account_id, (payload ->> 'action_id'), event_type)
    where event_type in ('DividendAccrualEvent', 'DividendPaymentEvent', 'DividendCancelEvent');

create table if not exists journal_entries (
    entry_id          bigserial primary key,
    event_seq         bigint not null,
    date              date not null,
    kind              text not null,
    source_id         text not null,
    reverses_entry_id bigint references journal_entries (entry_id),
    account_id        text not null,
    constraint journal_entries_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);

create table if not exists journal_lines (
    line_id      bigserial primary key,
    entry_id     bigint not null references journal_entries (entry_id),
    account_code text not null references accounts_chart (code),
    debit        bigint not null default 0 check (debit >= 0),
    credit       bigint not null default 0 check (credit >= 0),
    check ((debit = 0) <> (credit = 0))
);

create table if not exists position_ledger (
    id           bigserial primary key,
    event_seq    bigint not null,
    trade_date   date not null,
    symbol       text not null,
    exec_id      text not null,
    qty_delta    bigint not null,
    cost_delta   bigint not null,
    realized_pnl bigint,
    account_id   text not null,
    constraint position_ledger_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    constraint position_ledger_account_exec_key unique (account_id, exec_id)
);

create table if not exists cash_ledger (
    id        bigserial primary key,
    event_seq  bigint not null,
    date       date not null,
    reason     text not null,
    amount     bigint not null,
    ref_id     text not null,
    account_id text not null,
    constraint cash_ledger_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);

-- v2.2 일 마감 (스펙 D6, R-77~79): 마감 이벤트(DayClosedEvent)마다 한 행. 그날의 확정 기준가를 함께 남긴다.
-- 마감일과 그 이전 날짜로는 전표와 예수금 행이 더 들어가지 않는다 (아래 ministp_forbid_closed_day).
create table if not exists day_closes (
    account_id   text not null,
    date         date not null,
    event_seq    bigint not null,
    net_assets   bigint not null,
    units        bigint not null check (units >= 0),
    nav_per_1000 numeric(18, 2) not null,
    closed_at    timestamptz not null default now(),
    primary key (account_id, date),
    constraint day_closes_event_key unique (event_seq),
    constraint day_closes_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);

-- v2.3 감사 로그: 누가, 언제, 어디로, 무엇을 했고 어떻게 끝났는지. 거부된 요청도 한 줄이 남는다.
-- 번호, 시각, 앞 행의 해시와 자기 해시는 DB가 채운다 (아래 ministp_audit_chain). 인증키와 계좌번호는 넣지 않는다.
create table if not exists audit_log (
    id         bigint primary key check (id > 0),
    at         timestamptz not null,
    channel    text not null check (channel in ('CLI', 'UI', 'SYSTEM')),
    actor      text not null check (actor <> ''),
    action     text not null check (action <> ''),
    outcome    text not null check (outcome in ('DONE', 'REFUSED', 'FAILED')),
    account_id text references trading_accounts (account_id),
    target     text,
    detail     jsonb not null default '{}',
    message    text,
    prev_hash  text not null,
    hash       text not null,
    constraint audit_log_hash_key unique (hash)
);
create index if not exists audit_log_account_idx on audit_log (account_id, id);

-- Operations (Phase 2): instruments, orders, broker snapshots, reconciliation.
-- ERD v2.54 (R-162, 12/17 사용자 확정): 상품 유형과 묶음. 증권 계좌가 담을 수 있는 자산 전부를 아홉 묶음으로 나눈다.
-- 묶음 번호는 화면 번호의 자산 자리(C)와 같다. 원본은 코드(asset_catalog.GROUPS·TYPES)이고 이 표들은 같은 값을 싣는다.
-- 처리 규칙을 만든 유형만 사용(in_use)이고, 사용 전 유형은 종목으로 등록할 수 없다(트리거 ministp_asset_type_in_use).
-- 유형을 구현하면 마이그레이션이 사용으로 바꾼다.
create table if not exists asset_groups (
    group_no    smallint primary key check (group_no between 1 and 9),
    name        text not null check (name <> ''),
    description text not null default ''
);

create table if not exists asset_types (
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
    ('STOCK', 1, '주식', 'API', 'GENERAL', true, '보통주·우선주·리츠. 매도할 때 증권거래세가 붙어요', '{ST,RT,MF,SC,IF}'),
    ('ETF', 2, 'ETF', 'API', 'GENERAL', true, '상장지수펀드. 매도할 때 거래세가 없어요', '{EF}'),
    ('ETN', 2, 'ETN', 'API', 'GENERAL', true, '상장지수증권. 증권사가 발행한 채무증권이라 FVPL만', '{EN}'),
    ('BOND', 3, '채권', 'API', 'GENERAL', true, '장내 채권은 증권사 주문, 장외·해외 채권은 등록', '{}'),
    ('FUND', 4, '펀드', 'BOOKED', 'GENERAL', false, '수량은 좌, 가격은 1,000좌당 기준가. 환매 대금은 펀드마다 T+2~T+8', '{}'),
    ('FUTURE', 5, '선물', 'API', 'FUTOPT', false, '계약 수 × 승수. 증거금과 매일 정산', '{}'),
    ('OPTION', 5, '옵션', 'API', 'FUTOPT', false, '계약 수 × 승수. 프리미엄을 주고받아요', '{}'),
    ('ELS', 6, 'ELS·DLS', 'BOOKED', 'GENERAL', false, '청약하고 발행일에 확정. 평가가격은 증권사 제공가', '{}'),
    ('ELW', 6, 'ELW', 'API', 'GENERAL', false, '주식워런트증권. 거래소에서 주식처럼 사고팔아요', '{EW}'),
    ('GSTOCK', 7, '해외주식', 'API', 'GENERAL', false, '외화 예수금·환전·환율 평가가 함께 필요해요', '{}'),
    ('RP', 8, 'RP', 'BOOKED', 'GENERAL', true, '환매조건부채권. 약정 이율로 이자가 쌓여요', '{}'),
    ('NOTE', 8, '발행어음', 'BOOKED', 'GENERAL', true, '증권사가 발행한 어음. 약정 이율로 이자가 쌓여요', '{}'),
    ('MMF', 8, 'MMF', 'BOOKED', 'GENERAL', true, '머니마켓펀드. 좌수와 1,000좌당 기준가로 평가해요(R-167)', '{}'),
    ('BILL', 8, 'CP·전단채·CD', 'BOOKED', 'GENERAL', true, '할인해서 사고 만기에 액면을 받아요', '{}'),
    ('GOLD', 9, '금현물', 'BOOKED', 'GOLD', false, '1g 단위, 당일 결제. 금융상품이 아니라 원가 기준', '{}')
on conflict (asset_type) do nothing;

create table if not exists instruments (
    symbol     text primary key,
    name       text not null,
    market     text not null check (market in ('KOSPI', 'KOSDAQ', 'KRX_BOND')),      -- v2.39: KRX 일반채권시장
    asset_type text not null references asset_types (asset_type)                    -- v2.54: 상품 유형 표 (R-162)
               check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD')),
    constraint instruments_bond_market_check check ((asset_type = 'BOND') = (market = 'KRX_BOND'))
);

-- ERD v2.39 (R-133): 자산별 거래 규칙. 수량 단위·가격 기준 수량·결제 주기를 자산 유형마다 적용시작일과 함께 둔다.
-- 원본은 코드(asset_rules.RULES)이고 이 표는 같은 값을 화면·조회용으로 싣는다(시험이 둘이 같은지 확인).
-- 행은 고치지 않는다. 규칙이 바뀌면 새 적용시작일로 행을 더하고, 매매일에 적용 중인 행으로 계산한다.
create table if not exists asset_rules (
    asset_type     text not null check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD')),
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
create table if not exists bond_issues (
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
create table if not exists bond_cashflows (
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

insert into asset_rules (asset_type, effective_from, qty_unit, price_base, settle_days, qty_name, note) values
    ('STOCK', '1900-01-01', 1, 1, 2, '주식 수', '국내 주식 현물: 1주 단위, T+2 결제 (R-11)'),
    ('ETF', '1900-01-01', 1, 1, 2, '주식 수', 'ETF: 1주 단위, T+2 결제 (R-11)'),
    ('ETN', '1900-01-01', 1, 1, 2, '주식 수', 'ETN: 1주 단위, T+2 결제 (R-163)'),
    ('BOND', '1900-01-01', 1000, 10000, 0, '액면', 'KRX 일반채권시장: 액면 1,000원 단위, 가격은 액면 10,000원당 원, 당일 결제 (R-133)')
on conflict (asset_type, effective_from) do nothing;

-- ERD v2.40 (R-135~R-138): 채권 보유 원장. 채권 이벤트(체결·이자 발생·이자 지급·만기 상환)마다 한 줄이고 고치지 않는다.
-- 주식의 position_ledger와 따로 둔다: 수량이 주식 수가 아니라 액면 금액이고, 장부금액(경과이자 제외) 말고도 미수수익이
-- 함께 움직이기 때문이다. 합계가 보유다(bond_positions_v). 원장을 재생한 값과 같은지 무결성 점검이 확인한다.
create table if not exists bond_position_ledger (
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
create index if not exists bond_position_ledger_account_idx on bond_position_ledger (account_id, symbol, id);

-- 권리 원장 (ERD v2.4, R-57~59). 종목에 생긴 현금배당을 한 번 등록하면 모든 계좌의 daily가 읽는다.
-- 행은 고치지 않는다. 잘못 넣었거나 취소된 권리는 취소 행(action_type = 'CANCEL')을 더해 무효로 한다.
-- ERD v2.28 (R-126): 돈이 오가지 않고 수량만 바뀌는 권리 둘을 더한다. SPLIT(액면분할·병합)은 효력일(pay_date)에
-- 가진 주식 shares_from주가 shares_to주가 되고, BONUS(무상증자·주식배당)는 기준일(record_date)에 결제된 보유
-- shares_from주마다 shares_to주를 신주 상장일(pay_date)에 더 받는다. 한 주에 못 미치는 끝수는 버린다.
create table if not exists corporate_actions (
    action_id        bigserial primary key,
    symbol           text not null references instruments (symbol),
    action_type      text not null,
    record_date      date,
    pay_date         date,
    amount_per_share numeric(18,2) check (amount_per_share > 0),
    cancels_id       bigint references corporate_actions (action_id),
    note             text,
    registered_at    timestamptz not null default now(),
    shares_from      numeric(18,8) check (shares_from > 0),
    shares_to        numeric(18,8) check (shares_to > 0),
    constraint corporate_actions_cancel_key unique (cancels_id),
    constraint corporate_actions_action_type_check check (action_type in ('CASH_DIVIDEND', 'SPLIT', 'BONUS', 'CANCEL')),
    constraint corporate_actions_dividend_check check ((action_type = 'CASH_DIVIDEND')
        = (record_date is not null and pay_date is not null and amount_per_share is not null and cancels_id is null)),
    constraint corporate_actions_cancel_check check ((action_type = 'CANCEL') = (cancels_id is not null)),
    constraint corporate_actions_dates_check check (pay_date >= record_date),
    constraint corporate_actions_shares_check check ((action_type in ('SPLIT', 'BONUS'))
        = (shares_from is not null and shares_to is not null) and (shares_from is null) = (shares_to is null)),
    constraint corporate_actions_split_check check (action_type <> 'SPLIT'
        or (pay_date is not null and record_date is null and shares_from <> shares_to)),
    constraint corporate_actions_bonus_check check (action_type <> 'BONUS'
        or (pay_date is not null and record_date is not null))
);
create index if not exists corporate_actions_symbol_idx on corporate_actions (symbol, record_date);

-- 종목 마스터 이력 (ERD v2.7, R-94~95). 시장 전 종목의 속성(가격 제외)이 바뀐 날에만 한 행이 들어간다.
-- 적재(master load) 한 번에 master_loads 한 행. 등록 종목(instruments)과는 FK로 묶지 않고 대조 뷰가 맞춰 본다.
create table if not exists master_loads (
    load_id       bigserial primary key,
    base_date     date not null,
    fetched_at    timestamptz not null,
    kospi_sha256  text not null check (kospi_sha256 ~ '^[0-9a-f]{64}$'),
    kosdaq_sha256 text not null check (kosdaq_sha256 ~ '^[0-9a-f]{64}$'),
    rows_total    integer not null check (rows_total >= 0),
    rows_new      integer not null check (rows_new >= 0),
    rows_changed  integer not null check (rows_changed >= 0),
    rows_delisted integer not null check (rows_delisted >= 0),
    loaded_at     timestamptz not null default now(),
    constraint master_loads_base_date_key unique (base_date),
    constraint master_loads_files_key unique (kospi_sha256, kosdaq_sha256)
);

-- 2. 종목 마스터 이력: 속성이 바뀐 날에만 한 행 (가격은 담지 않는다) ------------------------------
create table if not exists instrument_master (
    master_id       bigserial primary key,
    symbol          text not null,
    valid_from      date not null,
    load_id         bigint not null references master_loads (load_id),
    listed          boolean not null,
    isin            text not null check (isin ~ '^[A-Z0-9]{12}$'),
    name            text not null check (name <> ''),
    market          text not null check (market in ('KOSPI', 'KOSDAQ')),
    sec_group       text not null check (sec_group ~ '^[A-Z]{2}$'),
    lot             integer not null check (lot >= 0),
    par_value       bigint not null check (par_value >= 0),
    listed_on       date,
    listed_shares_k bigint not null check (listed_shares_k >= 0),
    preferred       text not null,
    spac            boolean not null,
    halted          boolean not null,
    liquidation     boolean not null,
    managed         boolean not null,
    warning         text not null,
    constraint instrument_master_symbol_key unique (symbol, valid_from)
);
create index if not exists instrument_master_load_idx on instrument_master (load_id);

-- v2.17: 적재마다 종목별 전일 거래량 (속성 이력과 달리 매일 바뀌어서 따로 둔다, 투자 지침의 거래량 비율, R-107)
create table if not exists master_volumes (
    load_id     bigint not null references master_loads (load_id),
    symbol      text not null,
    prev_volume bigint not null check (prev_volume >= 0),
    primary key (load_id, symbol),
    -- v2.34: 매일 바뀌는 값 넷 (이 버전 전의 적재는 비어 있음)
    base_price    bigint check (base_price >= 0),
    market_cap_e8 bigint check (market_cap_e8 >= 0),
    lock_code     text,
    margin_rate   integer check (margin_rate >= 0)
);

-- v2.34 종목 마스터 상세 이력 (R-94, 12/4 사용자): KIS 마스터 파일의 나머지 항목. instrument_master처럼 값이 바뀐 날에만 한 행.
create table if not exists instrument_master_details (
    detail_id           bigserial primary key,
    symbol              text not null,
    valid_from          date not null,
    load_id             bigint not null references master_loads (load_id),
    cap_size            text,
    sector_l            text,
    sector_m            text,
    sector_s            text,
    manufacturing       boolean,
    venture             boolean,
    k200_sector         text,
    etp                 text,
    group_company       text,
    kospi_member        boolean,
    kospi100            boolean,
    kospi50             boolean,
    kosdaq150           boolean,
    krx                 boolean,
    krx100              boolean,
    krx300              boolean,
    governance          boolean,
    sri                 boolean,
    krx_auto            boolean,
    krx_semi            boolean,
    krx_bio             boolean,
    krx_bank            boolean,
    krx_energy          boolean,
    krx_steel           boolean,
    krx_media           boolean,
    krx_construction    boolean,
    krx_securities      boolean,
    krx_ship            boolean,
    krx_insurance       boolean,
    krx_transport       boolean,
    low_liquidity       boolean,
    short_overheat      text,
    warning_notice      boolean,
    unfaithful          boolean,
    caution_alert       boolean,
    short_sell_overheat boolean,
    abnormal_surge      boolean,
    backdoor            boolean,
    elw_issuer          boolean,
    odd_lot             bigint,
    credit_ok           boolean,
    credit_days         bigint,
    credit_limit_over   boolean,
    collateral_loan     boolean,
    stock_lending       boolean,
    par_change          text,
    capital_change      text,
    capital             numeric(21, 0),
    ipo_price           bigint,
    fiscal_month        text,
    fin_base            text,
    sales               bigint,
    op_profit           bigint,
    ord_profit          bigint,
    net_income          bigint,
    roe                 numeric,
    constraint instrument_master_details_symbol_key unique (symbol, valid_from)
);
create index if not exists instrument_master_details_load_idx on instrument_master_details (load_id);

-- v2.47 ETF 구성종목 (R-154): 받은 응답 파일 하나(ETF × 기준일 × 출처)가 적재 한 행. KIS는 비중 상위 30개 + 남은 비중 '기타' 한 줄,
-- KRX [13108] PDF 엑셀은 전체 구성. 같은 날 KRX가 있으면 KRX를 쓴다(etf_pdf_current_v). 둘 다 수정·삭제 금지.
create table if not exists etf_pdf_loads (
    load_id         bigserial primary key,
    etf_symbol      text not null,
    base_date       date not null,
    source          text not null check (source in ('KIS', 'KRX')),
    file_sha256     text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
    fetched_at      timestamptz,
    reported_count  integer check (reported_count >= 0),
    nav             numeric,
    cu_units        numeric check (cu_units > 0),
    loaded_by       text not null,
    loaded_at       timestamptz not null default now(),
    constraint etf_pdf_loads_file_key unique (etf_symbol, base_date, source, file_sha256)
);
create table if not exists etf_pdf_items (
    load_id    bigint not null references etf_pdf_loads (load_id),
    line_no    integer not null check (line_no >= 1),
    comp_code  text,
    comp_name  text not null,
    shares     numeric,
    value      numeric,
    weight     numeric,
    is_other   boolean not null default false,
    primary key (load_id, line_no),
    constraint etf_pdf_items_other_check check (not is_other or comp_code is null)
);
create or replace view etf_pdf_current_v as
select distinct on (etf_symbol, base_date) load_id, etf_symbol, base_date, source, reported_count, nav, cu_units, loaded_at
  from etf_pdf_loads
 order by etf_symbol, base_date, (source = 'KRX') desc, loaded_at desc, load_id desc;

-- v2.23 기관 마스터 (R-113, R-114): 우리 법인·증권사·은행·발행사·운용사·평가사를 기관 하나의 표에 두고, 역할과 식별자는 이력으로.
create table if not exists institutions (
    inst_id    text primary key check (inst_id ~ '^[FBPX][A-Z][0-9]{5}$'),
    inst_type  text not null check (inst_type in ('FIN', 'BIZ', 'PUB', 'FOREIGN')),
    inst_class text not null check (inst_class in ('FS', 'FB', 'FA', 'FI', 'FC', 'FE', 'BA', 'BB', 'BC', 'BD', 'BE', 'BF', 'BG', 'BH', 'BI', 'BJ', 'BK', 'BL', 'BM', 'BN', 'BO', 'BP', 'BQ', 'BR', 'BS', 'BZ', 'PX', 'PD', 'PB', 'PG', 'XF', 'XB')),
    created_at timestamptz not null default now(),
    constraint institutions_class_check check (left(inst_class, 1) = case inst_type when 'FIN' then 'F'
        when 'BIZ' then 'B' when 'PUB' then 'P' else 'X' end),
    constraint institutions_prefix_check check (left(inst_id, 2) = inst_class)
);

-- ERD v2.56 (R-164): 단기금융. RP·발행어음·CP·전단채·CD는 종목이 아니라 계약이다. 상품(증권사가 파는 상품 하나)을 한 번
-- 등록하고, 계약은 원장 이벤트(TermPlacementEvent 등, 계약번호 holding_id)로 남는다. 보유 원장은 이벤트마다 계약별 한 줄이고
-- 합계가 보유다(term_holdings_v). 원장을 재생한 값과 같은지 무결성 점검이 확인한다.
create table if not exists term_products (
    product_id  text primary key check (product_id ~ '^M[0-9]{4}$'),
    asset_type  text not null references asset_types (asset_type) check (asset_type in ('RP', 'NOTE', 'MMF', 'BILL')),
    name        text not null check (btrim(name) <> ''),
    inst_id     text references institutions (inst_id),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table if not exists term_position_ledger (
    id              bigserial primary key,
    event_seq       bigint not null,
    account_id      text not null,
    date            date not null,
    holding_id      text not null check (holding_id <> ''),
    kind            text not null check (kind in ('PLACE', 'RATE', 'ACCRUAL', 'REDEEM', 'PRICE')),
    principal_delta bigint not null,
    accrued_delta   bigint not null,
    interest        bigint not null default 0,
    tax             bigint not null default 0 check (tax >= 0),
    units_delta     bigint not null default 0,     -- v2.59 (R-167): MMF 좌수
    valuation_delta bigint not null default 0,     -- v2.59 (R-167): MMF 평가조정 (1210)
    constraint term_position_ledger_event_account_fkey
        foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    unique (event_seq, holding_id),
    check (kind in ('PLACE', 'REDEEM') or principal_delta = 0),
    check (kind <> 'RATE' or (accrued_delta = 0 and interest = 0 and tax = 0)),
    constraint term_position_ledger_price_check check (
        kind <> 'PRICE' or (principal_delta = 0 and accrued_delta = 0 and units_delta = 0 and interest = 0 and tax = 0)),
    constraint term_position_ledger_units_check check (kind in ('PLACE', 'REDEEM') or units_delta = 0)
);
create index if not exists term_position_ledger_account_idx on term_position_ledger (account_id, holding_id, id);

-- ERD v2.59 (R-167): 증권사 자산현황 맞춰 보기. 한 번 맞춰 볼 때마다(계좌·기준일·회차) 자산 묶음마다 한 줄. 원장 금액은
-- 그때 원장이 가진 값이고, 맞춰 보지 않는 묶음(주식·채권·예수금은 다른 대사가 맞춰요)은 비어 있다.
create table if not exists asset_recons (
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
create index if not exists asset_recons_account_idx on asset_recons (account_id, base_date, round_no);


create table if not exists institution_profiles (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    name           text not null check (length(btrim(name)) between 1 and 100),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index if not exists institution_profiles_inst_idx on institution_profiles (inst_id, effective_from);

create table if not exists institution_roles (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    role           text not null check (role in ('OWN', 'ISSUER', 'ASSET_MANAGER', 'BROKER', 'BANK', 'VALUATION',
                                                 'RATING', 'COUNTERPARTY')),
    active         boolean not null,
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index if not exists institution_roles_inst_idx on institution_roles (inst_id, role, effective_from);

create table if not exists institution_loads (
    load_id    bigserial primary key,
    source     text not null check (source in ('DART', 'FSC')),
    as_of      date not null,
    fetched_at timestamptz not null,
    sha256     text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    file_rows  integer not null check (file_rows >= 0),
    created_at timestamptz not null default now()
);

create table if not exists institution_load_items (
    load_id  bigint not null references institution_loads (load_id),
    item_no  integer not null check (item_no > 0),
    kind     text not null check (kind in ('NEW', 'CHANGE', 'UNMATCHED')),
    inst_id  text references institutions (inst_id),
    subject  text not null,
    field    text not null,
    before   text,
    after    text,
    note     text,
    payload  jsonb not null,
    primary key (load_id, item_no)
);

create table if not exists institution_load_ends (
    load_id  bigint primary key references institution_loads (load_id),
    outcome  text not null check (outcome in ('APPLIED', 'DISCARDED')),
    reason   text,
    ended_by text not null,
    ended_at timestamptz not null default now()
);

create table if not exists institution_ids (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    scheme         text not null check (scheme in ('CRNO', 'BZNO', 'DART', 'FSS', 'BANK_CODE', 'LEI', 'BROKER_CODE')),
    value          text not null check (value ~ '^[A-Z0-9]{1,20}$'),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index if not exists institution_ids_inst_idx on institution_ids (inst_id, scheme, effective_from);
create index if not exists institution_ids_value_idx on institution_ids (scheme, value);

create table if not exists institution_listings (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    market         text not null check (market in ('KOSPI', 'KOSDAQ', 'KONEX')),
    stock_code     text not null check (stock_code ~ '^[0-9A-Z]{6}$'),
    event          text not null check (event in ('LISTED', 'TRANSFER', 'DELISTED')),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    constraint institution_listings_load_check check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index if not exists institution_listings_inst_idx on institution_listings (inst_id, effective_from);
create index if not exists institution_listings_code_idx on institution_listings (stock_code);

create table if not exists institution_industries (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    ksic_code      text not null check (ksic_code ~ '^[A-Z]?[0-9]{2,5}$'),
    industry_name  text check (length(btrim(industry_name)) between 1 and 100),
    business_type  text check (length(btrim(business_type)) between 1 and 100),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    constraint institution_industries_load_check check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index if not exists institution_industries_inst_idx on institution_industries (inst_id, effective_from);

create table if not exists instrument_issuers (
    id             bigserial primary key,
    symbol         text not null references instruments (symbol),
    inst_id        text not null references institutions (inst_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index if not exists instrument_issuers_symbol_idx on instrument_issuers (symbol, effective_from);

create table if not exists company_institutions (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    inst_id        text not null references institutions (inst_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index if not exists company_institutions_company_idx on company_institutions (company_id, effective_from);

-- R-40: the order intent is stored before it is sent, the broker's answer after.
create table if not exists oms_orders (
    client_id   text primary key,
    trade_date  date not null,
    symbol      text not null references instruments (symbol),
    side        text not null check (side in ('BUY', 'SELL')),
    qty         bigint not null check (qty > 0),
    limit_price bigint,
    created_at  timestamptz not null default now(),
    account_id  text not null references trading_accounts (account_id)
);

create table if not exists oms_order_acks (
    client_id  text primary key references oms_orders (client_id),
    outcome    text not null check (outcome in ('ACCEPTED', 'REJECTED')),
    order_no   text,
    org_no     text,
    detail     text,
    created_at timestamptz not null default now(),
    check ((outcome = 'ACCEPTED') = (order_no is not null))
);
-- v1.1: broker order numbers restart every business day, so they are unique only
-- within a day (client_id, which carries the date, is the key). Drops the v1.0 constraint.
alter table oms_order_acks drop constraint if exists oms_order_acks_order_no_key;
create index if not exists oms_order_acks_order_no_idx on oms_order_acks (order_no);

-- R-70: broker answers are stored as received, before comparing.
create table if not exists broker_snapshots (
    snapshot_id bigserial primary key,
    date        date not null,
    kind        text not null,
    payload     jsonb not null,
    taken_at    timestamptz not null default now(),
    account_id  text not null references trading_accounts (account_id),
    constraint broker_snapshots_id_account_key unique (snapshot_id, account_id)
);

-- R-72~73: one row per item per run; a later judgement is a new row (supersedes_id).
create table if not exists recon_results (
    id             bigserial primary key,
    run_id         bigint not null,
    date           date not null,
    item           text not null,
    key            text not null,
    internal_value bigint not null,
    broker_value   bigint not null,
    diff           bigint not null,
    status         text not null check (status in ('MATCH', 'BREAK', 'RESOLVED')),
    cause_code     text,
    note           text,
    supersedes_id  bigint references recon_results (id),
    created_at     timestamptz not null default now(),
    account_id     text not null,
    constraint recon_results_run_account_fkey
        foreign key (run_id, account_id) references broker_snapshots (snapshot_id, account_id)
);

-- 주문 결재 (ERD v2.8, 스펙 D9, R-99~101): 사용자, 결재 권한 이력, 주문 요청(주문일 + 요청 번호)과 줄,
-- 결재 이력(요청 단위), 전송 이력(줄 단위). 모두 추가만 한다.
create table if not exists app_users (
    user_id    text primary key check (user_id ~ '^[^[:space:]]+$'),
    name       text not null check (name <> ''),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now()
);

create table if not exists user_rights (
    right_row_id    bigserial primary key,
    user_id         text not null references app_users (user_id),
    account_id      text references trading_accounts (account_id),
    right_code      text not null check (right_code in ('ORDER_WRITE', 'ORDER_APPROVE', 'RIGHTS_ADMIN', 'AI_ADMIN', 'SYS_ADMIN',
                                                    'DEV_REQUEST', 'DEV_IT', 'DEV_RELEASE')),
    granted         boolean not null,
    max_order_value bigint check (max_order_value > 0),
    self_approve    boolean not null default false,
    effective_from  date not null,
    granted_by      text not null check (granted_by <> ''),
    reason          text,
    created_at      timestamptz not null default now(),
    check (granted or (max_order_value is null and not self_approve)),
    check (right_code = 'ORDER_APPROVE' or (max_order_value is null and not self_approve))
);
create index if not exists user_rights_user_idx on user_rights (user_id, right_code);

-- v2.48: 사용자 마스터와 화면 권한 (R-155)·로그인 (R-156). 사용자 정보 이력, 권한 그룹과 그 이력, 그룹별 화면 권한, 사용자 그룹 배정.
-- 모두 추가만 한다. 사용자 그룹 배정이 한 행이라도 생기면 그때부터 화면 권한을 검사한다.
-- 사용자 정보 이력: 이름·부서·상태를 적용시작일과 함께 쌓는다. 행이 없으면 app_users의 이름, 상태 사용.
create table if not exists app_user_profiles (
    row_id         bigserial primary key,
    user_id        text not null references app_users (user_id),
    name           text not null check (length(btrim(name)) between 1 and 30),
    dept           text check (dept is null or length(btrim(dept)) between 1 and 30),
    status         text not null check (status in ('ACTIVE', 'LOCKED', 'RETIRED')),
    effective_from date not null,
    changed_by     text not null check (changed_by <> ''),
    reason         text,
    created_at     timestamptz not null default now()
);
create index if not exists app_user_profiles_user_idx on app_user_profiles (user_id, effective_from);

-- 권한 그룹: ID는 P + 2자리 순번. 이름·설명·사용 여부는 버전 행으로 쌓는다.
create table if not exists screen_roles (
    role_id    text primary key check (role_id ~ '^P[0-9]{2}$'),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now()
);

create table if not exists screen_role_versions (
    row_id      bigserial primary key,
    role_id     text not null references screen_roles (role_id),
    name        text not null check (length(btrim(name)) between 1 and 30),
    description text check (description is null or length(btrim(description)) between 1 and 200),
    in_use      boolean not null,
    changed_by  text not null check (changed_by <> ''),
    reason      text,
    created_at  timestamptz not null default now()
);
create index if not exists screen_role_versions_role_idx on screen_role_versions (role_id, row_id);

-- 그룹별 화면 권한 이력: 그룹 × 대표 화면마다 마지막 행이 지금 권한. 딸린 화면은 대표 화면을 따른다(프로그램).
create table if not exists role_screens (
    row_id     bigserial primary key,
    role_id    text not null references screen_roles (role_id),
    screen_id  text not null check (screen_id ~ '^STP-[0-9]{3}0$'),
    access     text not null check (access in ('NONE', 'READ', 'WRITE')),
    changed_by text not null check (changed_by <> ''),
    reason     text,
    created_at timestamptz not null default now()
);
create index if not exists role_screens_role_idx on role_screens (role_id, screen_id, row_id);

-- 사용자 그룹 배정 이력: 사용자 × 그룹마다 마지막 행이 배정(granted)이면 지금 그 그룹.
create table if not exists user_roles (
    row_id     bigserial primary key,
    user_id    text not null references app_users (user_id),
    role_id    text not null references screen_roles (role_id),
    granted    boolean not null,
    changed_by text not null check (changed_by <> ''),
    reason     text,
    created_at timestamptz not null default now()
);
create index if not exists user_roles_user_idx on user_roles (user_id, role_id, row_id);

-- 로그인 (R-156): 비밀번호 이력. 사용자마다 마지막 행이 지금 비밀번호(원문은 저장하지 않고 scrypt 해시만).
-- 한 행이라도 있으면 화면 서버가 로그인을 요구한다.
create table if not exists app_user_credentials (
    row_id      bigserial primary key,
    user_id     text not null references app_users (user_id),
    pw_hash     text not null check (pw_hash like 'scrypt$%'),
    must_change boolean not null,
    changed_by  text not null check (changed_by <> ''),
    reason      text,
    created_at  timestamptz not null default now()
);
create index if not exists app_user_credentials_user_idx on app_user_credentials (user_id, row_id);

-- 로그인 기록: 성공·실패·로그아웃·잠금 해제. 마지막 성공·잠금 해제·새 비밀번호 뒤의 실패가 5번이면 잠긴다.
create table if not exists login_events (
    row_id     bigserial primary key,
    user_id    text not null check (length(user_id) between 1 and 64),
    kind       text not null check (kind in ('LOGIN_OK', 'LOGIN_FAIL', 'LOGOUT', 'UNLOCK')),
    detail     text,
    created_at timestamptz not null default now()
);
create index if not exists login_events_user_idx on login_events (user_id, row_id);

-- v2.16: 투자 지침 (R-107). 한도 종류(사용자가 만들고 고침, 계산 방식은 프로그램), 지침(한도 묶음)과 종류별 한도 이력,
-- 계좌 매핑 이력(G00 = 지침 없음). 데이터(G00·G01과 기본 계좌 매핑)는 init_schema가 0016 마이그레이션과 같게 넣는다.
create table if not exists limit_kinds (
    kind_code    text primary key check (kind_code ~ '^[A-Z][A-Z0-9_]{1,29}$'),
    name         text not null check (length(btrim(name)) between 1 and 30),
    measure      text not null check (measure in ('SYMBOL_WEIGHT', 'TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE',
                                                  'OWNERSHIP', 'PRICE_DEVIATION', 'FLAGGED_BUY', 'VOLUME_SHARE')),
    breach_value numeric(18, 2) check (breach_value > 0),       -- 위반 기준 (법규·거래소·내규), 비우면 없음
    breach_basis text,
    in_use       boolean not null default true,
    sort_order   integer not null check (sort_order > 0),
    description  text not null default '',
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now(),
    check (measure not in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION', 'VOLUME_SHARE') or breach_value <= 100),
    check (measure not in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') or breach_value = trunc(breach_value)),
    check (measure <> 'FLAGGED_BUY' or breach_value is null)
);

create table if not exists investment_guides (
    guide_id    text primary key check (guide_id ~ '^G[0-9]{2}$'),
    name        text not null check (length(btrim(name)) between 1 and 50),
    description text,
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table if not exists guide_limits (
    id             bigserial primary key,
    guide_id       text not null references investment_guides (guide_id),
    limit_kind     text not null references limit_kinds (kind_code),
    limit_value    numeric(18, 2) check (limit_value > 0),      -- 비우면 그날부터 한도 없음, 단위는 종류의 계산 방식
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (guide_id <> 'G00')                                   -- 지침 없음에는 한도를 넣지 않는다
);
create index if not exists guide_limits_guide_idx on guide_limits (guide_id, limit_kind, effective_from);

create table if not exists account_guides (
    id             bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    guide_id       text not null references investment_guides (guide_id),   -- G00이면 그날부터 지침 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists account_guides_account_idx on account_guides (account_id, effective_from);

create table if not exists order_requests (
    trade_date  date not null,
    request_no  integer not null check (request_no > 0),
    account_id  text not null references trading_accounts (account_id),
    order_type  text not null check (order_type in ('SINGLE', 'BASKET')),
    created_by  text not null references app_users (user_id),
    created_at  timestamptz not null default now(),
    primary key (trade_date, request_no)
);
create index if not exists order_requests_account_idx on order_requests (account_id, trade_date);

create table if not exists order_request_lines (
    trade_date  date not null,
    request_no  integer not null,
    line_no     integer not null check (line_no > 0),
    symbol      text not null references instruments (symbol),
    side        text not null check (side in ('BUY', 'SELL')),
    qty         bigint not null check (qty > 0),
    limit_price bigint check (limit_price > 0),
    primary key (trade_date, request_no, line_no),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no)
);

create table if not exists order_approvals (
    id            bigserial primary key,
    trade_date    date not null,
    request_no    integer not null,
    action        text not null check (action in ('REQUEST', 'APPROVE', 'REJECT', 'CANCEL', 'EXPIRE')),
    actor         text references app_users (user_id),
    self_approved boolean not null default false,
    reason        text,
    set_check     jsonb not null default '{}',
    at            timestamptz not null default now(),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    check (actor is not null or action = 'EXPIRE'),
    check (action <> 'REJECT' or coalesce(reason, '') <> ''),
    check (self_approved = false or action = 'APPROVE')
);
create index if not exists order_approvals_request_idx on order_approvals (trade_date, request_no, id);

create table if not exists order_sends (
    id          bigserial primary key,
    trade_date  date not null,
    request_no  integer not null,
    line_no     integer not null,
    outcome     text not null check (outcome in ('SENT', 'FAILED')),
    client_id   text unique references oms_orders (client_id),
    reason      text,
    set_check   jsonb not null default '{}',
    at          timestamptz not null default now(),
    foreign key (trade_date, request_no, line_no) references order_request_lines (trade_date, request_no, line_no),
    constraint order_sends_line_key unique (trade_date, request_no, line_no),
    check ((outcome = 'SENT') = (client_id is not null)),
    check (outcome <> 'FAILED' or coalesce(reason, '') <> '')
);

-- 계좌 배분 여부 (ERD v2.24, 12/1 사용자 결정): 계좌 마스터(STP-4400)에서 Y로 정한 계좌만 기본 장부 말고 장부를 더하고
-- 비율표를 둔다. 행이 없으면 N, 마지막 행이 지금 값. 고치지 않고 바꿀 때마다 새 행.
create table if not exists account_allocation_history (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    uses_books  boolean not null,
    reason      text not null check (length(btrim(reason)) > 0),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now()
);
create index if not exists account_allocation_history_account_idx on account_allocation_history (account_id, id);

-- 배분 장부 (ERD v2.24, R-120): 법인 × 보유 목적 × 자금 출처·사업부. 주문·체결·대사는 계좌, 보유·평단·전표는 장부 단위.
-- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나에 매핑해 거래한다(v2.33, R-125: 매핑은 account_book_maps, account_id는
-- 처음 매핑한 계좌). 계좌마다 기본 장부가 하나 있고, 장부 배분이 없는 줄은 기본 장부 몫이다.
create table if not exists ledger_books (
    book_id     text primary key check (book_id ~ '^B[0-9]{4}$'),
    company_id  text not null references companies (company_id),
    account_id  text references trading_accounts (account_id),
    purpose     text not null check (purpose in ('FVPL', 'FVOCI', 'AC')),
    fund_source text not null default 'GENERAL' check (fund_source ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    name        text not null check (length(btrim(name)) > 0),
    is_default  boolean not null default false,
    opened_on   date not null,
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now(),
    check (not is_default or purpose = 'FVPL')
);

-- ERD v2.44 (R-149): 평가가격 원장. 평가와 기준가에 쓰는 가격을 출처·기준일·가격 유형·공정가치 서열과 함께 받은 대로
-- 남긴다(수정·삭제 금지). 같은 종목·기준일에 여러 출처의 가격이 있을 수 있고, 채택은 판정(valuation_price_decisions)과
-- 출처 우선순위로 정한다. 지금은 채권 가격(액면 10,000원당 원)만 받는다.
create table if not exists valuation_prices (
    price_id    bigserial primary key,
    base_date   date not null,
    symbol      text not null references instruments (symbol),
    price       numeric(12, 4) not null check (price > 0),
    price_type  text not null check (price_type in ('CLOSE', 'QUOTE', 'MODEL', 'CARRIED')),
    source      text not null check (source in ('MANUAL', 'FSC_KRX', 'FILE', 'BROKER')),
    fv_level    smallint not null check (fv_level in (1, 2, 3)),
    note        text,
    received_by text not null check (received_by <> ''),
    received_at timestamptz not null default now()
);
create index if not exists valuation_prices_day_idx on valuation_prices (symbol, base_date);

-- R-150: 가격마다 판정은 한 번. 검증을 통과한 가격은 받을 때 자동 채택(auto)되고, 걸린 가격은 사람이 사유와 함께
-- 채택하거나 버릴 때까지 승인 대기다(판정 행이 없음).
create table if not exists valuation_price_decisions (
    price_id   bigint primary key references valuation_prices (price_id),
    decision   text not null check (decision in ('ACCEPT', 'REJECT')),
    auto       boolean not null default false,
    decided_by text not null check (decided_by <> ''),
    reason     text,
    decided_at timestamptz not null default now(),
    check (auto or coalesce(reason, '') <> '')
);

-- ERD v2.43 (R-147): 채권 주문 결재. 요청 한 건 = 채권 주문 한 건(종목·매매구분·액면·지정가·장부)이다. 주식 요청
-- (order_requests)과 따로 둔다: 수량이 액면이고 가격이 소수이며 검증이 다르다. 권한과 결재 순서는 주식과 같다.
create table if not exists bond_order_requests (
    trade_date  date not null,
    request_no  integer not null check (request_no > 0),
    account_id  text not null references trading_accounts (account_id),
    symbol      text not null references instruments (symbol),
    side        text not null check (side in ('BUY', 'SELL')),
    face        bigint not null check (face > 0 and face % 1000 = 0),
    limit_price numeric(9, 2) not null check (limit_price > 0),
    book_id     text references ledger_books (book_id),
    created_by  text not null references app_users (user_id),
    created_at  timestamptz not null default now(),
    primary key (trade_date, request_no)
);
create index if not exists bond_order_requests_account_idx on bond_order_requests (account_id, trade_date);

create table if not exists bond_order_approvals (
    id            bigserial primary key,
    trade_date    date not null,
    request_no    integer not null,
    action        text not null check (action in ('REQUEST', 'APPROVE', 'REJECT', 'CANCEL', 'EXPIRE')),
    actor         text references app_users (user_id),
    self_approved boolean not null default false,
    reason        text,
    at            timestamptz not null default now(),
    foreign key (trade_date, request_no) references bond_order_requests (trade_date, request_no),
    check (actor is not null or action = 'EXPIRE'),
    check (action <> 'REJECT' or coalesce(reason, '') <> ''),
    check (self_approved = false or action = 'APPROVE')
);
create index if not exists bond_order_approvals_request_idx on bond_order_approvals (trade_date, request_no, id);

-- R-148: 승인된 요청을 보내기 직전의 확인에서 걸리면 주문 없이 여기에 사유만 남는다(다시 보내지 않는다).
create table if not exists bond_order_send_fails (
    trade_date date not null,
    request_no integer not null,
    reason     text not null check (reason <> ''),
    at         timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references bond_order_requests (trade_date, request_no)
);

-- ERD v2.41 (R-140): 채권 주문. 주식 주문(oms_orders)과 따로 둔다: 수량이 액면이고 가격이 소수(액면 10,000원당)이며
-- 당일 결제라 주문가능 금액의 계산이 다르다. 의도를 먼저 저장하고(bond_orders) 증권사 접수 결과(bond_order_acks)와
-- 미체결 잔량 취소(bond_order_cancels)를 따로 남긴다. 체결은 원장의 채권 체결 이벤트이고 체결 ID가 '주문번호-순번'이다.
create table if not exists bond_orders (
    client_id   text primary key,
    trade_date  date not null,
    symbol      text not null references instruments (symbol),
    side        text not null check (side in ('BUY', 'SELL')),
    face        bigint not null check (face > 0 and face % 1000 = 0),
    limit_price numeric(9, 2) not null check (limit_price > 0),
    created_at  timestamptz not null default now(),
    account_id  text not null references trading_accounts (account_id),
    book_id     text references ledger_books (book_id),
    request_date date,
    request_no  integer,
    constraint bond_orders_request_fkey foreign key (request_date, request_no)
        references bond_order_requests (trade_date, request_no),
    constraint bond_orders_request_key unique (request_date, request_no),
    constraint bond_orders_request_check check ((request_date is null) = (request_no is null))
);
create index if not exists bond_orders_day_idx on bond_orders (account_id, trade_date);

create table if not exists bond_order_acks (
    client_id  text primary key references bond_orders (client_id),
    outcome    text not null check (outcome in ('ACCEPTED', 'REJECTED')),
    order_no   text,
    org_no     text,
    detail     text,
    created_at timestamptz not null default now(),
    check ((outcome = 'ACCEPTED') = (order_no is not null))
);

create table if not exists bond_order_cancels (
    client_id     text primary key references bond_orders (client_id),
    canceled_face bigint not null check (canceled_face > 0),
    created_at    timestamptz not null default now()
);
create unique index if not exists ledger_books_default_key on ledger_books (account_id, company_id) where is_default;
create index if not exists ledger_books_company_idx on ledger_books (company_id);

-- v2.33 법인·계좌·장부 매핑 (R-125, 12/5 사용자 결정): 계좌의 법인은 거래 전까지만 바꾸고(이력), 장부는 법인 아래 만들어
-- 같은 법인 계좌에 매핑한다(매핑·해제 행을 쌓고 장부마다 마지막 행이 지금 상태). 둘 다 수정·삭제 금지.
create table if not exists account_company_history (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    company_id  text references companies (company_id),
    reason      text check (reason is null or length(btrim(reason)) > 0),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now()
);
create index if not exists account_company_history_account_idx on account_company_history (account_id, id);

create table if not exists account_book_maps (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    book_id     text not null references ledger_books (book_id),
    mapped      boolean not null,
    reason      text check (reason is null or length(btrim(reason)) > 0),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now()
);
create index if not exists account_book_maps_book_idx on account_book_maps (book_id, id);
create index if not exists account_book_maps_account_idx on account_book_maps (account_id, id);

-- 배분 비율표 (R-120, 12/1 사용자): 대부분의 주문은 늘 같은 비율로 장부에 나누므로 비율을 미리 정해 둔다.
-- 계좌마다 여러 개, 그중 하나가 기본이고 장부를 정하지 않은 매수 줄은 기본 비율표로 나눈다. 고치지 않고 새로 만든다.
create table if not exists allocation_ratios (
    ratio_id    text primary key check (ratio_id ~ '^P[0-9]{4}$'),
    account_id  text not null references trading_accounts (account_id),
    name        text not null check (length(btrim(name)) > 0),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);
create table if not exists allocation_ratio_books (
    ratio_id    text not null references allocation_ratios (ratio_id),
    book_id     text not null references ledger_books (book_id),
    pct         numeric(5, 2) not null check (pct > 0 and pct <= 100),
    primary key (ratio_id, book_id)
);
-- 기본으로 정함·기본 없앰·사용 중지. 계좌의 기본 비율표는 그 계좌의 마지막 DEFAULT·NO_DEFAULT 이벤트(중지된 비율표면 없음).
create table if not exists allocation_ratio_events (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    ratio_id    text references allocation_ratios (ratio_id),
    event       text not null check (event in ('DEFAULT', 'NO_DEFAULT', 'STOP')),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now(),
    check ((event = 'NO_DEFAULT') = (ratio_id is null))
);
create index if not exists allocation_ratio_events_account_idx on allocation_ratio_events (account_id, id);

-- 목표 자산배분 (ERD v2.25, R-122, 스펙 D10): 자산군·상세분류는 법인이 정하는 공통코드(ASSET_CLASS, ASSET_SUBCLASS).
-- 종목별 자산군은 적용 시작일이 있는 이력이고(주권은 정하지 않으면 국내주식으로 셈), 목표는 투자 지침마다 자산군별
-- 목표·하한·상한과 대표 종목을 한 벌로 쌓는다. 셋 다 수정·삭제·비우기 금지.
create table if not exists instrument_asset_classes (
    id             bigserial primary key,
    symbol         text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    class_code     text not null check (class_code ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    subclass_code  text check (subclass_code ~ '^[A-Z][A-Z0-9_]{0,29}$'),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (subclass_code is null or left(subclass_code, length(class_code) + 1) = class_code || '_')
);
create index if not exists instrument_asset_classes_symbol_idx on instrument_asset_classes (symbol, effective_from);

create table if not exists allocation_target_sets (
    set_id         bigserial primary key,
    guide_id       text not null references investment_guides (guide_id),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (guide_id <> 'G00')
);
create index if not exists allocation_target_sets_guide_idx on allocation_target_sets (guide_id, effective_from);

create table if not exists allocation_targets (
    set_id         bigint not null references allocation_target_sets (set_id),
    class_code     text not null check (class_code ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    target_pct     numeric(5, 2) not null,
    lower_pct      numeric(5, 2) not null,
    upper_pct      numeric(5, 2) not null,
    over_buy       text not null default 'NONE' check (over_buy in ('NONE', 'WARN', 'BLOCK')),
    rep_symbol     text check (rep_symbol ~ '^[0-9A-Z]{6,12}$'),
    primary key (set_id, class_code),
    check (0 <= lower_pct and lower_pct <= target_pct and target_pct <= upper_pct and upper_pct <= 100)
);

-- 장부 배분 (R-120): 요청 줄마다 장부별 수량. 결재 요청 뒤에는 더하지 못하고(줄과 같은 트리거), 요청할 때 합계가 줄 수량과 같아야 한다.
create table if not exists order_request_allocations (
    trade_date  date not null,
    request_no  integer not null,
    line_no     integer not null,
    book_id     text not null references ledger_books (book_id),
    qty         bigint not null check (qty > 0),
    ratio_id    text references allocation_ratios (ratio_id),
    primary key (trade_date, request_no, line_no, book_id),
    foreign key (trade_date, request_no, line_no) references order_request_lines (trade_date, request_no, line_no)
);


-- 체결 배분 (R-120): 체결마다 장부별 수량과 수수료·세금. 원장이 체결을 기록하는 같은 트랜잭션에서 남긴다.
-- 장부 배분이 있는 요청 줄의 체결은 누적 목표 방식(누적 체결 × 배분 비율, 끝수는 큰 몫부터)으로, 나머지는 기본 장부에 전부.
create table if not exists execution_allocations (
    event_seq   bigint not null references ledger_events (seq),
    account_id  text not null references trading_accounts (account_id),
    exec_id     text not null,
    book_id     text not null references ledger_books (book_id),
    qty         bigint not null check (qty > 0),
    commission  bigint not null check (commission >= 0),
    taxes       bigint not null check (taxes >= 0),
    trade_date  date,
    request_no  integer,
    line_no     integer,
    assigned_by   text check (assigned_by <> ''),
    assign_reason text check (length(btrim(assign_reason)) > 0),
    primary key (account_id, exec_id, book_id),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    foreign key (trade_date, request_no, line_no) references order_request_lines (trade_date, request_no, line_no),
    check ((trade_date is null) = (request_no is null) and (request_no is null) = (line_no is null)),
    check ((assigned_by is null) = (assign_reason is null)),
    check (assigned_by is null or trade_date is null)
);
create index if not exists execution_allocations_line_idx on execution_allocations (trade_date, request_no, line_no);

-- 입출금 장부 지정 (R-120 v1.84, ERD v2.29, 12/5 사용자 결정 '입출금에 장부 지정'): 입금·출금·계좌 간 대체·수동 조정과
-- 그 취소가 어느 장부의 돈인지. 원장이 그 이벤트를 기록하는 같은 트랜잭션에서 한 행을 남긴다(이벤트 하나 = 장부 하나,
-- 나누지 않음). 장부를 고르지 않으면 계좌의 기본 장부, 조정 취소는 그 조정의 장부. 이 행이 있는 이벤트는 장부별 원장에
-- 계좌 전표와 같은 분개의 장부 전표를 만든다(0029가 이미 있던 기록을 기본 장부로 채움). 행이 없으면 계좌 공통.
create table if not exists cash_allocations (
    event_seq   bigint primary key references ledger_events (seq),
    account_id  text not null references trading_accounts (account_id),
    book_id     text not null references ledger_books (book_id),
    amount      bigint not null check (amount <> 0),
    chosen      boolean not null,
    recorded_at timestamptz not null default now(),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);
create index if not exists cash_allocations_book_idx on cash_allocations (book_id);

-- 장부는 그 계좌의 장부, 이벤트는 그 계좌의 입출금·대체·조정 이벤트여야 한다.
create or replace function ministp_cash_allocation() returns trigger language plpgsql as $$
begin
    if ministp_book_account(new.book_id) is distinct from new.account_id then
        raise exception 'cash allocation %: book % is not a book of account %', new.event_seq, new.book_id,
            new.account_id using errcode = 'check_violation';
    end if;
    if not exists (select 1 from ledger_events e where e.seq = new.event_seq and e.event_type in
                   ('DepositEvent', 'WithdrawalEvent', 'TransferInEvent', 'TransferOutEvent', 'AdjustmentEvent',
                    'AdjustmentCancelEvent')) then
        raise exception 'cash allocation %: the event is not a deposit, withdrawal, transfer or adjustment',
            new.event_seq using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'cash_allocations_book') then
        create trigger cash_allocations_book before insert on cash_allocations
            for each row execute function ministp_cash_allocation();
    end if;
end $$;

-- 장부 간 자금 대체(ERD v2.30, R-120 v1.85)의 두 장부는 그 계좌의 서로 다른 장부, 금액은 0보다 커야 한다.
create or replace function ministp_book_cash_move() returns trigger language plpgsql as $$
begin
    if new.payload ->> 'from_book' = new.payload ->> 'to_book'
       or coalesce((new.payload ->> 'amount')::bigint, 0) <= 0
       or ministp_book_account(new.payload ->> 'from_book') is distinct from new.account_id
       or ministp_book_account(new.payload ->> 'to_book') is distinct from new.account_id then
        raise exception 'book cash move %: needs two different books of account % and a positive amount',
            new.payload ->> 'move_id', new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'ledger_events_book_cash_move') then
        create trigger ledger_events_book_cash_move before insert on ledger_events
            for each row when (new.event_type = 'BookCashMoveEvent') execute function ministp_book_cash_move();
    end if;
end $$;

-- 장부 간 자금 대체 요청 (ERD v2.31, R-120 v1.87, 12/5 사용자 결정 '승인 거치기'): 장부 간 대체는 바로 기록하지 않고
-- 요청으로 남긴다. 요청한 사람이 아닌 승인 권한자가 승인하면 그 트랜잭션에서 원장 이벤트(BookCashMoveEvent)가 기록되고
-- 결정 행에 그 대체 번호가 남는다. 결정 전에는 그날 마감이 막힌다. 번호는 대체일마다 1부터(M0001). 둘 다 수정·삭제 금지.
create table if not exists book_cash_move_requests (
    move_date    date not null,
    move_no      integer not null check (move_no > 0),
    account_id   text not null references trading_accounts (account_id),
    from_book    text not null references ledger_books (book_id),
    to_book      text not null references ledger_books (book_id),
    amount       bigint not null check (amount > 0),
    memo         text not null check (length(btrim(memo)) > 0),
    requested_by text not null check (requested_by <> ''),
    requested_at timestamptz not null default now(),
    primary key (move_date, move_no),
    check (from_book <> to_book)
);
create index if not exists book_cash_move_requests_account_idx on book_cash_move_requests (account_id, move_date);

create table if not exists book_cash_move_decisions (
    move_date   date not null,
    move_no     integer not null,
    decision    text not null,
    decided_by  text not null check (decided_by <> ''),
    reason      text check (reason is null or length(btrim(reason)) > 0),
    move_id     bigint unique,
    decided_at  timestamptz not null default now(),
    primary key (move_date, move_no),
    foreign key (move_date, move_no) references book_cash_move_requests (move_date, move_no),
    check (decision = 'APPROVED' or reason is not null),
    check ((decision = 'APPROVED') = (move_id is not null))
);

-- 요청의 두 장부는 그 계좌의 장부, 승인은 요청한 사람이 아닌 사람만.
create or replace function ministp_book_cash_move_request() returns trigger language plpgsql as $$
begin
    if new.from_book = new.to_book
       or ministp_book_account(new.from_book) is distinct from new.account_id
       or ministp_book_account(new.to_book) is distinct from new.account_id then
        raise exception 'book cash move request %-%: books must be two books of account %', new.move_date, new.move_no,
            new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_book_cash_move_decider() returns trigger language plpgsql as $$
begin
    if new.decision not in ('APPROVED', 'REJECTED') then   -- 요청(PENDING)은 결정이 없는 상태라 행이 없어요
        raise exception 'book cash move request %-%: decision % is not APPROVED or REJECTED', new.move_date, new.move_no,
            new.decision using errcode = 'check_violation';
    end if;
    if new.decision = 'APPROVED' and new.decided_by = (select requested_by from book_cash_move_requests
                                                       where move_date = new.move_date and move_no = new.move_no) then
        raise exception 'book cash move request %-%: the requester cannot approve it', new.move_date, new.move_no
            using errcode = 'insufficient_privilege';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'book_cash_move_requests_books') then
        create trigger book_cash_move_requests_books before insert on book_cash_move_requests
            for each row execute function ministp_book_cash_move_request();
        create trigger book_cash_move_decisions_decider before insert on book_cash_move_decisions
            for each row execute function ministp_book_cash_move_decider();
    end if;
end $$;

-- 장부 간 자금 대체 요청의 지금 상태: 결정이 없으면 요청(PENDING).
create or replace view book_cash_move_requests_v as
select r.move_date, r.move_no, r.account_id, r.from_book, r.to_book, r.amount, r.memo, r.requested_by, r.requested_at,
       coalesce(d.decision, 'PENDING') as status, d.decided_by, d.reason as decision_reason, d.decided_at, d.move_id
  from book_cash_move_requests r left join book_cash_move_decisions d using (move_date, move_no);

-- 그룹 공동 매수 (ERD v2.32, R-127, 12/1 사용자 활용 ③과 12/5 결정 '전원 승인 뒤 함께 전송'): 한 바스켓을 그룹 법인들의
-- 계좌로 주문 전에 나눈다. 그룹 주문 하나(그룹 주문일마다 번호, 화면 G0001) 아래 계좌마다 바스켓 요청 한 건. 결재는 계좌
-- (법인)마다 지금처럼 하고, 묶인 요청이 모두 승인돼야 어느 계좌든 보낸다. 둘 다 수정·삭제 금지.
create table if not exists group_orders (
    group_date   date not null,
    group_no     integer not null check (group_no > 0),
    side         text not null check (side in ('BUY', 'SELL')),
    total_amount bigint not null check (total_amount > 0),
    created_by   text not null references app_users (user_id),
    created_at   timestamptz not null default now(),
    primary key (group_date, group_no)
);

create table if not exists group_order_requests (
    trade_date   date not null,
    request_no   integer not null,
    group_date   date not null,
    group_no     integer not null,
    account_id   text not null references trading_accounts (account_id),
    amount       bigint not null check (amount > 0),
    primary key (trade_date, request_no),
    unique (group_date, group_no, account_id),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    foreign key (group_date, group_no) references group_orders (group_date, group_no)
);

-- 묶인 요청은 바스켓이고 그 계좌의 것이어야 한다.
create or replace function ministp_group_order_request() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from order_requests q where q.trade_date = new.trade_date and q.request_no = new.request_no
                   and q.account_id = new.account_id and q.order_type = 'BASKET') then
        raise exception 'group order %-%: request %-% must be a basket request of account %', new.group_date,
            new.group_no, new.trade_date, new.request_no, new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'group_order_requests_basket') then
        create trigger group_order_requests_basket before insert on group_order_requests
            for each row execute function ministp_group_order_request();
    end if;
end $$;


-- 미배분 체결 (ERD v2.24, 12/2 사용자 결정): 배분 여부 Y 계좌에서 결재 요청 없이 낸 주문의 체결은 장부에 넣지 않고
-- 여기 남긴다. 승인 권한자가 사유와 함께 장부를 지정하면(`execution_allocations.assigned_by`) 지정된 것이고,
-- 지정 전에는 그날 마감이 막힌다. 수정·삭제 금지.
create table if not exists unallocated_executions (
    event_seq   bigint not null references ledger_events (seq),
    account_id  text not null references trading_accounts (account_id),
    exec_id     text not null,
    trade_date  date not null,
    symbol      text not null,
    side        text not null check (side in ('BUY', 'SELL')),
    qty         bigint not null check (qty > 0),
    created_at  timestamptz not null default now(),
    primary key (account_id, exec_id),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);
create index if not exists unallocated_executions_day_idx on unallocated_executions (account_id, trade_date);

-- 배분 정정 (R-120, 12/2 사용자 '4번'): 체결 하나의 장부 몫을 다른 장부로 옮겨 다시 배분한다. 마감 전에만, 사유와 함께
-- 요청하고 요청한 사람이 아닌 승인 권한자가 승인해야 장부별 원장에 반영된다. FVOCI 장부로는 옮기지 못한다
-- (FVOCI는 취득 때 지정, 체결 뒤에 고르면 사전배분 통제를 비켜 감). 체결 배분 행은 그대로 두고 정정이 그 위에 얹힌다.
-- 번호는 요청일마다 1부터(F0001). 둘 다 수정·삭제 금지.
create table if not exists allocation_fixes (
    fix_date     date not null,
    fix_no       integer not null check (fix_no > 0),
    account_id   text not null references trading_accounts (account_id),
    exec_id      text not null,
    trade_date   date not null,
    from_book    text not null references ledger_books (book_id),
    to_book      text not null references ledger_books (book_id),
    qty          bigint not null check (qty > 0),
    reason       text not null check (length(btrim(reason)) > 0),
    requested_by text not null check (requested_by <> ''),
    requested_at timestamptz not null default now(),
    primary key (fix_date, fix_no),
    check (from_book <> to_book)
);
create index if not exists allocation_fixes_exec_idx on allocation_fixes (account_id, exec_id);

create table if not exists allocation_fix_decisions (
    fix_date    date not null,
    fix_no      integer not null,
    decision    text not null,
    decided_by  text not null check (decided_by <> ''),
    reason      text check (reason is null or length(btrim(reason)) > 0),
    decided_at  timestamptz not null default now(),
    primary key (fix_date, fix_no),
    foreign key (fix_date, fix_no) references allocation_fixes (fix_date, fix_no),
    check (decision = 'APPROVED' or reason is not null)
);

-- 정정의 두 장부는 그 계좌에 매핑된 장부, 옮겨 받는 장부는 FVOCI가 아니어야 한다. 승인은 요청한 사람이 아닌 사람만.
create or replace function ministp_fix_books() returns trigger language plpgsql as $$
begin
    if ministp_book_account(new.from_book) is distinct from new.account_id
       or ministp_book_account(new.to_book) is distinct from new.account_id then
        raise exception 'allocation fix %-%: books must belong to account %', new.fix_date, new.fix_no, new.account_id
            using errcode = 'check_violation';
    end if;
    if (select purpose from ledger_books where book_id = new.to_book) = 'FVOCI' then
        raise exception 'allocation fix %-%: moving into FVOCI book % is not allowed', new.fix_date, new.fix_no, new.to_book
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_fix_decider() returns trigger language plpgsql as $$
begin
    if new.decision not in ('APPROVED', 'REJECTED') then   -- 요청(PENDING)은 결정이 없는 상태라 행이 없어요
        raise exception 'allocation fix %-%: decision % is not APPROVED or REJECTED', new.fix_date, new.fix_no, new.decision
            using errcode = 'check_violation';
    end if;
    if new.decision = 'APPROVED' and new.decided_by = (select requested_by from allocation_fixes
                                                       where fix_date = new.fix_date and fix_no = new.fix_no) then
        raise exception 'allocation fix %-%: the requester cannot approve it', new.fix_date, new.fix_no
            using errcode = 'insufficient_privilege';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_fixes_books') then
        create trigger allocation_fixes_books before insert on allocation_fixes
            for each row execute function ministp_fix_books();
        create trigger allocation_fix_decisions_decider before insert on allocation_fix_decisions
            for each row execute function ministp_fix_decider();
    end if;
end $$;

-- 배분 정정의 지금 상태: 결정이 없으면 요청(PENDING).
create or replace view allocation_fixes_v as
select f.fix_date, f.fix_no, f.account_id, f.exec_id, f.trade_date, f.from_book, f.to_book, f.qty, f.reason,
       f.requested_by, f.requested_at, coalesce(d.decision, 'PENDING') as status, d.decided_by,
       d.reason as decision_reason, d.decided_at
  from allocation_fixes f left join allocation_fix_decisions d using (fix_date, fix_no);

comment on table allocation_fixes is '배분 정정 요청 (체결의 장부 몫을 다른 장부로 옮김, 마감 전에만, FVOCI로는 못 옮김, 수정·삭제 불가)';
comment on column allocation_fixes.fix_date is '요청일';
comment on column allocation_fixes.fix_no is '정정 번호 (요청일마다 1부터)';
comment on column allocation_fixes.account_id is '계좌 ID';
comment on column allocation_fixes.exec_id is '체결 ID';
comment on column allocation_fixes.trade_date is '체결일';
comment on column allocation_fixes.from_book is '빼는 장부';
comment on column allocation_fixes.to_book is '받는 장부';
comment on column allocation_fixes.qty is '옮기는 수량';
comment on column allocation_fixes.reason is '정정 사유';
comment on column allocation_fixes.requested_by is '요청한 사람';
comment on column allocation_fixes.requested_at is '요청 시각';
comment on table allocation_fix_decisions is '배분 정정 결정 (승인은 요청한 사람이 아닌 승인 권한자, 정정마다 한 번, 수정·삭제 불가)';
comment on column allocation_fix_decisions.fix_date is '요청일';
comment on column allocation_fix_decisions.fix_no is '정정 번호';
comment on column allocation_fix_decisions.decision is '결정 (승인·반려)';
comment on column allocation_fix_decisions.decided_by is '결정한 사람';
comment on column allocation_fix_decisions.reason is '결정 사유 (반려는 필수)';
comment on column allocation_fix_decisions.decided_at is '결정 시각';
comment on view allocation_fixes_v is '배분 정정의 지금 상태 (결정이 없으면 요청)';
comment on column allocation_fixes_v.fix_date is '요청일';
comment on column allocation_fixes_v.fix_no is '정정 번호';
comment on column allocation_fixes_v.account_id is '계좌 ID';
comment on column allocation_fixes_v.exec_id is '체결 ID';
comment on column allocation_fixes_v.trade_date is '체결일';
comment on column allocation_fixes_v.from_book is '빼는 장부';
comment on column allocation_fixes_v.to_book is '받는 장부';
comment on column allocation_fixes_v.qty is '옮기는 수량';
comment on column allocation_fixes_v.reason is '정정 사유';
comment on column allocation_fixes_v.requested_by is '요청한 사람';
comment on column allocation_fixes_v.requested_at is '요청 시각';
comment on column allocation_fixes_v.status is '상태 (요청·승인·반려)';
comment on column allocation_fixes_v.decided_by is '결정한 사람';
comment on column allocation_fixes_v.decision_reason is '결정 사유';
comment on column allocation_fixes_v.decided_at is '결정 시각';

-- 장부 예산 (R-120, 12/2 '7번'): 투자 지침(R-107)을 장부에도 매핑해요. 투자 합계·하루 매수 한도를 장부별로 걸고,
-- 계좌 지침과 둘 다 통과해야 해요. 행이 없거나 G00이면 그 장부에 따로 거는 한도가 없어요. 변경은 새 행으로.
create table if not exists book_guides (
    id             bigserial primary key,
    book_id        text not null references ledger_books (book_id),
    guide_id       text not null references investment_guides (guide_id),   -- G00이면 그날부터 장부 한도 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists book_guides_book_idx on book_guides (book_id, effective_from);

comment on table book_guides is '장부 지침 매핑 이력 (장부 예산, 변경은 새 행으로 추가)';
comment on column book_guides.id is '행 번호';
comment on column book_guides.book_id is '장부 ID';
comment on column book_guides.guide_id is '지침 ID (G00은 장부 한도 없음)';
comment on column book_guides.effective_from is '적용 시작일';
comment on column book_guides.reason is '사유';
comment on column book_guides.set_by is '정한 사람';
comment on column book_guides.created_at is '기록 시각';

-- 장부 전표 확정 저장 (ERD v2.27, R-120, 12/5 사용자 결정 '일 마감 때 확정 저장'). 장부별 원장의 분개는 계좌 원장
-- 이벤트와 체결 배분에서 다시 계산하는 값이라, 마감 전에는 배분 정정·미배분 확정이 그대로 반영된다. 일 마감 이벤트를
-- 기록하는 트랜잭션에서 그날까지의 장부 전표 가운데 아직 저장하지 않은 것을 여기에 확정해 남긴다. 전표 번호는 계좌 원장
-- 이벤트 번호 + 그 이벤트가 만든 장부 전표의 차례(ERP 증빙번호 MSTP-<이벤트>-<차례>와 같음). 저장한 뒤에는 다시 계산한
-- 값과 같아야 하고(verify, 다음 마감, ERP 내보내기가 대조), ERP 장부 단위 전표는 저장한 것만 내보낸다. 수정·삭제 금지.
create table if not exists book_journal_entries (
    account_id   text not null references trading_accounts (account_id),
    event_seq    bigint not null,
    entry_no     integer not null check (entry_no > 0),
    book_id      text not null references ledger_books (book_id),
    entry_date   date not null,
    kind         text not null check (kind <> ''),
    source_id    text not null,
    symbol       text not null default '',
    reverses_seq bigint,
    reverses_no  integer,
    closed_on    date not null,
    recorded_at  timestamptz not null default now(),
    primary key (account_id, event_seq, entry_no),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    foreign key (account_id, reverses_seq, reverses_no)
        references book_journal_entries (account_id, event_seq, entry_no),
    check ((reverses_seq is null) = (reverses_no is null)),
    check (entry_date <= closed_on)
);
create index if not exists book_journal_entries_date_idx on book_journal_entries (account_id, entry_date);
create index if not exists book_journal_entries_book_idx on book_journal_entries (book_id, entry_date);

create table if not exists book_journal_lines (
    account_id   text not null,
    event_seq    bigint not null,
    entry_no     integer not null,
    line_no      integer not null check (line_no > 0),
    account_code text not null references accounts_chart (code),
    debit        bigint not null default 0 check (debit >= 0),
    credit       bigint not null default 0 check (credit >= 0),
    primary key (account_id, event_seq, entry_no, line_no),
    foreign key (account_id, event_seq, entry_no)
        references book_journal_entries (account_id, event_seq, entry_no),
    check ((debit = 0) <> (credit = 0))
);

-- 장부 전표의 장부는 그 계좌의 장부, 확정한 마감일은 그 계좌가 실제로 마감한 날이어야 한다.
create or replace function ministp_book_entry_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from day_closes c where c.account_id = new.account_id and c.date = new.closed_on) then
        raise exception 'book journal entry %-%: account % has no day close on %', new.event_seq, new.entry_no,
            new.account_id, new.closed_on using errcode = 'check_violation';
    end if;
    if ministp_book_account(new.book_id) is distinct from new.account_id then
        raise exception 'book journal entry %-%: book % is not a book of account %', new.event_seq, new.entry_no,
            new.book_id, new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 장부 전표도 줄이 있고 차변 합 = 대변 합이어야 한다 (커밋 때 확인, 계좌 전표의 R-50과 같음).
create or replace function ministp_check_book_entry_balance() returns trigger language plpgsql as $$
declare
    dr bigint; cr bigint; n int;
begin
    select coalesce(sum(debit), 0), coalesce(sum(credit), 0), count(*) into dr, cr, n
      from book_journal_lines
     where account_id = new.account_id and event_seq = new.event_seq and entry_no = new.entry_no;
    if n = 0 or dr <> cr then
        raise exception 'book journal entry %-% unbalanced: % lines, debit %, credit %', new.event_seq,
            new.entry_no, n, dr, cr using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'book_journal_entries_book') then
        create trigger book_journal_entries_book before insert on book_journal_entries
            for each row execute function ministp_book_entry_book();
        create constraint trigger book_journal_entries_balanced after insert on book_journal_entries
            deferrable initially deferred for each row execute function ministp_check_book_entry_balance();
        create constraint trigger book_journal_lines_balanced after insert on book_journal_lines
            deferrable initially deferred for each row execute function ministp_check_book_entry_balance();
    end if;
end $$;

comment on table book_journal_entries is '장부 전표 (일 마감 때 확정 저장한 장부별 분개, 수정·삭제 불가)';
comment on column book_journal_entries.account_id is '계좌 ID';
comment on column book_journal_entries.event_seq is '원장 이벤트 순번';
comment on column book_journal_entries.entry_no is '전표 차례 (그 이벤트가 만든 장부 전표 중 몇 번째, 1부터)';
comment on column book_journal_entries.book_id is '장부 ID';
comment on column book_journal_entries.entry_date is '회계일';
comment on column book_journal_entries.kind is '전표 유형';
comment on column book_journal_entries.source_id is '원천 참조 (체결번호 등)';
comment on column book_journal_entries.symbol is '종목코드 (종목과 무관한 전표는 빈 값)';
comment on column book_journal_entries.reverses_seq is '되돌리는 전표의 이벤트 순번 (평가 환입)';
comment on column book_journal_entries.reverses_no is '되돌리는 전표의 차례';
comment on column book_journal_entries.closed_on is '확정한 마감일 (이 전표를 저장한 일 마감)';
comment on column book_journal_entries.recorded_at is '기록 시각';
comment on table book_journal_lines is '장부 전표 명세 (차변·대변 라인, 수정·삭제 불가)';
comment on column book_journal_lines.account_id is '계좌 ID';
comment on column book_journal_lines.event_seq is '원장 이벤트 순번';
comment on column book_journal_lines.entry_no is '전표 차례';
comment on column book_journal_lines.line_no is '라인 번호';
comment on column book_journal_lines.account_code is '계정코드';
comment on column book_journal_lines.debit is '차변 금액';
comment on column book_journal_lines.credit is '대변 금액';


-- ERP 전송 이력 (ERD v2.11, R-104): 내보낸 파일마다 한 행, 그 파일의 전표마다 한 행, ERP가 받지 않은 파일의 무효.
create table if not exists erp_exports (
    export_id      bigserial primary key,
    account_id     text references trading_accounts (account_id),
    date_from      date not null,
    date_to        date not null,
    unit           text not null check (unit in ('ENTRY', 'DAY')),
    company_code   text not null,
    document_type  text not null,
    mapping_sha256 text check (mapping_sha256 ~ '^[0-9a-f]{64}$'),
    documents      integer not null check (documents > 0),
    lines          integer not null check (lines > 0),
    debit_total    bigint not null check (debit_total >= 0),
    credit_total   bigint not null,
    file_name      text not null check (file_name <> ''),
    file_sha256    text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now(),
    check (date_from <= date_to),
    check (debit_total = credit_total)
);

create table if not exists erp_export_docs (
    export_id  bigint not null references erp_exports (export_id),
    doc_no     text not null check (doc_no ~ '^MSTP-'),
    account_id text not null references trading_accounts (account_id),
    doc_date   date not null,
    primary key (export_id, doc_no)
);
create index if not exists erp_export_docs_doc_idx on erp_export_docs (doc_no);
create index if not exists erp_export_docs_day_idx on erp_export_docs (account_id, doc_date);

create table if not exists erp_export_voids (
    export_id  bigint primary key references erp_exports (export_id),
    reason     text not null check (reason <> ''),
    voided_by  text not null check (voided_by <> ''),
    voided_at  timestamptz not null default now()
);

-- 마감 점검 (ERD v2.12, R-105): 단계 기준(고치되 지우지 않음)과 점검할 때마다 남는 결과.
create table if not exists close_steps (
    step_code   text primary key check (step_code ~ '^[A-Z][A-Z0-9_]{1,39}$'),
    name        text not null check (name <> ''),
    sort_order  integer not null check (sort_order > 0),
    in_use      boolean not null default true,
    required    boolean not null default true,
    screen      text check (screen ~ '^STP-[0-9]{4}$'),
    asset_type  text,
    description text not null default '',
    updated_at  timestamptz not null default now()
);

create table if not exists close_checks (
    check_id   bigserial primary key,
    account_id text not null references trading_accounts (account_id),
    check_date date not null,
    day_state  text not null check (day_state in ('DONE', 'OPEN', 'ATTENTION')),
    done       integer not null check (done >= 0),
    steps      integer not null check (steps >= done),
    command    text not null check (command <> ''),
    checked_by text not null check (checked_by <> ''),
    checked_at timestamptz not null default now()
);
create index if not exists close_checks_day_idx on close_checks (account_id, check_date, check_id);

create table if not exists close_check_steps (
    check_id  bigint not null references close_checks (check_id),
    step_no   integer not null check (step_no > 0),
    step_code text not null references close_steps (step_code),
    name      text not null,
    required  boolean not null,
    state     text not null check (state in ('DONE', 'NONE', 'WAIT', 'WARN', 'BAD', 'MISSING')),
    detail    text not null,
    primary key (check_id, step_no)
);

-- v2.18 일괄 업로드 (R-108): 법인이 가진 기준정보를 엑셀·CSV 한 파일로 넣은 이력. 파일마다 한 행과 행별 결과.
create table if not exists upload_batches (
    batch_id     bigserial primary key,
    file_name    text not null check (file_name <> ''),
    file_sha256  text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
    kinds        text not null check (kinds <> ''),
    outcome      text not null check (outcome in ('APPLIED', 'REFUSED')),
    rows_total   integer not null check (rows_total >= 0),
    rows_new     integer not null check (rows_new >= 0),
    rows_changed integer not null check (rows_changed >= 0),
    rows_same    integer not null check (rows_same >= 0),
    rows_error   integer not null check (rows_error >= 0),
    uploaded_by  text not null check (uploaded_by <> ''),
    uploaded_at  timestamptz not null default now(),
    check (rows_total = rows_new + rows_changed + rows_same + rows_error),
    check ((outcome = 'APPLIED') = (rows_error = 0))
);

create table if not exists upload_rows (
    batch_id  bigint not null references upload_batches (batch_id),
    row_no    integer not null check (row_no > 0),
    kind      text not null check (kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE',
                                            'GUIDE_LIMIT', 'ACCOUNT_GUIDE', 'COMPANY_ACCOUNT', 'ACCOUNT_MAP',
                                            'TEMPLATE_MAP', 'ERP_SETTING', 'OPENING', 'FEE_RATE',
                                            'COMMON_CODE')),
    sheet_row integer not null check (sheet_row >= 0),
    row_key   text not null,
    action    text not null check (action in ('NEW', 'CHANGE', 'SAME', 'ERROR')),
    changes   jsonb not null default '{}',
    message   text,
    warning   text,                                        -- v2.19
    primary key (batch_id, row_no),
    check ((action = 'ERROR') = (message is not null))
);

-- v2.19 법인 계정과목표·매핑 (R-109): 원장은 MiniSTP 계정으로 분개하고, ERP 전표·화면의 계정은 법인이 올린 표로 정한다.
-- 모형 줄 매핑 > 계정 매핑 > 없으면 내보내기 거부. 넷 다 적용시작일로 이력을 쌓는다.
create table if not exists company_accounts (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    code           text not null check (code ~ '^[A-Za-z0-9.-]{1,20}$'),
    name           text not null check (length(btrim(name)) between 1 and 60),
    normal_side    char(1) not null check (normal_side in ('D', 'C')),
    in_use         boolean not null default true,
    effective_from date not null,
    reason         text,
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists company_accounts_key_idx on company_accounts (company_id, code, effective_from);

create table if not exists company_account_maps (
    id              bigserial primary key,
    company_id      text not null references companies (company_id),
    ministp_account text not null references accounts_chart (code),
    company_account text not null check (company_account ~ '^[A-Za-z0-9.-]{1,20}$'),
    effective_from  date not null,
    reason          text,
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now()
);
create index if not exists company_account_maps_key_idx on company_account_maps (company_id, ministp_account, effective_from);

create table if not exists company_template_maps (
    id              bigserial primary key,
    company_id      text not null references companies (company_id),
    template_code   text not null check (template_code ~ '^JT-[1-9][0-3][0-9]{2}$'),
    side            char(1) not null check (side in ('D', 'C')),
    ministp_account text not null references accounts_chart (code),
    asset_type      text check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD')),
    company_account text check (company_account ~ '^[A-Za-z0-9.-]{1,20}$'),
    memo            text check (length(memo) between 1 and 100),
    effective_from  date not null,
    reason          text,
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now(),
    check (company_account is not null or memo is null)
);
create index if not exists company_template_maps_key_idx on company_template_maps (company_id, template_code, side, ministp_account,
                                                                     effective_from);

create table if not exists company_erp_settings (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    document_type  text not null check (document_type ~ '^[A-Za-z0-9_-]{1,10}$'),
    currency       text not null default 'KRW' check (currency ~ '^[A-Z]{3}$'),
    effective_from date not null,
    reason         text,
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists company_erp_settings_key_idx on company_erp_settings (company_id, effective_from);

-- v2.20 기초 잔고 (R-110): 법인 장부가로 올린 계좌의 원장 첫날. ERP 내보내기는 이 이벤트 범위의 전표를 뺀다.
create table if not exists account_openings (
    account_id   text primary key references trading_accounts (account_id),
    opening_date date not null,
    cash         bigint not null check (cash >= 0),
    positions    integer not null check (positions >= 0),
    first_seq    bigint not null,
    last_seq     bigint not null,
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now(),
    check (first_seq <= last_seq),
    check (cash > 0 or positions > 0)
);

-- v2.21 계좌별 수수료율 (R-111): 체결일에 적용 중인 행으로 위탁수수료를 계산. 행이 없는 계좌는 시스템 기본값.
create table if not exists account_fee_rates (
    id              bigint generated always as identity primary key,
    account_id      text not null references trading_accounts (account_id),
    effective_from  date not null,
    commission_rate numeric(10, 8) not null check (commission_rate >= 0 and commission_rate < 0.01),
    commission_unit integer not null check (commission_unit in (1, 10, 100)),
    reason          text not null check (reason <> ''),
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now()
);
create index if not exists account_fee_rates_key_idx on account_fee_rates (account_id, effective_from);

-- v2.26 공시 기준선과 보고 일정 (R-123): 사용자가 관리하는 지분율 기준선·기한 이력, 보유 목적, 특별관계자 보유, 보고 사건·처리.
create table if not exists disclosure_rules (
    rule_code  text primary key check (rule_code ~ '^[A-Z][A-Z0-9_]{1,29}$'),
    method     text not null check (method in ('CROSS_STEP', 'CROSS_ANY', 'CROSS_UP')),
    sort_order integer not null check (sort_order > 0),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now()
);

create table if not exists disclosure_rule_versions (
    id             bigserial primary key,
    rule_code      text not null references disclosure_rules (rule_code),
    effective_from date not null,
    name           text not null check (length(btrim(name)) between 1 and 30),
    threshold_pct  numeric(7, 4) not null check (threshold_pct > 0 and threshold_pct <= 100),
    step_pct       numeric(7, 4) check (step_pct > 0 and step_pct <= 100),
    basis          text not null check (length(btrim(basis)) > 0),
    in_use         boolean not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists disclosure_rule_versions_key_idx on disclosure_rule_versions (rule_code, effective_from);

create table if not exists disclosure_dues (
    id             bigserial primary key,
    rule_code      text not null references disclosure_rules (rule_code),
    purpose        text not null check (purpose in ('ANY', 'CONTROL', 'GENERAL', 'PASSIVE')),
    effective_from date not null,
    due_kind       text not null check (due_kind in ('BUSINESS_DAYS', 'CALENDAR_DAYS', 'NEXT_MONTH_DAY')),
    due_n          integer not null check (due_n between 1 and 366),
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (due_kind <> 'NEXT_MONTH_DAY' or due_n <= 31)
);
create index if not exists disclosure_dues_key_idx on disclosure_dues (rule_code, purpose, effective_from);

create table if not exists company_hold_purposes (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    symbol         text,                                         -- 비우면 그 법인의 모든 종목
    purpose        text not null check (purpose in ('CONTROL', 'GENERAL', 'PASSIVE')),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists company_hold_purposes_key_idx on company_hold_purposes (company_id, effective_from);

create table if not exists related_holdings (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    symbol         text not null check (symbol ~ '^[0-9A-Z]{6}$'),
    holder         text not null check (length(btrim(holder)) between 1 and 50),
    qty            bigint not null check (qty >= 0),             -- 0이면 그날부터 보유 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists related_holdings_key_idx on related_holdings (company_id, symbol, effective_from);

create table if not exists disclosure_events (
    event_id       bigserial primary key,
    company_id     text not null references companies (company_id),
    symbol         text not null,
    rule_code      text not null references disclosure_rules (rule_code),
    version_id     bigint not null references disclosure_rule_versions (id),
    due_id         bigint references disclosure_dues (id),        -- 다시 찾아 사유가 없어진 행(NONE)은 비움
    purpose        text check (purpose in ('CONTROL', 'GENERAL', 'PASSIVE')),   -- 비우면 보유 목적을 정하지 않음
    kind           text not null check (kind in ('UP', 'DOWN', 'STEP', 'CHANGE', 'NONE')),
    event_date     date not null,                                 -- 체결일 (계약체결일)
    before_qty     bigint not null check (before_qty >= 0),
    after_qty      bigint not null check (after_qty >= 0),
    related_qty    bigint not null check (related_qty >= 0),
    listed_shares  bigint not null check (listed_shares > 0),
    before_pct     numeric(9, 4) not null,
    after_pct      numeric(9, 4) not null,
    base_pct       numeric(9, 4),                                 -- 마지막으로 보고한 지분율 (변동폭의 기준)
    due_date       date,
    supersedes_id  bigint unique references disclosure_events (event_id),
    detected_by    text not null check (detected_by <> ''),
    detected_at    timestamptz not null default now(),
    check ((kind = 'NONE') = (due_date is null)),
    check (kind = 'NONE' or due_id is not null)
);
create index if not exists disclosure_events_key_idx on disclosure_events (company_id, symbol, rule_code, event_date);

create table if not exists disclosure_filings (
    id          bigserial primary key,
    event_id    bigint not null references disclosure_events (event_id),
    status      text not null check (status in ('FILED', 'NOT_REQUIRED')),
    filed_on    date,
    dart_no     text check (dart_no ~ '^[0-9]{14}$'),
    note        text not null default '',
    recorded_by text not null check (recorded_by <> ''),
    recorded_at timestamptz not null default now(),
    check (status <> 'FILED' or (filed_on is not null and dart_no is not null)),
    check (status <> 'NOT_REQUIRED' or length(btrim(note)) > 0)
);
create index if not exists disclosure_filings_event_idx on disclosure_filings (event_id);

-- 전략 운용 (ERD v2.35, R-128, 스펙 D11): 전략은 계좌 하나에 딸리고(T001부터), 버전마다 원문·명세·명세 해시를 쌓는다.
-- 승인 이력의 마지막 행이 그 버전의 상태다(승인 요청 → 승인·반려, 승인 → 중지, 중지 → 승인 요청).
-- 승인·반려는 그 버전을 쓴 사람이 아닌 사람만(직무 분리). 전략 주문은 결재 요청 한 건이 어느 전략 버전에서 나왔는지다.
create table if not exists strategies (
    strategy_id  text primary key check (strategy_id ~ '^T[0-9]{3}$'),
    account_id   text not null references trading_accounts (account_id),
    name         text not null check (length(btrim(name)) between 1 and 60),
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now()
);
create index if not exists strategies_account_idx on strategies (account_id);

create table if not exists strategy_versions (
    strategy_id  text not null references strategies (strategy_id),
    version      integer not null check (version > 0),
    kind         text not null check (kind in ('MAX_WEIGHT', 'TARGET_WEIGHTS', 'PAIR_SWITCH')),
    source_text  text not null check (length(btrim(source_text)) between 1 and 2000),
    spec         jsonb not null check (jsonb_typeof(spec) ~ '^object$'),
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    note         text not null default '',
    written_by   text not null check (written_by <> ''),
    written_at   timestamptz not null default now(),
    primary key (strategy_id, version),
    check (spec ->> 'kind' = kind)
);

create table if not exists strategy_events (
    id           bigserial primary key,
    strategy_id  text not null,
    version      integer not null,
    action       text not null check (action in ('REQUEST', 'APPROVE', 'REJECT', 'STOP')),
    reason       text not null default '',
    acted_by     text not null check (acted_by <> ''),
    acted_at     timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (action not in ('REJECT', 'STOP') or length(btrim(reason)) > 0)
);
create index if not exists strategy_events_version_idx on strategy_events (strategy_id, version, id);

create table if not exists strategy_orders (
    trade_date   date not null,
    request_no   integer not null,
    strategy_id  text not null,
    version      integer not null,
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    signal_date  date not null,
    inputs       jsonb not null check (jsonb_typeof(inputs) ~ '^object$'),
    created_at   timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (signal_date <= trade_date)
);
create index if not exists strategy_orders_strategy_idx on strategy_orders (strategy_id, signal_date);
-- 공통코드 (v2.1): 코드와 코드명. 원장이 직접 참조하는 코드(계정과목)는 전용 테이블에 둔다.
create table if not exists code_groups (
    group_id    text primary key check (group_id ~ '^[A-Z][A-Z0-9_]{1,39}$'),
    name        text not null check (name <> ''),
    description text,
    used_by     text,
    fixed       boolean not null default true,
    created_at  timestamptz not null default now()
);

create table if not exists common_codes (
    group_id    text not null references code_groups (group_id),
    code        text not null check (code <> ''),
    name        text not null check (name <> ''),
    description text,
    sort_order  integer not null default 0,
    in_use      boolean not null default true,
    updated_at  timestamptz not null default now(),
    primary key (group_id, code)
);

-- R-04: no UPDATE / DELETE / TRUNCATE on ledger tables.
create or replace function ministp_forbid_change() returns trigger language plpgsql as $$
begin
    raise exception 'append-only table %: % is not allowed', tg_table_name, tg_op
        using errcode = 'insufficient_privilege';
end $$;

-- R-50: every journal entry has lines and debits equal credits (checked at commit).
create or replace function ministp_check_entry_balance() returns trigger language plpgsql as $$
declare
    eid bigint := new.entry_id;
    dr bigint; cr bigint; n int;
begin
    select coalesce(sum(debit), 0), coalesce(sum(credit), 0), count(*)
      into dr, cr, n from journal_lines where entry_id = eid;
    if n = 0 or dr <> cr then
        raise exception 'journal entry % unbalanced: % lines, debit %, credit %', eid, n, dr, cr
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

-- AI 작업 (R-129): 사람이 맡긴 일 한 건. 날마다 번호(J0001)를 매기고, 상태는 작업 이력의 마지막 행이다.
create table if not exists ai_jobs (
    job_date      date not null,
    job_no        integer not null check (job_no > 0),
    kind          text not null check (kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV', 'QUICK')),
    screen_id     text not null default '' check (screen_id ~ '^(|STP-[0-9]{4})$'),
    account_id    text references trading_accounts (account_id),
    strategy_id   text references strategies (strategy_id),
    prompt        text not null check (length(btrim(prompt)) between 1 and 4000),
    parent_date   date,
    parent_no     integer,
    requested_by  text not null check (requested_by <> ''),
    requested_at  timestamptz not null default now(),
    primary key (job_date, job_no),
    foreign key (parent_date, parent_no) references ai_jobs (job_date, job_no),
    check (kind in ('CHECK', 'DEV') or account_id is not null)
);
create index if not exists ai_jobs_account_idx on ai_jobs (account_id, job_date);

create table if not exists ai_job_events (
    id         bigserial primary key,
    job_date   date not null,
    job_no     integer not null,
    status     text not null check (status in ('RUNNING', 'DONE', 'QUESTION', 'FAILED', 'CANCELED')),
    message    text not null default '',
    result     jsonb not null default '{}' check (jsonb_typeof(result) ~ '^object$'),
    acted_by   text not null check (acted_by <> ''),
    acted_at   timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);
create index if not exists ai_job_events_job_idx on ai_job_events (job_date, job_no, id);

create table if not exists ai_calls (
    id                bigserial primary key,
    job_date          date not null,
    job_no            integer not null,
    model             text not null check (model ~ '^[a-z0-9][a-z0-9.:-]*$'),
    prompt_name       text not null,
    effort            text not null check (effort in ('low', 'medium', 'high', 'xhigh', 'max')),
    rounds            integer not null check (rounds >= 0),
    tools             text[] not null default '{}',
    sent              jsonb not null check (jsonb_typeof(sent) ~ '^object$'),
    masked            integer not null default 0 check (masked >= 0),
    input_tokens      integer not null default 0 check (input_tokens >= 0),
    output_tokens     integer not null default 0 check (output_tokens >= 0),
    cache_read_tokens integer not null default 0 check (cache_read_tokens >= 0),
    cost_usd          numeric(12, 6) not null default 0 check (cost_usd >= 0),
    cost_won          integer not null default 0 check (cost_won >= 0),
    elapsed_ms        integer not null default 0 check (elapsed_ms >= 0),
    outcome           text not null check (outcome in ('OK', 'ERROR', 'REFUSED', 'BLOCKED')),
    error             text not null default '',
    worker_id         text not null default '',
    called_at         timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);
create index if not exists ai_calls_day_idx on ai_calls (job_date, job_no);

-- MCP 도구 호출 (R-116·R-130, 12/10 사용자 "MCP 서버를 AI 통제 안으로"): Claude 데스크톱·Claude Code 같은 MCP 클라이언트가
-- `ministp mcp` 서버의 읽기 도구를 부를 때마다 한 행. 킬 스위치·법인 AI 설정이 막으면 막음으로 남고 아무것도 나가지 않는다.
create table if not exists mcp_calls (
    id          bigserial primary key,
    session_id  text not null check (session_id <> ''),
    client      text not null default '',
    called_by   text not null check (called_by <> ''),
    account_id  text references trading_accounts (account_id),
    tool        text not null check (tool ~ '^[a-z][a-z_]*$'),
    args        jsonb not null default '{}' check (jsonb_typeof(args) ~ '^object$'),
    rows_out    integer not null default 0 check (rows_out >= 0),
    masked      integer not null default 0 check (masked >= 0),
    sent        text not null default '',
    elapsed_ms  integer not null default 0 check (elapsed_ms >= 0),
    outcome     text not null check (outcome in ('OK', 'ERROR', 'BLOCKED')),
    error       text not null default '',
    called_at   timestamptz not null default now()
);
create index if not exists mcp_calls_at_idx on mcp_calls (called_at);

create table if not exists ai_job_reviews (
    id           bigserial primary key,
    job_date     date not null,
    job_no       integer not null,
    verdict      text not null check (verdict in ('ADOPT', 'HOLD', 'DISMISS')),
    note         text not null default '',
    reviewed_by  text not null check (reviewed_by <> ''),
    reviewed_at  timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

-- AI 통제 (R-130): 법인별 사용·반출·마스킹·위임 허용, 전체 킬 스위치. 마지막 행이 지금 값이다.
create table if not exists ai_company_settings (
    id                bigserial primary key,
    company_id        text not null references companies (company_id),
    ai_enabled        boolean not null,
    external_llm      boolean not null,
    mask_accounts     boolean not null default true,
    mask_names        boolean not null default true,
    attach_files      boolean not null default false,
    mandates_allowed  boolean not null default false,
    reason            text not null check (length(btrim(reason)) > 0),
    set_by            text not null check (set_by <> ''),
    set_at            timestamptz not null default now(),
    check (ai_enabled or not external_llm)
);
create index if not exists ai_company_settings_company_idx on ai_company_settings (company_id, id);

create table if not exists ai_kill_switch (
    id      bigserial primary key,
    active  boolean not null,
    reason  text not null check (length(btrim(reason)) > 0),
    set_by  text not null check (set_by <> ''),
    set_at  timestamptz not null default now()
);

-- AI 운영 (R-130): 작업 종류별 모델(정확한 모델 ID로 고정)과 노력 수준, 하루 호출·비용 한도.
create table if not exists ai_model_settings (
    id          bigserial primary key,
    job_kind    text not null check (job_kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV', 'QUICK')),
    model       text not null check (model ~ '^[a-z0-9][a-z0-9.:-]*$'),
    effort      text not null check (effort in ('low', 'medium', 'high', 'xhigh', 'max')),
    max_tokens  integer not null check (max_tokens between 1024 and 64000),
    reason      text not null check (length(btrim(reason)) > 0),
    set_by      text not null check (set_by <> ''),
    set_at      timestamptz not null default now()
);

create table if not exists ai_limits (
    id              bigserial primary key,
    scope           text not null check (scope in ('ALL', 'COMPANY', 'USER', 'KIND')),
    scope_key       text not null default '',
    daily_calls     integer check (daily_calls > 0),
    daily_cost_won  integer check (daily_cost_won > 0),
    reason          text not null check (length(btrim(reason)) > 0),
    set_by          text not null check (set_by <> ''),
    set_at          timestamptz not null default now(),
    check ((scope = 'ALL') = (scope_key = ''))
);

create table if not exists ai_worker_events (
    id         bigserial primary key,
    worker_id  text not null check (worker_id <> ''),
    host       text not null default '',
    event      text not null check (event in ('START', 'BEAT', 'STOP')),
    note       text not null default '',
    at         timestamptz not null default now()
);
create index if not exists ai_worker_events_worker_idx on ai_worker_events (worker_id, id);

-- 블록 요청서 (R-131): 명세 블록이 없어 번역하지 못한 문장을 블록마다 모은다. 기다리는 전략 수가 우선순위다.
create table if not exists block_requests (
    request_id  text primary key check (request_id ~ '^K[0-9]{3}$'),
    block_code  text not null unique check (block_code ~ '^[a-z][a-z0-9_]{1,39}$'),
    block_kind  text not null check (block_kind in ('SOURCE', 'METRIC', 'CONDITION', 'ACTION', 'TIMING')),
    summary     text not null check (length(btrim(summary)) between 1 and 200),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table if not exists block_request_links (
    id          bigserial primary key,
    request_id  text not null references block_requests (request_id),
    strategy_id text references strategies (strategy_id),
    job_date    date,
    job_no      integer,
    quote       text not null check (length(btrim(quote)) between 1 and 400),
    linked_by   text not null check (linked_by <> ''),
    linked_at   timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

create table if not exists block_request_events (
    id          bigserial primary key,
    request_id  text not null references block_requests (request_id),
    status      text not null check (status in ('REVIEW', 'NEED_DATA', 'OUT_OF_SCOPE', 'BUILDING', 'DONE')),
    note        text not null default '',
    acted_by    text not null check (acted_by <> ''),
    acted_at    timestamptz not null default now()
);

-- 자동 실행 위임 (R-132, D11 S6): 전략 버전 하나에 한도·기간을 붙여 승인권자가 위임한다. 위임된 신호는 그
-- 승인권자 이름으로 결재까지 가고, 다음 영업일에 사람이 사후 확인한다.
create table if not exists strategy_mandates (
    mandate_id     text primary key check (mandate_id ~ '^M[0-9]{3}$'),
    strategy_id    text not null,
    version        integer not null,
    account_id     text not null references trading_accounts (account_id),
    daily_value    bigint not null check (daily_value > 0),
    daily_orders   integer not null check (daily_orders between 1 and 50),
    valid_from     date not null,
    valid_to       date not null,
    note           text not null default '',
    requested_by   text not null check (requested_by <> ''),
    requested_at   timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (valid_from <= valid_to and valid_to <= valid_from + 366)
);

create table if not exists strategy_mandate_events (
    id          bigserial primary key,
    mandate_id  text not null references strategy_mandates (mandate_id),
    action      text not null check (action in ('APPROVE', 'REJECT', 'REVOKE')),
    reason      text not null default '',
    acted_by    text not null check (acted_by <> ''),
    acted_at    timestamptz not null default now(),
    check (action = 'APPROVE' or length(btrim(reason)) > 0)
);

create table if not exists mandate_orders (
    trade_date   date not null,
    request_no   integer not null,
    mandate_id   text not null references strategy_mandates (mandate_id),
    amount       bigint not null check (amount >= 0),
    approved_by  text not null check (approved_by <> ''),
    created_at   timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no)
);

create table if not exists mandate_confirmations (
    trade_date    date not null,
    request_no    integer not null,
    note          text not null default '',
    confirmed_by  text not null check (confirmed_by <> ''),
    confirmed_at  timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references mandate_orders (trade_date, request_no)
);

-- 전략 실험 (R-131, D11 S3): 버전의 명세를 원장에 남은 종가로 돌려 본 결과. 주문·원장과는 상관없다.
create table if not exists strategy_backtests (
    run_id       text primary key check (run_id ~ '^L[0-9]{4}$'),
    strategy_id  text not null,
    version      integer not null,
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    date_from    date not null,
    date_to      date not null,
    capital      bigint not null check (capital > 0),
    result       jsonb not null check (jsonb_typeof(result) ~ '^object$'),
    run_by       text not null check (run_by <> ''),
    run_at       timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (date_from <= date_to)
);

-- 포트폴리오 관리와 정기 리밸런싱 (ERD v2.45, R-152): 자산군 안 종목 목표, 계좌별 리밸런싱 일정, 실행 이력. 셋 다 수정·삭제 금지.
create table if not exists allocation_symbol_targets (
    set_id      bigint not null,
    class_code  text not null,
    symbol      text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    weight_pct  numeric(5, 2) not null check (weight_pct > 0 and weight_pct <= 100),
    primary key (set_id, class_code, symbol),
    foreign key (set_id, class_code) references allocation_targets (set_id, class_code),
    check (class_code <> 'CASH')
);

-- 자산군 안 종목 비중 합계는 100 (트랜잭션 끝에 확인).
create or replace function ministp_symbol_target_total() returns trigger language plpgsql as $$
declare total numeric;
begin
    select sum(weight_pct) into total from allocation_symbol_targets
     where set_id = new.set_id and class_code = new.class_code;
    if total <> 100 then
        raise exception 'allocation target set % class %: symbol weights add up to %, not 100',
            new.set_id, new.class_code, total using errcode = 'check_violation';
    end if;
    return null;
end $$;

create table if not exists rebalance_schedules (
    schedule_id    bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    frequency      text not null check (frequency in ('OFF', 'MONTH_END', 'QUARTER_END', 'HALF_END', 'YEAR_END',
                                                      'MONTH_DAY')),
    month_day      smallint check (month_day between 1 and 31),
    scope          text not null default 'OUT_OF_RANGE' check (scope in ('OUT_OF_RANGE', 'ALL')),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check ((frequency = 'MONTH_DAY') = (month_day is not null))
);
create index if not exists rebalance_schedules_account_idx on rebalance_schedules (account_id, effective_from);

create table if not exists rebalance_runs (
    run_id        bigserial primary key,
    account_id    text not null references trading_accounts (account_id),
    base_date     date not null,
    kind          text not null check (kind in ('SCHEDULED', 'MANUAL')),
    schedule_id   bigint references rebalance_schedules (schedule_id),
    scope         text not null check (scope in ('OUT_OF_RANGE', 'ALL')),
    status        text not null check (status in ('REQUESTED', 'IN_RANGE', 'NO_LINES', 'FAILED')),
    guide_id      text,
    target_set_id bigint references allocation_target_sets (set_id),
    total_assets  bigint,
    drift_pct     numeric(6, 2),
    trade_date    date,
    request_no    integer,
    lines         integer not null default 0 check (lines >= 0),
    note          text not null default '',
    inputs        jsonb not null default '{}' check (jsonb_typeof(inputs) ~ '^object$'),
    run_by        text not null check (run_by <> ''),
    created_at    timestamptz not null default now(),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    check ((status = 'REQUESTED') = (request_no is not null)),
    check ((request_no is null) = (trade_date is null)),
    check (kind = 'MANUAL' or schedule_id is not null),
    check (trade_date is null or trade_date >= base_date)
);
-- 정기 실행은 계좌·기준일마다 한 번 (실패한 실행은 다시 할 수 있어요).
create unique index if not exists rebalance_runs_once on rebalance_runs (account_id, base_date)
    where kind = 'SCHEDULED' and status <> 'FAILED';
create index if not exists rebalance_runs_account_idx on rebalance_runs (account_id, base_date);

-- 공지 규칙 (R-154, v2.47): 사람이 등록한 공지. 자동 공지는 저장하지 않고 그때그때 계산해요.
create table if not exists announcement_rules (
    rule_id     text not null check (rule_id ~ '^N[0-9]{4}$'),
    version     integer not null check (version > 0),
    title       text not null check (length(btrim(title)) between 1 and 60),
    body        text not null default '' check (length(body) <= 1000),
    scope       text not null check (scope in ('COMMON', 'ACCOUNT')),
    account_id  text references trading_accounts (account_id),
    method      text not null check (method in ('DATE', 'RULE')),
    on_date     date,
    until_date  date,
    repeat      text not null default 'NONE' check (repeat in ('NONE', 'MONTHLY', 'YEARLY')),
    source      text check (source in ('SETTLEMENT', 'DIVIDEND_RECORD', 'DIVIDEND_EX', 'DIVIDEND_PAY', 'BOND_PAYMENT',
                                       'REBALANCE', 'DISCLOSURE', 'DERIV_EXPIRY', 'HOLIDAY', 'MONTH_END')),
    filters     jsonb not null default '{}' check (jsonb_typeof(filters) ~ '^object$'),
    shift_days  integer not null default 0 check (abs(shift_days) <= 20),
    level       text not null check (level in ('INFO', 'WARN', 'IMPORTANT')),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (rule_id, version),
    check ((scope = 'ACCOUNT') = (account_id is not null)),
    check (method <> 'DATE' or (on_date is not null and source is null and shift_days = 0 and filters = '{}')),
    check (method <> 'RULE' or (source is not null and on_date is null and until_date is null and repeat = 'NONE')),
    check (until_date is null or (until_date >= on_date and until_date < on_date + 31))
);

-- 규칙마다 마지막 판 (삭제한 규칙은 in_use = false인 판이 마지막이에요).
create or replace view announcement_rules_v as
select distinct on (rule_id) rule_id, version, title, body, scope, account_id, method, on_date, until_date, repeat,
       source, filters, shift_days, level, in_use, set_by, created_at
  from announcement_rules order by rule_id, version desc;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_symbol_targets_total') then
        create constraint trigger allocation_symbol_targets_total after insert on allocation_symbol_targets
            deferrable initially deferred for each row execute function ministp_symbol_target_total();
    end if;
end $$;

do $$
declare t text;
begin
    foreach t in array array['ledger_events', 'journal_entries', 'journal_lines',
                             'position_ledger', 'cash_ledger', 'instruments', 'oms_orders',
                             'oms_order_acks', 'broker_snapshots', 'recon_results',
                             'companies', 'account_status_history', 'day_closes',
                             'audit_log', 'corporate_actions', 'master_loads', 'instrument_master',
                             'app_users', 'user_rights', 'order_requests', 'order_request_lines',
                             'order_approvals', 'order_sends', 'erp_exports', 'erp_export_docs',
                             'erp_export_voids', 'close_checks', 'close_check_steps', 'company_erp_codes',
                             'company_profiles', 'investment_guides', 'guide_limits',
                             'account_guides', 'master_volumes', 'instrument_master_details', 'upload_batches', 'upload_rows',
                             'company_accounts', 'company_account_maps', 'company_template_maps',
                             'company_erp_settings', 'account_openings', 'account_fee_rates', 'institutions',
                             'institution_profiles',
                             'institution_roles', 'institution_loads', 'institution_load_items',
                             'institution_load_ends', 'institution_ids', 'institution_listings', 'institution_industries',
                             'instrument_issuers',
                             'company_institutions', 'ledger_books', 'order_request_allocations',
                             'execution_allocations', 'unallocated_executions', 'allocation_ratios', 'allocation_ratio_books',
                             'allocation_ratio_events', 'account_allocation_history', 'allocation_fixes',
                             'allocation_fix_decisions', 'book_guides', 'instrument_asset_classes',
                             'allocation_target_sets', 'allocation_targets',
                             'disclosure_rules', 'disclosure_rule_versions', 'disclosure_dues',
                             'company_hold_purposes', 'related_holdings', 'disclosure_events',
                             'disclosure_filings', 'book_journal_entries', 'book_journal_lines', 'cash_allocations',
                             'book_cash_move_requests', 'book_cash_move_decisions',
                             'group_orders', 'group_order_requests', 'account_company_history', 'account_book_maps',
                             'strategies', 'strategy_versions', 'strategy_events',
                             'strategy_orders', 'ai_jobs', 'ai_job_events', 'ai_calls', 'mcp_calls', 'ai_job_reviews',
                             'ai_company_settings', 'ai_kill_switch', 'ai_model_settings', 'ai_limits',
                             'ai_worker_events', 'block_requests', 'block_request_links', 'block_request_events',
                             'strategy_mandates', 'strategy_mandate_events', 'mandate_orders',
                             'mandate_confirmations', 'strategy_backtests',
                             'asset_rules', 'bond_issues', 'bond_cashflows', 'bond_position_ledger',
                             'bond_orders', 'bond_order_acks', 'bond_order_cancels',
                             'bond_order_requests', 'bond_order_approvals', 'bond_order_send_fails',
                             'valuation_prices', 'valuation_price_decisions',
                             'allocation_symbol_targets', 'rebalance_schedules', 'rebalance_runs', 'etf_pdf_loads', 'etf_pdf_items',
                             'app_user_profiles', 'screen_roles', 'screen_role_versions', 'role_screens',
                             'user_roles', 'app_user_credentials', 'login_events',
                             'announcement_rules', 'term_products', 'term_position_ledger', 'asset_recons'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()',
                           t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()',
                           t || '_no_truncate', t);
        end if;
    end loop;
    if not exists (select 1 from pg_trigger where tgname = 'journal_entries_balanced') then
        create constraint trigger journal_entries_balanced after insert on journal_entries
            deferrable initially deferred for each row execute function ministp_check_entry_balance();
        create constraint trigger journal_lines_balanced after insert on journal_lines
            deferrable initially deferred for each row execute function ministp_check_entry_balance();
    end if;
end $$;

-- R-78: a closed day takes no more entries. An entry, a cash row or another close dated on or
-- before a close of the same account is refused, whoever tries (the program books a correction
-- on the open day instead).
create or replace function ministp_forbid_closed_day() returns trigger language plpgsql as $$
begin
    if exists (select 1 from day_closes c where c.account_id = new.account_id and c.date >= new.date) then
        raise exception '%: % is inside a closed day of account % (book a correction on the open day)',
            tg_table_name, new.date, new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    foreach t in array array['journal_entries', 'cash_ledger', 'day_closes'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_closed_day') then
            execute format('create trigger %I before insert on %I
                            for each row execute function ministp_forbid_closed_day()', t || '_closed_day', t);
        end if;
    end loop;
end $$;

-- 감사 로그의 해시 사슬. 한 행의 해시는 앞 행의 해시와 자기 내용 전체로 계산한다.
-- 가운데 행을 고치거나 지우면 그 뒤의 사슬이 맞지 않게 된다 (verify가 확인).
create or replace function ministp_audit_hash(prev text, r audit_log) returns text language sql stable as $$
    select encode(sha256(convert_to(jsonb_build_array(
        prev, r.id, to_char(r.at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), r.channel, r.actor,
        r.action, r.outcome, r.account_id, r.target, r.detail, r.message)::text, 'UTF8')), 'hex')
$$;

create or replace function ministp_audit_chain() returns trigger language plpgsql as $$
declare
    last_id bigint; last_hash text;
begin
    perform pg_advisory_xact_lock(7412002);   -- one row at a time: the chain has one end
    select id, hash into last_id, last_hash from audit_log order by id desc limit 1;
    new.id := coalesce(last_id, 0) + 1;
    new.at := clock_timestamp();
    new.prev_hash := coalesce(last_hash, repeat('0', 64));
    new.hash := ministp_audit_hash(new.prev_hash, new);
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'audit_log_chain') then
        create trigger audit_log_chain before insert on audit_log
            for each row execute function ministp_audit_chain();
    end if;
end $$;

-- 결재 흐름 (ERD v2.8, R-100): 요청 → 승인·반려·취소, 만료. 승인된 요청의 줄마다 전송·전송 실패 한 번. 그 밖의 순서는 DB가 거부한다.
-- 같은 요청에 두 사람이 동시에 손대도 하나만 통과하도록 요청마다 잠그고 읽는다.
-- 요청과 취소는 작성자만, 셀프 승인 표시는 DB가 작성자와 승인자를 비교해 채운다(프로그램이 넣은 값은 무시).
create or replace function ministp_order_approval_flow() returns trigger language plpgsql as $$
declare
    last_action text;
    writer text;
    key text := new.trade_date || '-' || new.request_no;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.order_request:' || key));
    select created_by into writer from order_requests where trade_date = new.trade_date and request_no = new.request_no;
    select action into last_action from order_approvals
     where trade_date = new.trade_date and request_no = new.request_no order by id desc limit 1;
    if not ((new.action = 'REQUEST' and last_action is null)
         or (new.action in ('APPROVE', 'REJECT') and last_action = 'REQUEST')
         or (new.action in ('CANCEL', 'EXPIRE') and last_action in ('REQUEST', 'APPROVE'))) then
        raise exception 'order request %: % after % is not allowed', key, new.action,
            coalesce(last_action, 'nothing') using errcode = 'check_violation';
    end if;
    if new.action in ('CANCEL', 'EXPIRE') and exists (select 1 from order_sends s
            where s.trade_date = new.trade_date and s.request_no = new.request_no) then
        raise exception 'order request %: % after a line was sent is not allowed', key, new.action
            using errcode = 'check_violation';
    end if;
    if new.action = 'REQUEST' and not exists (select 1 from order_request_lines l
            where l.trade_date = new.trade_date and l.request_no = new.request_no) then
        raise exception 'order request %: no lines', key using errcode = 'check_violation';
    end if;
    if new.action in ('REQUEST', 'CANCEL') and new.actor is distinct from writer then
        raise exception 'order request %: only its writer % may %', key, writer, new.action
            using errcode = 'check_violation';
    end if;
    new.self_approved := new.action = 'APPROVE' and new.actor = writer;
    return new;
end $$;

-- 줄은 요청과 함께 쓰고(결재 요청 전), 결재가 시작된 요청에는 줄을 더하지 못한다.
create or replace function ministp_order_lines_fixed() returns trigger language plpgsql as $$
begin
    if exists (select 1 from order_approvals a where a.trade_date = new.trade_date and a.request_no = new.request_no) then
        raise exception 'order request %-%: lines are fixed once it is requested', new.trade_date, new.request_no
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 전송은 승인된 요청의 줄마다 한 번 (R-101). 승인 뒤 취소·만료와 겹치지 않게 같은 잠금을 잡는다.
create or replace function ministp_order_send_flow() returns trigger language plpgsql as $$
declare
    last_action text;
    key text := new.trade_date || '-' || new.request_no;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.order_request:' || key));
    select action into last_action from order_approvals
     where trade_date = new.trade_date and request_no = new.request_no order by id desc limit 1;
    if last_action is distinct from 'APPROVE' then
        raise exception 'order request %: % after % is not allowed', key, new.outcome,
            coalesce(last_action, 'nothing') using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'order_approvals_flow') then
        create trigger order_approvals_flow before insert on order_approvals
            for each row execute function ministp_order_approval_flow();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'order_request_lines_fixed') then
        create trigger order_request_lines_fixed before insert on order_request_lines
            for each row execute function ministp_order_lines_fixed();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'order_sends_flow') then
        create trigger order_sends_flow before insert on order_sends
            for each row execute function ministp_order_send_flow();
    end if;
end $$;

-- 채권 결재 흐름 (ERD v2.43, R-147): 주식 결재(ministp_order_approval_flow)와 같은 순서를 DB가 지킨다.
-- 요청 → 승인·반려·취소, 만료. 요청과 취소는 작성자만, 셀프 승인 표시는 DB가 채운다. 주문이 나갔거나 전송 실패로
-- 끝난 요청은 취소·만료하지 못한다.
create or replace function ministp_bond_approval_flow() returns trigger language plpgsql as $$
declare
    last_action text;
    writer text;
    key text := new.trade_date || '-' || new.request_no;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.bond_request:' || key));
    select created_by into writer from bond_order_requests where trade_date = new.trade_date and request_no = new.request_no;
    select action into last_action from bond_order_approvals
     where trade_date = new.trade_date and request_no = new.request_no order by id desc limit 1;
    if not ((new.action = 'REQUEST' and last_action is null)
         or (new.action in ('APPROVE', 'REJECT') and last_action = 'REQUEST')
         or (new.action in ('CANCEL', 'EXPIRE') and last_action in ('REQUEST', 'APPROVE'))) then
        raise exception 'bond order request %: % after % is not allowed', key, new.action,
            coalesce(last_action, 'nothing') using errcode = 'check_violation';
    end if;
    if new.action in ('CANCEL', 'EXPIRE') and (
            exists (select 1 from bond_orders o where o.request_date = new.trade_date and o.request_no = new.request_no)
         or exists (select 1 from bond_order_send_fails f where f.trade_date = new.trade_date and f.request_no = new.request_no)) then
        raise exception 'bond order request %: % after it was sent is not allowed', key, new.action
            using errcode = 'check_violation';
    end if;
    if new.action in ('REQUEST', 'CANCEL') and new.actor is distinct from writer then
        raise exception 'bond order request %: only its writer % may %', key, writer, new.action
            using errcode = 'check_violation';
    end if;
    new.self_approved := new.action = 'APPROVE' and new.actor = writer;
    return new;
end $$;

-- 전송은 승인된 요청마다 한 번 (R-148): 주문 한 건이 나가거나 전송 실패 한 줄이 남는다. 요청의 종목·매매구분·액면·
-- 지정가·장부·계좌와 다른 주문은 그 요청으로 나가지 못한다.
create or replace function ministp_bond_send_flow() returns trigger language plpgsql as $$
declare
    last_action text;
    day date;
    q bond_order_requests%rowtype;
    key text;
begin
    if tg_table_name = 'bond_orders' then
        if new.request_no is null then
            return new;
        end if;
        day := new.request_date;
    else
        day := new.trade_date;
    end if;
    key := day || '-' || new.request_no;
    perform pg_advisory_xact_lock(hashtext('ministp.bond_request:' || key));
    select action into last_action from bond_order_approvals
     where trade_date = day and request_no = new.request_no order by id desc limit 1;
    if last_action is distinct from 'APPROVE' then
        raise exception 'bond order request %: sending after % is not allowed', key,
            coalesce(last_action, 'nothing') using errcode = 'check_violation';
    end if;
    if exists (select 1 from bond_orders o where o.request_date = day and o.request_no = new.request_no)
       or exists (select 1 from bond_order_send_fails f where f.trade_date = day and f.request_no = new.request_no) then
        raise exception 'bond order request %: already sent', key using errcode = 'check_violation';
    end if;
    if tg_table_name = 'bond_orders' then
        select * into q from bond_order_requests where trade_date = day and request_no = new.request_no;
        if (q.account_id, q.symbol, q.side, q.face, q.limit_price, q.trade_date) is distinct from
           (new.account_id, new.symbol, new.side, new.face, new.limit_price, new.trade_date)
           or q.book_id is distinct from new.book_id then
            raise exception 'bond order %: differs from its request %', new.client_id, key using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'bond_order_approvals_flow') then
        create trigger bond_order_approvals_flow before insert on bond_order_approvals
            for each row execute function ministp_bond_approval_flow();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'bond_orders_send_flow') then
        create trigger bond_orders_send_flow before insert on bond_orders
            for each row execute function ministp_bond_send_flow();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'bond_order_send_fails_flow') then
        create trigger bond_order_send_fails_flow before insert on bond_order_send_fails
            for each row execute function ministp_bond_send_flow();
    end if;
end $$;

-- R-104: 같은 전표를 ERP로 두 번 내지 않는다.
-- 무효가 아닌 내보내기에 같은 증빙번호가 있거나, 같은 계좌·같은 날이 다른 단위로 나갔으면 거부한다.
-- 건별과 일별 합계를 같은 날에 함께 올리면 ERP에 그날이 두 번 잡히기 때문이다. 계좌·날마다 잠그고 읽는다.
create or replace function ministp_erp_doc_once() returns trigger language plpgsql as $$
declare
    my_unit text;
    clash text;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.erp:' || new.account_id || ':' || new.doc_date));
    select unit into my_unit from erp_exports where export_id = new.export_id;
    if exists (select 1 from erp_export_voids v where v.export_id = new.export_id) then
        raise exception 'erp export %: already void', new.export_id using errcode = 'check_violation';
    end if;
    select d.doc_no || ' (내보내기 ' || d.export_id || ')' into clash
      from erp_export_docs d join erp_exports e using (export_id)
     where d.export_id <> new.export_id
       and not exists (select 1 from erp_export_voids v where v.export_id = d.export_id)
       and (d.doc_no = new.doc_no or (d.account_id = new.account_id and d.doc_date = new.doc_date and e.unit <> my_unit))
     limit 1;
    if clash is not null then
        raise exception 'erp document % % already exported as %', new.doc_no, new.account_id, clash
            using errcode = 'unique_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'erp_export_docs_once') then
        create trigger erp_export_docs_once before insert on erp_export_docs
            for each row execute function ministp_erp_doc_once();
    end if;
end $$;

-- R-105: 마감 점검 단계 기준은 고치되 지우지 않는다(지난 점검 결과가 가리킴). 단계 코드도 바꾸지 않는다.
create or replace function ministp_guard_close_steps() returns trigger language plpgsql as $$
begin
    if tg_op = 'UPDATE' and new.step_code = old.step_code then
        new.updated_at := now();
        return new;
    end if;
    raise exception 'close_steps: % of a step is not allowed (rename it or switch it off)', lower(tg_op)
        using errcode = 'insufficient_privilege';
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'close_steps_guard') then
        create trigger close_steps_guard before update or delete on close_steps
            for each row execute function ministp_guard_close_steps();
        create trigger close_steps_no_truncate before truncate on close_steps
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

insert into close_steps (step_code, name, sort_order, in_use, required, screen, asset_type, description) values
    ('SETTLEMENT', '결제', 1, true, true, 'STP-3400', null, '그날 결제일인 체결이 모두 결제됐는지'),
    ('ORDERS', '주문·체결', 2, true, true, 'STP-1200', null, '낸 주문마다 접수·체결·결제 진행'),
    ('DIVIDENDS', '배당', 3, true, true, 'STP-3200', null, '그날 인식·입금할 배당이 기록됐는지 (R-57~59)'),
    ('PRICES', '시세', 4, true, true, 'STP-2300', null, '보유 종목 종가를 받았고 크게 튄 값이 없는지'),
    ('NAV', '순자산', 5, true, true, 'STP-2210', null, '순자산을 냈고 그 변동이 분개로 설명되는지'),
    ('RECON', '증권사 대사', 6, true, true, 'STP-2100', null, '일 마감 대사의 불일치를 모두 판단했는지'),
    ('BOOKS', '장부 배분', 7, true, true, 'STP-1410', null, '배분 계좌만: 미배분 체결을 모두 확정했고 계좌 보유 = 장부 보유 합인지 (R-120)'),
    ('DAY_CLOSE', '일 마감', 8, true, true, 'STP-2200', null, '장부를 그날까지 마감했는지 (R-77)'),
    ('ERP_EXPORT', 'ERP 전송', 9, true, false, null, null, '그날 전표를 ERP로 내보냈는지 (R-104). 기본은 선택 단계'),
    ('INTEGRITY', '원장 내부 대사', 10, true, true, 'STP-2110', null, '지금 원장이 이벤트를 다시 계산한 결과와 같은지')
on conflict (step_code) do nothing;

-- R-107: 한도 종류는 고치되 지우지 않는다(지침의 한도 행이 가리킴). 종류 코드와 계산 방식도 바꾸지 않는다.
create or replace function ministp_guard_limit_kinds() returns trigger language plpgsql as $$
begin
    if tg_op = 'UPDATE' and new.kind_code = old.kind_code and new.measure = old.measure
       and new.created_by = old.created_by and new.created_at = old.created_at then
        new.updated_at := now();
        return new;
    end if;
    raise exception 'limit_kinds: % of a kind is not allowed (rename it, change its breach value or switch it off)',
        lower(tg_op) using errcode = 'insufficient_privilege';
end $$;

-- R-107: 한도 값의 단위는 종류의 계산 방식을 따른다 (비율은 100 이하, 금액은 원 단위, 주의 종목은 1=켬).
create or replace function ministp_guide_limit_unit() returns trigger language plpgsql as $$
declare m text;
begin
    select measure into m from limit_kinds where kind_code = new.limit_kind;
    if m is null or new.limit_value is null
       or (m in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION', 'VOLUME_SHARE') and new.limit_value <= 100)
       or (m in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') and new.limit_value = trunc(new.limit_value))
       or (m = 'FLAGGED_BUY' and new.limit_value = 1) then
        return new;
    end if;
    raise exception 'guide_limits: % does not fit the measure % of %', new.limit_value, m, new.limit_kind
        using errcode = 'check_violation';
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'limit_kinds_guard') then
        create trigger limit_kinds_guard before update or delete on limit_kinds
            for each row execute function ministp_guard_limit_kinds();
        create trigger limit_kinds_no_truncate before truncate on limit_kinds
            for each statement execute function ministp_forbid_change();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'guide_limits_unit') then
        create trigger guide_limits_unit before insert on guide_limits
            for each row execute function ministp_guide_limit_unit();
    end if;
end $$;

-- 한도 종류 (ministp.limits.MEASURES와 같은 코드로 시작, 사용자가 더해요)
insert into limit_kinds (kind_code, name, measure, breach_value, breach_basis, sort_order, description, created_by) values
    ('SYMBOL_WEIGHT', '종목당 비중', 'SYMBOL_WEIGHT', null, null, 1, '한 종목에 총자산의 몇 %까지 쓰나', 'migration'),
    ('TOTAL_STOCK', '총 투자한도', 'TOTAL_STOCK', null, null, 2, '주식·ETF에 쓰는 돈의 합계 상한', 'migration'),
    ('DAILY_BUY', '일일 매수 한도', 'DAILY_BUY', null, null, 3, '하루에 사는 금액의 상한', 'migration'),
    ('ORDER_VALUE', '1회 주문 금액', 'ORDER_VALUE', null, null, 4, '주문 한 줄 금액의 상한', 'migration'),
    ('OWNERSHIP', '지분율', 'OWNERSHIP', 5, '자본시장법 대량보유 보고: 5% 이상 보유하면 5영업일 안에 보고', 5,
     '상장주식수 대비 법인 전체 보유', 'migration'),
    ('PRICE_DEVIATION', '가격 괴리', 'PRICE_DEVIATION', 30, '거래소 가격제한폭 ±30% (전일 종가 기준)', 6,
     '지정가가 현재가에서 벗어난 정도', 'migration'),
    ('FLAGGED_BUY', '주의 종목 매수 막기', 'FLAGGED_BUY', null, null, 7,
     '거래정지·정리매매·관리종목·투자경고·투자위험 종목은 사지 않음', 'migration'),
    ('VOLUME_SHARE', '거래량 대비 비율', 'VOLUME_SHARE', null, null, 8, '전일 거래량의 몇 %까지 사고파나 (v2.17)', 'migration')
on conflict (kind_code) do nothing;

-- R-123: 변동폭은 CROSS_STEP 기준선에만 있고 반드시 있어야 한다.
create or replace function ministp_disclosure_step() returns trigger language plpgsql as $$
declare m text;
begin
    select method into m from disclosure_rules where rule_code = new.rule_code;
    if (m = 'CROSS_STEP') = (new.step_pct is not null) then
        return new;
    end if;
    raise exception 'disclosure_rule_versions: step_pct is required for CROSS_STEP and only for it (rule %, method %)',
        new.rule_code, m using errcode = 'check_violation';
end $$;
do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'disclosure_rule_versions_step') then
        create trigger disclosure_rule_versions_step before insert on disclosure_rule_versions
            for each row execute function ministp_disclosure_step();
    end if;
end $$;

-- R-128: 버전 번호는 1부터 빈칸 없이, 승인 이력은 차례대로, 승인·반려는 쓴 사람이 아닌 사람만.
create or replace function ministp_strategy_version_next() returns trigger language plpgsql as $$
declare last_no integer;
begin
    select max(version) into last_no from strategy_versions where strategy_id = new.strategy_id;
    if new.version <> coalesce(last_no, 0) + 1 then
        raise exception 'strategy %: next version is %, not %', new.strategy_id, coalesce(last_no, 0) + 1, new.version
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_strategy_event_order() returns trigger language plpgsql as $$
declare
    prev text;
    author text;
begin
    select coalesce((select action from strategy_events where strategy_id = new.strategy_id and version = new.version
                     order by id desc limit 1), '') into prev;
    if not ((new.action = 'REQUEST' and prev in ('', 'STOP'))
            or (new.action in ('APPROVE', 'REJECT') and prev = 'REQUEST')
            or (new.action = 'STOP' and prev = 'APPROVE')) then
        raise exception 'strategy % v%: % cannot follow %', new.strategy_id, new.version, new.action,
            case prev when '' then 'nothing' else prev end
            using errcode = 'check_violation';
    end if;
    if new.action in ('APPROVE', 'REJECT') then
        select written_by into author from strategy_versions where strategy_id = new.strategy_id and version = new.version;
        if author = new.acted_by then
            raise exception 'strategy % v%: the author % cannot approve or reject it', new.strategy_id, new.version, author
                using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

-- R-128: 전략 주문은 그 버전의 명세 해시로, 전략 계좌의 결재 요청에만.
create or replace function ministp_strategy_order_match() returns trigger language plpgsql as $$
declare
    want_hash text;
    want_account text;
    got_account text;
begin
    select v.spec_hash, s.account_id into want_hash, want_account
      from strategy_versions v join strategies s using (strategy_id)
     where v.strategy_id = new.strategy_id and v.version = new.version;
    select account_id into got_account from order_requests where trade_date = new.trade_date and request_no = new.request_no;
    if new.spec_hash <> want_hash or got_account <> want_account then
        raise exception 'strategy order %-%: spec hash or account does not match strategy % v%',
            new.trade_date, new.request_no, new.strategy_id, new.version using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'strategy_versions_next') then
        create trigger strategy_versions_next before insert on strategy_versions
            for each row execute function ministp_strategy_version_next();
        create trigger strategy_events_order before insert on strategy_events
            for each row execute function ministp_strategy_event_order();
        create trigger strategy_orders_match before insert on strategy_orders
            for each row execute function ministp_strategy_order_match();
    end if;
end $$;

-- R-129: 작업 이력은 차례대로(시작 → 끝 한 번, 시작 전에만 취소). R-132: 위임은 요청자·버전 작성자가 아닌 사람이
-- 승인·반려하고, 승인된 위임만 거둬들인다. 위임 주문의 승인자는 위임을 승인한 사람이다.
create or replace function ministp_ai_job_event_order() returns trigger language plpgsql as $$
declare prev text;
begin
    select coalesce((select status from ai_job_events where job_date = new.job_date and job_no = new.job_no
                     order by id desc limit 1), '') into prev;
    if not ((new.status in ('RUNNING', 'CANCELED') and prev = '')
            or (new.status in ('DONE', 'QUESTION', 'FAILED') and prev = 'RUNNING')) then
        raise exception 'ai job % %: % cannot follow %', new.job_date, new.job_no, new.status,
            case prev when '' then 'nothing' else prev end using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_mandate_event_order() returns trigger language plpgsql as $$
declare
    prev text;
    asker text;
    author text;
begin
    select coalesce((select action from strategy_mandate_events where mandate_id = new.mandate_id
                     order by id desc limit 1), '') into prev;
    if not ((new.action in ('APPROVE', 'REJECT') and prev = '') or (new.action = 'REVOKE' and prev = 'APPROVE')) then
        raise exception 'mandate %: % cannot follow %', new.mandate_id, new.action,
            case prev when '' then 'nothing' else prev end using errcode = 'check_violation';
    end if;
    if new.action in ('APPROVE', 'REJECT') then
        select m.requested_by, v.written_by into asker, author
          from strategy_mandates m join strategy_versions v using (strategy_id, version)
         where m.mandate_id = new.mandate_id;
        if new.acted_by in (asker, author) then
            raise exception 'mandate %: % asked for it or wrote the version and cannot approve or reject it',
                new.mandate_id, new.acted_by using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_mandate_order_match() returns trigger language plpgsql as $$
declare
    approver text;
    want_account text;
    got_account text;
begin
    select e.acted_by, m.account_id into approver, want_account
      from strategy_mandates m join strategy_mandate_events e using (mandate_id)
     where m.mandate_id = new.mandate_id and e.action = 'APPROVE';
    select account_id into got_account from order_requests where trade_date = new.trade_date and request_no = new.request_no;
    if approver is null or new.approved_by <> approver or got_account <> want_account then
        raise exception 'mandate order %-%: mandate % is not approved, or approver or account does not match',
            new.trade_date, new.request_no, new.mandate_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'ai_job_events_order') then
        create trigger ai_job_events_order before insert on ai_job_events
            for each row execute function ministp_ai_job_event_order();
        create trigger strategy_mandate_events_order before insert on strategy_mandate_events
            for each row execute function ministp_mandate_event_order();
        create trigger mandate_orders_match before insert on mandate_orders
            for each row execute function ministp_mandate_order_match();
    end if;
end $$;

-- 처음 공시 기준선 셋 (마이그레이션 0026과 같아요). 기준선이 하나라도 있으면 넣지 않아요(사용자가 관리).
do $$
begin
    if not exists (select 1 from disclosure_rules) then
        insert into disclosure_rules (rule_code, method, sort_order, created_by) values
            ('LARGE_HOLDING', 'CROSS_STEP', 1, 'migration'),
            ('MAJOR_HOLDER', 'CROSS_ANY', 2, 'migration'),
            ('MERGER_FILING', 'CROSS_UP', 3, 'migration');
        insert into disclosure_rule_versions (rule_code, effective_from, name, threshold_pct, step_pct, basis, in_use, reason, set_by)
        values
            ('LARGE_HOLDING', '2000-01-01', '대량보유 보고', 5, 1, '자본시장법 147조, 시행령 154조 (5% 이상 보유, 1%p 이상 변동)',
             true, '처음 기준선', 'migration'),
            ('MAJOR_HOLDER', '2000-01-01', '주요주주 소유상황 보고', 10, null, '자본시장법 173조 (10% 이상 주요주주, 변동마다)',
             true, '처음 기준선', 'migration'),
            ('MERGER_FILING', '2000-01-01', '기업결합 신고', 15, null, '공정거래법 기업결합 신고 (상장사 15%, 회사 규모 요건 확인)',
             false, '처음 기준선 (회사 규모 요건이 있어 끈 채로 시작)', 'migration');
        insert into disclosure_dues (rule_code, purpose, effective_from, due_kind, due_n, reason, set_by) values
            ('LARGE_HOLDING', 'ANY', '2000-01-01', 'BUSINESS_DAYS', 5, '처음 기한 (경영권 영향 목적·목적 미지정)', 'migration'),
            ('LARGE_HOLDING', 'GENERAL', '2000-01-01', 'BUSINESS_DAYS', 10, '처음 기한 (단순투자 아님, 시행령 154조 3항 2호)', 'migration'),
            ('LARGE_HOLDING', 'PASSIVE', '2000-01-01', 'NEXT_MONTH_DAY', 10, '처음 기한 (단순투자, 시행령 154조 3항 1호)', 'migration'),
            ('MAJOR_HOLDER', 'ANY', '2000-01-01', 'BUSINESS_DAYS', 5, '처음 기한', 'migration'),
            ('MERGER_FILING', 'ANY', '2000-01-01', 'CALENDAR_DAYS', 30, '처음 기한 (사후 신고)', 'migration');
    end if;
end $$;

-- 계정과목표 v2 (ERD v2.13): 사용 중지한 계정으로는 새 분개 줄이 들어가지 않는다.
create or replace function ministp_account_in_use() returns trigger language plpgsql as $$
begin
    if not (select in_use from accounts_chart where code = new.account_code) then
        raise exception 'account % is retired: no new journal line may use it', new.account_code
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'journal_lines_account_in_use') then
        create trigger journal_lines_account_in_use before insert on journal_lines
            for each row execute function ministp_account_in_use();
    end if;
end $$;

-- A code is renamed or switched off, never removed: old rows still carry it.
create or replace function ministp_guard_codes() returns trigger language plpgsql as $$
begin
    if tg_op = 'UPDATE' and tg_table_name = 'common_codes' then
        if new.group_id = old.group_id and new.code = old.code then
            new.updated_at := now();
            return new;
        end if;
    elsif tg_op = 'UPDATE' then
        if new.group_id = old.group_id and new.fixed = old.fixed then
            return new;
        end if;
    end if;
    raise exception 'code table %: % is not allowed (a code is renamed or switched off, never removed)',
        tg_table_name, tg_op using errcode = 'insufficient_privilege';
end $$;

do $$
declare t text;
begin
    foreach t in array array['code_groups', 'common_codes'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_guard') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_guard_codes()', t || '_guard', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_guard_codes()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

create or replace view account_balances_v as
select t.account_id, a.code, a.name, a.normal_side,
       case when a.normal_side = 'D'
            then coalesce(sum(l.debit - l.credit), 0)
            else coalesce(sum(l.credit - l.debit), 0) end as balance
  from trading_accounts t
 cross join accounts_chart a
  left join journal_entries e on e.account_id = t.account_id
  left join journal_lines l on l.entry_id = e.entry_id and l.account_code = a.code
 group by t.account_id, a.code, a.name, a.normal_side;

create or replace view positions_v as
select account_id, symbol, sum(qty_delta) as qty, sum(cost_delta) as book_cost
  from position_ledger group by account_id, symbol having sum(qty_delta) <> 0;

-- ERD v2.40 (R-135): 채권 보유 = 채권 보유 원장의 합. 다 팔았어도 받을 이표(미수수익)가 남아 있으면 보인다.
create or replace view bond_positions_v as
select account_id, symbol, sum(face_delta) as face, sum(cost_delta) as book_cost, sum(accrued_delta) as accrued,
       coalesce(sum(realized_pnl), 0) as realized_pnl, sum(interest) as interest, sum(tax) as tax
  from bond_position_ledger group by account_id, symbol
having sum(face_delta) <> 0 or sum(accrued_delta) <> 0;

-- ERD v2.56 (R-164): 단기금융 계약 = 보유 원장의 합. 상환이 끝난 계약도 보인다(원금 0, 끝난 날). 가입 조건은 첫 가입 이벤트에서.
create or replace view term_holdings_v as
select l.account_id, l.holding_id, p.payload ->> 'product_id' as product_id, min(l.date) as opened_on,
       (p.payload ->> 'maturity')::date as maturity, sum(l.principal_delta) as principal,
       sum(l.accrued_delta) as accrued, sum(l.interest) as interest, sum(l.tax) as tax,
       case when sum(l.principal_delta) = 0 then max(l.date) filter (where l.kind = 'REDEEM') end as closed_on,
       sum(l.units_delta) as units, sum(l.valuation_delta) as valuation   -- v2.59 (R-167): MMF
  from term_position_ledger l
  join lateral (select e.payload from ledger_events e where e.account_id = l.account_id
                   and e.event_type = 'TermPlacementEvent' and e.payload ->> 'holding_id' = l.holding_id
                 order by e.seq limit 1) p on true
 group by l.account_id, l.holding_id, p.payload;

create or replace view cash_balance_v as
select t.account_id, coalesce(sum(c.amount), 0) as balance
  from trading_accounts t left join cash_ledger c on c.account_id = t.account_id
 group by t.account_id;

create or replace view account_status_v as
select t.account_id, t.company_id, t.alias, s.status, s.effective_from
  from trading_accounts t
  join lateral (select h.status, h.effective_from from account_status_history h
                 where h.account_id = t.account_id order by h.effective_from desc, h.id desc limit 1) s on true;

create or replace view company_positions_v as
select t.company_id, p.symbol, sum(p.qty_delta) as qty, sum(p.cost_delta) as book_cost
  from position_ledger p join trading_accounts t on t.account_id = p.account_id
 group by t.company_id, p.symbol having sum(p.qty_delta) <> 0;

-- ABOR (스펙 D6, R-79): 마지막 마감이 남긴 장부. 그 뒤에 쌓인 이벤트는 들어 있지 않다.
create or replace view last_close_v as
select distinct on (account_id) account_id, date, event_seq, net_assets, units, nav_per_1000, closed_at
  from day_closes order by account_id, date desc;

create or replace view abor_positions_v as
select c.account_id, c.date as closed_date, p.symbol, sum(p.qty_delta) as qty, sum(p.cost_delta) as book_cost
  from last_close_v c join position_ledger p on p.account_id = c.account_id and p.event_seq <= c.event_seq
 group by c.account_id, c.date, p.symbol having sum(p.qty_delta) <> 0;

-- IBOR와 ABOR의 차이는 이 이벤트들로만 설명된다.
create or replace view unclosed_events_v as
select e.account_id, e.seq, e.event_type, e.recorded_at
  from ledger_events e left join last_close_v c on c.account_id = e.account_id
 where c.event_seq is null or e.seq > c.event_seq;

-- 권리 목록과 계좌별 배당 현황 (ERD v2.4). 배당 현황은 원장 이벤트에서 바로 읽는다.
create or replace view corporate_actions_v as
select a.action_id, a.symbol, a.action_type, a.record_date, a.pay_date, a.amount_per_share, a.note,
       a.registered_at, c.registered_at as canceled_at, c.note as cancel_reason, a.shares_from, a.shares_to
  from corporate_actions a left join corporate_actions c on c.cancels_id = a.action_id
 where a.action_type <> 'CANCEL';

-- 계좌별 수량 변경 권리 반영 내역 (ERD v2.28, R-126). 원장 이벤트에서 바로 읽는다.
create or replace view share_changes_v as
select e.account_id, (e.payload ->> 'action_id')::bigint as action_id, e.payload ->> 'symbol' as symbol,
       e.payload ->> 'kind' as kind, (e.payload ->> 'effective')::date as effective,
       (e.payload ->> 'date')::date as booked_on, (e.payload ->> 'base_qty')::bigint as base_qty,
       (e.payload ->> 'qty_delta')::bigint as qty_delta, e.seq as event_seq
  from ledger_events e
 where e.event_type = 'ShareChangeEvent';

create or replace view dividends_v as
select e.account_id, (e.payload ->> 'action_id')::bigint as action_id, max(e.payload ->> 'symbol') as symbol,
       max((e.payload ->> 'qty')::bigint) filter (where e.event_type = 'DividendAccrualEvent') as qty,
       coalesce(max((e.payload ->> 'gross')::bigint) filter (where e.event_type = 'DividendAccrualEvent'), 0)
           as accrued_gross,
       max((e.payload ->> 'date')::date) filter (where e.event_type = 'DividendAccrualEvent') as accrued_on,
       max((e.payload ->> 'gross')::bigint) filter (where e.event_type = 'DividendPaymentEvent') as paid_gross,
       max((e.payload ->> 'tax')::bigint) filter (where e.event_type = 'DividendPaymentEvent') as tax,
       max((e.payload ->> 'date')::date) filter (where e.event_type = 'DividendPaymentEvent') as paid_on,
       max((e.payload ->> 'date')::date) filter (where e.event_type = 'DividendCancelEvent') as canceled_on,
       case when bool_or(e.event_type = 'DividendCancelEvent') then 'CANCELED'
            when bool_or(e.event_type = 'DividendPaymentEvent') then 'PAID' else 'ACCRUED' end as status
  from ledger_events e
 where e.event_type in ('DividendAccrualEvent', 'DividendPaymentEvent', 'DividendCancelEvent')
 group by e.account_id, (e.payload ->> 'action_id')::bigint;

-- v2.5 입출금·대체 (R-56, R-65): 원장 이벤트에서 바로 읽는다 (프로젝션 테이블 없음).
create or replace view cash_movements_v as
select e.account_id, e.seq as event_seq, (e.payload ->> 'date')::date as date,
       case e.event_type when 'DepositEvent' then 'DEPOSIT' when 'WithdrawalEvent' then 'WITHDRAWAL'
                         when 'TransferInEvent' then 'TRANSFER_IN' else 'TRANSFER_OUT' end as kind,
       case when e.event_type in ('DepositEvent', 'TransferInEvent') then 1 else -1 end
           * (e.payload ->> 'amount')::bigint as amount,
       (e.payload ->> 'transfer_id')::bigint as transfer_id,
       coalesce(e.payload ->> 'to_account', e.payload ->> 'from_account') as counter_account
  from ledger_events e
 where e.event_type in ('DepositEvent', 'WithdrawalEvent', 'TransferInEvent', 'TransferOutEvent');

create or replace view transfers_v as
select o.transfer_id, o.date, o.account_id as from_account, i.account_id as to_account, -o.amount as amount,
       o.event_seq as out_seq, i.event_seq as in_seq
  from cash_movements_v o join cash_movements_v i on i.transfer_id = o.transfer_id and i.kind = 'TRANSFER_IN'
 where o.kind = 'TRANSFER_OUT';

-- v2.6 수동 조정 (R-66): 조정 이벤트와 그 취소를 한 행으로. 원장 이벤트에서 바로 읽는다.
create or replace view adjustments_v as
select a.account_id, (a.payload ->> 'adjustment_id')::bigint as adjustment_id, a.seq as event_seq,
       (a.payload ->> 'date')::date as date, a.payload ->> 'reason' as reason,
       (a.payload ->> 'amount')::bigint as amount, (a.payload ->> 'tax')::bigint as tax,
       (a.payload ->> 'amount')::bigint - (a.payload ->> 'tax')::bigint as cash_amount,
       a.payload ->> 'memo' as memo, (a.payload ->> 'recon_result_id')::bigint as recon_result_id,
       (c.payload ->> 'date')::date as canceled_on, c.payload ->> 'memo' as cancel_reason
  from ledger_events a
  left join ledger_events c on c.event_type = 'AdjustmentCancelEvent'
       and c.payload ->> 'adjustment_id' = a.payload ->> 'adjustment_id'
 where a.event_type = 'AdjustmentEvent';

-- v2.7 종목 마스터 (R-94~95): 종목마다 최근 이력 행, 그리고 등록 종목과의 대조.
create or replace view instrument_master_current_v as
select distinct on (m.symbol) m.symbol, m.listed, m.name, m.market, m.sec_group, m.isin, m.lot, m.par_value,
       m.listed_on, m.listed_shares_k, m.preferred, m.spac, m.halted, m.liquidation, m.managed, m.warning,
       m.valid_from, m.load_id
  from instrument_master m
 order by m.symbol, m.valid_from desc;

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

-- v2.8 주문 결재 (R-99~100): 지금 권한과 요청마다의 상태.
create or replace view user_rights_v as
select r.user_id, u.name as user_name, r.account_id, r.right_code, r.max_order_value, r.self_approve,
       r.effective_from, r.granted_by, r.reason, r.right_row_id
  from (select distinct on (user_id, coalesce(account_id, ''), right_code) *
          from user_rights
         where effective_from <= current_date
         order by user_id, coalesce(account_id, ''), right_code, effective_from desc, right_row_id desc) r
  join app_users u using (user_id)
 where r.granted;

-- 지금 사용자: 오늘 적용되는 최근 정보 행(없으면 등록 때 이름, 상태 사용).
create or replace view app_users_v as
select u.user_id, coalesce(p.name, u.name) as name, p.dept, coalesce(p.status, 'ACTIVE') as status,
       p.effective_from as status_from, u.created_by, u.created_at
  from app_users u
  left join lateral (select x.name, x.dept, x.status, x.effective_from from app_user_profiles x
                      where x.user_id = u.user_id and x.effective_from <= current_date
                      order by x.effective_from desc, x.row_id desc limit 1) p on true;

-- 지금 권한 그룹: 최근 버전 행.
create or replace view screen_roles_v as
select r.role_id, v.name, v.description, v.in_use, r.created_by, r.created_at
  from screen_roles r
  join lateral (select x.name, x.description, x.in_use from screen_role_versions x
                 where x.role_id = r.role_id order by x.row_id desc limit 1) v on true;

-- 지금 그룹별 화면 권한: 그룹 × 화면마다 최근 행 (권한 없음 행 포함).
create or replace view role_screens_v as
select distinct on (role_id, screen_id) role_id, screen_id, access, changed_by, reason, created_at, row_id
  from role_screens order by role_id, screen_id, row_id desc;

-- 지금 사용자 그룹 배정: 최근 행이 배정이고 그룹이 사용 중인 것.
create or replace view user_roles_v as
select a.user_id, a.role_id, a.changed_by, a.reason, a.created_at, a.row_id
  from (select distinct on (user_id, role_id) * from user_roles order by user_id, role_id, row_id desc) a
  join screen_roles_v r using (role_id)
 where a.granted and r.in_use;

-- 로그인 상태: 비밀번호가 있는지, 첫 변경이 필요한지, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤로 틀린 횟수.
create or replace view login_status_v as
select u.user_id, c.row_id is not null as has_password, coalesce(c.must_change, false) as must_change,
       c.created_at as password_set_at, ok.last_login,
       (select count(*) from login_events f
         where f.user_id = u.user_id and f.kind = 'LOGIN_FAIL'
           and f.created_at > greatest(c.created_at, r.reset_at, '-infinity'::timestamptz))::int as failures
  from app_users u
  left join lateral (select x.row_id, x.must_change, x.created_at from app_user_credentials x
                      where x.user_id = u.user_id order by x.row_id desc limit 1) c on true
  left join lateral (select max(e.created_at) as last_login from login_events e
                      where e.user_id = u.user_id and e.kind = 'LOGIN_OK') ok on true
  left join lateral (select max(e.created_at) as reset_at from login_events e
                      where e.user_id = u.user_id and e.kind in ('LOGIN_OK', 'UNLOCK')) r on true;

create or replace view order_requests_v as
select q.trade_date, q.request_no, q.account_id, q.order_type, q.created_by, q.created_at,
       n.lines as line_count, n.amount,
       case when l.action = 'APPROVE' and s.unknown > 0 then 'SEND_UNKNOWN'
            when l.action = 'APPROVE' and s.done = n.lines then case when s.accepted > 0 then 'SENT' else 'SEND_FAILED' end
            else case l.action when 'REQUEST' then 'PENDING' when 'APPROVE' then 'APPROVED' when 'REJECT' then 'REJECTED'
                               when 'CANCEL' then 'CANCELED' when 'EXPIRE' then 'EXPIRED' end end as status,
       a.actor as approved_by, a.self_approved, a.at as approved_at,
       coalesce(s.sent, 0) as sent_lines, coalesce(s.failed, 0) as failed_lines,
       case when l.action = 'APPROVE' and (s.failed > 0 or s.rejected > 0) then s.reason else l.reason end as last_reason,
       greatest(l.at, s.at) as status_at,
       coalesce(s.accepted, 0) as accepted_lines, coalesce(s.rejected, 0) as rejected_lines,
       coalesce(s.unknown, 0) as unknown_lines
  from order_requests q
  join lateral (select count(*) as lines, sum(qty * limit_price) as amount from order_request_lines r
                 where r.trade_date = q.trade_date and r.request_no = q.request_no) n on true
  join lateral (select action, reason, at from order_approvals o
                 where o.trade_date = q.trade_date and o.request_no = q.request_no order by id desc limit 1) l on true
  left join lateral (select actor, self_approved, at from order_approvals o
                      where o.trade_date = q.trade_date and o.request_no = q.request_no and o.action = 'APPROVE'
                      order by id desc limit 1) a on true
  left join lateral (select count(*) as done, count(*) filter (where x.outcome = 'SENT') as sent,
                            count(*) filter (where x.outcome = 'FAILED') as failed,
                            count(*) filter (where k.outcome = 'ACCEPTED') as accepted,
                            count(*) filter (where k.outcome = 'REJECTED') as rejected,
                            count(*) filter (where x.outcome = 'SENT' and k.client_id is null) as unknown,
                            greatest(max(x.at), max(k.created_at)) as at,
                            (array_agg(coalesce(x.reason, k.detail) order by x.id desc)
                               filter (where x.outcome = 'FAILED' or k.outcome = 'REJECTED'))[1] as reason
                       from order_sends x left join oms_order_acks k on k.client_id = x.client_id
                      where x.trade_date = q.trade_date and x.request_no = q.request_no) s on true;

-- ERD v2.44 (R-149·R-150): 평가가격과 지금 상태. 판정 행이 없으면 승인 대기(HOLD).
create or replace view valuation_prices_v as
select p.price_id, p.base_date, p.symbol, p.price, p.price_type, p.source, p.fv_level, p.note, p.received_by, p.received_at,
       case d.decision when 'ACCEPT' then 'ACCEPTED' when 'REJECT' then 'REJECTED' else 'HOLD' end as status,
       coalesce(d.auto, false) as auto_accepted, d.decided_by, d.reason, d.decided_at
  from valuation_prices p left join valuation_price_decisions d using (price_id);

-- ERD v2.43 (R-147·R-148): 채권 주문 요청 현황. 상태는 결재 이력의 마지막 행과 그 요청으로 나간 주문의 접수 결과다.
create or replace view bond_order_requests_v as
select q.trade_date, q.request_no, q.account_id, q.symbol, q.side, q.face, q.limit_price, q.book_id,
       q.created_by, q.created_at,
       case when l.action = 'APPROVE' and o.client_id is not null then
                 case when k.client_id is null then 'SEND_UNKNOWN' when k.outcome = 'ACCEPTED' then 'SENT' else 'SEND_FAILED' end
            when l.action = 'APPROVE' and f.request_no is not null then 'SEND_FAILED'
            else case l.action when 'REQUEST' then 'PENDING' when 'APPROVE' then 'APPROVED' when 'REJECT' then 'REJECTED'
                               when 'CANCEL' then 'CANCELED' when 'EXPIRE' then 'EXPIRED' end end as status,
       a.actor as approved_by, a.self_approved, a.at as approved_at,
       case when f.request_no is not null then f.reason when k.outcome = 'REJECTED' then k.detail else l.reason end as last_reason,
       o.client_id
  from bond_order_requests q
  join lateral (select action, reason, at from bond_order_approvals x
                 where x.trade_date = q.trade_date and x.request_no = q.request_no order by id desc limit 1) l on true
  left join lateral (select actor, self_approved, at from bond_order_approvals x
                      where x.trade_date = q.trade_date and x.request_no = q.request_no and x.action = 'APPROVE'
                      order by id desc limit 1) a on true
  left join bond_orders o on o.request_date = q.trade_date and o.request_no = q.request_no
  left join bond_order_acks k on k.client_id = o.client_id
  left join bond_order_send_fails f on f.trade_date = q.trade_date and f.request_no = q.request_no;

create or replace view order_request_lines_v as
select r.trade_date, r.request_no, r.line_no, q.account_id, q.order_type, r.symbol, r.side, r.qty, r.limit_price,
       r.qty * r.limit_price as amount, s.outcome as send_outcome, s.client_id, s.reason as send_reason, s.at as sent_at,
       k.outcome as ack_outcome, k.order_no, k.detail as ack_detail,
       (s.outcome = 'SENT' and k.client_id is null) as awaiting_ack
  from order_request_lines r
  join order_requests q using (trade_date, request_no)
  left join order_sends s using (trade_date, request_no, line_no)
  left join oms_order_acks k on k.client_id = s.client_id;

create or replace view erp_exports_v as
select e.export_id, e.account_id, e.date_from, e.date_to, e.unit, e.company_code, e.document_type, e.mapping_sha256,
       e.documents, e.lines, e.debit_total, e.credit_total, e.file_name, e.file_sha256, e.created_by, e.created_at,
       case when v.export_id is null then 'EXPORTED' else 'VOIDED' end as status,
       v.reason as void_reason, v.voided_by, v.voided_at
  from erp_exports e
  left join erp_export_voids v using (export_id);

create or replace view close_checks_last_v as
select distinct on (c.account_id, c.check_date)
       c.account_id, c.check_date, c.check_id, c.day_state, c.done, c.steps, c.command, c.checked_by, c.checked_at
  from close_checks c
 order by c.account_id, c.check_date, c.check_id desc;

create or replace view institution_loads_v as
select l.load_id, l.source, l.as_of, l.fetched_at, l.sha256, l.file_rows, l.created_at,
       coalesce(e.outcome, 'PREVIEW') as status,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'NEW') as new_count,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'CHANGE') as change_count,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'UNMATCHED') as unmatched_count,
       e.ended_at, e.ended_by, e.reason
  from institution_loads l left join institution_load_ends e using (load_id);

-- Korean names (한글 명칭). Shown in pgAdmin and in docs/erd. Every table, view and
-- column must have one; tests/db/test_erd.py fails otherwise.
comment on table accounts_chart is '계정과목';
comment on column accounts_chart.code is '계정코드';
comment on column accounts_chart.name is '계정명';
comment on column accounts_chart.normal_side is '정상잔액 방향 (D 차변 / C 대변)';
comment on column accounts_chart.in_use is '사용 여부 (사용 중지한 계정은 지난 전표만 가리키고 새 분개에 쓰지 않음)';

comment on table ledger_events is '원장 이벤트 (모든 기록의 원천, 수정·삭제 불가)';
comment on column ledger_events.seq is '이벤트 순번';
comment on column ledger_events.event_type is '이벤트 유형';
comment on column ledger_events.payload is '이벤트 내용';
comment on column ledger_events.recorded_at is '기록 시각';

comment on table journal_entries is '분개 전표';
comment on column journal_entries.entry_id is '전표 번호';
comment on column journal_entries.event_seq is '원장 이벤트 순번';
comment on column journal_entries.date is '회계일';
comment on column journal_entries.kind is '전표 유형';
comment on column journal_entries.source_id is '원천 참조 (체결번호 등)';
comment on column journal_entries.reverses_entry_id is '역분개 대상 전표 번호';

comment on table journal_lines is '분개 명세 (차변·대변 라인)';
comment on column journal_lines.line_id is '라인 번호';
comment on column journal_lines.entry_id is '전표 번호';
comment on column journal_lines.account_code is '계정코드';
comment on column journal_lines.debit is '차변 금액';
comment on column journal_lines.credit is '대변 금액';

comment on table position_ledger is '보유수량 원장 (매매일 기준)';
comment on column position_ledger.id is '행 번호';
comment on column position_ledger.event_seq is '원장 이벤트 순번';
comment on column position_ledger.trade_date is '매매일';
comment on column position_ledger.symbol is '종목코드';
comment on column position_ledger.qty_delta is '수량 증감';
comment on column position_ledger.cost_delta is '장부금액 증감';
comment on column position_ledger.realized_pnl is '실현손익';

comment on table cash_ledger is '예수금 원장 (결제일 기준)';
comment on column cash_ledger.id is '행 번호';
comment on column cash_ledger.event_seq is '원장 이벤트 순번';
comment on column cash_ledger.date is '일자';
comment on column cash_ledger.reason is '사유 (입금, 결제 등)';
comment on column cash_ledger.amount is '금액 (+입금 / −출금)';
comment on column cash_ledger.ref_id is '참조 ID';

comment on table instruments is '종목 마스터';
comment on column instruments.symbol is '종목코드';
comment on column instruments.name is '종목명';
comment on column instruments.market is '시장 (KOSPI / KOSDAQ / KRX_BOND 일반채권시장)';
comment on column instruments.asset_type is '상품 유형 (사용 중인 유형만)';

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
-- 단기금융(묶음 8)은 종목이 아니라 계약이라 받지 않는다 (R-164, v2.56).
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

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'instruments_asset_type_in_use') then
        create trigger instruments_asset_type_in_use before insert on instruments
            for each row execute function ministp_asset_type_in_use();
    end if;
end $$;

comment on table oms_orders is '주문 의도 (증권사 전송 전 기록)';
comment on column oms_orders.client_id is '내부 주문번호';
comment on column oms_orders.trade_date is '주문일';
comment on column oms_orders.symbol is '종목코드';
comment on column oms_orders.side is '매매구분 (BUY / SELL)';
comment on column oms_orders.qty is '주문수량';
comment on column oms_orders.limit_price is '지정가 (없으면 시장가)';
comment on column oms_orders.created_at is '생성 시각';

comment on table oms_order_acks is '주문 접수 결과 (증권사 응답)';
comment on column oms_order_acks.client_id is '내부 주문번호';
comment on column oms_order_acks.outcome is '결과 (ACCEPTED 접수 / REJECTED 거부)';
comment on column oms_order_acks.order_no is '증권사 주문번호 (영업일마다 다시 시작될 수 있음)';
comment on column oms_order_acks.org_no is '주문조직번호 (취소 시 필요)';
comment on column oms_order_acks.detail is '거부 사유';
comment on column oms_order_acks.created_at is '기록 시각';

comment on table broker_snapshots is '증권사 응답 원본 (대사 실행, 체결통보, 원장 시작)';
comment on column broker_snapshots.snapshot_id is '스냅샷 번호';
comment on column broker_snapshots.date is '기준일';
comment on column broker_snapshots.kind is '유형 (OPENING_BALANCE / DAILY_RECON / INTRADAY_RECON / FILL_NOTICE)';
comment on column broker_snapshots.payload is '응답 원본';
comment on column broker_snapshots.taken_at is '수신 시각';

comment on table recon_results is '대사 결과 (판단은 새 행으로 추가)';
comment on column recon_results.id is '행 번호';
comment on column recon_results.run_id is '대사 실행 스냅샷 번호';
comment on column recon_results.date is '기준일';
comment on column recon_results.item is '대사 항목';
comment on column recon_results.key is '항목 키 (종목코드 등)';
comment on column recon_results.internal_value is '내부(원장) 값';
comment on column recon_results.broker_value is '증권사 값';
comment on column recon_results.diff is '차이 (절대값)';
comment on column recon_results.status is '상태 (MATCH 일치 / BREAK 불일치 / RESOLVED 해결)';
comment on column recon_results.cause_code is '원인 코드';
comment on column recon_results.note is '판단 메모';
comment on column recon_results.supersedes_id is '해결 대상 행 번호';
comment on column recon_results.created_at is '기록 시각';

comment on table companies is '법인 (장부를 가진 회사, 별칭만 관리)';
comment on column companies.company_id is '법인 ID';
comment on column companies.alias is '법인 별칭';
comment on column companies.created_at is '등록 시각';

comment on table trading_accounts is '위탁계좌 (계좌번호·인증키는 DB에 없음)';
comment on column trading_accounts.account_id is '계좌 ID';
comment on column trading_accounts.company_id is '법인 ID (비면 법인 미지정, 거래 전까지만 바꿈)';
comment on column trading_accounts.alias is '계좌 별칭';
comment on column trading_accounts.broker is '증권사 (KIS)';
comment on column trading_accounts.env is '환경 (PAPER 모의 / LIVE 실전)';
comment on column trading_accounts.account_type is '계좌 유형 (GENERAL 위탁종합 / FUTOPT 선물옵션 / GOLD 금현물)';
comment on column trading_accounts.credential_ref is '인증정보 참조 (PC 환경변수 이름 머리말)';
comment on column trading_accounts.opened_on is '개설일';
comment on column trading_accounts.created_at is '등록 시각';

comment on table account_status_history is '계좌 상태 이력 (변경은 새 행으로 추가)';
comment on column account_status_history.id is '행 번호';
comment on column account_status_history.account_id is '계좌 ID';
comment on column account_status_history.status is '상태 (OPEN 정상 / SUSPENDED 정지 / CLOSED 해지)';
comment on column account_status_history.effective_from is '적용 시작일';
comment on column account_status_history.reason is '사유';
comment on column account_status_history.created_at is '기록 시각';

comment on table company_erp_codes is '법인 ERP 회사코드 이력 (변경은 새 행으로 추가)';
comment on column company_erp_codes.id is '행 번호';
comment on column company_erp_codes.company_id is '법인 ID';
comment on column company_erp_codes.erp_company_code is 'ERP 회사코드';
comment on column company_erp_codes.effective_from is '적용 시작일';
comment on column company_erp_codes.reason is '사유';
comment on column company_erp_codes.created_at is '기록 시각';

comment on table company_profiles is '법인 정보 이력 (변경은 새 행으로 추가)';
comment on column company_profiles.id is '행 번호';
comment on column company_profiles.company_id is '법인 ID';
comment on column company_profiles.legal_name is '법인명';
comment on column company_profiles.biz_reg_no is '사업자등록번호 (숫자 10자리, 없으면 비움)';
comment on column company_profiles.fiscal_end_month is '결산월';
comment on column company_profiles.effective_from is '적용 시작일';
comment on column company_profiles.reason is '사유';
comment on column company_profiles.created_at is '기록 시각';
comment on table limit_kinds is '투자 지침 한도 종류 (사용자가 만들고 이름·위반 기준·사용·순서를 고침, 삭제 불가)';
comment on column limit_kinds.kind_code is '한도 종류 코드';
comment on column limit_kinds.name is '한도 종류 이름';
comment on column limit_kinds.measure is '계산 방식 (프로그램의 계산과 짝, 바꾸지 않음)';
comment on column limit_kinds.breach_value is '위반 기준 (법규·거래소·내규의 선, 한도와 같은 단위, 비우면 없음)';
comment on column limit_kinds.breach_basis is '위반 기준 근거';
comment on column limit_kinds.in_use is '사용 여부 (끄면 지침에 넣은 값도 검증에서 빠짐)';
comment on column limit_kinds.sort_order is '순서';
comment on column limit_kinds.description is '설명';
comment on column limit_kinds.created_by is '만든 사람';
comment on column limit_kinds.created_at is '등록 시각';
comment on column limit_kinds.updated_at is '마지막 변경 시각';
comment on table investment_guides is '투자 지침 (한도 묶음, 지우지 않음)';
comment on column investment_guides.guide_id is '지침 ID';
comment on column investment_guides.name is '지침 이름';
comment on column investment_guides.description is '설명';
comment on column investment_guides.created_by is '만든 사람';
comment on column investment_guides.created_at is '등록 시각';
comment on table guide_limits is '투자 지침 한도 이력 (변경은 새 행으로 추가)';
comment on column guide_limits.id is '행 번호';
comment on column guide_limits.guide_id is '지침 ID';
comment on column guide_limits.limit_kind is '한도 종류 코드';
comment on column guide_limits.limit_value is '한도 (종류의 계산 방식 단위: 비율은 %, 금액은 원, 주의 종목은 1=켬, 비우면 한도 없음)';
comment on column guide_limits.effective_from is '적용 시작일';
comment on column guide_limits.reason is '사유';
comment on column guide_limits.set_by is '정한 사람';
comment on column guide_limits.created_at is '기록 시각';
comment on table account_guides is '계좌 지침 매핑 이력 (변경은 새 행으로 추가)';
comment on column account_guides.id is '행 번호';
comment on column account_guides.account_id is '계좌 ID';
comment on column account_guides.guide_id is '지침 ID (G00은 지침 없음)';
comment on column account_guides.effective_from is '적용 시작일';
comment on column account_guides.reason is '사유';
comment on column account_guides.set_by is '정한 사람';
comment on column account_guides.created_at is '기록 시각';

comment on column ledger_events.account_id is '계좌 ID';
comment on column journal_entries.account_id is '계좌 ID';
comment on column position_ledger.account_id is '계좌 ID';
comment on column position_ledger.exec_id is '체결 ID (계좌 안에서 유일, 기초 보유는 OPEN-종목코드, 수량 변경 권리는 CA-권리번호)';
comment on column cash_ledger.account_id is '계좌 ID';
comment on column oms_orders.account_id is '계좌 ID';
comment on column broker_snapshots.account_id is '계좌 ID';
comment on column recon_results.account_id is '계좌 ID';

comment on view account_balances_v is '계좌별·계정별 잔액 (시산표)';
comment on column account_balances_v.account_id is '계좌 ID';
comment on column account_balances_v.code is '계정코드';
comment on column account_balances_v.name is '계정명';
comment on column account_balances_v.normal_side is '정상잔액 방향';
comment on column account_balances_v.balance is '잔액';

comment on view positions_v is '계좌별·종목별 보유 현황';
comment on column positions_v.account_id is '계좌 ID';
comment on column positions_v.symbol is '종목코드';
comment on column positions_v.qty is '보유수량';
comment on column positions_v.book_cost is '장부금액 (매입금액)';

comment on view cash_balance_v is '계좌별 예수금 잔액';
comment on column cash_balance_v.account_id is '계좌 ID';
comment on column cash_balance_v.balance is '잔액';

comment on view account_status_v is '계좌별 현재 상태';
comment on column account_status_v.account_id is '계좌 ID';
comment on column account_status_v.company_id is '법인 ID';
comment on column account_status_v.alias is '계좌 별칭';
comment on column account_status_v.status is '현재 상태';
comment on column account_status_v.effective_from is '상태 적용 시작일';

comment on view company_positions_v is '법인별·종목별 보유 합계 (여러 계좌 합산)';
comment on column company_positions_v.company_id is '법인 ID';
comment on column company_positions_v.symbol is '종목코드';
comment on column company_positions_v.qty is '보유수량';
comment on column company_positions_v.book_cost is '장부금액 (매입금액)';

comment on table code_groups is '공통코드 그룹';
comment on column code_groups.group_id is '코드 그룹 ID';
comment on column code_groups.name is '코드 그룹명';
comment on column code_groups.description is '코드 그룹 설명';
comment on column code_groups.used_by is '쓰는 곳 (이 코드를 저장하는 테이블.컬럼)';
comment on column code_groups.fixed is '코드 고정 여부 (프로그램이 정한 코드는 이름만 바꿀 수 있음)';
comment on column code_groups.created_at is '등록 시각';

comment on table common_codes is '공통코드 (코드와 코드명)';
comment on column common_codes.group_id is '코드 그룹 ID';
comment on column common_codes.code is '코드';
comment on column common_codes.name is '코드명';
comment on column common_codes.description is '코드 설명';
comment on column common_codes.sort_order is '표시 순서';
comment on column common_codes.in_use is '사용 여부';
comment on column common_codes.updated_at is '수정 시각';

comment on table day_closes is '일 마감 (마감 이벤트마다 한 행, 그날의 확정 기준가)';
comment on column day_closes.account_id is '계좌 ID';
comment on column day_closes.date is '마감일 (이 날짜까지 장부 마감)';
comment on column day_closes.event_seq is '마감 이벤트 순번';
comment on column day_closes.net_assets is '마감 순자산';
comment on column day_closes.units is '마감 좌수';
comment on column day_closes.nav_per_1000 is '마감 기준가 (1,000좌당)';
comment on column day_closes.closed_at is '마감 기록 시각';

comment on view last_close_v is '계좌별 마지막 마감';
comment on column last_close_v.account_id is '계좌 ID';
comment on column last_close_v.date is '마지막 마감일';
comment on column last_close_v.event_seq is '마감 이벤트 순번';
comment on column last_close_v.net_assets is '마감 순자산';
comment on column last_close_v.units is '마감 좌수';
comment on column last_close_v.nav_per_1000 is '마감 기준가 (1,000좌당)';
comment on column last_close_v.closed_at is '마감 기록 시각';

comment on view abor_positions_v is '마지막 마감 시점의 계좌별·종목별 보유 (ABOR)';
comment on column abor_positions_v.account_id is '계좌 ID';
comment on column abor_positions_v.closed_date is '마감일';
comment on column abor_positions_v.symbol is '종목코드';
comment on column abor_positions_v.qty is '마감 보유수량';
comment on column abor_positions_v.book_cost is '마감 장부금액 (매입금액)';

comment on view unclosed_events_v is '마지막 마감 뒤에 쌓인 이벤트 (IBOR와 ABOR의 차이)';
comment on column unclosed_events_v.account_id is '계좌 ID';
comment on column unclosed_events_v.seq is '이벤트 순번';
comment on column unclosed_events_v.event_type is '이벤트 유형';
comment on column unclosed_events_v.recorded_at is '기록 시각';

comment on table corporate_actions is '권리 원장 (종목에 생긴 현금배당, 수량이 바뀌는 권리, 그 취소. 수정·삭제 불가)';
comment on column corporate_actions.action_id is '권리 번호';
comment on column corporate_actions.symbol is '종목코드';
comment on column corporate_actions.action_type is '권리 유형 (CASH_DIVIDEND 현금배당 / SPLIT 분할·병합 / BONUS 무상증자·주식배당 / CANCEL 취소)';
comment on column corporate_actions.record_date is '기준일 (배당기준일, 신주배정기준일. 분할·병합은 비움)';
comment on column corporate_actions.pay_date is '지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일)';
comment on column corporate_actions.amount_per_share is '주당 배당금 (세전, 원)';
comment on column corporate_actions.cancels_id is '취소 대상 권리 번호 (취소 행일 때)';
comment on column corporate_actions.note is '메모 (취소 행은 취소 사유)';
comment on column corporate_actions.registered_at is '등록 시각';
comment on column corporate_actions.shares_from is '기존 주식 수 (분할·병합: 이만큼이 shares_to주가 됨 / 무상증자·주식배당: 이만큼마다 shares_to주를 더 받음)';
comment on column corporate_actions.shares_to is '새 주식 수 (shares_from 참고)';

comment on view corporate_actions_v is '권리 목록 (취소 여부 포함)';
comment on column corporate_actions_v.action_id is '권리 번호';
comment on column corporate_actions_v.symbol is '종목코드';
comment on column corporate_actions_v.action_type is '권리 유형';
comment on column corporate_actions_v.record_date is '기준일 (분할·병합은 비움)';
comment on column corporate_actions_v.pay_date is '지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일)';
comment on column corporate_actions_v.amount_per_share is '주당 배당금 (세전, 원)';
comment on column corporate_actions_v.note is '메모';
comment on column corporate_actions_v.registered_at is '등록 시각';
comment on column corporate_actions_v.canceled_at is '취소 시각 (취소되지 않았으면 비움)';
comment on column corporate_actions_v.cancel_reason is '취소 사유';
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

comment on view dividends_v is '계좌별 배당 현황 (인식, 입금, 취소)';
comment on column dividends_v.account_id is '계좌 ID';
comment on column dividends_v.action_id is '권리 번호';
comment on column dividends_v.symbol is '종목코드';
comment on column dividends_v.qty is '권리 수량 (기준일까지 결제된 보유)';
comment on column dividends_v.accrued_gross is '인식한 배당금 (세전)';
comment on column dividends_v.accrued_on is '인식일';
comment on column dividends_v.paid_gross is '입금된 배당금 (세전)';
comment on column dividends_v.tax is '원천징수세액';
comment on column dividends_v.paid_on is '입금일';
comment on column dividends_v.canceled_on is '인식 취소일';
comment on column dividends_v.status is '상태 (ACCRUED 인식 / PAID 입금 / CANCELED 취소)';

comment on view cash_movements_v is '입출금·대체 내역 (계좌에 넣거나 뺀 돈, 원장 이벤트에서 계산)';
comment on column cash_movements_v.account_id is '계좌 ID';
comment on column cash_movements_v.event_seq is '원장 이벤트 순번';
comment on column cash_movements_v.date is '기록일 (돈이 움직인 날짜)';
comment on column cash_movements_v.kind is '구분 (DEPOSIT 입금 / WITHDRAWAL 출금 / TRANSFER_IN 대체 입금 / TRANSFER_OUT 대체 출금)';
comment on column cash_movements_v.amount is '금액 (들어오면 +, 나가면 -)';
comment on column cash_movements_v.transfer_id is '대체 번호 (대체일 때)';
comment on column cash_movements_v.counter_account is '상대 계좌 ID (대체일 때)';

comment on view transfers_v is '계좌 간 대체 (보낸 쪽과 받은 쪽을 한 행으로)';
comment on column transfers_v.transfer_id is '대체 번호';
comment on column transfers_v.date is '대체일';
comment on column transfers_v.from_account is '보낸 계좌 ID';
comment on column transfers_v.to_account is '받은 계좌 ID';
comment on column transfers_v.amount is '금액';
comment on column transfers_v.out_seq is '보낸 쪽 원장 이벤트 순번';
comment on column transfers_v.in_seq is '받은 쪽 원장 이벤트 순번';

comment on view adjustments_v is '수동 조정 내역 (예탁금 이용료, 증권사와의 수수료·세금·배당 차이, 취소 여부 포함)';
comment on column adjustments_v.account_id is '계좌 ID';
comment on column adjustments_v.adjustment_id is '조정 번호';
comment on column adjustments_v.event_seq is '원장 이벤트 순번';
comment on column adjustments_v.date is '기록일';
comment on column adjustments_v.reason is '조정 사유 (INTEREST 예탁금 이용료 / FEE 수수료 차이 / TAX 거래세 차이 / DIVIDEND 배당금 차이 / WITHHOLDING 원천징수 차이 / OTHER 기타)';
comment on column adjustments_v.amount is '금액 (세전, 예수금이 늘면 +, 줄면 -)';
comment on column adjustments_v.tax is '원천징수세액 (예탁금 이용료에서 뗀 세금)';
comment on column adjustments_v.cash_amount is '예수금 변동액 (금액 - 세금)';
comment on column adjustments_v.memo is '메모 (조정하는 이유)';
comment on column adjustments_v.recon_result_id is '이 조정으로 정리하는 대사 불일치 행 ID';
comment on column adjustments_v.canceled_on is '취소일 (취소되지 않았으면 비움)';
comment on column adjustments_v.cancel_reason is '취소 사유';

comment on table audit_log is '감사 로그 (누가 언제 무엇을 했고 어떻게 끝났는지, 수정·삭제 불가)';
comment on column audit_log.id is '행 번호 (1부터 빈 번호 없이)';
comment on column audit_log.at is '기록 시각';
comment on column audit_log.channel is '경로 (CLI 명령 / UI 화면 / SYSTEM 시스템)';
comment on column audit_log.actor is '실행한 PC 계정';
comment on column audit_log.action is '행위 코드';
comment on column audit_log.outcome is '결과 (DONE 처리 / REFUSED 거부 / FAILED 실패)';
comment on column audit_log.account_id is '계좌 ID (계좌와 무관한 행위는 비움)';
comment on column audit_log.target is '대상 (주문번호, 대사 행 번호, 코드 등)';
comment on column audit_log.detail is '입력 내용 (인증키·계좌번호 제외)';
comment on column audit_log.message is '결과 메시지 (거부·실패 사유)';
comment on column audit_log.prev_hash is '앞 행의 해시';
comment on column audit_log.hash is '이 행의 해시 (앞 행 해시 + 이 행 내용)';

comment on table master_loads is '종목 마스터 적재 기록 (KIS 마스터 파일을 DB에 넣은 날마다 한 행, 수정·삭제 불가)';
comment on column master_loads.load_id is '적재 번호';
comment on column master_loads.base_date is '기준일 (파일을 받은 날)';
comment on column master_loads.fetched_at is '파일을 받은 시각';
comment on column master_loads.kospi_sha256 is '코스피 파일 해시 (SHA-256)';
comment on column master_loads.kosdaq_sha256 is '코스닥 파일 해시 (SHA-256)';
comment on column master_loads.rows_total is '종목 수';
comment on column master_loads.rows_new is '신규 (처음 나타난 종목 수)';
comment on column master_loads.rows_changed is '변경 (속성이 바뀐 종목 수)';
comment on column master_loads.rows_delisted is '빠짐 (파일에서 빠진 종목 수)';
comment on column master_loads.loaded_at is '적재 시각';

comment on column master_volumes.load_id is '적재 번호';
comment on column master_volumes.symbol is '종목코드';
comment on column master_volumes.prev_volume is '전일 거래량 (주)';
comment on table master_volumes is '적재별 종목 일별 값 (마스터 파일의 전일 거래량·기준가·시가총액·락구분·증거금률, 수정·삭제 불가)';
comment on table etf_pdf_loads is 'ETF 구성종목 적재 (받은 파일 하나 = ETF × 기준일 × 출처, 수정·삭제 불가, R-154)';
comment on column etf_pdf_loads.load_id is '적재 번호';
comment on column etf_pdf_loads.etf_symbol is 'ETF 종목코드';
comment on column etf_pdf_loads.base_date is '기준일 (KIS는 받은 날, KRX는 엑셀의 조회일)';
comment on column etf_pdf_loads.source is '출처 (KIS 구성종목시세 상위 30 / KRX 정보데이터시스템 PDF 전체)';
comment on column etf_pdf_loads.file_sha256 is '받은 파일의 SHA-256';
comment on column etf_pdf_loads.fetched_at is '받은 시각 (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.reported_count is 'ETF 기본의 구성종목 수 (KIS가 알려 준 값, KRX는 엑셀 줄 수)';
comment on column etf_pdf_loads.nav is 'NAV (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.cu_units is 'CU 단위 증권 수 (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.loaded_by is '적재한 사람 (PC 로그인)';
comment on column etf_pdf_loads.loaded_at is '적재 시각';
comment on table etf_pdf_items is 'ETF 구성종목 줄 (적재마다, 수정·삭제 불가)';
comment on column etf_pdf_items.load_id is '적재 번호';
comment on column etf_pdf_items.line_no is '줄 번호 (비중 큰 순)';
comment on column etf_pdf_items.comp_code is '구성종목 코드 (현금·기타는 비움)';
comment on column etf_pdf_items.comp_name is '구성종목명';
comment on column etf_pdf_items.shares is 'CU당 수량 (KRX 엑셀, KIS는 비움)';
comment on column etf_pdf_items.value is 'CU당 평가금액 (원)';
comment on column etf_pdf_items.weight is '비중 (%)';
comment on column etf_pdf_items.is_other is '기타 묶음 여부 (KIS 상위 30 밖의 남은 비중 한 줄)';
comment on view etf_pdf_current_v is 'ETF·기준일마다 쓰는 적재 (KRX가 있으면 KRX, 없으면 마지막 KIS)';
comment on column etf_pdf_current_v.load_id is '적재 번호';
comment on column etf_pdf_current_v.etf_symbol is 'ETF 종목코드';
comment on column etf_pdf_current_v.base_date is '기준일';
comment on column etf_pdf_current_v.source is '출처';
comment on column etf_pdf_current_v.reported_count is 'ETF 기본의 구성종목 수';
comment on column etf_pdf_current_v.nav is 'NAV';
comment on column etf_pdf_current_v.cu_units is 'CU 단위 증권 수';
comment on column etf_pdf_current_v.loaded_at is '적재 시각';
comment on column master_volumes.base_price is '기준가 (원, v2.34 전 적재는 비어 있음)';
comment on column master_volumes.market_cap_e8 is '전일 기준 시가총액 (억 원, v2.34 전 적재는 비어 있음)';
comment on column master_volumes.lock_code is '락구분 (00 없음, 01 권리락, 02 배당락, 03 분배락, 04 권배락, 05 중간배당락, 06 권리중간배당락, 99 기타)';
comment on column master_volumes.margin_rate is '증거금률 (%)';
comment on table instrument_master_details is '종목 마스터 상세 이력 (KIS 마스터 파일의 나머지 항목, 바뀐 날에만 한 행, 수정·삭제 불가)';
comment on column instrument_master_details.detail_id is '상세 이력 번호';
comment on column instrument_master_details.symbol is '종목코드';
comment on column instrument_master_details.valid_from is '적용 시작일 (적재 기준일)';
comment on column instrument_master_details.load_id is '적재 번호';
comment on column instrument_master_details.cap_size is '시가총액 규모 (KIS 코드)';
comment on column instrument_master_details.sector_l is '지수업종 대분류 (KIS 업종코드)';
comment on column instrument_master_details.sector_m is '지수업종 중분류 (KIS 업종코드)';
comment on column instrument_master_details.sector_s is '지수업종 소분류 (KIS 업종코드)';
comment on column instrument_master_details.manufacturing is '제조업 여부 (코스피만)';
comment on column instrument_master_details.venture is '벤처기업 여부 (코스닥만)';
comment on column instrument_master_details.k200_sector is 'KOSPI200 섹터업종 (KIS 코드) (코스피만)';
comment on column instrument_master_details.etp is 'ETP 상품 구분 (KIS 코드)';
comment on column instrument_master_details.group_company is '그룹사 코드 (KIS 코드)';
comment on column instrument_master_details.kospi_member is 'KOSPI 편입 여부 (코스피만)';
comment on column instrument_master_details.kospi100 is 'KOSPI100 편입 여부 (코스피만)';
comment on column instrument_master_details.kospi50 is 'KOSPI50 편입 여부 (코스피만)';
comment on column instrument_master_details.kosdaq150 is 'KOSDAQ150 편입 여부 (코스닥만)';
comment on column instrument_master_details.krx is 'KRX 종목 여부';
comment on column instrument_master_details.krx100 is 'KRX100 편입 여부';
comment on column instrument_master_details.krx300 is 'KRX300 편입 여부';
comment on column instrument_master_details.governance is '지배구조지수 편입 여부 (코스피만)';
comment on column instrument_master_details.sri is 'SRI 지수 편입 여부 (코스피만)';
comment on column instrument_master_details.krx_auto is 'KRX 자동차 여부';
comment on column instrument_master_details.krx_semi is 'KRX 반도체 여부';
comment on column instrument_master_details.krx_bio is 'KRX 바이오 여부';
comment on column instrument_master_details.krx_bank is 'KRX 은행 여부';
comment on column instrument_master_details.krx_energy is 'KRX 에너지화학 여부';
comment on column instrument_master_details.krx_steel is 'KRX 철강 여부';
comment on column instrument_master_details.krx_media is 'KRX 미디어통신 여부';
comment on column instrument_master_details.krx_construction is 'KRX 건설 여부';
comment on column instrument_master_details.krx_securities is 'KRX 증권 여부';
comment on column instrument_master_details.krx_ship is 'KRX 선박 여부';
comment on column instrument_master_details.krx_insurance is 'KRX 보험 여부';
comment on column instrument_master_details.krx_transport is 'KRX 운송 여부';
comment on column instrument_master_details.low_liquidity is '저유동성 여부';
comment on column instrument_master_details.short_overheat is '단기과열 구분 (0 해당 없음, 그 밖은 KIS 코드)';
comment on column instrument_master_details.warning_notice is '시장경고 예고 여부';
comment on column instrument_master_details.unfaithful is '불성실공시 여부';
comment on column instrument_master_details.caution_alert is '투자주의환기 여부 (코스닥만)';
comment on column instrument_master_details.short_sell_overheat is '공매도과열 여부';
comment on column instrument_master_details.abnormal_surge is '이상급등 여부';
comment on column instrument_master_details.backdoor is '우회상장 여부';
comment on column instrument_master_details.elw_issuer is 'ELW 발행 여부 (코스피만)';
comment on column instrument_master_details.odd_lot is '시간외 매매수량단위 (주)';
comment on column instrument_master_details.credit_ok is '신용주문 가능 여부';
comment on column instrument_master_details.credit_days is '신용기간 (일)';
comment on column instrument_master_details.credit_limit_over is '회사신용한도 초과 여부';
comment on column instrument_master_details.collateral_loan is '담보대출 가능 여부';
comment on column instrument_master_details.stock_lending is '대주 가능 여부';
comment on column instrument_master_details.par_change is '액면변경 구분 (00 해당 없음, 01 액면분할, 02 액면병합, 99 기타)';
comment on column instrument_master_details.capital_change is '증자 구분 (00 해당 없음, 01 유상증자, 02 무상증자, 03 유무상증자, 99 기타)';
comment on column instrument_master_details.capital is '자본금 (원, KIS 표기 그대로)';
comment on column instrument_master_details.ipo_price is '공모가 (원)';
comment on column instrument_master_details.fiscal_month is '결산월 (MM)';
comment on column instrument_master_details.fin_base is '재무 기준년월 (KIS 재무 요약의 기준, YYYYMM)';
comment on column instrument_master_details.sales is '매출액 (KIS 재무 요약, 억 원으로 보임, 실파일 확인 전)';
comment on column instrument_master_details.op_profit is '영업이익 (KIS 재무 요약)';
comment on column instrument_master_details.ord_profit is '경상이익 (KIS 재무 요약)';
comment on column instrument_master_details.net_income is '당기순이익 (KIS 재무 요약, 폭 5자리)';
comment on column instrument_master_details.roe is 'ROE (KIS 재무 요약, %)';
comment on table instrument_master is '종목 마스터 이력 (시장 전 종목, 속성이 바뀐 날에만 한 행, 수정·삭제 불가)';
comment on column instrument_master.master_id is '이력 번호';
comment on column instrument_master.symbol is '단축코드';
comment on column instrument_master.valid_from is '적용 시작일 (이 속성이 처음 보인 기준일)';
comment on column instrument_master.load_id is '적재 번호';
comment on column instrument_master.listed is '상장 여부 (파일에서 빠지면 거짓인 행이 생김)';
comment on column instrument_master.isin is '표준코드 (ISIN)';
comment on column instrument_master.name is '종목명';
comment on column instrument_master.market is '시장 (KOSPI / KOSDAQ)';
comment on column instrument_master.sec_group is '증권그룹 구분 (ST 주권, EF ETF 등)';
comment on column instrument_master.lot is '매매수량단위';
comment on column instrument_master.par_value is '액면가 (원)';
comment on column instrument_master.listed_on is '상장일';
comment on column instrument_master.listed_shares_k is '상장주수 (천 주)';
comment on column instrument_master.preferred is '우선주 구분 (0 보통주)';
comment on column instrument_master.spac is '스팩 여부';
comment on column instrument_master.halted is '거래정지 여부';
comment on column instrument_master.liquidation is '정리매매 여부';
comment on column instrument_master.managed is '관리종목 여부';
comment on column instrument_master.warning is '시장경고 구분 (00 없음, 01 투자주의, 02 투자경고, 03 투자위험)';

comment on view instrument_master_current_v is '종목 마스터 현재 (종목마다 가장 최근 이력 행)';
comment on column instrument_master_current_v.symbol is '단축코드';
comment on column instrument_master_current_v.listed is '상장 여부';
comment on column instrument_master_current_v.name is '종목명';
comment on column instrument_master_current_v.market is '시장';
comment on column instrument_master_current_v.sec_group is '증권그룹 구분';
comment on column instrument_master_current_v.isin is '표준코드 (ISIN)';
comment on column instrument_master_current_v.lot is '매매수량단위';
comment on column instrument_master_current_v.par_value is '액면가 (원)';
comment on column instrument_master_current_v.listed_on is '상장일';
comment on column instrument_master_current_v.listed_shares_k is '상장주수 (천 주)';
comment on column instrument_master_current_v.preferred is '우선주 구분';
comment on column instrument_master_current_v.spac is '스팩 여부';
comment on column instrument_master_current_v.halted is '거래정지 여부';
comment on column instrument_master_current_v.liquidation is '정리매매 여부';
comment on column instrument_master_current_v.managed is '관리종목 여부';
comment on column instrument_master_current_v.warning is '시장경고 구분';
comment on column instrument_master_current_v.valid_from is '적용 시작일';
comment on column instrument_master_current_v.load_id is '적재 번호';

comment on view instrument_master_match_v is '등록 종목과 종목 마스터 대조 (원장이 쓰는 종목마다 한 행)';
comment on column instrument_master_match_v.symbol is '종목코드';
comment on column instrument_master_match_v.name is '등록 종목명';
comment on column instrument_master_match_v.market is '등록 시장';
comment on column instrument_master_match_v.asset_type is '등록 자산 유형';
comment on column instrument_master_match_v.master_name is '마스터 종목명';
comment on column instrument_master_match_v.master_market is '마스터 시장';
comment on column instrument_master_match_v.master_group is '마스터 증권그룹 구분';
comment on column instrument_master_match_v.listed is '마스터 상장 여부';
comment on column instrument_master_match_v.halted is '거래정지 여부';
comment on column instrument_master_match_v.liquidation is '정리매매 여부';
comment on column instrument_master_match_v.managed is '관리종목 여부';
comment on column instrument_master_match_v.warning is '시장경고 구분';
comment on column instrument_master_match_v.valid_from is '마스터 적용 시작일';
comment on column instrument_master_match_v.status is '대조 결과 (MATCH 일치 / RENAMED 이름만 다름 / DIFFERENT 시장·구분 다름 / DELISTED 상장폐지 / MISSING 마스터에 없음)';

comment on table app_users is '사용자 (주문을 쓰고 승인하는 사람, 추가만 가능)';
comment on column app_users.user_id is '사용자 ID (지금은 PC 로그인 이름)';
comment on column app_users.name is '이름';
comment on column app_users.created_by is '등록한 사람';
comment on column app_users.created_at is '등록 시각';

comment on table user_rights is '결재 권한 이력 (부여·회수마다 한 행, 수정·삭제 불가)';
comment on column user_rights.right_row_id is '권한 행 번호';
comment on column user_rights.user_id is '사용자 ID';
comment on column user_rights.account_id is '계좌 ID (비어 있으면 모든 계좌)';
comment on column user_rights.right_code is '권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영 / SYS_ADMIN 시스템 관리 / DEV_REQUEST 개발 요청 / DEV_IT 개발 담당 / DEV_RELEASE 배포 승인)';
comment on column user_rights.granted is '부여 여부 (거짓이면 회수 행)';
comment on column user_rights.max_order_value is '1건 승인 한도 (원, 비어 있으면 한도 없음)';
comment on column user_rights.self_approve is '셀프 승인 허용 (자기가 쓴 요청을 승인할 수 있음)';
comment on column user_rights.effective_from is '적용 시작일';
comment on column user_rights.granted_by is '부여·회수한 사람';
comment on column user_rights.reason is '사유';
comment on column user_rights.created_at is '기록 시각';

comment on table order_requests is '주문 요청 (결재 한 건: 단건은 종목 한 줄, 바스켓은 여러 줄, 수정·삭제 불가)';
comment on column order_requests.trade_date is '주문일 (요청 키, 이날 장중에만 나가고 장 마감에 만료)';
comment on column order_requests.request_no is '요청 번호 (주문일마다 1부터, 계좌와 무관)';
comment on column order_requests.account_id is '계좌 ID';
comment on column order_requests.order_type is '주문 유형 (SINGLE 단건 / BASKET 바스켓)';
comment on column order_requests.created_by is '작성자';
comment on column order_requests.created_at is '작성 시각';

comment on table order_request_lines is '주문 요청 줄 (요청의 종목 줄, 결재 요청 뒤에는 더하지 못함, 수정·삭제 불가)';
comment on column order_request_lines.trade_date is '주문일';
comment on column order_request_lines.request_no is '요청 번호';
comment on column order_request_lines.line_no is '줄 번호 (보내는 순서)';
comment on column order_request_lines.symbol is '종목코드';
comment on column order_request_lines.side is '매매 구분';
comment on column order_request_lines.qty is '수량';
comment on column order_request_lines.limit_price is '지정가 (비어 있으면 시장가)';

comment on table order_approvals is '결재 이력 (요청 단위: 요청·승인·반려·취소·만료마다 한 행, 수정·삭제 불가)';
comment on column order_approvals.id is '이력 번호';
comment on column order_approvals.trade_date is '주문일';
comment on column order_approvals.request_no is '요청 번호';
comment on column order_approvals.action is '결재 행위 (REQUEST 요청 / APPROVE 승인 / REJECT 반려 / CANCEL 취소 / EXPIRE 만료)';
comment on column order_approvals.actor is '처리한 사람 (만료는 비어 있음: run이 처리)';
comment on column order_approvals.self_approved is '셀프 승인 (작성자가 승인, DB가 채움)';
comment on column order_approvals.reason is '사유 (반려는 필수)';
comment on column order_approvals.set_check is '그때의 묶음 검증 결과 (R-98)';
comment on column order_approvals.at is '처리 시각';

comment on table order_sends is '전송 이력 (줄 단위: 승인된 요청의 줄마다 한 번, 수정·삭제 불가)';
comment on column order_sends.id is '전송 이력 번호';
comment on column order_sends.trade_date is '주문일';
comment on column order_sends.request_no is '요청 번호';
comment on column order_sends.line_no is '줄 번호';
comment on column order_sends.outcome is '전송 결과 (SENT 전송 / FAILED 전송 실패)';
comment on column order_sends.client_id is '주문 ID (전송한 주문)';
comment on column order_sends.reason is '사유 (전송 실패는 필수)';
comment on column order_sends.set_check is '보내기 직전 묶음 검증 결과 (R-98)';
comment on column order_sends.at is '처리 시각';

comment on view user_rights_v is '현재 결재 권한 (사용자·계좌·권한마다 오늘 적용되는 최근 행, 부여된 것만)';
comment on column user_rights_v.user_id is '사용자 ID';
comment on column user_rights_v.user_name is '이름';
comment on column user_rights_v.account_id is '계좌 ID (비어 있으면 모든 계좌)';
comment on column user_rights_v.right_code is '권한';
comment on column user_rights_v.max_order_value is '1건 승인 한도 (원)';
comment on column user_rights_v.self_approve is '셀프 승인 허용';
comment on column user_rights_v.effective_from is '적용 시작일';
comment on column user_rights_v.granted_by is '부여한 사람';
comment on column user_rights_v.reason is '사유';
comment on column user_rights_v.right_row_id is '권한 행 번호';
comment on table app_user_profiles is '사용자 정보 이력 (이름·부서·상태, 적용시작일, 수정·삭제 불가)';
comment on column app_user_profiles.row_id is '행 번호';
comment on column app_user_profiles.user_id is '사용자 ID';
comment on column app_user_profiles.name is '이름';
comment on column app_user_profiles.dept is '부서';
comment on column app_user_profiles.status is '상태 (ACTIVE 사용 / LOCKED 정지 / RETIRED 퇴사)';
comment on column app_user_profiles.effective_from is '적용 시작일';
comment on column app_user_profiles.changed_by is '바꾼 사람';
comment on column app_user_profiles.reason is '사유';
comment on column app_user_profiles.created_at is '기록 시각';
comment on table screen_roles is '권한 그룹 (화면 권한을 묶어 사용자에게 주는 단위, ID P + 2자리, 수정·삭제 불가)';
comment on column screen_roles.role_id is '권한 그룹 ID';
comment on column screen_roles.created_by is '만든 사람';
comment on column screen_roles.created_at is '만든 시각';
comment on table screen_role_versions is '권한 그룹 이력 (이름·설명·사용 여부, 바꿀 때마다 한 행, 수정·삭제 불가)';
comment on column screen_role_versions.row_id is '행 번호';
comment on column screen_role_versions.role_id is '권한 그룹 ID';
comment on column screen_role_versions.name is '권한 그룹명';
comment on column screen_role_versions.description is '설명';
comment on column screen_role_versions.in_use is '사용 여부';
comment on column screen_role_versions.changed_by is '바꾼 사람';
comment on column screen_role_versions.reason is '사유';
comment on column screen_role_versions.created_at is '기록 시각';
comment on table role_screens is '그룹별 화면 권한 이력 (그룹 × 대표 화면마다 마지막 행이 지금 권한, 딸린 화면은 대표 화면을 따름, 수정·삭제 불가)';
comment on column role_screens.row_id is '행 번호';
comment on column role_screens.role_id is '권한 그룹 ID';
comment on column role_screens.screen_id is '화면번호';
comment on column role_screens.access is '화면 권한 (NONE 권한 없음 / READ 조회 / WRITE 조회·처리)';
comment on column role_screens.changed_by is '바꾼 사람';
comment on column role_screens.reason is '사유';
comment on column role_screens.created_at is '기록 시각';
comment on table user_roles is '사용자 그룹 배정 이력 (배정·해제마다 한 행, 한 행이라도 있으면 화면 권한을 검사, 수정·삭제 불가)';
comment on column user_roles.row_id is '행 번호';
comment on column user_roles.user_id is '사용자 ID';
comment on column user_roles.role_id is '권한 그룹 ID';
comment on column user_roles.granted is '배정 여부 (거짓이면 해제 행)';
comment on column user_roles.changed_by is '바꾼 사람';
comment on column user_roles.reason is '사유';
comment on column user_roles.created_at is '기록 시각';
comment on view app_users_v is '지금 사용자 (오늘 적용되는 최근 정보 행, 없으면 등록 때 이름·사용)';
comment on column app_users_v.user_id is '사용자 ID';
comment on column app_users_v.name is '이름';
comment on column app_users_v.dept is '부서';
comment on column app_users_v.status is '상태';
comment on column app_users_v.status_from is '상태 적용 시작일';
comment on column app_users_v.created_by is '등록한 사람';
comment on column app_users_v.created_at is '등록 시각';
comment on view screen_roles_v is '지금 권한 그룹 (최근 버전 행)';
comment on column screen_roles_v.role_id is '권한 그룹 ID';
comment on column screen_roles_v.name is '권한 그룹명';
comment on column screen_roles_v.description is '설명';
comment on column screen_roles_v.in_use is '사용 여부';
comment on column screen_roles_v.created_by is '만든 사람';
comment on column screen_roles_v.created_at is '만든 시각';
comment on view role_screens_v is '지금 그룹별 화면 권한 (그룹 × 화면마다 최근 행)';
comment on column role_screens_v.role_id is '권한 그룹 ID';
comment on column role_screens_v.screen_id is '화면번호';
comment on column role_screens_v.access is '화면 권한';
comment on column role_screens_v.changed_by is '바꾼 사람';
comment on column role_screens_v.reason is '사유';
comment on column role_screens_v.created_at is '기록 시각';
comment on column role_screens_v.row_id is '행 번호';
comment on view user_roles_v is '지금 사용자 그룹 배정 (최근 행이 배정이고 그룹이 사용 중)';
comment on column user_roles_v.user_id is '사용자 ID';
comment on column user_roles_v.role_id is '권한 그룹 ID';
comment on column user_roles_v.changed_by is '배정한 사람';
comment on column user_roles_v.reason is '사유';
comment on column user_roles_v.created_at is '배정 시각';
comment on column user_roles_v.row_id is '행 번호';
comment on table app_user_credentials is '비밀번호 이력 (사용자마다 마지막 행이 지금 비밀번호, 원문 없이 해시만, 한 행이라도 있으면 화면이 로그인을 요구, 수정·삭제 불가)';
comment on column app_user_credentials.row_id is '행 번호';
comment on column app_user_credentials.user_id is '사용자 ID';
comment on column app_user_credentials.pw_hash is '비밀번호 해시 (scrypt, 원문은 저장하지 않음)';
comment on column app_user_credentials.must_change is '변경 필요 여부 (관리자가 정한 비밀번호는 첫 로그인 때 바꿈)';
comment on column app_user_credentials.changed_by is '정한 사람';
comment on column app_user_credentials.reason is '사유';
comment on column app_user_credentials.created_at is '기록 시각';
comment on table login_events is '로그인 기록 (성공·실패·로그아웃·잠금 해제, 수정·삭제 불가)';
comment on column login_events.row_id is '행 번호';
comment on column login_events.user_id is '사용자 ID (실패는 입력한 그대로)';
comment on column login_events.kind is '기록 종류 (LOGIN_OK 로그인 / LOGIN_FAIL 실패 / LOGOUT 로그아웃 / UNLOCK 잠금 해제)';
comment on column login_events.detail is '내용';
comment on column login_events.created_at is '기록 시각';
comment on view login_status_v is '로그인 상태 (비밀번호 유무, 변경 필요, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤로 틀린 횟수)';
comment on column login_status_v.user_id is '사용자 ID';
comment on column login_status_v.has_password is '비밀번호 여부';
comment on column login_status_v.must_change is '변경 필요 여부';
comment on column login_status_v.password_set_at is '비밀번호 정한 시각';
comment on column login_status_v.last_login is '마지막 로그인';
comment on column login_status_v.failures is '틀린 횟수';

comment on view order_requests_v is '주문 요청 현황 (요청마다 한 행, 상태는 결재 이력의 마지막 행과 줄별 전송 결과)';
comment on column order_requests_v.trade_date is '주문일';
comment on column order_requests_v.request_no is '요청 번호';
comment on column order_requests_v.account_id is '계좌 ID';
comment on column order_requests_v.order_type is '주문 유형';
comment on column order_requests_v.created_by is '작성자';
comment on column order_requests_v.created_at is '작성 시각';
comment on column order_requests_v.line_count is '줄 수';
comment on column order_requests_v.amount is '주문금액 합계 (지정가 줄만, 시장가 줄은 빠짐)';
comment on column order_requests_v.status is '상태 (PENDING 결재 대기 / APPROVED 승인·전송 대기 / REJECTED 반려 / CANCELED 취소 / SENT 전송 / SEND_FAILED 전송 실패 / SEND_UNKNOWN 결과 미확인 / EXPIRED 만료)';
comment on column order_requests_v.approved_by is '승인자';
comment on column order_requests_v.self_approved is '셀프 승인';
comment on column order_requests_v.approved_at is '승인 시각';
comment on column order_requests_v.sent_lines is '전송한 줄 수';
comment on column order_requests_v.failed_lines is '전송 실패한 줄 수';
comment on column order_requests_v.last_reason is '마지막 사유';
comment on column order_requests_v.status_at is '상태 시각';
comment on column order_requests_v.accepted_lines is '증권사가 접수한 줄 수';
comment on column order_requests_v.rejected_lines is '증권사가 거부한 줄 수';
comment on column order_requests_v.unknown_lines is '보냈지만 접수 결과를 모르는 줄 수 (R-103)';

comment on view order_request_lines_v is '주문 요청 줄 현황 (줄마다 한 행, 전송 결과와 주문 ID)';
comment on column order_request_lines_v.trade_date is '주문일';
comment on column order_request_lines_v.request_no is '요청 번호';
comment on column order_request_lines_v.line_no is '줄 번호';
comment on column order_request_lines_v.account_id is '계좌 ID';
comment on column order_request_lines_v.order_type is '주문 유형';
comment on column order_request_lines_v.symbol is '종목코드';
comment on column order_request_lines_v.side is '매매 구분';
comment on column order_request_lines_v.qty is '수량';
comment on column order_request_lines_v.limit_price is '지정가';
comment on column order_request_lines_v.amount is '주문금액 (지정가 줄만)';
comment on column order_request_lines_v.send_outcome is '전송 결과';
comment on column order_request_lines_v.client_id is '주문 ID';
comment on column order_request_lines_v.send_reason is '전송 실패 사유';
comment on column order_request_lines_v.sent_at is '전송 시각';
comment on column order_request_lines_v.ack_outcome is '증권사 접수 결과 (ACCEPTED 접수 / REJECTED 거부, 비어 있으면 아직 모름)';
comment on column order_request_lines_v.order_no is '증권사 주문번호';
comment on column order_request_lines_v.ack_detail is '접수 결과 내용 (거부 사유, 조회로 찾음 등)';
comment on column order_request_lines_v.awaiting_ack is '보냈지만 접수 결과를 모름 (R-103)';

-- 마이그레이션 적용 기록. 새 DB는 이 스키마로 만들어지면서 그때까지의 마이그레이션이 적용된 것으로 기록된다.
comment on table upload_batches is '일괄 업로드 이력 (파일마다 한 행, 적용했거나 거부된 것, 미리보기는 남기지 않음)';
comment on column upload_batches.batch_id is '업로드 번호';
comment on column upload_batches.file_name is '파일 이름';
comment on column upload_batches.file_sha256 is '파일 해시 (SHA-256)';
comment on column upload_batches.kinds is '업로드 종류 (쉼표로 이어 적음)';
comment on column upload_batches.outcome is '결과 (APPLIED 적용, REFUSED 거부)';
comment on column upload_batches.rows_total is '행 수';
comment on column upload_batches.rows_new is '새로 넣은 행 수';
comment on column upload_batches.rows_changed is '바꾼 행 수';
comment on column upload_batches.rows_same is '같아서 건너뛴 행 수';
comment on column upload_batches.rows_error is '오류 행 수';
comment on column upload_batches.uploaded_by is '올린 사람';
comment on column upload_batches.uploaded_at is '올린 시각';
comment on table upload_rows is '일괄 업로드 행별 결과';
comment on column upload_rows.batch_id is '업로드 번호';
comment on column upload_rows.row_no is '결과 순번';
comment on column upload_rows.kind is '업로드 종류';
comment on column upload_rows.sheet_row is '파일의 행 번호 (0이면 시트 전체)';
comment on column upload_rows.row_key is '행의 키 (예: 법인 ID)';
comment on column upload_rows.action is '처리 (NEW 새로, CHANGE 바뀜, SAME 같음, ERROR 오류)';
comment on column upload_rows.changes is '바뀌는 값 (항목마다 [전, 후])';
comment on column upload_rows.message is '오류 사유';
comment on table company_accounts is '법인 계정과목표 이력 (법인 ERP의 계정, 바뀌면 새 행)';
comment on column company_accounts.id is '행 번호';
comment on column company_accounts.company_id is '법인 ID';
comment on column company_accounts.code is '법인 계정코드';
comment on column company_accounts.name is '법인 계정명';
comment on column company_accounts.normal_side is '정상잔액 방향 (D 차변 / C 대변)';
comment on column company_accounts.in_use is '사용 여부 (사용 안 함이면 그날부터 새 매핑이 가리킬 수 없음)';
comment on column company_accounts.effective_from is '적용 시작일';
comment on column company_accounts.reason is '사유';
comment on column company_accounts.created_by is '기록한 사람';
comment on column company_accounts.created_at is '기록 시각';
comment on table company_account_maps is '계정 매핑 이력 (MiniSTP 계정 → 법인 계정, 기본 매핑)';
comment on column company_account_maps.id is '행 번호';
comment on column company_account_maps.company_id is '법인 ID';
comment on column company_account_maps.ministp_account is 'MiniSTP 계정코드';
comment on column company_account_maps.company_account is '법인 계정코드';
comment on column company_account_maps.effective_from is '적용 시작일';
comment on column company_account_maps.reason is '사유';
comment on column company_account_maps.created_by is '기록한 사람';
comment on column company_account_maps.created_at is '기록 시각';
comment on table company_template_maps is '분개 모형 줄 매핑 이력 (모형 + 차대 + MiniSTP 계정 [+ 자산유형] → 법인 계정, 계정 매핑보다 먼저)';
comment on column company_template_maps.id is '행 번호';
comment on column company_template_maps.company_id is '법인 ID';
comment on column company_template_maps.template_code is '분개 모형 코드 (JT- + 이벤트 성격·보유 목적·순번 네 자리)';
comment on column company_template_maps.side is '차대 (D 차변 / C 대변)';
comment on column company_template_maps.ministp_account is 'MiniSTP 계정코드';
comment on column company_template_maps.asset_type is '상품 유형 조건 (비어 있으면 모두)';
comment on column company_template_maps.company_account is '법인 계정코드 (비어 있으면 이 예외를 끔)';
comment on column company_template_maps.memo is '적요 (비어 있으면 MiniSTP 적요)';
comment on column company_template_maps.effective_from is '적용 시작일';
comment on column company_template_maps.reason is '사유';
comment on column company_template_maps.created_by is '기록한 사람';
comment on column company_template_maps.created_at is '기록 시각';
comment on table company_erp_settings is '법인 ERP 설정 이력 (전표유형·통화)';
comment on column company_erp_settings.id is '행 번호';
comment on column company_erp_settings.company_id is '법인 ID';
comment on column company_erp_settings.document_type is 'ERP 전표유형 (예: SA 일반전표)';
comment on column company_erp_settings.currency is '통화';
comment on column company_erp_settings.effective_from is '적용 시작일';
comment on column company_erp_settings.reason is '사유';
comment on column company_erp_settings.created_by is '기록한 사람';
comment on column company_erp_settings.created_at is '기록 시각';
comment on column upload_rows.warning is '경고 (적용은 됨, 예: 정상잔액 방향이 다른 매핑)';
comment on table account_openings is '기초 잔고 기록 (법인 장부가로 올린 계좌의 원장 첫날, 계좌마다 한 행)';
comment on column account_openings.account_id is '계좌 ID';
comment on column account_openings.opening_date is '기준일 (원장 첫날)';
comment on column account_openings.cash is '기초 예수금';
comment on column account_openings.positions is '기초 보유 종목 수';
comment on column account_openings.first_seq is '기초 잔고 첫 이벤트 번호';
comment on column account_openings.last_seq is '기초 잔고 마지막 이벤트 번호 (이 범위의 전표는 ERP로 내보내지 않음)';
comment on column account_openings.created_by is '올린 사람';
comment on column account_openings.created_at is '기록 시각';
comment on table account_fee_rates is '계좌별 수수료율 이력 (체결일에 적용 중인 행으로 위탁수수료 계산, 같은 날은 나중 행이 이김)';
comment on column account_fee_rates.id is '행 번호';
comment on column account_fee_rates.account_id is '계좌 ID';
comment on column account_fee_rates.effective_from is '적용시작일 (체결일 기준, 이미 체결이 있는 날 이후만)';
comment on column account_fee_rates.commission_rate is '위탁수수료율 (소수, 0.00015 = 0.015%)';
comment on column account_fee_rates.commission_unit is '수수료 절사 단위 (원, 1·10·100)';
comment on column account_fee_rates.reason is '사유';
comment on column account_fee_rates.created_by is '올린 사람';
comment on column account_fee_rates.created_at is '기록 시각';
comment on table disclosure_rules is '공시 기준선 (사용자가 만듦, 계산 방식은 바꾸지 않음, 값은 이력에)';
comment on column disclosure_rules.rule_code is '기준선 코드';
comment on column disclosure_rules.method is '계산 방식 (CROSS_STEP 넘음·내려감 + 변동폭 / CROSS_ANY 넘음·내려감 + 수량 변동 / CROSS_UP 넘을 때만)';
comment on column disclosure_rules.sort_order is '순서';
comment on column disclosure_rules.created_by is '만든 사람';
comment on column disclosure_rules.created_at is '만든 시각';
comment on table disclosure_rule_versions is '공시 기준선 이력 (적용시작일마다 이름·기준선·변동폭·근거·사용, 수정·삭제 불가)';
comment on column disclosure_rule_versions.id is '행 번호';
comment on column disclosure_rule_versions.rule_code is '기준선 코드';
comment on column disclosure_rule_versions.effective_from is '적용시작일 (제도 시행일)';
comment on column disclosure_rule_versions.name is '보고 이름';
comment on column disclosure_rule_versions.threshold_pct is '기준선 (지분율 %)';
comment on column disclosure_rule_versions.step_pct is '다시 보고하는 변동폭 (%p, CROSS_STEP만)';
comment on column disclosure_rule_versions.basis is '근거 (법령·조문)';
comment on column disclosure_rule_versions.in_use is '사용 여부';
comment on column disclosure_rule_versions.reason is '사유';
comment on column disclosure_rule_versions.set_by is '바꾼 사람';
comment on column disclosure_rule_versions.created_at is '기록 시각';
comment on table disclosure_dues is '보고 기한 이력 (기준선·보유 목적마다, 수정·삭제 불가)';
comment on column disclosure_dues.id is '행 번호';
comment on column disclosure_dues.rule_code is '기준선 코드';
comment on column disclosure_dues.purpose is '보유 목적 (ANY 목적 무관 / CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자)';
comment on column disclosure_dues.effective_from is '적용시작일';
comment on column disclosure_dues.due_kind is '기한 방식 (BUSINESS_DAYS N영업일 / CALENDAR_DAYS N일 / NEXT_MONTH_DAY 다음 달 N일)';
comment on column disclosure_dues.due_n is '기한 숫자 N';
comment on column disclosure_dues.reason is '사유';
comment on column disclosure_dues.set_by is '바꾼 사람';
comment on column disclosure_dues.created_at is '기록 시각';
comment on table company_hold_purposes is '법인 보유 목적 이력 (법인 전체 또는 법인·종목, 수정·삭제 불가)';
comment on column company_hold_purposes.id is '행 번호';
comment on column company_hold_purposes.company_id is '법인 ID';
comment on column company_hold_purposes.symbol is '종목코드 (비우면 그 법인의 모든 종목)';
comment on column company_hold_purposes.purpose is '보유 목적 (CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자)';
comment on column company_hold_purposes.effective_from is '적용시작일';
comment on column company_hold_purposes.reason is '사유';
comment on column company_hold_purposes.set_by is '바꾼 사람';
comment on column company_hold_purposes.created_at is '기록 시각';
comment on table related_holdings is '특별관계자 보유 이력 (MiniSTP 밖 계열사·임원 보유를 수기로, 수정·삭제 불가)';
comment on column related_holdings.id is '행 번호';
comment on column related_holdings.company_id is '법인 ID';
comment on column related_holdings.symbol is '종목코드';
comment on column related_holdings.holder is '관계자 (예 대표이사, 계열사명)';
comment on column related_holdings.qty is '보유 수량 (0이면 그날부터 없음)';
comment on column related_holdings.effective_from is '적용시작일';
comment on column related_holdings.reason is '사유';
comment on column related_holdings.set_by is '입력한 사람';
comment on column related_holdings.created_at is '기록 시각';
comment on table disclosure_events is '공시 보고 사건 (체결일 기준으로 기준선을 넘은 날, 다시 찾으면 앞 행을 대체하는 새 행, 수정·삭제 불가)';
comment on column disclosure_events.event_id is '사건 번호';
comment on column disclosure_events.company_id is '법인 ID';
comment on column disclosure_events.symbol is '종목코드';
comment on column disclosure_events.rule_code is '기준선 코드';
comment on column disclosure_events.version_id is '계산한 기준선 이력 행';
comment on column disclosure_events.due_id is '계산한 기한 이력 행';
comment on column disclosure_events.purpose is '그날 보유 목적 (비우면 정하지 않음)';
comment on column disclosure_events.kind is '사건 종류 (UP 넘음 / DOWN 아래로 / STEP 변동폭 / CHANGE 수량 변동 / NONE 사유 없음)';
comment on column disclosure_events.event_date is '사건일 (체결일)';
comment on column disclosure_events.before_qty is '전날까지 수량 (법인 전체 + 특별관계자)';
comment on column disclosure_events.after_qty is '그날 수량 (법인 전체 + 특별관계자)';
comment on column disclosure_events.related_qty is '그중 특별관계자 수량';
comment on column disclosure_events.listed_shares is '상장주식수 (그날 종목 마스터)';
comment on column disclosure_events.before_pct is '전 지분율 (%)';
comment on column disclosure_events.after_pct is '후 지분율 (%)';
comment on column disclosure_events.base_pct is '마지막 보고 지분율 (%)';
comment on column disclosure_events.due_date is '보고 기한';
comment on column disclosure_events.supersedes_id is '대체한 사건 번호 (같은 날을 다시 찾음)';
comment on column disclosure_events.detected_by is '찾은 곳 (daily, disclose scan, 화면)';
comment on column disclosure_events.detected_at is '찾은 시각';
comment on table disclosure_filings is '공시 처리 기록 (보고함·보고 불필요, 마지막 행이 이김, 수정·삭제 불가)';
comment on column disclosure_filings.id is '행 번호';
comment on column disclosure_filings.event_id is '사건 번호';
comment on column disclosure_filings.status is '처리 (FILED 보고함 / NOT_REQUIRED 보고 불필요)';
comment on column disclosure_filings.filed_on is '제출일';
comment on column disclosure_filings.dart_no is 'DART 접수번호 (14자리)';
comment on column disclosure_filings.note is '메모 (보고 불필요면 까닭)';
comment on column disclosure_filings.recorded_by is '처리 주체';
comment on column disclosure_filings.recorded_at is '기록 시각';

create table if not exists schema_migrations (
    version     integer primary key check (version > 0),
    name        text not null,
    erd_version text,
    checksum    text not null,
    applied_at  timestamptz not null default now()
);
comment on table schema_migrations is '스키마 마이그레이션 적용 기록';
comment on column schema_migrations.version is '마이그레이션 번호';
comment on column schema_migrations.name is '마이그레이션 이름';
comment on column schema_migrations.erd_version is '적용 후 ERD 버전';
comment on column schema_migrations.checksum is '적용한 파일의 해시';
comment on column schema_migrations.applied_at is '적용 시각';

comment on table erp_exports is 'ERP 전송 이력 (erp export가 만든 파일마다 한 행, 수정·삭제 불가)';
comment on column erp_exports.export_id is '내보내기 번호';
comment on column erp_exports.account_id is '계좌 ID (비어 있으면 모든 계좌)';
comment on column erp_exports.date_from is '시작일';
comment on column erp_exports.date_to is '종료일';
comment on column erp_exports.unit is '전표 단위 (ENTRY 건별 / DAY 일별 합계)';
comment on column erp_exports.company_code is '회사코드 (계좌 법인의 ERP 회사코드, 없으면 매핑 파일의 값, 법인이 여럿이면 쉼표로)';
comment on column erp_exports.document_type is '전표유형 (매핑 파일, 없으면 빈 값)';
comment on column erp_exports.mapping_sha256 is '매핑 파일 해시 (SHA-256, 비어 있으면 MiniSTP 계정 그대로)';
comment on column erp_exports.documents is '전표 수';
comment on column erp_exports.lines is '줄 수';
comment on column erp_exports.debit_total is '차변 합계';
comment on column erp_exports.credit_total is '대변 합계';
comment on column erp_exports.file_name is '파일 이름';
comment on column erp_exports.file_sha256 is '파일 해시 (SHA-256, 통제 파일에도 적음)';
comment on column erp_exports.created_by is '내보낸 사람 (PC 로그인 이름)';
comment on column erp_exports.created_at is '내보낸 시각';

comment on table erp_export_docs is 'ERP 전송 전표 (내보내기에 든 증빙번호마다 한 행, 수정·삭제 불가)';
comment on column erp_export_docs.export_id is '내보내기 번호';
comment on column erp_export_docs.doc_no is '증빙번호';
comment on column erp_export_docs.account_id is '계좌 ID';
comment on column erp_export_docs.doc_date is '전표일자';

comment on table erp_export_voids is 'ERP 전송 무효 (ERP가 받지 않은 내보내기, 그 전표는 다시 낼 수 있음, 수정·삭제 불가)';
comment on column erp_export_voids.export_id is '내보내기 번호';
comment on column erp_export_voids.reason is '사유';
comment on column erp_export_voids.voided_by is '처리자 (PC 로그인 이름)';
comment on column erp_export_voids.voided_at is '처리 시각';

comment on view erp_exports_v is 'ERP 전송 현황 (내보내기마다 한 행, 무효 여부 포함)';
comment on column erp_exports_v.export_id is '내보내기 번호';
comment on column erp_exports_v.account_id is '계좌 ID (비어 있으면 모든 계좌)';
comment on column erp_exports_v.date_from is '시작일';
comment on column erp_exports_v.date_to is '종료일';
comment on column erp_exports_v.unit is '전표 단위 (ENTRY 건별 / DAY 일별 합계)';
comment on column erp_exports_v.company_code is '회사코드';
comment on column erp_exports_v.document_type is '전표유형';
comment on column erp_exports_v.mapping_sha256 is '매핑 파일 해시';
comment on column erp_exports_v.documents is '전표 수';
comment on column erp_exports_v.lines is '줄 수';
comment on column erp_exports_v.debit_total is '차변 합계';
comment on column erp_exports_v.credit_total is '대변 합계';
comment on column erp_exports_v.file_name is '파일 이름';
comment on column erp_exports_v.file_sha256 is '파일 해시';
comment on column erp_exports_v.created_by is '내보낸 사람';
comment on column erp_exports_v.created_at is '내보낸 시각';
comment on column erp_exports_v.status is '상태 (EXPORTED 내보냄 / VOIDED 무효)';
comment on column erp_exports_v.void_reason is '무효 사유';
comment on column erp_exports_v.voided_by is '무효 처리자';
comment on column erp_exports_v.voided_at is '무효 처리 시각';

comment on table close_steps is '마감 점검 단계 기준 (단계마다 한 행, 이름·순서·사용·필수·화면·자산 유형을 고침, 삭제 불가)';
comment on column close_steps.step_code is '단계 코드 (프로그램의 점검 로직과 짝)';
comment on column close_steps.name is '단계 이름';
comment on column close_steps.sort_order is '순서';
comment on column close_steps.in_use is '사용 여부 (끄면 점검에서 빠짐)';
comment on column close_steps.required is '필수 여부 (선택 단계는 상태만 보이고 그날의 점검 완료를 막지 않음)';
comment on column close_steps.screen is '상세 화면';
comment on column close_steps.asset_type is '적용 자산 유형 (비어 있으면 모든 계좌, 있으면 그 자산을 거래·보유한 계좌에만)';
comment on column close_steps.description is '설명';
comment on column close_steps.updated_at is '마지막 변경 시각';

comment on table close_checks is '마감 점검 결과 (점검할 때마다 계좌·영업일마다 한 행, 수정·삭제 불가)';
comment on column close_checks.check_id is '점검 번호';
comment on column close_checks.account_id is '계좌 ID';
comment on column close_checks.check_date is '영업일';
comment on column close_checks.day_state is '그날 상태 (DONE 점검 완료 / OPEN 진행 중 / ATTENTION 확인 필요)';
comment on column close_checks.done is '끝난 필수 단계 수';
comment on column close_checks.steps is '필수 단계 수';
comment on column close_checks.command is '점검한 명령 (daily, close, close-check)';
comment on column close_checks.checked_by is '점검한 사람 (PC 로그인 이름)';
comment on column close_checks.checked_at is '점검 시각';

comment on table close_check_steps is '마감 점검 단계 결과 (점검 한 번의 단계마다 한 행, 수정·삭제 불가)';
comment on column close_check_steps.check_id is '점검 번호';
comment on column close_check_steps.step_no is '순서';
comment on column close_check_steps.step_code is '단계 코드';
comment on column close_check_steps.name is '단계 이름 (점검 때의 이름)';
comment on column close_check_steps.required is '필수 여부 (점검 때의 기준)';
comment on column close_check_steps.state is '상태 (DONE 완료 / NONE 대상 없음 / WAIT 대기 / WARN 주의 / BAD 확인 필요 / MISSING 누락)';
comment on column close_check_steps.detail is '내용 (그렇게 본 까닭)';

comment on view close_checks_last_v is '계좌·영업일마다 마지막 마감 점검 결과';
comment on column close_checks_last_v.account_id is '계좌 ID';
comment on column close_checks_last_v.check_date is '영업일';
comment on column close_checks_last_v.check_id is '점검 번호';
comment on column close_checks_last_v.day_state is '그날 상태 (DONE 점검 완료 / OPEN 진행 중 / ATTENTION 확인 필요)';
comment on column close_checks_last_v.done is '끝난 필수 단계 수';
comment on column close_checks_last_v.steps is '필수 단계 수';
comment on column close_checks_last_v.command is '점검한 명령';
comment on column close_checks_last_v.checked_by is '점검한 사람';
comment on column close_checks_last_v.checked_at is '점검 시각';

comment on table institutions is '기관 (ID는 기관 구분 앞 글자 + 상세 분류 글자 + 순번 5자리, 수정·삭제 불가)';
comment on column institutions.inst_id is '기관 ID';
comment on column institutions.inst_type is '기관 구분';
comment on column institutions.inst_class is '기관 상세 분류 (ID 앞 두 글자)';
comment on column institutions.created_at is '등록 시각';
comment on table institution_industries is '기관 업종 이력 (한국표준산업분류, 수정·삭제 불가)';
comment on column institution_industries.id is '행 번호';
comment on column institution_industries.inst_id is '기관 ID';
comment on column institution_industries.ksic_code is '업종 코드 (KSIC)';
comment on column institution_industries.industry_name is '업종명 (DART 기업개황은 코드만)';
comment on column institution_industries.business_type is '업태 (사업자등록증, 선택)';
comment on column institution_industries.source is '출처';
comment on column institution_industries.load_id is '외부 적재 번호';
comment on column institution_industries.effective_from is '적용 시작일';
comment on column institution_industries.reason is '사유';
comment on column institution_industries.created_at is '기록 시각';
comment on table institution_listings is '기관 상장 이력 (시장·거래코드·이벤트, 수정·삭제 불가)';
comment on column institution_listings.id is '행 번호';
comment on column institution_listings.inst_id is '기관 ID';
comment on column institution_listings.market is '상장 시장';
comment on column institution_listings.stock_code is '거래코드 (종목코드)';
comment on column institution_listings.event is '상장 이벤트 (상장·시장 이전·상장 폐지)';
comment on column institution_listings.source is '출처';
comment on column institution_listings.load_id is '외부 적재 번호';
comment on column institution_listings.effective_from is '적용 시작일';
comment on column institution_listings.reason is '사유';
comment on column institution_listings.created_at is '기록 시각';
comment on table institution_profiles is '기관 정보 이력 (변경은 새 행으로 추가)';
comment on column institution_profiles.id is '행 번호';
comment on column institution_profiles.inst_id is '기관 ID';
comment on column institution_profiles.name is '기관명';
comment on column institution_profiles.effective_from is '적용 시작일';
comment on column institution_profiles.reason is '사유';
comment on column institution_profiles.created_at is '기록 시각';
comment on table institution_roles is '기관 역할 이력 (역할마다 켬·끔을 새 행으로 추가)';
comment on column institution_roles.id is '행 번호';
comment on column institution_roles.inst_id is '기관 ID';
comment on column institution_roles.role is '역할';
comment on column institution_roles.active is '사용 여부';
comment on column institution_roles.effective_from is '적용 시작일';
comment on column institution_roles.reason is '사유';
comment on column institution_roles.created_at is '기록 시각';
comment on table institution_ids is '기관 식별자 이력 (종류마다 마지막 행이 그날의 값)';
comment on column institution_ids.id is '행 번호';
comment on column institution_ids.inst_id is '기관 ID';
comment on column institution_ids.scheme is '식별자 종류';
comment on column institution_ids.value is '식별자 값';
comment on column institution_ids.source is '출처';
comment on column institution_ids.load_id is '적재 번호 (외부 적재로 들어온 값)';
comment on column institution_ids.effective_from is '적용 시작일';
comment on column institution_ids.reason is '사유';
comment on column institution_ids.created_at is '기록 시각';
comment on table instrument_issuers is '종목 발행사 이력 (ETF는 운용사)';
comment on column instrument_issuers.id is '행 번호';
comment on column instrument_issuers.symbol is '종목코드';
comment on column instrument_issuers.inst_id is '기관 ID';
comment on column instrument_issuers.effective_from is '적용 시작일';
comment on column instrument_issuers.reason is '사유';
comment on column instrument_issuers.created_at is '기록 시각';
comment on table company_institutions is '법인과 기관의 연결 이력 (우리 법인도 기관 하나)';
comment on column company_institutions.id is '행 번호';
comment on column company_institutions.company_id is '법인 ID';
comment on column company_institutions.inst_id is '기관 ID';
comment on column company_institutions.effective_from is '적용 시작일';
comment on column company_institutions.reason is '사유';
comment on column company_institutions.created_at is '기록 시각';
comment on table institution_loads is '기관 외부 적재 (받은 파일 하나에 한 행)';
comment on column institution_loads.load_id is '적재 번호';
comment on column institution_loads.source is '출처';
comment on column institution_loads.as_of is '기준일';
comment on column institution_loads.fetched_at is '받은 시각';
comment on column institution_loads.sha256 is '받은 파일 SHA-256';
comment on column institution_loads.file_rows is '파일 행 수';
comment on column institution_loads.created_at is '차이 저장 시각';
comment on table institution_load_items is '기관 적재 차이 (적용하면 이렇게 들어가요)';
comment on column institution_load_items.load_id is '적재 번호';
comment on column institution_load_items.item_no is '줄 번호';
comment on column institution_load_items.kind is '차이 구분';
comment on column institution_load_items.inst_id is '기관 ID (신규는 적용 때 정해요)';
comment on column institution_load_items.subject is '대상';
comment on column institution_load_items.field is '항목';
comment on column institution_load_items.before is '지금 값';
comment on column institution_load_items.after is '받은 값';
comment on column institution_load_items.note is '판단';
comment on column institution_load_items.payload is '적용할 내용';
comment on table institution_load_ends is '기관 적재 끝 (적용 또는 버림, 적재마다 한 번)';
comment on column institution_load_ends.load_id is '적재 번호';
comment on column institution_load_ends.outcome is '결과';
comment on column institution_load_ends.reason is '사유';
comment on column institution_load_ends.ended_by is '처리한 사람';
comment on column institution_load_ends.ended_at is '처리 시각';
comment on view institution_loads_v is '기관 외부 적재와 그 상태·차이 건수';
comment on column institution_loads_v.load_id is '적재 번호';
comment on column institution_loads_v.source is '출처';
comment on column institution_loads_v.as_of is '기준일';
comment on column institution_loads_v.fetched_at is '받은 시각';
comment on column institution_loads_v.sha256 is '받은 파일 SHA-256';
comment on column institution_loads_v.file_rows is '파일 행 수';
comment on column institution_loads_v.created_at is '차이 저장 시각';
comment on column institution_loads_v.status is '상태';
comment on column institution_loads_v.new_count is '신규';
comment on column institution_loads_v.change_count is '변경';
comment on column institution_loads_v.unmatched_count is '못 맞춤';
comment on column institution_loads_v.ended_at is '처리 시각';
comment on column institution_loads_v.ended_by is '처리한 사람';
comment on column institution_loads_v.reason is '사유';

-- 장부의 법인은 그 계좌의 법인이어야 한다(명의 = 장부 주인, 12/1 사용자 결정: 다른 법인 몫은 그 법인 계좌로 주문 전에 나눔).
-- v2.33: 계좌 없이 법인 아래 만든 장부는 계좌를 비우고, 기본 장부는 계좌가 있어야 한다.
create or replace function ministp_book_company() returns trigger language plpgsql as $$
begin
    if new.account_id is null then
        if new.is_default then
            raise exception 'default book % needs its account', new.book_id using errcode = 'check_violation';
        end if;
        return new;
    end if;
    if not exists (select 1 from trading_accounts a where a.account_id = new.account_id and a.company_id = new.company_id) then
        raise exception 'book %: account % does not belong to company %', new.book_id, new.account_id, new.company_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 장부 배분의 장부는 요청 계좌에 매핑된 장부여야 한다(v2.33, R-125). FVOCI 장부로 사는 줄은 주식(지분상품)만 (v2.27, R-120:
-- ETF 같은 수익증권은 FVOCI로 지정할 수 없다, K-IFRS 1109 4.1.4·5.7.5. 프로그램 검사 `check_fvoci_eligible`의 DB 쪽).
create or replace function ministp_allocation_book() returns trigger language plpgsql as $$
declare kind text;
begin
    if not exists (select 1 from order_requests q
                    where q.trade_date = new.trade_date and q.request_no = new.request_no
                      and q.account_id = ministp_book_account(new.book_id)) then
        raise exception 'order request %-%: book % is not a book of the request''s account', new.trade_date,
            new.request_no, new.book_id using errcode = 'check_violation';
    end if;
    if (select purpose from ledger_books where book_id = new.book_id) = 'FVOCI' then
        select i.asset_type into kind
          from order_request_lines l join instruments i using (symbol)
         where l.trade_date = new.trade_date and l.request_no = new.request_no and l.line_no = new.line_no
           and l.side = 'BUY';
        if kind is not null and kind <> 'STOCK' then
            raise exception 'order request %-% line %: FVOCI book % takes shares only, not %', new.trade_date,
                new.request_no, new.line_no, new.book_id, kind using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

-- 결재 요청 때 장부 배분이 있는 줄은 장부별 수량 합계가 줄 수량과 같아야 한다.
create or replace function ministp_allocation_complete() returns trigger language plpgsql as $$
declare bad integer;
begin
    if new.action <> 'REQUEST' then
        return new;
    end if;
    select l.line_no into bad
      from order_request_lines l
      join order_request_allocations a using (trade_date, request_no, line_no)
     where l.trade_date = new.trade_date and l.request_no = new.request_no
     group by l.line_no, l.qty having sum(a.qty) <> l.qty limit 1;
    if bad is not null then
        raise exception 'order request %-% line %: allocated quantity differs from the order quantity',
            new.trade_date, new.request_no, bad using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'ledger_books_company') then
        create trigger ledger_books_company before insert on ledger_books
            for each row execute function ministp_book_company();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'order_request_allocations_fixed') then
        create trigger order_request_allocations_fixed before insert on order_request_allocations
            for each row execute function ministp_order_lines_fixed();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'order_request_allocations_book') then
        create trigger order_request_allocations_book before insert on order_request_allocations
            for each row execute function ministp_allocation_book();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'order_approvals_allocation') then
        create trigger order_approvals_allocation before insert on order_approvals
            for each row execute function ministp_allocation_complete();
    end if;
end $$;

-- 장부마다 지금 매핑된 계좌 (매핑 안 됐으면 비움).
create or replace view ledger_books_v as
select b.book_id, b.company_id, m.account_id, b.purpose, b.fund_source, b.name, b.is_default, b.opened_on,
       b.created_by, b.created_at, m.actor as map_by, m.at as map_at
  from ledger_books b
  left join lateral (select case when x.mapped then x.account_id end as account_id, x.actor, x.at
                       from account_book_maps x where x.book_id = b.book_id order by x.id desc limit 1) m on true;

-- 줄마다 실제로 나눌 장부별 수량: 장부 배분이 있으면 그대로, 없으면 계좌 기본 장부에 줄 수량 전부.
create or replace view order_line_books_v as
select a.trade_date, a.request_no, a.line_no, a.book_id, a.qty, true as specified
  from order_request_allocations a
union all
select l.trade_date, l.request_no, l.line_no, b.book_id, l.qty, false
  from order_request_lines l
  join order_requests q using (trade_date, request_no)
  join ledger_books_v b on b.account_id = q.account_id and b.is_default
 where not exists (select 1 from order_request_allocations a
                    where a.trade_date = l.trade_date and a.request_no = l.request_no and a.line_no = l.line_no);

comment on table ledger_books is '배분 장부 (법인 × 보유 목적 × 자금 출처·사업부, 그 법인 계좌 하나에 매핑해 거래, 수정·삭제 불가)';
comment on column ledger_books.book_id is '장부 ID (B와 숫자 4자리)';
comment on column ledger_books.company_id is '법인 ID';
comment on column ledger_books.account_id is '처음 매핑한 계좌 ID (기본 장부는 그 계좌의 것, 지금 매핑은 ledger_books_v)';
comment on column ledger_books.purpose is '보유 목적 (FVPL 당기손익 / FVOCI 기타포괄손익, 정한 뒤 바꾸지 못함)';
comment on column ledger_books.fund_source is '자금 출처·사업부 (공통코드 FUND_SOURCE, 기본 GENERAL)';
comment on column ledger_books.name is '장부명';
comment on column ledger_books.is_default is '기본 장부 여부 (계좌·법인마다 하나, 장부 배분 없는 줄의 몫)';
comment on column ledger_books.opened_on is '개설일';
comment on column ledger_books.created_by is '만든 사람';
comment on column ledger_books.created_at is '기록 시각';
comment on table order_request_allocations is '장부 배분 (요청 줄마다 장부별 수량, 결재 요청 뒤에는 더하지 못함, 수정·삭제 불가)';
comment on column order_request_allocations.trade_date is '주문일';
comment on column order_request_allocations.request_no is '요청 번호';
comment on column order_request_allocations.line_no is '줄 번호';
comment on column order_request_allocations.book_id is '장부 ID';
comment on column order_request_allocations.qty is '배분 수량';
comment on view order_line_books_v is '요청 줄의 장부별 수량 (장부 배분이 없으면 계좌 기본 장부에 전부)';
comment on column order_line_books_v.trade_date is '주문일';
comment on column order_line_books_v.request_no is '요청 번호';
comment on column order_line_books_v.line_no is '줄 번호';
comment on column order_line_books_v.book_id is '장부 ID';
comment on column order_line_books_v.qty is '배분 수량';
comment on column order_line_books_v.specified is '장부 배분으로 정함 여부 (거짓이면 기본 장부)';
comment on table execution_allocations is '체결 배분 (체결마다 장부별 수량·수수료·세금, 원장이 체결을 기록할 때 함께, 수정·삭제 불가)';
comment on column execution_allocations.event_seq is '원장 이벤트 순번';
comment on column execution_allocations.account_id is '계좌 ID';
comment on column execution_allocations.exec_id is '체결 ID';
comment on column execution_allocations.book_id is '장부 ID';
comment on column execution_allocations.qty is '배분 수량';
comment on column execution_allocations.commission is '배분 수수료';
comment on column execution_allocations.taxes is '배분 세금 (거래세·농특세)';
comment on column execution_allocations.trade_date is '요청 주문일 (요청 없이 낸 주문은 비움)';
comment on column execution_allocations.request_no is '요청 번호';
comment on column execution_allocations.line_no is '줄 번호';
comment on column execution_allocations.assigned_by is '장부를 지정한 사람 (미배분 체결을 지정했을 때만, 자동 배분은 비움)';
comment on column execution_allocations.assign_reason is '지정 사유';
comment on table cash_allocations is '입출금 장부 지정 (입금·출금·대체·조정 이벤트마다 어느 장부의 돈인지, 원장이 기록할 때 함께, 수정·삭제 불가)';
comment on column cash_allocations.event_seq is '원장 이벤트 순번';
comment on column cash_allocations.account_id is '계좌 ID';
comment on column cash_allocations.book_id is '장부 ID';
comment on column cash_allocations.amount is '예수금 증감 (들어오면 +, 나가면 −, 세금 뗀 뒤)';
comment on column cash_allocations.chosen is '장부를 사람이 골랐는지 (false = 기본 장부나 조정의 장부로 자동)';
comment on column cash_allocations.recorded_at is '기록 시각';
comment on table book_cash_move_requests is '장부 간 자금 대체 요청 (같은 계좌의 장부 사이에 예치금을 옮기자는 요청, 승인돼야 원장에 기록, 수정·삭제 불가)';
comment on column book_cash_move_requests.move_date is '대체일';
comment on column book_cash_move_requests.move_no is '대체 요청 번호 (대체일마다 1부터)';
comment on column book_cash_move_requests.account_id is '계좌 ID';
comment on column book_cash_move_requests.from_book is '보내는 장부';
comment on column book_cash_move_requests.to_book is '받는 장부';
comment on column book_cash_move_requests.amount is '금액';
comment on column book_cash_move_requests.memo is '적요';
comment on column book_cash_move_requests.requested_by is '요청한 사람';
comment on column book_cash_move_requests.requested_at is '요청 시각';
comment on table book_cash_move_decisions is '장부 간 자금 대체 결정 (승인은 요청한 사람이 아닌 승인 권한자, 요청마다 한 번, 수정·삭제 불가)';
comment on column book_cash_move_decisions.move_date is '대체일';
comment on column book_cash_move_decisions.move_no is '대체 요청 번호';
comment on column book_cash_move_decisions.decision is '결정 (승인·반려)';
comment on column book_cash_move_decisions.decided_by is '결정한 사람';
comment on column book_cash_move_decisions.reason is '결정 사유 (반려는 필수)';
comment on column book_cash_move_decisions.move_id is '원장 대체 번호 (승인하면 기록한 BookCashMoveEvent)';
comment on column book_cash_move_decisions.decided_at is '결정 시각';
comment on view book_cash_move_requests_v is '장부 간 자금 대체 요청의 지금 상태 (결정이 없으면 요청)';
comment on column book_cash_move_requests_v.move_date is '대체일';
comment on column book_cash_move_requests_v.move_no is '대체 요청 번호';
comment on column book_cash_move_requests_v.account_id is '계좌 ID';
comment on column book_cash_move_requests_v.from_book is '보내는 장부';
comment on column book_cash_move_requests_v.to_book is '받는 장부';
comment on column book_cash_move_requests_v.amount is '금액';
comment on column book_cash_move_requests_v.memo is '적요';
comment on column book_cash_move_requests_v.requested_by is '요청한 사람';
comment on column book_cash_move_requests_v.requested_at is '요청 시각';
comment on column book_cash_move_requests_v.status is '상태 (요청·승인·반려)';
comment on column book_cash_move_requests_v.decided_by is '결정한 사람';
comment on column book_cash_move_requests_v.decision_reason is '결정 사유';
comment on column book_cash_move_requests_v.decided_at is '결정 시각';
comment on column book_cash_move_requests_v.move_id is '원장 대체 번호';
-- 그룹 주문의 지금 상태: 반려·취소·만료가 하나라도 있으면 막힘, 결재 대기가 있으면 승인 대기, 모두 보냈으면 전송,
-- 그 밖(모두 승인, 일부는 이미 나감)은 전송 가능.
create or replace view group_orders_v as
select g.group_date, g.group_no, g.side, g.total_amount, g.created_by, g.created_at,
       count(r.request_no)::int as requests,
       count(*) filter (where q.status <> 'PENDING' and q.status not in ('REJECTED', 'CANCELED', 'EXPIRED'))::int as approved,
       case when bool_or(q.status in ('REJECTED', 'CANCELED', 'EXPIRED')) then 'BLOCKED'
            when bool_or(q.status = 'PENDING') then 'WAITING'
            when bool_and(q.status in ('SENT', 'SEND_FAILED', 'SEND_UNKNOWN')) then 'SENT'
            else 'READY' end as status
  from group_orders g join group_order_requests r using (group_date, group_no)
  join order_requests_v q on q.trade_date = r.trade_date and q.request_no = r.request_no
 group by g.group_date, g.group_no, g.side, g.total_amount, g.created_by, g.created_at;

comment on table group_orders is '그룹 공동 매수 (한 바스켓을 그룹 법인 계좌로 주문 전에 나눔, 계좌마다 바스켓 요청, 수정·삭제 불가)';
comment on column group_orders.group_date is '그룹 주문일';
comment on column group_orders.group_no is '그룹 주문 번호 (그룹 주문일마다 1부터)';
comment on column group_orders.side is '매매구분';
comment on column group_orders.total_amount is '총 주문금액';
comment on column group_orders.created_by is '작성자';
comment on column group_orders.created_at is '작성 시각';
comment on table group_order_requests is '그룹 주문의 계좌별 요청 (계좌마다 바스켓 요청 한 건, 모두 승인돼야 보냄, 수정·삭제 불가)';
comment on column group_order_requests.trade_date is '주문일';
comment on column group_order_requests.request_no is '요청 번호';
comment on column group_order_requests.group_date is '그룹 주문일';
comment on column group_order_requests.group_no is '그룹 주문 번호';
comment on column group_order_requests.account_id is '계좌 ID';
comment on column group_order_requests.amount is '계좌 금액';
comment on view group_orders_v is '그룹 주문의 지금 상태 (승인 대기·전송 가능·전송·막힘)';
comment on column group_orders_v.group_date is '그룹 주문일';
comment on column group_orders_v.group_no is '그룹 주문 번호';
comment on column group_orders_v.side is '매매구분';
comment on column group_orders_v.total_amount is '총 주문금액';
comment on column group_orders_v.created_by is '작성자';
comment on column group_orders_v.created_at is '작성 시각';
comment on column group_orders_v.requests is '계좌 수';
comment on column group_orders_v.approved is '승인 계좌 수';
comment on column group_orders_v.status is '그룹 상태';
comment on table unallocated_executions is '미배분 체결 (배분 계좌에서 결재 요청 없이 낸 주문의 체결, 승인 권한자가 장부를 지정할 때까지 마감이 막힘, 수정·삭제 불가)';
comment on column unallocated_executions.event_seq is '원장 이벤트 순번';
comment on column unallocated_executions.account_id is '계좌 ID';
comment on column unallocated_executions.exec_id is '체결 ID';
comment on column unallocated_executions.trade_date is '체결일';
comment on column unallocated_executions.symbol is '종목코드';
comment on column unallocated_executions.side is '매매구분';
comment on column unallocated_executions.qty is '체결 수량';
comment on column unallocated_executions.created_at is '기록 시각';

-- 배분 비율표 (R-120): 비율표의 장부는 비율표 계좌의 장부, 비율 합계는 100(트랜잭션 끝에 확인), 이벤트의 비율표는 그 계좌 것.
create or replace function ministp_ratio_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from allocation_ratios r
                    where r.ratio_id = new.ratio_id and r.account_id = ministp_book_account(new.book_id)) then
        raise exception 'allocation ratio %: book % is not a book of the ratio''s account', new.ratio_id, new.book_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_ratio_total() returns trigger language plpgsql as $$
declare total numeric;
begin
    select sum(pct) into total from allocation_ratio_books where ratio_id = new.ratio_id;
    if total <> 100 then
        raise exception 'allocation ratio %: percentages add up to %, not 100', new.ratio_id, total
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

create or replace function ministp_ratio_event() returns trigger language plpgsql as $$
begin
    if new.ratio_id is not null and not exists (select 1 from allocation_ratios r
                                                 where r.ratio_id = new.ratio_id and r.account_id = new.account_id) then
        raise exception 'allocation ratio % is not a ratio of account %', new.ratio_id, new.account_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_ratio_books_book') then
        create trigger allocation_ratio_books_book before insert on allocation_ratio_books
            for each row execute function ministp_ratio_book();
        create constraint trigger allocation_ratio_books_total after insert on allocation_ratio_books
            deferrable initially deferred for each row execute function ministp_ratio_total();
        create trigger allocation_ratio_events_ratio before insert on allocation_ratio_events
            for each row execute function ministp_ratio_event();
    end if;
end $$;

-- 비율표의 지금 상태: 구성(장부명 비율), 사용 중(중지 이벤트 없음), 계좌 기본(그 계좌의 마지막 DEFAULT·NO_DEFAULT가 이 비율표).
create or replace view allocation_ratios_v as
select r.ratio_id, r.account_id, r.name,
       (select string_agg(b.name || ' ' || to_char(x.pct, 'FM990.99') || '%', ' · ' order by x.pct desc, x.book_id)
          from allocation_ratio_books x join ledger_books b using (book_id) where x.ratio_id = r.ratio_id) as books,
       not exists (select 1 from allocation_ratio_events e where e.ratio_id = r.ratio_id and e.event = 'STOP') as in_use,
       coalesce((select e.ratio_id = r.ratio_id from allocation_ratio_events e
                  where e.account_id = r.account_id and e.event in ('DEFAULT', 'NO_DEFAULT')
                  order by e.id desc limit 1), false)
         and not exists (select 1 from allocation_ratio_events e where e.ratio_id = r.ratio_id and e.event = 'STOP') as is_default,
       r.created_by, r.created_at
  from allocation_ratios r;

comment on table allocation_ratios is '배분 비율표 (계좌마다 여러 개, 장부를 정하지 않은 매수 줄을 기본 비율표로 나눔, 수정·삭제 불가)';
comment on column allocation_ratios.ratio_id is '비율표 ID (P와 숫자 4자리)';
comment on column allocation_ratios.account_id is '계좌 ID';
comment on column allocation_ratios.name is '비율표명';
comment on column allocation_ratios.created_by is '만든 사람';
comment on column allocation_ratios.created_at is '기록 시각';
comment on table allocation_ratio_books is '배분 비율표의 장부별 비율 (합계 100%, 수정·삭제 불가)';
comment on column allocation_ratio_books.ratio_id is '비율표 ID';
comment on column allocation_ratio_books.book_id is '장부 ID';
comment on column allocation_ratio_books.pct is '비율 (%)';
comment on table allocation_ratio_events is '배분 비율표 이력 (기본으로 정함·기본 없앰·사용 중지, 수정·삭제 불가)';
comment on column allocation_ratio_events.id is '이력 순번';
comment on column allocation_ratio_events.account_id is '계좌 ID';
comment on column allocation_ratio_events.ratio_id is '비율표 ID (기본 없앰이면 비움)';
comment on column allocation_ratio_events.event is '비율표 이벤트 (DEFAULT 기본으로 / NO_DEFAULT 기본 없앰 / STOP 사용 중지)';
comment on column allocation_ratio_events.actor is '한 사람';
comment on column allocation_ratio_events.at is '기록 시각';
comment on column order_request_allocations.ratio_id is '근거 비율표 ID (비율표로 나눈 줄이면)';
comment on view allocation_ratios_v is '배분 비율표의 지금 상태 (구성, 사용 여부, 계좌 기본 여부)';
comment on column allocation_ratios_v.ratio_id is '비율표 ID';
comment on column allocation_ratios_v.account_id is '계좌 ID';
comment on column allocation_ratios_v.name is '비율표명';
comment on column allocation_ratios_v.books is '구성 (장부명 비율)';
comment on column allocation_ratios_v.in_use is '사용 여부';
comment on column allocation_ratios_v.is_default is '기본 비율표 여부';
comment on column allocation_ratios_v.created_by is '만든 사람';
comment on column allocation_ratios_v.created_at is '기록 시각';


-- 기본 장부가 아닌 장부와 배분 비율표는 배분 여부가 Y인 계좌에만 (계좌 마스터에서 정함). 장부 매핑은 ministp_book_map이 확인.
create or replace function ministp_account_uses_books(acct text) returns boolean language sql stable as $$
    select coalesce((select uses_books from account_allocation_history where account_id = acct order by id desc limit 1), false)
$$;

create or replace function ministp_allocation_on() returns trigger language plpgsql as $$
begin
    if TG_TABLE_NAME = 'ledger_books' then
        if new.is_default or new.account_id is null then
            return new;
        end if;
    end if;
    if not ministp_account_uses_books(new.account_id) then
        raise exception 'account % does not use books (배분 여부 N): % refused', new.account_id, TG_TABLE_NAME
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'ledger_books_allocation_on') then
        create trigger ledger_books_allocation_on before insert on ledger_books
            for each row execute function ministp_allocation_on();
        create trigger allocation_ratios_allocation_on before insert on allocation_ratios
            for each row execute function ministp_allocation_on();
    end if;
end $$;

-- v2.33 법인·계좌·장부 매핑 (R-125).
-- 장부가 지금 매핑된 계좌 (없으면 null): 장부마다 마지막 매핑 행.
create or replace function ministp_book_account(book text) returns text language sql stable as $$
    select case when m.mapped then m.account_id end
      from account_book_maps m where m.book_id = book order by m.id desc limit 1
$$;

-- 계좌에 거래가 있는지: 원장 이벤트, 주문 요청, 주문 가운데 하나라도.
create or replace function ministp_account_traded(acct text) returns boolean language sql stable as $$
    select exists (select 1 from ledger_events where account_id = acct)
        or exists (select 1 from order_requests where account_id = acct)
        or exists (select 1 from oms_orders where account_id = acct)
$$;

-- 계좌는 법인 칸만, 거래 전에만 바뀐다. 다른 칸 수정과 삭제는 금지.
create or replace function ministp_guard_trading_accounts() returns trigger language plpgsql as $$
begin
    if tg_op = 'UPDATE'
       and (new.account_id, new.alias, new.broker, new.env, new.account_type, new.credential_ref, new.opened_on,
            new.created_at) is not distinct from (old.account_id, old.alias, old.broker, old.env, old.account_type,
                                                  old.credential_ref, old.opened_on, old.created_at) then
        if new.company_id is distinct from old.company_id and ministp_account_traded(old.account_id) then
            raise exception 'account %: the company cannot change after the first trade', old.account_id
                using errcode = 'check_violation';
        end if;
        return new;
    end if;
    raise exception 'trading_accounts: % is not allowed (only the company of an account without trades changes)',
        lower(tg_op) using errcode = 'insufficient_privilege';
end $$;

-- 법인이 없는 계좌는 주문을 받지 않는다.
create or replace function ministp_account_has_company() returns trigger language plpgsql as $$
begin
    if (select company_id from trading_accounts where account_id = new.account_id) is null then
        raise exception 'account % belongs to no company: % refused', new.account_id, tg_table_name
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 장부 매핑: 매핑은 매핑 안 된 장부를 같은 법인 계좌에(기본 장부는 처음 계좌에만, 계좌마다 하나; 다른 장부는 배분 여부 Y
-- 계좌에만), 해제는 그 계좌에 매핑된 장부를 거래 기록과 사용 중인 비율표가 없을 때만(기본 장부는 계좌 법인이 바뀔 때만).
create or replace function ministp_book_map() returns trigger language plpgsql as $$
declare
    b ledger_books%rowtype;
    cur text := ministp_book_account(new.book_id);
    co text := (select company_id from trading_accounts where account_id = new.account_id);
begin
    select * into b from ledger_books where book_id = new.book_id;
    if new.mapped then
        if cur is not null then
            raise exception 'book % is already mapped to account %', new.book_id, cur using errcode = 'check_violation';
        end if;
        if co is distinct from b.company_id then
            raise exception 'book %: account % does not belong to company %', new.book_id, new.account_id, b.company_id
                using errcode = 'check_violation';
        end if;
        if b.is_default then
            if b.account_id <> new.account_id then
                raise exception 'default book % belongs to account %', new.book_id, b.account_id
                    using errcode = 'check_violation';
            end if;
            if exists (select 1 from ledger_books d where d.is_default and d.account_id = new.account_id
                          and ministp_book_account(d.book_id) = new.account_id) then
                raise exception 'account % already has a default book', new.account_id using errcode = 'check_violation';
            end if;
        elsif not ministp_account_uses_books(new.account_id) then
            raise exception 'account % does not use books (배분 여부 N): mapping % refused', new.account_id, new.book_id
                using errcode = 'check_violation';
        end if;
    else
        if cur is distinct from new.account_id then
            raise exception 'book % is not mapped to account %', new.book_id, new.account_id
                using errcode = 'check_violation';
        end if;
        if b.is_default and co is not distinct from b.company_id then
            raise exception 'default book % stays with account % while it belongs to %', new.book_id, new.account_id, co
                using errcode = 'check_violation';
        end if;
        if exists (select 1 from order_request_allocations a join order_requests q using (trade_date, request_no)
                    where a.book_id = new.book_id and q.account_id = new.account_id)
           or exists (select 1 from execution_allocations x where x.book_id = new.book_id and x.account_id = new.account_id)
           or exists (select 1 from allocation_fixes f where f.account_id = new.account_id
                         and new.book_id in (f.from_book, f.to_book))
           or exists (select 1 from cash_allocations c where c.book_id = new.book_id and c.account_id = new.account_id)
           or exists (select 1 from book_journal_entries j where j.book_id = new.book_id and j.account_id = new.account_id)
           or exists (select 1 from book_cash_move_requests r where r.account_id = new.account_id
                         and new.book_id in (r.from_book, r.to_book)) then
            raise exception 'book % has allocations in account %: it stays mapped', new.book_id, new.account_id
                using errcode = 'check_violation';
        end if;
        if exists (select 1 from allocation_ratio_books x join allocation_ratios r using (ratio_id)
                    where x.book_id = new.book_id and r.account_id = new.account_id
                      and not exists (select 1 from allocation_ratio_events e where e.ratio_id = r.ratio_id and e.event = 'STOP')) then
            raise exception 'book % is in a ratio of account % still in use', new.book_id, new.account_id
                using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

do $$
begin
    drop trigger if exists trading_accounts_append_only on trading_accounts;
    if not exists (select 1 from pg_trigger where tgname = 'trading_accounts_guard') then
        create trigger trading_accounts_guard before update or delete on trading_accounts
            for each row execute function ministp_guard_trading_accounts();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'trading_accounts_no_truncate') then
        create trigger trading_accounts_no_truncate before truncate on trading_accounts
            for each statement execute function ministp_forbid_change();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'account_book_maps_check') then
        create trigger account_book_maps_check before insert on account_book_maps
            for each row execute function ministp_book_map();
        create trigger order_requests_account_company before insert on order_requests
            for each row execute function ministp_account_has_company();
        create trigger oms_orders_account_company before insert on oms_orders
            for each row execute function ministp_account_has_company();
    end if;
end $$;


comment on table account_company_history is '계좌 법인 매핑 이력 (마지막 행이 지금 법인, 거래 전까지만 바뀜, 수정·삭제 불가)';
comment on column account_company_history.id is '이력 순번';
comment on column account_company_history.account_id is '계좌 ID';
comment on column account_company_history.company_id is '법인 ID (비면 법인에서 뺌)';
comment on column account_company_history.reason is '사유';
comment on column account_company_history.actor is '한 사람';
comment on column account_company_history.at is '기록 시각';
comment on table account_book_maps is '장부 계좌 매핑 이력 (장부마다 마지막 행이 지금 상태, 한 번에 계좌 하나, 수정·삭제 불가)';
comment on column account_book_maps.id is '이력 순번';
comment on column account_book_maps.account_id is '계좌 ID';
comment on column account_book_maps.book_id is '장부 ID';
comment on column account_book_maps.mapped is '매핑 여부 (거짓이면 매핑 해제)';
comment on column account_book_maps.reason is '사유';
comment on column account_book_maps.actor is '한 사람';
comment on column account_book_maps.at is '기록 시각';
comment on view ledger_books_v is '장부와 지금 매핑된 계좌 (매핑 안 됐으면 계좌 비움)';
comment on column ledger_books_v.book_id is '장부 ID';
comment on column ledger_books_v.company_id is '법인 ID';
comment on column ledger_books_v.account_id is '매핑 계좌 ID';
comment on column ledger_books_v.purpose is '보유 목적';
comment on column ledger_books_v.fund_source is '자금 출처·사업부';
comment on column ledger_books_v.name is '장부명';
comment on column ledger_books_v.is_default is '기본 장부 여부';
comment on column ledger_books_v.opened_on is '개설일';
comment on column ledger_books_v.created_by is '만든 사람';
comment on column ledger_books_v.created_at is '기록 시각';
comment on column ledger_books_v.map_by is '마지막 매핑 변경한 사람';
comment on column ledger_books_v.map_at is '마지막 매핑 변경 시각';

-- 계좌별 지금 배분 여부 (행이 없으면 N).
create or replace view account_allocation_v as
select a.account_id, ministp_account_uses_books(a.account_id) as uses_books,
       h.at as changed_at, h.reason, h.actor
  from trading_accounts a
  left join lateral (select at, reason, actor from account_allocation_history x
                      where x.account_id = a.account_id order by id desc limit 1) h on true;

comment on table account_allocation_history is '계좌 배분 여부 이력 (Y면 장부를 더하고 비율표를 둠, 행이 없으면 N, 수정·삭제 불가)';
comment on column account_allocation_history.id is '이력 순번';
comment on column account_allocation_history.account_id is '계좌 ID';
comment on column account_allocation_history.uses_books is '장부 배분 여부';
comment on column account_allocation_history.reason is '사유';
comment on column account_allocation_history.actor is '바꾼 사람';
comment on column account_allocation_history.at is '기록 시각';
comment on view account_allocation_v is '계좌별 지금 배분 여부';
comment on column account_allocation_v.account_id is '계좌 ID';
comment on column account_allocation_v.uses_books is '장부 배분 여부';
comment on column account_allocation_v.changed_at is '마지막 변경 시각';
comment on column account_allocation_v.reason is '마지막 변경 사유';
comment on column account_allocation_v.actor is '바꾼 사람';

-- 한 벌의 목표 합계는 100 (트랜잭션 끝에 확인).
create or replace function ministp_target_total() returns trigger language plpgsql as $$
declare total numeric;
begin
    select sum(target_pct) into total from allocation_targets where set_id = new.set_id;
    if total <> 100 then
        raise exception 'allocation target set %: targets add up to %, not 100', new.set_id, total
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_targets_total') then
        create constraint trigger allocation_targets_total after insert on allocation_targets
            deferrable initially deferred for each row execute function ministp_target_total();
    end if;
end $$;

comment on table instrument_asset_classes is '종목별 자산군 이력 (적용 시작일, 정하지 않은 주권은 국내주식, 수정·삭제 불가)';
comment on column instrument_asset_classes.id is '이력 순번';
comment on column instrument_asset_classes.symbol is '종목코드';
comment on column instrument_asset_classes.class_code is '자산군 (공통코드 ASSET_CLASS)';
comment on column instrument_asset_classes.subclass_code is '상세분류 (공통코드 ASSET_SUBCLASS, 자산군 코드로 시작)';
comment on column instrument_asset_classes.effective_from is '적용 시작일';
comment on column instrument_asset_classes.reason is '사유';
comment on column instrument_asset_classes.set_by is '정한 사람';
comment on column instrument_asset_classes.created_at is '기록 시각';
comment on table allocation_target_sets is '목표 자산배분 (투자 지침마다 적용 시작일이 있는 한 벌, 수정·삭제 불가)';
comment on column allocation_target_sets.set_id is '목표 번호';
comment on column allocation_target_sets.guide_id is '지침 ID';
comment on column allocation_target_sets.effective_from is '적용 시작일';
comment on column allocation_target_sets.reason is '사유';
comment on column allocation_target_sets.set_by is '정한 사람';
comment on column allocation_target_sets.created_at is '기록 시각';
comment on table allocation_targets is '자산군별 목표 (목표·하한·상한 %, 목표 합계 100, 수정·삭제 불가)';
comment on column allocation_targets.set_id is '목표 번호';
comment on column allocation_targets.class_code is '자산군';
comment on column allocation_targets.target_pct is '목표 (%)';
comment on column allocation_targets.lower_pct is '하한 (%)';
comment on column allocation_targets.upper_pct is '상한 (%)';
comment on column allocation_targets.over_buy is '상한 초과 매수 (NONE 그대로 / WARN 경고 / BLOCK 막음)';
comment on column allocation_targets.rep_symbol is '대표 종목 (리밸런싱 주문안에 쓰는 종목)';
comment on table strategies is '전략 (계좌 하나에 딸림, 전략 ID는 T + 순번 3자리, 수정·삭제 불가)';
comment on column strategies.strategy_id is '전략 ID';
comment on column strategies.account_id is '계좌 ID';
comment on column strategies.name is '전략명';
comment on column strategies.created_by is '만든 사람';
comment on column strategies.created_at is '만든 시각';
comment on table strategy_versions is '전략 버전 (원문·명세·명세 해시, 1부터 빈칸 없이, 수정·삭제 불가)';
comment on column strategy_versions.strategy_id is '전략 ID';
comment on column strategy_versions.version is '버전';
comment on column strategy_versions.kind is '전략 종류 (MAX_WEIGHT 최대 편입 / TARGET_WEIGHTS 목표 비중 / PAIR_SWITCH 페어 전환)';
comment on column strategy_versions.source_text is '원문 (운용역 문장)';
comment on column strategy_versions.spec is '명세 (검증한 규칙, JSON)';
comment on column strategy_versions.spec_hash is '명세 해시 (SHA-256)';
comment on column strategy_versions.note is '바뀐 점';
comment on column strategy_versions.written_by is '작성자';
comment on column strategy_versions.written_at is '작성 시각';
comment on table strategy_events is '전략 승인 이력 (승인 요청·승인·반려·중지, 마지막 행이 버전 상태, 수정·삭제 불가)';
comment on column strategy_events.id is '이력 번호';
comment on column strategy_events.strategy_id is '전략 ID';
comment on column strategy_events.version is '버전';
comment on column strategy_events.action is '처리 (REQUEST 승인 요청 / APPROVE 승인 / REJECT 반려 / STOP 중지)';
comment on column strategy_events.reason is '사유';
comment on column strategy_events.acted_by is '처리자';
comment on column strategy_events.acted_at is '처리 시각';
comment on table strategy_orders is '전략 주문 (결재 요청 한 건의 전략 버전·명세 해시·입력, 수정·삭제 불가)';
comment on column strategy_orders.trade_date is '주문일';
comment on column strategy_orders.request_no is '요청 번호';
comment on column strategy_orders.strategy_id is '전략 ID';
comment on column strategy_orders.version is '버전';
comment on column strategy_orders.spec_hash is '명세 해시';
comment on column strategy_orders.signal_date is '신호일';
comment on column strategy_orders.inputs is '근거 (가격·보유·총자산·한도·계산)';
comment on column strategy_orders.created_at is '기록 시각';
comment on table ai_jobs is 'AI 작업 (사람이 맡긴 일, 날마다 번호, 수정·삭제 불가)';
comment on column ai_jobs.job_date is '요청일';
comment on column ai_jobs.job_no is 'LLM 요청번호';
comment on column ai_jobs.kind is '작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청 / DEV 개발 해석 / QUICK 간편 질문)';
comment on column ai_jobs.screen_id is '출발 화면';
comment on column ai_jobs.account_id is '계좌 ID';
comment on column ai_jobs.strategy_id is '전략 ID';
comment on column ai_jobs.prompt is '요청 (원문·질문)';
comment on column ai_jobs.parent_date is '앞 작업 요청일';
comment on column ai_jobs.parent_no is '앞 LLM 요청번호';
comment on column ai_jobs.requested_by is '요청자';
comment on column ai_jobs.requested_at is '요청 시각';
comment on table ai_job_events is 'AI 작업 이력 (시작·완료·질문·실패·취소, 마지막 행이 상태, 수정·삭제 불가)';
comment on column ai_job_events.id is '이력 번호';
comment on column ai_job_events.job_date is '요청일';
comment on column ai_job_events.job_no is 'LLM 요청번호';
comment on column ai_job_events.status is '상태 (RUNNING 처리 중 / DONE 완료 / QUESTION 질문 / FAILED 실패 / CANCELED 취소)';
comment on column ai_job_events.message is '메시지';
comment on column ai_job_events.result is '결과 (답·명세 초안·주문안·질문, JSON)';
comment on column ai_job_events.acted_by is '처리자';
comment on column ai_job_events.acted_at is '처리 시각';
comment on table ai_calls is 'AI 호출 기록 (모델·도구·밖으로 나간 내용·토큰·비용, 수정·삭제 불가)';
comment on column ai_calls.id is '호출 번호';
comment on column ai_calls.job_date is '요청일';
comment on column ai_calls.job_no is 'LLM 요청번호';
comment on column ai_calls.model is '모델';
comment on column ai_calls.prompt_name is '프롬프트';
comment on column ai_calls.effort is '노력 수준';
comment on column ai_calls.rounds is '왕복 수';
comment on column ai_calls.tools is '도구 호출 (차례대로)';
comment on column ai_calls.sent is '반출 내용 (마스킹 뒤, JSON)';
comment on column ai_calls.masked is '마스킹 항목 수';
comment on column ai_calls.input_tokens is '입력 토큰';
comment on column ai_calls.output_tokens is '출력 토큰';
comment on column ai_calls.cache_read_tokens is '캐시 읽기 토큰';
comment on column ai_calls.cost_usd is '비용 (USD)';
comment on column ai_calls.cost_won is '비용 (원, 추정 환율)';
comment on column ai_calls.elapsed_ms is '걸린 시간 (ms)';
comment on column ai_calls.outcome is '결과 (OK 완료 / ERROR 오류 / REFUSED 모델 거절 / BLOCKED 통제로 막음)';
comment on column ai_calls.error is '오류';
comment on column ai_calls.worker_id is '작업자';
comment on column ai_calls.called_at is '호출 시각';
comment on table mcp_calls is 'MCP 도구 호출 기록 (부른 사람·계좌·도구·밖으로 나간 결과, 수정·삭제 불가)';
comment on column mcp_calls.id is '호출 번호';
comment on column mcp_calls.session_id is 'MCP 세션';
comment on column mcp_calls.client is '클라이언트';
comment on column mcp_calls.called_by is '부른 사람';
comment on column mcp_calls.account_id is '계좌 ID';
comment on column mcp_calls.tool is '도구';
comment on column mcp_calls.args is '입력 (JSON)';
comment on column mcp_calls.rows_out is '내보낸 행 수';
comment on column mcp_calls.masked is '마스킹 항목 수';
comment on column mcp_calls.sent is '반출 내용 (마스킹 뒤)';
comment on column mcp_calls.elapsed_ms is '걸린 시간 (ms)';
comment on column mcp_calls.outcome is '결과 (OK 정상 / ERROR 오류 / BLOCKED 통제로 막음)';
comment on column mcp_calls.error is '오류';
comment on column mcp_calls.called_at is '호출 시각';
comment on table ai_job_reviews is 'AI 의견 검토 (채택·보류·기각, 마지막 행이 판단, 수정·삭제 불가)';
comment on column ai_job_reviews.id is '검토 번호';
comment on column ai_job_reviews.job_date is '요청일';
comment on column ai_job_reviews.job_no is 'LLM 요청번호';
comment on column ai_job_reviews.verdict is '판단 (ADOPT 채택 / HOLD 보류 / DISMISS 기각)';
comment on column ai_job_reviews.note is '메모';
comment on column ai_job_reviews.reviewed_by is '검토자';
comment on column ai_job_reviews.reviewed_at is '검토 시각';
comment on table ai_company_settings is '법인별 AI 설정 이력 (마지막 행이 지금 값, 수정·삭제 불가)';
comment on column ai_company_settings.id is '이력 번호';
comment on column ai_company_settings.company_id is '법인 ID';
comment on column ai_company_settings.ai_enabled is 'AI 사용';
comment on column ai_company_settings.external_llm is '외부 LLM 반출';
comment on column ai_company_settings.mask_accounts is '계좌번호 가림';
comment on column ai_company_settings.mask_names is '이름 가림';
comment on column ai_company_settings.attach_files is '첨부 파일 반출';
comment on column ai_company_settings.mandates_allowed is '자동 실행 위임 허용';
comment on column ai_company_settings.reason is '사유';
comment on column ai_company_settings.set_by is '바꾼 사람';
comment on column ai_company_settings.set_at is '바꾼 시각';
comment on table ai_kill_switch is 'AI 킬 스위치 이력 (마지막 행이 지금 값, 켜지면 모든 AI 작업·위임 멈춤, 수정·삭제 불가)';
comment on column ai_kill_switch.id is '이력 번호';
comment on column ai_kill_switch.active is '켬';
comment on column ai_kill_switch.reason is '사유';
comment on column ai_kill_switch.set_by is '바꾼 사람';
comment on column ai_kill_switch.set_at is '바꾼 시각';
comment on table ai_model_settings is 'AI 작업 종류별 모델 이력 (종류마다 마지막 행, 수정·삭제 불가)';
comment on column ai_model_settings.id is '이력 번호';
comment on column ai_model_settings.job_kind is '작업 종류';
comment on column ai_model_settings.model is '모델';
comment on column ai_model_settings.effort is '노력 수준';
comment on column ai_model_settings.max_tokens is '최대 출력 토큰';
comment on column ai_model_settings.reason is '사유';
comment on column ai_model_settings.set_by is '바꾼 사람';
comment on column ai_model_settings.set_at is '바꾼 시각';
comment on table ai_limits is 'AI 하루 한도 이력 (범위마다 마지막 행, 빈 값은 한도 없음, 수정·삭제 불가)';
comment on column ai_limits.id is '이력 번호';
comment on column ai_limits.scope is '범위 (ALL 전체 / COMPANY 법인 / USER 사용자 / KIND 작업 종류)';
comment on column ai_limits.scope_key is '범위 키';
comment on column ai_limits.daily_calls is '하루 호출 수';
comment on column ai_limits.daily_cost_won is '하루 비용 (원)';
comment on column ai_limits.reason is '사유';
comment on column ai_limits.set_by is '바꾼 사람';
comment on column ai_limits.set_at is '바꾼 시각';
comment on table ai_worker_events is 'AI 작업자 기록 (시작·살아 있음·멈춤, 수정·삭제 불가)';
comment on column ai_worker_events.id is '기록 번호';
comment on column ai_worker_events.worker_id is '작업자';
comment on column ai_worker_events.host is 'PC';
comment on column ai_worker_events.event is '기록 (START 시작 / BEAT 살아 있음 / STOP 멈춤)';
comment on column ai_worker_events.note is '메모';
comment on column ai_worker_events.at is '시각';
comment on table block_requests is '블록 요청서 (명세에 없는 블록, K + 순번, 수정·삭제 불가)';
comment on column block_requests.request_id is '요청서 ID';
comment on column block_requests.block_code is '블록';
comment on column block_requests.block_kind is '블록 종류 (SOURCE 출처 / METRIC 지표 / CONDITION 조건 / ACTION 동작 / TIMING 실행 시점)';
comment on column block_requests.summary is '내용';
comment on column block_requests.created_by is '만든 사람';
comment on column block_requests.created_at is '만든 시각';
comment on table block_request_links is '블록을 기다리는 전략 (원문에서 그 블록이 필요한 문장, 수정·삭제 불가)';
comment on column block_request_links.id is '번호';
comment on column block_request_links.request_id is '요청서 ID';
comment on column block_request_links.strategy_id is '전략 ID';
comment on column block_request_links.job_date is '요청일';
comment on column block_request_links.job_no is 'LLM 요청번호';
comment on column block_request_links.quote is '원문에서';
comment on column block_request_links.linked_by is '연결한 사람';
comment on column block_request_links.linked_at is '연결 시각';
comment on table block_request_events is '블록 요청서 처리 이력 (마지막 행이 상태, 수정·삭제 불가)';
comment on column block_request_events.id is '이력 번호';
comment on column block_request_events.request_id is '요청서 ID';
comment on column block_request_events.status is '상태 (REVIEW 검토 / NEED_DATA 데이터 출처 결정 필요 / OUT_OF_SCOPE 범위 밖 / BUILDING 개발 중 / DONE 배포)';
comment on column block_request_events.note is '메모';
comment on column block_request_events.acted_by is '처리자';
comment on column block_request_events.acted_at is '처리 시각';
comment on table strategy_mandates is '자동 실행 위임 (전략 버전 하나, 하루 금액·건수 한도, 기간, M + 순번, 수정·삭제 불가)';
comment on column strategy_mandates.mandate_id is '위임 ID';
comment on column strategy_mandates.strategy_id is '전략 ID';
comment on column strategy_mandates.version is '버전';
comment on column strategy_mandates.account_id is '계좌 ID';
comment on column strategy_mandates.daily_value is '하루 주문금액 한도';
comment on column strategy_mandates.daily_orders is '하루 주문 줄 한도';
comment on column strategy_mandates.valid_from is '시작일';
comment on column strategy_mandates.valid_to is '종료일';
comment on column strategy_mandates.note is '메모';
comment on column strategy_mandates.requested_by is '요청자';
comment on column strategy_mandates.requested_at is '요청 시각';
comment on table strategy_mandate_events is '위임 승인 이력 (승인·반려·해제, 마지막 행, 수정·삭제 불가)';
comment on column strategy_mandate_events.id is '이력 번호';
comment on column strategy_mandate_events.mandate_id is '위임 ID';
comment on column strategy_mandate_events.action is '처리 (APPROVE 승인 / REJECT 반려 / REVOKE 해제)';
comment on column strategy_mandate_events.reason is '사유';
comment on column strategy_mandate_events.acted_by is '처리자';
comment on column strategy_mandate_events.acted_at is '처리 시각';
comment on table mandate_orders is '위임 주문 (위임으로 결재까지 간 요청, 수정·삭제 불가)';
comment on column mandate_orders.trade_date is '주문일';
comment on column mandate_orders.request_no is '요청 번호';
comment on column mandate_orders.mandate_id is '위임 ID';
comment on column mandate_orders.amount is '금액 (신호 종가 기준)';
comment on column mandate_orders.approved_by is '위임 승인자';
comment on column mandate_orders.created_at is '기록 시각';
comment on table mandate_confirmations is '위임 주문 사후 확인 (사람이 다음 영업일에 확인, 수정·삭제 불가)';
comment on column mandate_confirmations.trade_date is '주문일';
comment on column mandate_confirmations.request_no is '요청 번호';
comment on column mandate_confirmations.note is '메모';
comment on column mandate_confirmations.confirmed_by is '확인자';
comment on column mandate_confirmations.confirmed_at is '확인 시각';
comment on table strategy_backtests is '전략 실험 (버전 명세를 남은 종가로 돌린 결과, L + 순번, 수정·삭제 불가)';
comment on column strategy_backtests.run_id is '실험 ID';
comment on column strategy_backtests.strategy_id is '전략 ID';
comment on column strategy_backtests.version is '버전';
comment on column strategy_backtests.spec_hash is '명세 해시';
comment on column strategy_backtests.date_from is '시작일';
comment on column strategy_backtests.date_to is '종료일';
comment on column strategy_backtests.capital is '시작 금액';
comment on column strategy_backtests.result is '결과 (지표·일별 순자산·거래, JSON)';
comment on column strategy_backtests.run_by is '실행자';
comment on column strategy_backtests.run_at is '실행 시각';

comment on table allocation_symbol_targets is '종목 목표 (목표 한 벌 안에서 자산군 안 종목 비중 %, 자산군마다 합계 100, 수정·삭제 불가)';
comment on column allocation_symbol_targets.set_id is '목표 번호';
comment on column allocation_symbol_targets.class_code is '자산군';
comment on column allocation_symbol_targets.symbol is '종목코드';
comment on column allocation_symbol_targets.weight_pct is '자산군 안 비중 (%)';
comment on table rebalance_schedules is '정기 리밸런싱 일정 (계좌마다 적용 시작일이 있는 이력, 수정·삭제 불가)';
comment on column rebalance_schedules.schedule_id is '일정 번호';
comment on column rebalance_schedules.account_id is '계좌 ID';
comment on column rebalance_schedules.frequency is '주기 (OFF 끔 / MONTH_END 월말 / QUARTER_END 분기말 / HALF_END 반기말 / YEAR_END 연말 / MONTH_DAY 매월 N일)';
comment on column rebalance_schedules.month_day is '매월 날짜 (매월 N일만)';
comment on column rebalance_schedules.scope is '대상 (OUT_OF_RANGE 범위 밖만 / ALL 전부)';
comment on column rebalance_schedules.effective_from is '적용 시작일';
comment on column rebalance_schedules.reason is '사유';
comment on column rebalance_schedules.set_by is '정한 사람';
comment on column rebalance_schedules.created_at is '기록 시각';
comment on table rebalance_runs is '리밸런싱 실행 (정기·수동 한 번의 결과와 근거, 수정·삭제 불가)';
comment on column rebalance_runs.run_id is '실행 번호';
comment on column rebalance_runs.account_id is '계좌 ID';
comment on column rebalance_runs.base_date is '기준일';
comment on column rebalance_runs.kind is '구분 (SCHEDULED 정기 / MANUAL 수동)';
comment on column rebalance_runs.schedule_id is '일정 번호';
comment on column rebalance_runs.scope is '대상';
comment on column rebalance_runs.status is '결과 (REQUESTED 결재 요청 / IN_RANGE 범위 안 / NO_LINES 낼 줄 없음 / FAILED 못 함)';
comment on column rebalance_runs.guide_id is '지침 ID';
comment on column rebalance_runs.target_set_id is '목표 번호';
comment on column rebalance_runs.total_assets is '총자산';
comment on column rebalance_runs.drift_pct is '괴리 (%p)';
comment on column rebalance_runs.trade_date is '주문일';
comment on column rebalance_runs.request_no is '요청 번호';
comment on column rebalance_runs.lines is '주문 줄 수';
comment on column rebalance_runs.note is '비고';
comment on column rebalance_runs.inputs is '근거 (비중·주문안, JSON)';
comment on column rebalance_runs.run_by is '실행자';
comment on column rebalance_runs.created_at is '기록 시각';
comment on table announcement_rules is '공지 규칙 (사람이 등록한 공지: 특정일이나 조건, 고치면 다음 판, 수정·삭제 불가)';
comment on column announcement_rules.rule_id is '공지 ID';
comment on column announcement_rules.version is '판';
comment on column announcement_rules.title is '제목';
comment on column announcement_rules.body is '내용';
comment on column announcement_rules.scope is '대상 (COMMON 공통 / ACCOUNT 계좌)';
comment on column announcement_rules.account_id is '계좌 ID (계좌 공지만)';
comment on column announcement_rules.method is '방식 (DATE 특정일 / RULE 조건)';
comment on column announcement_rules.on_date is '날짜 (특정일)';
comment on column announcement_rules.until_date is '끝 날짜 (기간 공지, 31일 안)';
comment on column announcement_rules.repeat is '반복 (NONE 없음 / MONTHLY 매월 / YEARLY 매년)';
comment on column announcement_rules.source is '원천 (조건 공지: 날을 내는 기록, 공통코드 ANNOUNCE_SOURCE)';
comment on column announcement_rules.filters is '거르기 조건 (종목·매매구분·금액 이상·보유 종목만·분기말 달만, 모두 맞아야)';
comment on column announcement_rules.shift_days is '앞당김·미룸 (영업일, 음수면 앞)';
comment on column announcement_rules.level is '중요도 (INFO 안내 / WARN 주의 / IMPORTANT 중요)';
comment on column announcement_rules.in_use is '사용 (삭제하면 사용 안 함 판)';
comment on column announcement_rules.set_by is '등록한 사람';
comment on column announcement_rules.created_at is '기록 시각';
comment on view announcement_rules_v is '공지 규칙 현재 (규칙마다 마지막 판)';
comment on column announcement_rules_v.rule_id is '공지 ID';
comment on column announcement_rules_v.version is '판';
comment on column announcement_rules_v.title is '제목';
comment on column announcement_rules_v.body is '내용';
comment on column announcement_rules_v.scope is '대상';
comment on column announcement_rules_v.account_id is '계좌 ID';
comment on column announcement_rules_v.method is '방식';
comment on column announcement_rules_v.on_date is '날짜';
comment on column announcement_rules_v.until_date is '끝 날짜';
comment on column announcement_rules_v.repeat is '반복';
comment on column announcement_rules_v.source is '원천';
comment on column announcement_rules_v.filters is '거르기 조건';
comment on column announcement_rules_v.shift_days is '앞당김·미룸 (영업일)';
comment on column announcement_rules_v.level is '중요도';
comment on column announcement_rules_v.in_use is '사용';
comment on column announcement_rules_v.set_by is '등록한 사람';
comment on column announcement_rules_v.created_at is '기록 시각';

-- 분개 모형·계정과목 관리 (ERD v2.46, R-153): 세목 계정, 계정 변경 이력, 모형 변경 이력과 사용자 모형.
-- 원장은 기본 계정·코드의 모형으로 분개하고, 분개 조회·ERP 전표가 이 표로 보여 줄 계정을 정한다.
create table if not exists accounts_chart_history (
    id         bigserial primary key,
    code       text not null references accounts_chart (code),
    name       text not null check (length(btrim(name)) between 1 and 40),
    in_use     boolean not null,
    reason     text not null check (length(btrim(reason)) > 0),
    set_by     text not null check (set_by <> ''),
    created_at timestamptz not null default now()
);
create index if not exists accounts_chart_history_code_idx on accounts_chart_history (code, id);

create or replace view accounts_chart_v as
select a.code, coalesce(h.name, a.name) as name, a.normal_side, coalesce(h.in_use, a.in_use) as in_use, a.parent_code,
       h.created_at as changed_at
  from accounts_chart a
  left join lateral (select x.name, x.in_use, x.created_at from accounts_chart_history x where x.code = a.code
                      order by x.id desc limit 1) h on true;

-- 세목은 기본 계정(상위가 없는 계정) 바로 아래 하나 층이고, 정상잔액 방향은 상위 계정과 같다.
create or replace function ministp_account_parent() returns trigger language plpgsql as $$
declare p record;
begin
    if new.parent_code is null then
        return new;
    end if;
    select parent_code, normal_side into p from accounts_chart where code = new.parent_code;
    if p.parent_code is not null or p.normal_side <> new.normal_side then
        raise exception 'accounts_chart %: a sub-account sits right under a base account and keeps its normal side',
            new.code using errcode = 'check_violation';
    end if;
    return new;
end $$;

create table if not exists journal_templates (
    code       text primary key check (code ~ '^JT-[1-9][0-3][0-9]{2}$'),
    base_code  text references journal_templates (code),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now(),
    check ((base_code is null) = (right(code, 2) < '51')),
    check (base_code is null or (left(base_code, 5) = left(code, 5) and right(base_code, 2) < '51'))
);

create table if not exists journal_template_versions (
    id             bigserial primary key,
    code           text not null references journal_templates (code),
    effective_from date not null,
    name           text not null check (length(btrim(name)) between 1 and 40),
    asset_type     text check (asset_type in ('STOCK', 'ETF', 'BOND', 'ETN', 'FUND', 'FUTURE', 'OPTION', 'ELS', 'ELW', 'GSTOCK', 'RP', 'NOTE', 'MMF', 'BILL', 'GOLD')),
    market         text check (market in ('KOSPI', 'KOSDAQ')),
    note           text not null default '',
    in_use         boolean not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists journal_template_versions_key_idx on journal_template_versions (code, effective_from, id);

create table if not exists journal_template_lines (
    version_id   bigint not null references journal_template_versions (id),
    seq          integer not null check (seq > 0),
    side         char(1) not null check (side in ('D', 'C')),
    base_account text references accounts_chart (code),
    account_code text references accounts_chart (code),
    amount       text not null,
    rule         text not null default '',
    primary key (version_id, seq),
    check ((base_account is null) = (account_code is null))
);

-- 모형 줄의 계정은 그 줄의 기본 계정이나 그 세목이다.
create or replace function ministp_template_line_account() returns trigger language plpgsql as $$
begin
    if new.account_code is distinct from new.base_account
       and not exists (select 1 from accounts_chart a where a.code = new.account_code and a.parent_code = new.base_account) then
        raise exception 'journal_template_lines %/%: account % is neither % nor one of its sub-accounts',
            new.version_id, new.seq, new.account_code, new.base_account using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'accounts_chart_parent') then
        create trigger accounts_chart_parent before insert on accounts_chart
            for each row execute function ministp_account_parent();
        create trigger journal_template_lines_account before insert on journal_template_lines
            for each row execute function ministp_template_line_account();
    end if;
    foreach t in array array['accounts_chart_history', 'journal_templates', 'journal_template_versions',
                             'journal_template_lines'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on column accounts_chart.parent_code is '상위 계정 (세목만, 기본 계정은 빈칸)';
comment on table accounts_chart_history is '계정과목 변경 이력 (계정명·사용 여부를 고칠 때마다 한 행, 마지막 행이 현재 값, 수정·삭제 불가)';
comment on column accounts_chart_history.id is '행 번호';
comment on column accounts_chart_history.code is '계정코드';
comment on column accounts_chart_history.name is '계정명';
comment on column accounts_chart_history.in_use is '사용 여부';
comment on column accounts_chart_history.reason is '사유';
comment on column accounts_chart_history.set_by is '바꾼 사람';
comment on column accounts_chart_history.created_at is '기록 시각';
comment on view accounts_chart_v is '계정과목 (현재 값: 변경 이력의 마지막 행)';
comment on column accounts_chart_v.code is '계정코드';
comment on column accounts_chart_v.name is '계정명';
comment on column accounts_chart_v.normal_side is '정상잔액 방향 (D 차변 / C 대변)';
comment on column accounts_chart_v.in_use is '사용 여부';
comment on column accounts_chart_v.parent_code is '상위 계정';
comment on column accounts_chart_v.changed_at is '마지막 변경 시각';
comment on table journal_templates is '관리하는 분개 모형 (기본 모형은 처음 고칠 때, 사용자 모형은 만들 때 한 행, 수정·삭제 불가)';
comment on column journal_templates.code is '모형 코드 (JT- + 이벤트 성격·보유 목적·순번, 사용자 모형은 순번 51~99)';
comment on column journal_templates.base_code is '바탕 기본 모형 (사용자 모형만)';
comment on column journal_templates.created_by is '만든 사람';
comment on column journal_templates.created_at is '기록 시각';
comment on table journal_template_versions is '분개 모형 이력 (적용시작일마다 이름·조건·참고·사용, 수정·삭제 불가)';
comment on column journal_template_versions.id is '버전 번호';
comment on column journal_template_versions.code is '모형 코드';
comment on column journal_template_versions.effective_from is '적용시작일';
comment on column journal_template_versions.name is '이벤트명';
comment on column journal_template_versions.asset_type is '자산 유형 조건 (빈칸은 전체)';
comment on column journal_template_versions.market is '시장 조건 (빈칸은 전체)';
comment on column journal_template_versions.note is '참고';
comment on column journal_template_versions.in_use is '사용 여부';
comment on column journal_template_versions.reason is '사유';
comment on column journal_template_versions.set_by is '바꾼 사람';
comment on column journal_template_versions.created_at is '기록 시각';
comment on table journal_template_lines is '분개 모형 버전의 줄 (차대·금액 산식은 기본 모형 그대로, 계정은 기본 계정이나 그 세목, 수정·삭제 불가)';
comment on column journal_template_lines.version_id is '버전 번호';
comment on column journal_template_lines.seq is '순번';
comment on column journal_template_lines.side is '차대 (D 차변 / C 대변)';
comment on column journal_template_lines.base_account is '기본 계정 (원장이 쓰는 계정, 빈칸은 원 전표를 따름)';
comment on column journal_template_lines.account_code is '보여 줄 계정 (기본 계정이나 그 세목)';
comment on column journal_template_lines.amount is '금액 산식';
comment on column journal_template_lines.rule is '업무 규칙';

-- 개발 요청 (ERD v2.51, R-158, 12/12 사용자 "현업 개발 요구 → IT 확인 → AI 해석 → 설계·개발 → 테스트 → 운영 배포"):
-- 회의·메일·협업 툴에 흩어지던 개발안과 판단 근거를 요청 한 건에 쌓는다. AI는 해석서까지만 쓰고(코드를 고치지 않음),
-- 단계는 사람이 넘긴다. 일곱 표 모두 수정·삭제 금지이고, 지금 상태는 단계 이력의 마지막 행이다.
create table if not exists dev_requests (
    request_no    integer primary key check (request_no between 1 and 9999),
    requested_on  date not null,
    requested_by  text not null check (requested_by <> ''),
    requested_at  timestamptz not null default now()
);

create table if not exists dev_request_texts (
    id          bigserial primary key,
    request_no  integer not null references dev_requests (request_no),
    version     integer not null check (version > 0),
    title       text not null check (length(btrim(title)) between 1 and 100),
    category    text not null check (category in ('POLICY', 'LEDGER', 'NEW_SCREEN', 'SCREEN', 'CONTROL', 'INTERFACE',
                                                  'OTHER')),
    body        text not null check (length(btrim(body)) between 1 and 4000),
    related     text[] not null default '{}' check (cardinality(related) <= 20),
    due_date    date,
    written_by  text not null check (written_by <> ''),
    written_at  timestamptz not null default now(),
    unique (request_no, version)
);

create table if not exists dev_request_events (
    id            bigserial primary key,
    request_no    integer not null references dev_requests (request_no),
    status        text not null check (status in ('SUBMITTED', 'RETURNED', 'REJECTED', 'ACCEPTED', 'AI_REQUESTED',
                                                    'AI_DONE', 'AI_QUESTION', 'AI_FAILED', 'AI_SKIPPED', 'DESIGNED',
                                                    'DEVELOPING', 'TEST_REQUESTED', 'TEST_FAILED', 'TESTED',
                                                    'RELEASE_APPROVED', 'DEPLOYED', 'CLOSED', 'CANCELED')),
    message       text not null default '' check (length(message) <= 2000),
    assignee      text check (assignee <> ''),
    tester        text check (tester <> ''),
    job_date      date,
    job_no        integer,
    text_version  integer check (text_version > 0),
    same_person   boolean not null default false,
    acted_by      text not null check (acted_by <> ''),
    acted_at      timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no),
    check (status not in ('RETURNED', 'REJECTED', 'AI_SKIPPED', 'TEST_FAILED', 'CANCELED')
           or length(btrim(message)) > 0),
    check ((status in ('AI_REQUESTED', 'AI_DONE', 'AI_QUESTION', 'AI_FAILED')) = (job_no is not null)),
    check ((status = 'TEST_REQUESTED') = (tester is not null)),
    check (assignee is null or status = 'ACCEPTED'),
    check (not same_person or status = 'RELEASE_APPROVED')
);
create index if not exists dev_request_events_request_idx on dev_request_events (request_no, id);
create index if not exists dev_request_events_job_idx on dev_request_events (job_date, job_no);

create table if not exists dev_interpretations (
    id             bigserial primary key,
    request_no     integer not null references dev_requests (request_no),
    version        integer not null check (version > 0),
    job_date       date not null,
    job_no         integer not null,
    text_version   integer not null check (text_version > 0),
    status         text not null check (status in ('DRAFT', 'QUESTIONS')),
    summary        text not null check (length(btrim(summary)) > 0),
    body           text not null check (length(btrim(body)) > 0),
    result         jsonb not null check (jsonb_typeof(result) ~ '^object$'),
    source_commit  text not null default '',
    spec_version   text not null default '',
    erd_version    text not null default '',
    created_at     timestamptz not null default now(),
    unique (request_no, version),
    unique (job_date, job_no),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

create table if not exists dev_evidence (
    id           bigserial primary key,
    request_no   integer not null references dev_requests (request_no),
    kind         text not null check (kind in ('MEETING', 'COMMENT', 'MAIL', 'LINK', 'FILE')),
    title        text not null default '' check (length(title) <= 200),
    body         text not null default '' check (length(body) <= 20000),
    url          text not null default '',
    file_name    text,
    file_size    integer check (file_size between 1 and 10485760),
    file_sha256  text check (file_sha256 ~ '^[0-9a-f]{64}$'),
    file_data    bytea,
    written_by   text not null check (written_by <> ''),
    written_at   timestamptz not null default now(),
    check (kind not in ('MEETING', 'COMMENT', 'MAIL') or length(btrim(body)) > 0),
    check (kind <> 'LINK' or url ~ '^https?://\S+$'),
    check ((kind = 'FILE') = (file_data is not null)),
    check ((file_data is null) = (file_name is null) and (file_data is null) = (file_size is null)
           and (file_data is null) = (file_sha256 is null))
);
create index if not exists dev_evidence_request_idx on dev_evidence (request_no, id);

create table if not exists dev_records (
    id                      bigserial primary key,
    request_no              integer not null references dev_requests (request_no),
    kind                    text not null check (kind in ('DESIGN', 'PR', 'TEST', 'DEPLOY')),
    interpretation_version  integer,
    option_no               integer check (option_no > 0),
    body                    text not null default '',
    pr_no                   integer check (pr_no > 0),
    branch                  text not null default '',
    commit_sha              text not null default '' check (commit_sha ~ '^([0-9a-f]{7,40})?$'),
    migrations              text[] not null default '{}',
    spec_version            text not null default '',
    erd_version             text not null default '',
    verify                  jsonb not null default '{}' check (jsonb_typeof(verify) ~ '^object$'),
    written_by              text not null check (written_by <> ''),
    written_at              timestamptz not null default now(),
    foreign key (request_no, interpretation_version) references dev_interpretations (request_no, version),
    check (kind = 'DESIGN' or (interpretation_version is null and option_no is null)),
    check (option_no is null or interpretation_version is not null),
    check (kind <> 'DESIGN' or length(btrim(body)) > 0),
    check (kind <> 'PR' or pr_no is not null or branch <> ''),
    check (kind <> 'DEPLOY' or commit_sha <> '')
);
create index if not exists dev_records_request_idx on dev_records (request_no, id);

-- 소스 반출 (R-158, 12/12 사용자 결정): AI 해석이 시스템 소스·스펙을 밖(외부 LLM)으로 보내도 되는지. 법인 AI 설정과 따로,
-- 권한 관리자가 켜고 끈다. 마지막 행이 지금 값이고 행이 없으면 꺼져 있다.
create table if not exists ai_source_settings (
    id       bigserial primary key,
    allowed  boolean not null,
    reason   text not null check (length(btrim(reason)) > 0),
    set_by   text not null check (set_by <> ''),
    set_at   timestamptz not null default now()
);

create or replace function ministp_dev_request_text() returns trigger language plpgsql as $$
declare
    last_version integer;
    requester text;
    now_status text;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select coalesce(max(version), 0) into last_version from dev_request_texts where request_no = new.request_no;
    if new.version <> last_version + 1 then
        raise exception 'dev_request_texts DR-%: the next version is %, not %', lpad(new.request_no::text, 4, '0'),
            last_version + 1, new.version using errcode = 'check_violation';
    end if;
    select requested_by into requester from dev_requests where request_no = new.request_no;
    if new.written_by <> requester then
        raise exception 'dev_request_texts DR-%: only the requester % writes the request', lpad(new.request_no::text, 4, '0'),
            requester using errcode = 'check_violation';
    end if;
    if new.version > 1 then
        select status into now_status from dev_request_events where request_no = new.request_no order by id desc limit 1;
        if now_status is null or now_status not in ('SUBMITTED', 'RETURNED') then
            raise exception 'dev_request_texts DR-%: the request is locked once IT accepts it (now %)',
                lpad(new.request_no::text, 4, '0'), coalesce(now_status, '(none)') using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_dev_request_event() returns trigger language plpgsql as $$
declare
    prev text;
    ok boolean;
    who text;
    last_date date;
    last_no integer;
    cat text;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select status into prev from dev_request_events where request_no = new.request_no order by id desc limit 1;
    ok := case coalesce(prev, '')
        when '' then new.status = 'SUBMITTED'
        when 'SUBMITTED' then new.status in ('ACCEPTED', 'RETURNED', 'REJECTED', 'CANCELED')
        when 'RETURNED' then new.status in ('SUBMITTED', 'CANCELED')
        when 'ACCEPTED' then new.status in ('AI_REQUESTED', 'AI_SKIPPED', 'RETURNED', 'CANCELED')
        when 'AI_REQUESTED' then new.status in ('AI_DONE', 'AI_QUESTION', 'AI_FAILED', 'CANCELED')
        when 'AI_DONE' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'AI_QUESTION' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'AI_FAILED' then new.status in ('AI_REQUESTED', 'AI_SKIPPED', 'RETURNED', 'CANCELED')
        when 'AI_SKIPPED' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'DESIGNED' then new.status in ('DEVELOPING', 'CANCELED')
        when 'DEVELOPING' then new.status in ('TEST_REQUESTED', 'CANCELED')
        when 'TEST_REQUESTED' then new.status in ('TESTED', 'TEST_FAILED')
        when 'TEST_FAILED' then new.status in ('DEVELOPING', 'TEST_REQUESTED', 'CANCELED')
        when 'TESTED' then new.status in ('RELEASE_APPROVED', 'DEVELOPING', 'CANCELED')
        when 'RELEASE_APPROVED' then new.status = 'DEPLOYED'
        when 'DEPLOYED' then new.status = 'CLOSED'
        else false end;
    if not ok then
        raise exception 'dev_request_events DR-%: cannot go from % to %', lpad(new.request_no::text, 4, '0'),
            coalesce(prev, '(none)'), new.status using errcode = 'check_violation';
    end if;
    if new.status = 'SUBMITTED' then
        select requested_by into who from dev_requests where request_no = new.request_no;
        if new.acted_by <> who then
            raise exception 'dev_request_events DR-%: only the requester % submits', lpad(new.request_no::text, 4, '0'),
                who using errcode = 'check_violation';
        end if;
    elsif new.status in ('AI_DONE', 'AI_QUESTION', 'AI_FAILED') then
        select job_date, job_no into last_date, last_no from dev_request_events
         where request_no = new.request_no and status = 'AI_REQUESTED' order by id desc limit 1;
        if new.job_date is distinct from last_date or new.job_no is distinct from last_no then
            raise exception 'dev_request_events DR-%: the AI result must answer the job asked last',
                lpad(new.request_no::text, 4, '0') using errcode = 'check_violation';
        end if;
    elsif new.status in ('TESTED', 'TEST_FAILED') then
        select tester into who from dev_request_events
         where request_no = new.request_no and status = 'TEST_REQUESTED' order by id desc limit 1;
        if new.acted_by <> who then
            raise exception 'dev_request_events DR-%: only the tester % records the test result',
                lpad(new.request_no::text, 4, '0'), who using errcode = 'check_violation';
        end if;
    elsif new.status = 'RELEASE_APPROVED' and not new.same_person then
        select acted_by into who from dev_request_events
         where request_no = new.request_no and status = 'DEVELOPING' order by id desc limit 1;
        if new.acted_by = who then
            raise exception 'dev_request_events DR-%: the developer % cannot approve the release',
                lpad(new.request_no::text, 4, '0'), who using errcode = 'check_violation';
        end if;
    elsif new.status = 'DESIGNED' then
        select category into cat from dev_request_texts where request_no = new.request_no order by version desc limit 1;
        if cat in ('POLICY', 'LEDGER') and not exists (
                select 1 from dev_evidence where request_no = new.request_no and kind = 'MEETING') then
            raise exception 'dev_request_events DR-%: a % request needs meeting minutes before the design is fixed',
                lpad(new.request_no::text, 4, '0'), cat using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_dev_interpretation() returns trigger language plpgsql as $$
declare
    last_version integer;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select coalesce(max(version), 0) into last_version from dev_interpretations where request_no = new.request_no;
    if new.version <> last_version + 1 then
        raise exception 'dev_interpretations DR-%: the next version is %, not %', lpad(new.request_no::text, 4, '0'),
            last_version + 1, new.version using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'dev_request_texts_order') then
        create trigger dev_request_texts_order before insert on dev_request_texts
            for each row execute function ministp_dev_request_text();
        create trigger dev_request_events_order before insert on dev_request_events
            for each row execute function ministp_dev_request_event();
        create trigger dev_interpretations_order before insert on dev_interpretations
            for each row execute function ministp_dev_interpretation();
    end if;
    foreach t in array array['dev_requests', 'dev_request_texts', 'dev_request_events', 'dev_interpretations',
                             'dev_evidence', 'dev_records', 'ai_source_settings'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table dev_requests is '개발 요청 (현업이 올린 시스템 개발 요구 한 건, 번호 DR- + 네 자리, 수정·삭제 불가)';
comment on column dev_requests.request_no is '요청번호 (DR- + 네 자리)';
comment on column dev_requests.requested_on is '요청일';
comment on column dev_requests.requested_by is '요청자';
comment on column dev_requests.requested_at is '요청 시각';
comment on table dev_request_texts is '요청서 판 (고칠 때마다 한 판, IT 접수 뒤엔 보완 요청 때만, 수정·삭제 불가)';
comment on column dev_request_texts.id is '행 번호';
comment on column dev_request_texts.request_no is '요청번호';
comment on column dev_request_texts.version is '판';
comment on column dev_request_texts.title is '제목';
comment on column dev_request_texts.category is '구분 (POLICY 제도 도입 / LEDGER 원장·회계 로직 / NEW_SCREEN 화면 신설 / SCREEN 화면 개선 / CONTROL 통제·권한 / INTERFACE 외부 연동 / OTHER 기타)';
comment on column dev_request_texts.body is '요청 내용 (배경·근거, 요구 내용, 바라는 결과)';
comment on column dev_request_texts.related is '관련 (계정·모형·화면·규칙 번호)';
comment on column dev_request_texts.due_date is '희망 시행일';
comment on column dev_request_texts.written_by is '쓴 사람';
comment on column dev_request_texts.written_at is '쓴 시각';
comment on table dev_request_events is '개발 요청 단계 이력 (마지막 행이 지금 상태, 순서·요청자·검수자·배포 승인 분리·회의록은 트리거가 지킴, 수정·삭제 불가)';
comment on column dev_request_events.id is '행 번호';
comment on column dev_request_events.request_no is '요청번호';
comment on column dev_request_events.status is '상태';
comment on column dev_request_events.message is '의견·사유';
comment on column dev_request_events.assignee is 'IT 담당 (접수 때)';
comment on column dev_request_events.tester is '검수자 (테스트 요청 때)';
comment on column dev_request_events.job_date is 'AI 요청일';
comment on column dev_request_events.job_no is 'LLM 요청번호';
comment on column dev_request_events.text_version is '요청서 판';
comment on column dev_request_events.same_person is '개발자 배포 승인 여부 (다른 배포 승인권자가 없을 때만)';
comment on column dev_request_events.acted_by is '한 사람';
comment on column dev_request_events.acted_at is '한 시각';
comment on table dev_interpretations is 'AI 해석서 (AI가 소스·스펙을 읽고 쓴 판, 코드는 고치지 않음, 수정·삭제 불가)';
comment on column dev_interpretations.id is '행 번호';
comment on column dev_interpretations.request_no is '요청번호';
comment on column dev_interpretations.version is '해석서 판';
comment on column dev_interpretations.job_date is 'AI 요청일';
comment on column dev_interpretations.job_no is 'LLM 요청번호';
comment on column dev_interpretations.text_version is '읽은 요청서 판';
comment on column dev_interpretations.status is '해석 상태 (DRAFT 해석안 / QUESTIONS 질문만)';
comment on column dev_interpretations.summary is '요구 요약';
comment on column dev_interpretations.body is '해석서 (요약·근거·대안·영향·질문)';
comment on column dev_interpretations.result is '해석 결과 (근거·대안·영향·질문 구조)';
comment on column dev_interpretations.source_commit is '읽은 소스 커밋';
comment on column dev_interpretations.spec_version is '스펙 판';
comment on column dev_interpretations.erd_version is 'ERD 판';
comment on column dev_interpretations.created_at is '기록 시각';
comment on table dev_evidence is '개발 요청 증적 (회의록·의견·메일 원문·링크·첨부, 첨부는 sha256으로 묶음, 수정·삭제 불가)';
comment on column dev_evidence.id is '행 번호';
comment on column dev_evidence.request_no is '요청번호';
comment on column dev_evidence.kind is '증적 종류 (MEETING 회의록 / COMMENT 의견 / MAIL 메일 원문 / LINK 외부 링크 / FILE 첨부 파일)';
comment on column dev_evidence.title is '제목';
comment on column dev_evidence.body is '내용';
comment on column dev_evidence.url is '링크';
comment on column dev_evidence.file_name is '파일 이름';
comment on column dev_evidence.file_size is '파일 크기 (바이트)';
comment on column dev_evidence.file_sha256 is '파일 sha256';
comment on column dev_evidence.file_data is '파일 내용';
comment on column dev_evidence.written_by is '남긴 사람';
comment on column dev_evidence.written_at is '남긴 시각';
comment on table dev_records is '개발 기록 (설계 확정·PR·테스트 결과·운영 배포, 수정·삭제 불가)';
comment on column dev_records.id is '행 번호';
comment on column dev_records.request_no is '요청번호';
comment on column dev_records.kind is '기록 종류 (DESIGN 설계 확정 / PR 개발 PR / TEST 테스트 결과 / DEPLOY 운영 배포)';
comment on column dev_records.interpretation_version is '채택한 해석서 판';
comment on column dev_records.option_no is '채택한 대안';
comment on column dev_records.body is '내용';
comment on column dev_records.pr_no is 'PR 번호';
comment on column dev_records.branch is '브랜치';
comment on column dev_records.commit_sha is '커밋';
comment on column dev_records.migrations is '적용 마이그레이션';
comment on column dev_records.spec_version is '스펙 판';
comment on column dev_records.erd_version is 'ERD 판';
comment on column dev_records.verify is 'verify 결과';
comment on column dev_records.written_by is '남긴 사람';
comment on column dev_records.written_at is '남긴 시각';
comment on table ai_source_settings is 'AI 소스 반출 허용 (개발 해석이 소스·스펙을 외부 LLM에 보내도 되는지, 마지막 행이 지금 값, 행이 없으면 꺼짐, 수정·삭제 불가)';
comment on column ai_source_settings.id is '행 번호';
comment on column ai_source_settings.allowed is '반출 허용';
comment on column ai_source_settings.reason is '사유';
comment on column ai_source_settings.set_by is '바꾼 사람';
comment on column ai_source_settings.set_at is '바꾼 시각';

-- 조회 전용 DB 역할(README의 ministp_reader)이 있으면 새 표를 읽고, MCP 호출 기록만 남길 수 있게 (그 밖의 쓰기는 없음)
do $$
begin
    if exists (select 1 from pg_roles where rolname = 'ministp_reader') then
        execute 'grant select on all tables in schema public to ministp_reader';
        execute 'grant insert on mcp_calls to ministp_reader';
        execute 'grant usage on sequence mcp_calls_id_seq to ministp_reader';
    end if;
end $$;

comment on table asset_rules is '자산별 거래 규칙 (자산 유형마다 수량 단위·가격 기준 수량·결제 주기, 매매일에 적용 중인 행으로 계산)';
comment on column asset_rules.asset_type is '상품 유형';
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
comment on table term_products is '단기금융 상품 (RP·발행어음·MMF·CP, 상품 ID는 M + 순번 4자리, 수정·삭제 불가)';
comment on column term_products.product_id is '상품 ID';
comment on column term_products.asset_type is '상품 유형 (RP·발행어음·MMF·CP·전단채·CD)';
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
comment on table bond_orders is '채권 주문 의도 (증권사 전송 전 기록)';
comment on column bond_orders.client_id is '내부 주문번호 (B + 매매일 + 순번)';
comment on column bond_orders.trade_date is '매매일';
comment on column bond_orders.symbol is '종목번호';
comment on column bond_orders.side is '매매구분 (공통코드 ORDER_SIDE)';
comment on column bond_orders.face is '주문 액면 (1,000원 단위)';
comment on column bond_orders.limit_price is '지정가 (액면 10,000원당 원, 경과이자 포함)';
comment on column bond_orders.created_at is '기록 시각';
comment on column bond_orders.account_id is '계좌 ID';
comment on column bond_orders.book_id is '받을 장부 (비우면 기본 장부, 보유 목적이 회계처리를 정함)';
comment on table bond_order_acks is '채권 주문 접수 결과 (증권사 응답)';
comment on column bond_order_acks.client_id is '내부 주문번호';
comment on column bond_order_acks.outcome is '결과 (공통코드 ORDER_ACK)';
comment on column bond_order_acks.order_no is '증권사 주문번호';
comment on column bond_order_acks.org_no is '주문조직번호 (취소 시 필요)';
comment on column bond_order_acks.detail is '거부 사유';
comment on column bond_order_acks.created_at is '기록 시각';
comment on table bond_order_cancels is '채권 주문 취소 (미체결 잔량)';
comment on column bond_order_cancels.client_id is '내부 주문번호';
comment on column bond_order_cancels.canceled_face is '취소한 액면';
comment on column bond_order_cancels.created_at is '기록 시각';
comment on column bond_orders.request_date is '이 주문을 낸 결재 요청의 주문일 (요청 없이 나간 주문은 비어 있음)';
comment on column bond_orders.request_no is '이 주문을 낸 결재 요청의 번호';
comment on table bond_order_requests is '채권 주문 결재 요청 (요청 한 건 = 채권 주문 한 건)';
comment on column bond_order_requests.trade_date is '주문일';
comment on column bond_order_requests.request_no is '요청 번호 (주문일마다 1부터, 주식 요청 번호와 따로 셈)';
comment on column bond_order_requests.account_id is '계좌 ID';
comment on column bond_order_requests.symbol is '종목번호';
comment on column bond_order_requests.side is '매매구분 (공통코드 ORDER_SIDE)';
comment on column bond_order_requests.face is '주문 액면 (1,000원 단위)';
comment on column bond_order_requests.limit_price is '지정가 (액면 10,000원당 원, 경과이자 포함)';
comment on column bond_order_requests.book_id is '받을 장부 (비우면 기본 장부)';
comment on column bond_order_requests.created_by is '작성자';
comment on column bond_order_requests.created_at is '작성 시각';
comment on table bond_order_approvals is '채권 주문 결재 이력 (요청·승인·반려·취소·만료마다 한 행, 수정·삭제 불가)';
comment on column bond_order_approvals.id is '이력 번호';
comment on column bond_order_approvals.trade_date is '주문일';
comment on column bond_order_approvals.request_no is '요청 번호';
comment on column bond_order_approvals.action is '결재 행위 (공통코드 APPROVAL_ACTION)';
comment on column bond_order_approvals.actor is '처리한 사람 (만료는 비어 있음)';
comment on column bond_order_approvals.self_approved is '셀프 승인 (작성자가 승인, DB가 채움)';
comment on column bond_order_approvals.reason is '사유 (반려는 필수)';
comment on column bond_order_approvals.at is '처리 시각';
comment on table bond_order_send_fails is '채권 주문 전송 실패 (승인된 요청이 보내기 직전 확인에서 걸림)';
comment on column bond_order_send_fails.trade_date is '주문일';
comment on column bond_order_send_fails.request_no is '요청 번호';
comment on column bond_order_send_fails.reason is '사유';
comment on column bond_order_send_fails.at is '기록 시각';
comment on view bond_order_requests_v is '채권 주문 요청 현황 (요청마다 한 행, 상태는 결재 이력의 마지막 행과 주문 접수 결과)';
comment on column bond_order_requests_v.trade_date is '주문일';
comment on column bond_order_requests_v.request_no is '요청 번호';
comment on column bond_order_requests_v.account_id is '계좌 ID';
comment on column bond_order_requests_v.symbol is '종목번호';
comment on column bond_order_requests_v.side is '매매구분';
comment on column bond_order_requests_v.face is '주문 액면';
comment on column bond_order_requests_v.limit_price is '지정가';
comment on column bond_order_requests_v.book_id is '받을 장부';
comment on column bond_order_requests_v.created_by is '작성자';
comment on column bond_order_requests_v.created_at is '작성 시각';
comment on column bond_order_requests_v.status is '상태 (공통코드 REQUEST_STATUS)';
comment on column bond_order_requests_v.approved_by is '승인자';
comment on column bond_order_requests_v.self_approved is '셀프 승인';
comment on column bond_order_requests_v.approved_at is '승인 시각';
comment on column bond_order_requests_v.last_reason is '마지막 사유 (반려·취소·만료·전송 실패·증권사 거부)';
comment on column bond_order_requests_v.client_id is '이 요청으로 나간 채권 주문';
comment on table valuation_prices is '평가가격 원장 (받은 가격마다 한 행, 수정·삭제 불가)';
comment on column valuation_prices.price_id is '가격 번호';
comment on column valuation_prices.base_date is '기준일';
comment on column valuation_prices.symbol is '종목번호';
comment on column valuation_prices.price is '가격 (채권: 액면 10,000원당 원, 경과이자 포함)';
comment on column valuation_prices.price_type is '가격 유형 (공통코드 PRICE_TYPE)';
comment on column valuation_prices.source is '출처 (공통코드 PRICE_SOURCE)';
comment on column valuation_prices.fv_level is '공정가치 서열 (1 시장 가격 / 2 관측 가능한 투입변수 / 3 관측 불가)';
comment on column valuation_prices.note is '비고 (이월·정정 사유 등)';
comment on column valuation_prices.received_by is '받은 사람 (자동 수신은 프로그램 이름)';
comment on column valuation_prices.received_at is '받은 시각';
comment on table valuation_price_decisions is '평가가격 판정 (가격마다 한 번, 수정·삭제 불가)';
comment on column valuation_price_decisions.price_id is '가격 번호';
comment on column valuation_price_decisions.decision is '판정 (공통코드 PRICE_DECISION)';
comment on column valuation_price_decisions.auto is '자동 채택 (검증을 통과해 받을 때 채택)';
comment on column valuation_price_decisions.decided_by is '판정한 사람';
comment on column valuation_price_decisions.reason is '사유 (사람의 판정은 필수)';
comment on column valuation_price_decisions.decided_at is '판정 시각';
comment on view valuation_prices_v is '평가가격 현황 (가격마다 한 행과 지금 상태)';
comment on column valuation_prices_v.price_id is '가격 번호';
comment on column valuation_prices_v.base_date is '기준일';
comment on column valuation_prices_v.symbol is '종목번호';
comment on column valuation_prices_v.price is '가격';
comment on column valuation_prices_v.price_type is '가격 유형';
comment on column valuation_prices_v.source is '출처';
comment on column valuation_prices_v.fv_level is '공정가치 서열';
comment on column valuation_prices_v.note is '비고';
comment on column valuation_prices_v.received_by is '받은 사람';
comment on column valuation_prices_v.received_at is '받은 시각';
comment on column valuation_prices_v.status is '상태 (공통코드 PRICE_STATUS)';
comment on column valuation_prices_v.auto_accepted is '자동 채택';
comment on column valuation_prices_v.decided_by is '판정한 사람';
comment on column valuation_prices_v.reason is '판정 사유';
comment on column valuation_prices_v.decided_at is '판정 시각';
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
comment on column term_holdings_v.units is '남은 좌수 (MMF)';
comment on column term_holdings_v.valuation is '평가조정 (MMF)';
comment on column term_position_ledger.units_delta is '좌수 증감';
comment on column term_position_ledger.valuation_delta is '평가조정 증감';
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
comment on view bond_positions_v is '채권 보유 (채권 보유 원장의 합)';
comment on column bond_positions_v.account_id is '계좌 ID';
comment on column bond_positions_v.symbol is '종목번호';
comment on column bond_positions_v.face is '보유 액면';
comment on column bond_positions_v.book_cost is '장부금액 (경과이자 제외)';
comment on column bond_positions_v.accrued is '미수수익';
comment on column bond_positions_v.realized_pnl is '처분손익 누계';
comment on column bond_positions_v.interest is '이자수익 누계';
comment on column bond_positions_v.tax is '원천징수세액 누계';

-- 저장 바스켓 (ERD v2.52, R-159, 11/24 사용자 '게이트 뒤: 저장'): 자주 쓰는 종목·배분 비율 묶음에 이름을 붙여 두고
-- 바스켓 시뮬레이션(STP-1310)·그룹 공동 매수(STP-1320)의 처음 구성으로 불러온다. 법인 전체가 같이 쓰고(계좌 없음),
-- 바스켓 ID(S0001)마다 판을 쌓는다(고치면 다음 판, 삭제는 사용 안 함 판). 둘 다 수정·삭제 금지.
create table if not exists saved_baskets (
    basket_id   text not null check (basket_id ~ '^S[0-9]{4}$'),
    version     integer not null check (version > 0),
    name        text not null check (length(btrim(name)) between 1 and 40),
    note        text not null default '' check (length(note) <= 200),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (basket_id, version)
);

create table if not exists saved_basket_lines (
    basket_id   text not null,
    version     integer not null,
    symbol      text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    weight_pct  numeric(5, 2) not null check (weight_pct > 0 and weight_pct <= 100),
    primary key (basket_id, version, symbol),
    foreign key (basket_id, version) references saved_baskets (basket_id, version)
);

-- 바스켓마다 마지막 판 (삭제한 바스켓은 in_use = false인 판이 마지막이에요).
create or replace view saved_baskets_v as
select distinct on (b.basket_id) b.basket_id, b.version, b.name, b.note, b.in_use, b.set_by, b.created_at,
       (select count(*) from saved_basket_lines l where l.basket_id = b.basket_id and l.version = b.version)::integer
           as line_count
  from saved_baskets b order by b.basket_id, b.version desc;

-- 쓰는 판은 줄이 있고 배분 비율 합계가 100, 사용 안 함 판은 줄이 없다 (트랜잭션 끝에 확인).
create or replace function ministp_saved_basket_total() returns trigger language plpgsql as $$
declare total numeric; used boolean;
begin
    select in_use into used from saved_baskets where basket_id = new.basket_id and version = new.version;
    select sum(weight_pct) into total from saved_basket_lines where basket_id = new.basket_id and version = new.version;
    if used and coalesce(total, 0) <> 100 then
        raise exception 'saved basket % version %: weights add up to %, not 100', new.basket_id, new.version,
            coalesce(total, 0) using errcode = 'check_violation';
    end if;
    if not used and total is not null then
        raise exception 'saved basket % version %: a retired version has no lines', new.basket_id, new.version
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'saved_baskets_total') then
        create constraint trigger saved_baskets_total after insert on saved_baskets
            deferrable initially deferred for each row execute function ministp_saved_basket_total();
        create constraint trigger saved_basket_lines_total after insert on saved_basket_lines
            deferrable initially deferred for each row execute function ministp_saved_basket_total();
    end if;
    foreach t in array array['saved_baskets', 'saved_basket_lines'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table saved_baskets is '저장 바스켓 (이름 붙인 종목·배분 비율 묶음의 판, 고치면 다음 판, 수정·삭제 불가)';
comment on column saved_baskets.basket_id is '바스켓 ID (S + 네 자리)';
comment on column saved_baskets.version is '판';
comment on column saved_baskets.name is '바스켓 이름';
comment on column saved_baskets.note is '메모';
comment on column saved_baskets.in_use is '사용 (삭제하면 사용 안 함 판)';
comment on column saved_baskets.set_by is '저장한 사람';
comment on column saved_baskets.created_at is '기록 시각';
comment on table saved_basket_lines is '저장 바스켓의 종목 줄 (판마다 배분 비율 합계 100, 수정·삭제 불가)';
comment on column saved_basket_lines.basket_id is '바스켓 ID';
comment on column saved_basket_lines.version is '판';
comment on column saved_basket_lines.symbol is '종목코드';
comment on column saved_basket_lines.weight_pct is '배분 비율 (%)';
comment on view saved_baskets_v is '저장 바스켓 현재 (바스켓마다 마지막 판)';
comment on column saved_baskets_v.basket_id is '바스켓 ID';
comment on column saved_baskets_v.version is '판';
comment on column saved_baskets_v.name is '바스켓 이름';
comment on column saved_baskets_v.note is '메모';
comment on column saved_baskets_v.in_use is '사용';
comment on column saved_baskets_v.set_by is '저장한 사람';
comment on column saved_baskets_v.created_at is '기록 시각';
comment on column saved_baskets_v.line_count is '종목 수';

-- 날짜별 거래시간 (ERD v2.53, R-160, 12/12 코어 재점검 F4): 수능일처럼 거래소가 장 시간을 바꾸는 날을 날짜마다 적어 둔다.
-- 적은 날은 그 시간으로 주문을 받고(개장 ~ 마감 10분 전), 장중 run은 마감까지, 일 마감(daily)은 마감 10분 뒤부터 돈다.
-- 적지 않은 날은 평소 09:00~15:30(새해 첫 거래일은 10:00 개장, 코드에 있는 거래소 관례). 날짜마다 판을 쌓는다
-- (고치면 다음 판, 지우면 사용 안 함 판 = 평소 시간으로). 수정·삭제 금지.
create table if not exists market_hours (
    trade_date  date not null,
    version     integer not null check (version > 0),
    open_time   time not null,
    close_time  time not null,
    note        text not null check (length(btrim(note)) between 1 and 100),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (trade_date, version),
    check (extract(isodow from trade_date) < 6),
    check (open_time between '07:00' and '12:00' and close_time between '12:00' and '18:00')
);

-- 날짜마다 마지막 판 (지운 날은 in_use = false인 판이 마지막이에요).
create or replace view market_hours_v as
select distinct on (trade_date) trade_date, version, open_time, close_time, note, in_use, set_by, created_at
  from market_hours order by trade_date, version desc;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'market_hours_append_only') then
        create trigger market_hours_append_only before update or delete on market_hours
            for each row execute function ministp_forbid_change();
        create trigger market_hours_no_truncate before truncate on market_hours
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

comment on table market_hours is '날짜별 거래시간 (수능일처럼 장 시간이 바뀌는 날의 판, 고치면 다음 판, 수정·삭제 불가)';
comment on column market_hours.trade_date is '거래일';
comment on column market_hours.version is '판';
comment on column market_hours.open_time is '개장 시각';
comment on column market_hours.close_time is '마감 시각';
comment on column market_hours.note is '사유';
comment on column market_hours.in_use is '사용 (지우면 사용 안 함 판, 평소 시간으로)';
comment on column market_hours.set_by is '등록한 사람';
comment on column market_hours.created_at is '기록 시각';
comment on view market_hours_v is '날짜별 거래시간 현재 (날짜마다 마지막 판)';
comment on column market_hours_v.trade_date is '거래일';
comment on column market_hours_v.version is '판';
comment on column market_hours_v.open_time is '개장 시각';
comment on column market_hours_v.close_time is '마감 시각';
comment on column market_hours_v.note is '사유';
comment on column market_hours_v.in_use is '사용';
comment on column market_hours_v.set_by is '등록한 사람';
comment on column market_hours_v.created_at is '기록 시각';
