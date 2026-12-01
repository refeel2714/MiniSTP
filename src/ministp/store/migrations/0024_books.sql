-- title: 배분 장부와 사전 배분명세: 법인 × 보유 목적 × 자금 출처 장부, 요청 줄마다 장부별 수량
-- erd: 2.24
-- changes-data: code_groups, common_codes
--
-- ERD v2.23 -> v2.24 (스펙 R-118, 12/1 사용자 결정). 운용사 사전배분 원칙을 법인용 '배분 층'으로 넣는 첫 단계.
-- 주문·체결·증권사 대사는 계좌 단위 그대로, 보유·평단·분개·전표를 나눌 단위로 장부 `ledger_books`(법인 × 보유 목적 FVPL·FVOCI
-- × 자금 출처·사업부)를 둔다. 장부는 그 법인 명의 계좌 하나로 거래하고(다른 법인 몫은 그 법인 계좌로 주문 전에 나눔),
-- 결재 요청 줄마다 장부별 수량 `order_request_allocations`를 남긴다. 합계는 줄 수량과 같아야 하고 요청 뒤에는 더하지 못한다.
-- 둘 다 수정·삭제·비우기 금지. 있는 계좌마다 기본 장부(FVPL, B0001부터 계좌 ID 순)를 만들어서, 배분명세 없는 요청과
-- 지금까지의 데이터는 그대로 기본 장부 몫이다. 체결 배분과 장부별 원장은 다음 단계. 기존 행은 바뀌지 않는다.

-- 배분 장부 (ERD v2.24, R-118): 법인 × 보유 목적 × 자금 출처·사업부. 주문·체결·대사는 계좌, 보유·평단·전표는 장부 단위.
-- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래한다. 계좌마다 기본 장부가 하나 있고, 배분명세가 없는 줄은 기본 장부 몫이다.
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

-- 사전 배분명세 (R-118): 요청 줄마다 장부별 수량. 결재 요청 뒤에는 더하지 못하고(줄과 같은 트리거), 요청할 때 합계가 줄 수량과 같아야 한다.
create table if not exists order_request_allocations (
    trade_date  date not null,
    request_no  integer not null,
    line_no     integer not null,
    book_id     text not null references ledger_books (book_id),
    qty         bigint not null check (qty > 0),
    primary key (trade_date, request_no, line_no, book_id),
    foreign key (trade_date, request_no, line_no) references order_request_lines (trade_date, request_no, line_no)
);

-- 장부의 법인은 그 계좌의 법인이어야 한다(명의 = 장부 주인, 12/1 사용자 결정: 다른 법인 몫은 그 법인 계좌로 주문 전에 나눔).
create or replace function ministp_book_company() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from trading_accounts a where a.account_id = new.account_id and a.company_id = new.company_id) then
        raise exception 'book %: account % does not belong to company %', new.book_id, new.account_id, new.company_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 배분명세의 장부는 요청 계좌의 장부여야 한다.
create or replace function ministp_allocation_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from order_requests q join ledger_books b on b.account_id = q.account_id
                    where q.trade_date = new.trade_date and q.request_no = new.request_no and b.book_id = new.book_id) then
        raise exception 'order request %-%: book % is not a book of the request''s account', new.trade_date,
            new.request_no, new.book_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 결재 요청 때 배분명세가 있는 줄은 장부별 수량 합계가 줄 수량과 같아야 한다.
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

-- 줄마다 실제로 나눌 장부별 수량: 배분명세가 있으면 그대로, 없으면 계좌 기본 장부에 줄 수량 전부.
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
comment on column ledger_books.fund_source is '자금 출처·사업부 코드 (기본 GENERAL)';
comment on column ledger_books.name is '장부명';
comment on column ledger_books.is_default is '계좌 기본 장부 여부 (계좌마다 하나, 배분명세 없는 줄의 몫)';
comment on column ledger_books.opened_on is '개설일';
comment on column ledger_books.created_by is '만든 사람';
comment on column ledger_books.created_at is '기록 시각';
comment on table order_request_allocations is '사전 배분명세 (요청 줄마다 장부별 수량, 결재 요청 뒤에는 더하지 못함, 수정·삭제 불가)';
comment on column order_request_allocations.trade_date is '주문일';
comment on column order_request_allocations.request_no is '요청 번호';
comment on column order_request_allocations.line_no is '줄 번호';
comment on column order_request_allocations.book_id is '장부 ID';
comment on column order_request_allocations.qty is '배분 수량';
comment on view order_line_books_v is '요청 줄의 장부별 수량 (배분명세가 없으면 계좌 기본 장부에 전부)';
comment on column order_line_books_v.trade_date is '주문일';
comment on column order_line_books_v.request_no is '요청 번호';
comment on column order_line_books_v.line_no is '줄 번호';
comment on column order_line_books_v.book_id is '장부 ID';
comment on column order_line_books_v.qty is '배분 수량';
comment on column order_line_books_v.specified is '배분명세로 정함 여부 (거짓이면 기본 장부)';

insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name, is_default, opened_on, created_by)
select 'B' || lpad((row_number() over (order by account_id))::text, 4, '0'), company_id, account_id, 'FVPL', 'GENERAL',
       '기본 장부', true, opened_on, 'migration'
  from trading_accounts;

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('BOOK_PURPOSE', '장부 보유 목적', '배분 장부의 금융자산 분류 (R-118). 장부를 만들 때 정하고 바꾸지 않아요.', 'ledger_books.purpose', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('BOOK_PURPOSE', 'FVPL', '당기손익-공정가치', '평가손익과 처분손익을 당기손익으로 (기본 장부)', 1),
    ('BOOK_PURPOSE', 'FVOCI', '기타포괄손익-공정가치', '평가손익은 기타포괄손익, 처분 때 이익잉여금으로 옮김 (최초 지정, 취소 불가)', 2),
    ('AUDIT_ACTION', 'BOOK_ADD', '장부 등록', '계좌에 배분 장부(보유 목적·자금 출처)를 만듦', 57);
