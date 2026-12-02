-- title: 배분 장부와 주문 줄 배분: 법인 × 보유 목적 × 자금 출처 장부, 요청 줄마다 장부별 수량
-- erd: 2.24
-- changes-data: code_groups, common_codes, accounts_chart, close_steps
--
-- ERD v2.23 -> v2.24 (스펙 R-120, 12/1 사용자 결정). 비금융 법인의 세 가지 활용(보유 목적별, 사업부·자금 출처별, 그룹 공동 매수)을 위한 '배분 층'.
-- 주문·체결·증권사 대사는 계좌 단위 그대로, 보유·평단·분개·전표를 나눌 단위로 장부 `ledger_books`(법인 × 보유 목적 FVPL·FVOCI
-- × 자금 출처·사업부)를 둔다. 장부는 그 법인 명의 계좌 하나로 거래하고(다른 법인 몫은 그 법인 계좌로 주문 전에 나눔),
-- 결재 요청 줄마다 장부별 수량 `order_request_allocations`를 남긴다. 합계는 줄 수량과 같아야 하고 요청 뒤에는 더하지 못한다.
-- 둘 다 수정·삭제·비우기 금지. 있는 계좌마다 기본 장부(FVPL, B0001부터 계좌 ID 순)를 만들어서, 장부 배분 없는 요청과
-- 지금까지의 데이터는 그대로 기본 장부 몫이다. 체결은 원장이 기록할 때 `execution_allocations`에 장부별 몫으로 남는다
-- (누적 목표 방식). 장부별 보유·분개는 그 둘에서 다시 계산하는 보기다. 기존 행은 바뀌지 않는다.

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
-- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래한다. 계좌마다 기본 장부가 하나 있고, 장부 배분이 없는 줄은 기본 장부 몫이다.
create table if not exists ledger_books (
    book_id     text primary key check (book_id ~ '^B[0-9]{4}$'),
    company_id  text not null references companies (company_id),
    account_id  text not null references trading_accounts (account_id),
    purpose     text not null check (purpose in ('FVPL', 'FVOCI')),
    fund_source text not null default 'GENERAL' check (fund_source ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    name        text not null check (length(btrim(name)) > 0),
    is_default  boolean not null default false,
    opened_on   date not null,
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now(),
    check (not is_default or purpose = 'FVPL')
);
create unique index if not exists ledger_books_default_key on ledger_books (account_id) where is_default;
create index if not exists ledger_books_company_idx on ledger_books (company_id);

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

-- 장부의 법인은 그 계좌의 법인이어야 한다(명의 = 장부 주인, 12/1 사용자 결정: 다른 법인 몫은 그 법인 계좌로 주문 전에 나눔).
create or replace function ministp_book_company() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from trading_accounts a where a.account_id = new.account_id and a.company_id = new.company_id) then
        raise exception 'book %: account % does not belong to company %', new.book_id, new.account_id, new.company_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 장부 배분의 장부는 요청 계좌의 장부여야 한다.
create or replace function ministp_allocation_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from order_requests q join ledger_books b on b.account_id = q.account_id
                    where q.trade_date = new.trade_date and q.request_no = new.request_no and b.book_id = new.book_id) then
        raise exception 'order request %-%: book % is not a book of the request''s account', new.trade_date,
            new.request_no, new.book_id using errcode = 'check_violation';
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
    if not exists (select 1 from pg_trigger where tgname = 'ledger_books_append_only') then
        create trigger ledger_books_append_only before update or delete on ledger_books
            for each row execute function ministp_forbid_change();
        create trigger ledger_books_no_truncate before truncate on ledger_books
            for each statement execute function ministp_forbid_change();
        create trigger order_request_allocations_append_only before update or delete on order_request_allocations
            for each row execute function ministp_forbid_change();
        create trigger order_request_allocations_no_truncate before truncate on order_request_allocations
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

-- 줄마다 실제로 나눌 장부별 수량: 장부 배분이 있으면 그대로, 없으면 계좌 기본 장부에 줄 수량 전부.
create or replace view order_line_books_v as
select a.trade_date, a.request_no, a.line_no, a.book_id, a.qty, true as specified
  from order_request_allocations a
union all
select l.trade_date, l.request_no, l.line_no, b.book_id, l.qty, false
  from order_request_lines l
  join order_requests q using (trade_date, request_no)
  join ledger_books b on b.account_id = q.account_id and b.is_default
 where not exists (select 1 from order_request_allocations a
                    where a.trade_date = l.trade_date and a.request_no = l.request_no and a.line_no = l.line_no);

comment on table ledger_books is '배분 장부 (법인 × 보유 목적 × 자금 출처·사업부, 그 법인 계좌 하나로 거래, 수정·삭제 불가)';
comment on column ledger_books.book_id is '장부 ID (B와 숫자 4자리)';
comment on column ledger_books.company_id is '법인 ID (계좌의 법인과 같아야 함)';
comment on column ledger_books.account_id is '거래 계좌 ID';
comment on column ledger_books.purpose is '보유 목적 (FVPL 당기손익 / FVOCI 기타포괄손익, 정한 뒤 바꾸지 못함)';
comment on column ledger_books.fund_source is '자금 출처·사업부 (공통코드 FUND_SOURCE, 기본 GENERAL)';
comment on column ledger_books.name is '장부명';
comment on column ledger_books.is_default is '계좌 기본 장부 여부 (계좌마다 하나, 장부 배분 없는 줄의 몫)';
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

create trigger execution_allocations_append_only before update or delete on execution_allocations
    for each row execute function ministp_forbid_change();
create trigger execution_allocations_no_truncate before truncate on execution_allocations
    for each statement execute function ministp_forbid_change();
create trigger unallocated_executions_append_only before update or delete on unallocated_executions
    for each row execute function ministp_forbid_change();
create trigger unallocated_executions_no_truncate before truncate on unallocated_executions
    for each statement execute function ministp_forbid_change();

-- FVOCI 장부 계정 (12/2): 장부 배분 계좌의 FVOCI 장부와 ERP 전표(장부 단위)가 써요. 계좌 원장은 쓰지 않아요.
insert into accounts_chart (code, name, normal_side) values ('1120', 'FVOCI 금융자산', 'D'),
    ('1130', 'FVOCI 금융자산 평가조정', 'D'), ('3110', 'FVOCI 평가손익(기타포괄)', 'C'),
    ('3120', '이익잉여금(FVOCI 처분 대체)', 'C');

insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name, is_default, opened_on, created_by)
select 'B' || lpad((row_number() over (order by account_id))::text, 4, '0'), company_id, account_id, 'FVPL', 'GENERAL',
       '기본 장부', true, opened_on, 'migration'
  from trading_accounts;

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('FUND_SOURCE', '자금 출처·사업부', '배분 장부의 자금 출처나 사업부 (R-120). 법인이 정하는 값이라 코드 관리(STP-4600)에서 더하고 이름을 바꿔요. 장부를 만들 때 이 코드 가운데 하나를 골라요.', 'ledger_books.fund_source', false),
    ('BOOK_PURPOSE', '장부 보유 목적', '배분 장부의 금융자산 분류 (R-120). 장부를 만들 때 정하고 바꾸지 않아요.', 'ledger_books.purpose', true),
    ('RATIO_EVENT', '배분 비율표 이벤트', '배분 비율표 이력의 종류 (R-120). 비율표는 고치지 않고 새로 만들어요.', 'allocation_ratio_events.event', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('FUND_SOURCE', 'GENERAL', '일반 자금', '따로 정하지 않은 자금 (계좌 기본 장부)', 1),
    ('BOOK_PURPOSE', 'FVPL', '당기손익-공정가치', '평가손익과 처분손익을 당기손익으로 (기본 장부)', 1),
    ('BOOK_PURPOSE', 'FVOCI', '기타포괄손익-공정가치', '평가손익은 기타포괄손익, 처분 때 이익잉여금으로 옮김 (최초 지정, 취소 불가)', 2),
    ('RATIO_EVENT', 'DEFAULT', '기본으로', '계좌의 기본 비율표로 정함 (장부를 정하지 않은 매수 줄에 자동 적용)', 1),
    ('RATIO_EVENT', 'NO_DEFAULT', '기본 없앰', '계좌에 기본 비율표를 두지 않음 (장부를 정하지 않은 매수 줄은 기본 장부)', 2),
    ('RATIO_EVENT', 'STOP', '사용 중지', '더는 쓰지 않음. 이미 나눈 요청 줄의 근거로는 남아요', 3),
    ('AUDIT_ACTION', 'BOOK_ADD', '장부 등록', '계좌에 배분 장부(보유 목적·자금 출처)를 만듦', 57),
    ('AUDIT_ACTION', 'RATIO_ADD', '배분 비율표 등록', '계좌에 장부별 비율(합계 100%) 비율표를 만듦', 58),
    ('AUDIT_ACTION', 'RATIO_DEFAULT', '기본 비율표 지정', '계좌의 기본 비율표를 정하거나 없앰', 59),
    ('AUDIT_ACTION', 'RATIO_STOP', '배분 비율표 사용 중지', '비율표를 더는 쓰지 않음', 60),
    ('AUDIT_ACTION', 'ACCOUNT_ALLOCATION', '계좌 배분 여부 변경', '계좌가 장부 배분을 쓰는지(Y/N)를 바꿈', 61),
    ('AUDIT_ACTION', 'FILL_ASSIGN', '미배분 체결 규칙 확정', '결재 요청 없이 나간 주문의 체결을 규칙대로 장부에 나눠 확정', 62);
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
    if not exists (select 1 from allocation_ratios r join ledger_books b on b.account_id = r.account_id
                    where r.ratio_id = new.ratio_id and b.book_id = new.book_id) then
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
comment on column allocation_ratios_v.is_default is '계좌 기본 비율표 여부';
comment on column allocation_ratios_v.created_by is '만든 사람';
comment on column allocation_ratios_v.created_at is '기록 시각';

-- 기본 장부가 아닌 장부와 배분 비율표는 배분 여부가 Y인 계좌에만 (계좌 마스터에서 정함).
create or replace function ministp_account_uses_books(acct text) returns boolean language sql stable as $$
    select coalesce((select uses_books from account_allocation_history where account_id = acct order by id desc limit 1), false)
$$;

create or replace function ministp_allocation_on() returns trigger language plpgsql as $$
begin
    if TG_TABLE_NAME = 'ledger_books' then
        if new.is_default then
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


create trigger allocation_ratios_append_only before update or delete on allocation_ratios
    for each row execute function ministp_forbid_change();
create trigger allocation_ratios_no_truncate before truncate on allocation_ratios
    for each statement execute function ministp_forbid_change();
create trigger allocation_ratio_books_append_only before update or delete on allocation_ratio_books
    for each row execute function ministp_forbid_change();
create trigger allocation_ratio_books_no_truncate before truncate on allocation_ratio_books
    for each statement execute function ministp_forbid_change();
create trigger allocation_ratio_events_append_only before update or delete on allocation_ratio_events
    for each row execute function ministp_forbid_change();
create trigger allocation_ratio_events_no_truncate before truncate on allocation_ratio_events
    for each statement execute function ministp_forbid_change();

create trigger account_allocation_history_append_only before update or delete on account_allocation_history
    for each row execute function ministp_forbid_change();
create trigger account_allocation_history_no_truncate before truncate on account_allocation_history
    for each statement execute function ministp_forbid_change();

-- 마감 점검 단계 '장부 배분' (R-120, 12/2): 증권사 대사 다음, 일 마감 앞. 뒤 단계는 한 칸씩 밀어요(고친 순서는 그대로 뒤로).
update close_steps set sort_order = sort_order + 1 where sort_order >= 7;
insert into close_steps (step_code, name, sort_order, in_use, required, screen, asset_type, description) values
    ('BOOKS', '장부 배분', 7, true, true, 'STP-1410', null, '배분 계좌만: 미배분 체결을 모두 확정했고 계좌 보유 = 장부 보유 합인지 (R-120)')
on conflict (step_code) do nothing;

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

-- 정정의 두 장부는 그 계좌의 장부, 옮겨 받는 장부는 FVOCI가 아니어야 한다. 승인은 요청한 사람이 아닌 사람만.
create or replace function ministp_fix_books() returns trigger language plpgsql as $$
begin
    if exists (select 1 from ledger_books b where b.book_id in (new.from_book, new.to_book)
                and b.account_id <> new.account_id) then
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

create trigger allocation_fixes_append_only before update or delete on allocation_fixes
    for each row execute function ministp_forbid_change();
create trigger allocation_fixes_no_truncate before truncate on allocation_fixes
    for each statement execute function ministp_forbid_change();
create trigger allocation_fix_decisions_append_only before update or delete on allocation_fix_decisions
    for each row execute function ministp_forbid_change();
create trigger allocation_fix_decisions_no_truncate before truncate on allocation_fix_decisions
    for each statement execute function ministp_forbid_change();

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

create trigger book_guides_append_only before update or delete on book_guides
    for each row execute function ministp_forbid_change();
create trigger book_guides_no_truncate before truncate on book_guides
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ALLOC_FIX_STATUS', '배분 정정 상태', '배분 정정의 진행 (R-120). 요청한 사람이 아닌 승인 권한자가 마감 전에 승인하거나 반려해요.', 'allocation_fixes_v.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('ALLOC_FIX_STATUS', 'PENDING', '요청', '승인을 기다림. 그날 마감이 막혀요', 1),
    ('ALLOC_FIX_STATUS', 'APPROVED', '승인', '장부별 원장에 반영됨', 2),
    ('ALLOC_FIX_STATUS', 'REJECTED', '반려', '반영하지 않음', 3),
    ('AUDIT_ACTION', 'FIX_REQUEST', '배분 정정 요청', '체결의 장부 몫을 다른 장부로 옮기자고 사유와 함께 요청', 63),
    ('AUDIT_ACTION', 'FIX_APPROVE', '배분 정정 승인', '요청한 사람이 아닌 승인 권한자가 배분 정정을 승인해 장부에 반영', 64),
    ('AUDIT_ACTION', 'FIX_REJECT', '배분 정정 반려', '배분 정정을 반영하지 않고 사유와 함께 끝냄', 65),
    ('AUDIT_ACTION', 'BOOK_GUIDE', '장부 지침 매핑', '장부에 투자 지침을 매핑(장부 예산: 투자 합계·하루 매수 한도)', 66);
