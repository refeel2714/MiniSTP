-- title: 채권 주문 결재: 결재 요청·결재 이력·전송 실패, 채권 주문과 요청의 연결
-- erd: 2.43
--
-- ERD v2.42 -> v2.43 (스펙 R-147~R-148 v1.104). 채권 주문을 주식과 같은 권한(주문 작성·주문 승인, 1건 한도, 셀프 승인)으로
-- 결재한다. 결재 요청(bond_order_requests), 결재 이력(bond_order_approvals), 전송 실패(bond_order_send_fails)를 만들고
-- 채권 주문에 그 주문을 낸 요청을 적는다. 세 표 모두 수정·삭제 금지다. 기존 행은 바뀌지 않는다: 이미 낸 채권 주문은
-- 요청 없이 나간 주문으로 남는다.

-- ERD v2.43 (R-147): 채권 주문 결재. 요청 한 건 = 채권 주문 한 건(종목·매매구분·액면·지정가·장부)이다. 주식 요청
-- (order_requests)과 따로 둔다: 수량이 액면이고 가격이 소수이며 검증이 다르다. 권한과 결재 순서는 주식과 같다.
create table bond_order_requests (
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
create index bond_order_requests_account_idx on bond_order_requests (account_id, trade_date);

create table bond_order_approvals (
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
create index bond_order_approvals_request_idx on bond_order_approvals (trade_date, request_no, id);

-- R-148: 승인된 요청을 보내기 직전의 확인에서 걸리면 주문 없이 여기에 사유만 남는다(다시 보내지 않는다).
create table bond_order_send_fails (
    trade_date date not null,
    request_no integer not null,
    reason     text not null check (reason <> ''),
    at         timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references bond_order_requests (trade_date, request_no)
);

alter table bond_orders add column request_date date, add column request_no integer,
    add constraint bond_orders_request_fkey foreign key (request_date, request_no)
        references bond_order_requests (trade_date, request_no),
    add constraint bond_orders_request_key unique (request_date, request_no),
    add constraint bond_orders_request_check check ((request_date is null) = (request_no is null));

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

create trigger bond_order_approvals_flow before insert on bond_order_approvals
    for each row execute function ministp_bond_approval_flow();
create trigger bond_orders_send_flow before insert on bond_orders
    for each row execute function ministp_bond_send_flow();
create trigger bond_order_send_fails_flow before insert on bond_order_send_fails
    for each row execute function ministp_bond_send_flow();

do $$
declare t text;
begin
    foreach t in array array['bond_order_requests', 'bond_order_approvals', 'bond_order_send_fails'] loop
        execute format('create trigger %I before update or delete on %I for each row execute function ministp_forbid_change()',
                       t || '_append_only', t);
        execute format('create trigger %I before truncate on %I for each statement execute function ministp_forbid_change()',
                       t || '_no_truncate', t);
    end loop;
end $$;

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
