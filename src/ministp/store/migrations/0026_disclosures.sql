-- title: 공시 기준선과 보고 일정: 지분율 기준선(사용자 관리, 적용시작일 이력), 보유 목적, 특별관계자 보유, 보고 사건과 처리
-- erd: 2.26
-- changes-data: code_groups, common_codes
--
-- ERD v2.25 -> v2.26 (스펙 R-123, 12/1 제도·컴플라이언스 조사의 C-2·C-3). 법인이 상장주식을 사고팔면 지분율이 기준선
-- (5% 대량보유, 10% 주요주주, 15% 기업결합 등)을 넘거나 내려간 날부터 정해진 기한 안에 보고해야 한다. 투자 지침 한도
-- (R-107)는 주문을 막는 값이라 여기에 쓰지 않고, 막지 않고 보고를 챙기는 '공시 기준선'을 따로 둔다.
-- 기준선은 사용자가 만들고 바꾼다(disclosure_rules). 기준선마다 프로그램이 아는 계산 방식 하나를 고르고(공통코드
-- DISCLOSE_METHOD, 바꾸지 않음), 이름·기준선(%)·다시 보고하는 변동폭·근거·사용 여부는 적용시작일이 있는 이력으로
-- 쌓는다(disclosure_rule_versions). 기한도 기준선마다, 보유 목적마다 이력으로 둔다(disclosure_dues: N영업일, N일,
-- 다음 달 N일). 제도가 바뀌면 시행일을 적용시작일로 새 행을 더한다. 사건은 그날 적용 중인 행으로 계산하고 그 행을
-- 가리키므로, 지난 사건의 기한은 바뀌지 않는다.
-- 법인별 보유 목적(company_hold_purposes)과 MiniSTP가 모르는 특별관계자(계열사·임원) 보유(related_holdings)도
-- 적용시작일 이력이다. 사건(disclosure_events)은 체결일(계약체결일) 기준으로 법인의 모든 계좌 보유 + 특별관계자 보유를
-- 그날 상장주식수로 나눠 찾고, 같은 날을 다시 찾아 값이 달라지면 앞 행을 대체하는 새 행을 더한다. 보고함·보고 불필요는
-- disclosure_filings에 쌓는다. 여섯 테이블 모두 수정·삭제 금지.
-- 처음 기준선 셋: 대량보유 5%(1%p 변동, 5영업일·일반투자 10영업일·단순투자 다음 달 10일), 주요주주 10%(수량 변동마다,
-- 5영업일), 기업결합 15%(넘을 때만, 30일, 회사 규모 요건이 있어 끈 채로 시작).
-- 기존 행은 바뀌지 않는다. code_groups는 다섯 그룹, common_codes는 그 코드들과 감사 행위 여덟이 는다.

create table disclosure_rules (
    rule_code  text primary key check (rule_code ~ '^[A-Z][A-Z0-9_]{1,29}$'),
    method     text not null check (method in ('CROSS_STEP', 'CROSS_ANY', 'CROSS_UP')),
    sort_order integer not null check (sort_order > 0),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now()
);

create table disclosure_rule_versions (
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
create index disclosure_rule_versions_key_idx on disclosure_rule_versions (rule_code, effective_from);

create table disclosure_dues (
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
create index disclosure_dues_key_idx on disclosure_dues (rule_code, purpose, effective_from);

create table company_hold_purposes (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    symbol         text,                                         -- 비우면 그 법인의 모든 종목
    purpose        text not null check (purpose in ('CONTROL', 'GENERAL', 'PASSIVE')),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index company_hold_purposes_key_idx on company_hold_purposes (company_id, effective_from);

create table related_holdings (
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
create index related_holdings_key_idx on related_holdings (company_id, symbol, effective_from);

create table disclosure_events (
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
create index disclosure_events_key_idx on disclosure_events (company_id, symbol, rule_code, event_date);

create table disclosure_filings (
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
create index disclosure_filings_event_idx on disclosure_filings (event_id);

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
create trigger disclosure_rule_versions_step before insert on disclosure_rule_versions
    for each row execute function ministp_disclosure_step();

create trigger disclosure_rules_append_only before update or delete on disclosure_rules
    for each row execute function ministp_forbid_change();
create trigger disclosure_rules_no_truncate before truncate on disclosure_rules
    for each statement execute function ministp_forbid_change();
create trigger disclosure_rule_versions_append_only before update or delete on disclosure_rule_versions
    for each row execute function ministp_forbid_change();
create trigger disclosure_rule_versions_no_truncate before truncate on disclosure_rule_versions
    for each statement execute function ministp_forbid_change();
create trigger disclosure_dues_append_only before update or delete on disclosure_dues
    for each row execute function ministp_forbid_change();
create trigger disclosure_dues_no_truncate before truncate on disclosure_dues
    for each statement execute function ministp_forbid_change();
create trigger company_hold_purposes_append_only before update or delete on company_hold_purposes
    for each row execute function ministp_forbid_change();
create trigger company_hold_purposes_no_truncate before truncate on company_hold_purposes
    for each statement execute function ministp_forbid_change();
create trigger related_holdings_append_only before update or delete on related_holdings
    for each row execute function ministp_forbid_change();
create trigger related_holdings_no_truncate before truncate on related_holdings
    for each statement execute function ministp_forbid_change();
create trigger disclosure_events_append_only before update or delete on disclosure_events
    for each row execute function ministp_forbid_change();
create trigger disclosure_events_no_truncate before truncate on disclosure_events
    for each statement execute function ministp_forbid_change();
create trigger disclosure_filings_append_only before update or delete on disclosure_filings
    for each row execute function ministp_forbid_change();
create trigger disclosure_filings_no_truncate before truncate on disclosure_filings
    for each statement execute function ministp_forbid_change();

-- 처음 기준선 셋 (ministp.disclosures.SEED_RULES와 같아요). 적용시작일 2000-01-01 = 처음부터.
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

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('DISCLOSE_METHOD', '공시 기준선 계산 방식', '기준선이 고르는 계산 (R-123). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요. 기준선은 STP-5400에서 만들어요.', 'disclosure_rules.method', true),
    ('DUE_KIND', '보고 기한 방식', '보고 기한을 세는 방식 (R-123). 숫자 N은 기준선마다 정해요.', 'disclosure_dues.due_kind', true),
    ('HOLD_PURPOSE', '보유 목적', '대량보유 보고의 보유 목적 (자본시장법 147조). 목적마다 기한이 달라요.', 'disclosure_dues.purpose', true),
    ('DISCLOSE_KIND', '공시 사건 종류', '기준선에 대해 일어난 일 (R-123).', 'disclosure_events.kind', true),
    ('FILING_STATUS', '공시 처리', '찾은 사건을 어떻게 닫았나 (R-123).', 'disclosure_filings.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('DISCLOSE_METHOD', 'CROSS_STEP', '넘음·내려감 + 변동폭', '기준선을 넘거나 내려갈 때, 기준선 이상에서 마지막 보고보다 변동폭 이상 바뀔 때 (예 대량보유 5%, 1%p)', 1),
    ('DISCLOSE_METHOD', 'CROSS_ANY', '넘음·내려감 + 수량 변동', '기준선을 넘거나 내려갈 때, 기준선 이상에서 수량이 바뀔 때마다 (예 주요주주 10%)', 2),
    ('DISCLOSE_METHOD', 'CROSS_UP', '넘을 때만', '기준선을 넘을 때만 (예 기업결합 15%)', 3),
    ('DUE_KIND', 'BUSINESS_DAYS', 'N영업일', '사건일 다음 영업일부터 N번째 영업일 (휴장일 달력)', 1),
    ('DUE_KIND', 'CALENDAR_DAYS', 'N일', '사건일부터 N일 뒤, 휴장일이면 다음 영업일', 2),
    ('DUE_KIND', 'NEXT_MONTH_DAY', '다음 달 N일', '사건일이 속한 달의 다음 달 N일, 휴장일이면 다음 영업일', 3),
    ('HOLD_PURPOSE', 'ANY', '목적 무관', '보유 목적에 맞는 기한 행이 없을 때 쓰는 기본 기한 (기한 행에만)', 1),
    ('HOLD_PURPOSE', 'CONTROL', '경영권 영향', '발행회사 경영권에 영향을 주려는 목적', 2),
    ('HOLD_PURPOSE', 'GENERAL', '일반투자', '경영권 영향은 아니지만 단순투자도 아님 (배당·지배구조 요구 등)', 3),
    ('HOLD_PURPOSE', 'PASSIVE', '단순투자', '법률상 보장된 주주 권리만 행사', 4),
    ('DISCLOSE_KIND', 'UP', '기준선 넘음', '기준선 아래에서 기준선 이상으로', 1),
    ('DISCLOSE_KIND', 'DOWN', '기준선 아래로', '마지막 보고가 기준선 이상이었는데 기준선 아래로', 2),
    ('DISCLOSE_KIND', 'STEP', '변동폭 넘음', '기준선 이상에서 마지막 보고보다 변동폭 이상 바뀜', 3),
    ('DISCLOSE_KIND', 'CHANGE', '수량 변동', '기준선 이상에서 수량이 바뀜', 4),
    ('DISCLOSE_KIND', 'NONE', '사유 없음 (다시 찾음)', '같은 날을 다시 찾아 보니 보고 사유가 없어짐 (앞 행을 대체)', 5),
    ('FILING_STATUS', 'FILED', '보고함', 'DART 접수번호와 제출일을 적음', 1),
    ('FILING_STATUS', 'NOT_REQUIRED', '보고 불필요', '보고하지 않아도 되는 까닭을 적음', 2),
    ('AUDIT_ACTION', 'DISCLOSE_RULE_ADD', '공시 기준선 등록', '계산 방식 하나를 골라 공시 기준선을 만듦', 69),
    ('AUDIT_ACTION', 'DISCLOSE_RULE_SET', '공시 기준선 변경', '공시 기준선의 이름·기준선·변동폭·근거·사용에 새 행을 더함', 70),
    ('AUDIT_ACTION', 'DISCLOSE_DUE_SET', '보고 기한 변경', '기준선·보유 목적의 보고 기한에 새 행을 더함', 71),
    ('AUDIT_ACTION', 'HOLD_PURPOSE_SET', '보유 목적 변경', '법인(또는 법인·종목)의 보유 목적에 새 행을 더함', 72),
    ('AUDIT_ACTION', 'RELATED_HOLDING_SET', '특별관계자 보유 입력', '법인의 특별관계자 보유 수량에 새 행을 더함', 73),
    ('AUDIT_ACTION', 'DISCLOSE_SCAN', '공시 사건 찾기', '체결에서 기준선을 넘은 날을 찾아 보고 사건을 남김', 74),
    ('AUDIT_ACTION', 'DISCLOSE_FILE', '공시 보고 기록', '찾은 사건에 보고함(DART 접수번호)을 적음', 75),
    ('AUDIT_ACTION', 'DISCLOSE_SKIP', '공시 보고 불필요 기록', '찾은 사건을 보고 불필요로 닫음 (까닭)', 76);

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
