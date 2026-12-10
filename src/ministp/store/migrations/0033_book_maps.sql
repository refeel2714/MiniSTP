-- title: 법인·계좌·장부 매핑: 계좌의 법인은 거래 전까지만 바꾸고, 장부는 법인 아래 만들어 계좌에 매핑
-- erd: 2.33
-- changes-data: common_codes
--
-- ERD v2.32 -> v2.33 (스펙 R-125, 처음 초안은 v2.26 -> v2.27이었고 12/12 통합 때 리뷰 보완 0027~0032 뒤로 옮김, 12/5 사용자 결정 '매핑 테이블로 바꾸기'). 지금까지 계좌는 등록할 때 법인이 정해져
-- 바뀌지 않았고, 장부는 계좌 아래에서 만들어 그 계좌에 묶였다. 매핑 관리 화면(STP-4420)에서 법인 | 전체 계좌 | 매핑 계좌,
-- 계좌 | 전체 장부 | 매핑 장부로 추가·삭제하려고 둘을 바꾼다.
--
-- 계좌의 법인: `trading_accounts.company_id`를 비울 수 있게 하고(법인 미지정 계좌), 수정 금지 트리거를 좁힌 보호
-- 트리거로 바꾼다. 바뀌는 칸은 법인 하나뿐이고, 그 계좌에 원장 이벤트·주문 요청·주문이 하나라도 있으면 거부한다
-- (거래 전까지만). 다른 칸 수정과 삭제·비우기는 여전히 금지. 바꿀 때마다 `account_company_history`에 한 행.
-- 법인이 없는 계좌에는 주문 요청·주문을 넣지 못한다.
--
-- 장부의 계좌: 장부는 법인 소속 그대로(`ledger_books.company_id`)이고, 어느 계좌로 거래하는지는 매핑 이력
-- `account_book_maps`(매핑·해제 행을 쌓음, 마지막 행이 지금 상태)로 정한다. 장부 하나는 한 번에 계좌 하나, 그 계좌는
-- 장부와 같은 법인이어야 한다. 해제는 그 계좌에서 주문 요청 배분·체결 배분·배분 정정이 없고 사용 중인 비율표에 없을
-- 때만. `ledger_books.account_id`는 '처음 매핑한 계좌'가 되어 비울 수 있다(계좌 없이 법인 아래 만든 장부).
-- 기본 장부는 계좌의 것이라 처음 계좌에 매핑된 채로 만들고, 계좌의 법인이 바뀔 때만 빠진다. 계좌·법인마다 기본 장부는
-- 하나(유일 인덱스를 계좌 + 법인으로). 지금 매핑은 뷰 `ledger_books_v`, 트리거는 함수 `ministp_book_account`로 읽는다.
--
-- 있는 행은 바뀌지 않는다. 있는 장부마다 지금 계좌로 매핑 행 하나, 있는 계좌마다 지금 법인으로 이력 행 하나를 넣어
-- 적용 직후 동작은 전과 같다. common_codes는 감사 행위 둘이 는다.

alter table trading_accounts alter column company_id drop not null;
alter table ledger_books alter column account_id drop not null;
drop index if exists ledger_books_default_key;
create unique index if not exists ledger_books_default_key on ledger_books (account_id, company_id) where is_default;

create table account_company_history (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    company_id  text references companies (company_id),
    reason      text check (reason is null or length(btrim(reason)) > 0),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now()
);
create index account_company_history_account_idx on account_company_history (account_id, id);

create table account_book_maps (
    id          bigserial primary key,
    account_id  text not null references trading_accounts (account_id),
    book_id     text not null references ledger_books (book_id),
    mapped      boolean not null,
    reason      text check (reason is null or length(btrim(reason)) > 0),
    actor       text not null check (actor <> ''),
    at          timestamptz not null default now()
);
create index account_book_maps_book_idx on account_book_maps (book_id, id);
create index account_book_maps_account_idx on account_book_maps (account_id, id);

insert into account_company_history (account_id, company_id, reason, actor, at)
select account_id, company_id, '계좌 등록 (ERD v2.33 전)', 'migration', created_at from trading_accounts order by account_id;
insert into account_book_maps (account_id, book_id, mapped, reason, actor, at)
select account_id, book_id, true, '장부 등록 (ERD v2.33 전)', created_by, created_at from ledger_books order by book_id;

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

-- 장부를 만들 때: 계좌를 적으면 그 계좌의 법인과 같아야 하고, 기본 장부는 계좌가 있어야 한다.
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

-- 장부 배분의 장부는 요청 계좌에 매핑된 장부여야 하고, FVOCI 장부로는 주식만 산다(0027_book_journal 규칙 그대로).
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

-- 정정의 두 장부는 그 계좌에 매핑된 장부, 옮겨 받는 장부는 FVOCI가 아니어야 한다.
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

-- 비율표의 장부는 비율표 계좌에 매핑된 장부여야 한다.
create or replace function ministp_ratio_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from allocation_ratios r
                    where r.ratio_id = new.ratio_id and r.account_id = ministp_book_account(new.book_id)) then
        raise exception 'allocation ratio %: book % is not a book of the ratio''s account', new.ratio_id, new.book_id
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 기본 장부가 아닌 장부를 계좌에 붙여 만들 때와 비율표는 배분 여부 Y 계좌에만 (매핑은 ministp_book_map이 따로 확인).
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

-- 리뷰 보완 0027~0032가 만든 트리거도 장부의 계좌를 ledger_books.account_id(처음 매핑한 계좌) 대신 지금 매핑으로 읽는다.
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

drop trigger trading_accounts_append_only on trading_accounts;
create trigger trading_accounts_guard before update or delete on trading_accounts
    for each row execute function ministp_guard_trading_accounts();
create trigger account_company_history_append_only before update or delete on account_company_history
    for each row execute function ministp_forbid_change();
create trigger account_company_history_no_truncate before truncate on account_company_history
    for each statement execute function ministp_forbid_change();
create trigger account_book_maps_append_only before update or delete on account_book_maps
    for each row execute function ministp_forbid_change();
create trigger account_book_maps_no_truncate before truncate on account_book_maps
    for each statement execute function ministp_forbid_change();
create trigger account_book_maps_check before insert on account_book_maps
    for each row execute function ministp_book_map();
create trigger order_requests_account_company before insert on order_requests
    for each row execute function ministp_account_has_company();
create trigger oms_orders_account_company before insert on oms_orders
    for each row execute function ministp_account_has_company();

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

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'ACCOUNT_COMPANY', '계좌 법인 매핑', '거래 전 계좌를 법인에 매핑하거나 뺌 (장부 매핑도 함께 바뀜)', 77),
    ('AUDIT_ACTION', 'BOOK_MAP', '장부 계좌 매핑', '법인 장부를 같은 법인 계좌에 매핑하거나 뺌', 78);

comment on column trading_accounts.company_id is '법인 ID (비면 법인 미지정, 거래 전까지만 바꿈)';
comment on table ledger_books is '배분 장부 (법인 × 보유 목적 × 자금 출처·사업부, 그 법인 계좌 하나에 매핑해 거래, 수정·삭제 불가)';
comment on column ledger_books.company_id is '법인 ID';
comment on column ledger_books.account_id is '처음 매핑한 계좌 ID (기본 장부는 그 계좌의 것, 지금 매핑은 ledger_books_v)';
comment on column ledger_books.is_default is '기본 장부 여부 (계좌·법인마다 하나, 장부 배분 없는 줄의 몫)';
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
