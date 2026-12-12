-- title: 그룹 공동 매수: 한 바스켓을 그룹 법인 계좌로 주문 전에 나누고, 모두 승인돼야 함께 보낸다
-- erd: 2.32
-- changes-data: code_groups, common_codes
--
-- ERD v2.31 -> v2.32 (스펙 R-127 v1.88, 12/1 사용자 활용 ③ 그룹 공동 매수, 12/5 사용자 결정 '전원 승인 뒤 함께 전송').
-- group_orders(그룹 주문)와 group_order_requests(계좌마다 바스켓 요청 한 건)를 더하고, 뷰 group_orders_v가 묶인 요청들의
-- 상태로 그룹 상태(승인 대기·전송 가능·전송·막힘)를 낸다. 기존 행은 바뀌지 않는다. 코드 그룹 하나(GROUP_ORDER_STATUS)와
-- 감사 행위 하나(GROUP_ORDER)가 는다.

-- 그룹 공동 매수 (ERD v2.32, R-127, 12/1 사용자 활용 ③과 12/5 결정 '전원 승인 뒤 함께 전송'): 한 바스켓을 그룹 법인들의
-- 계좌로 주문 전에 나눈다. 그룹 주문 하나(그룹 주문일마다 번호, 화면 G0001) 아래 계좌마다 바스켓 요청 한 건. 결재는 계좌
-- (법인)마다 지금처럼 하고, 묶인 요청이 모두 승인돼야 어느 계좌든 보낸다. 둘 다 수정·삭제 금지.
create table group_orders (
    group_date   date not null,
    group_no     integer not null check (group_no > 0),
    side         text not null check (side in ('BUY', 'SELL')),
    total_amount bigint not null check (total_amount > 0),
    created_by   text not null references app_users (user_id),
    created_at   timestamptz not null default now(),
    primary key (group_date, group_no)
);

create table group_order_requests (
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

create trigger group_orders_append_only before update or delete on group_orders
    for each row execute function ministp_forbid_change();
create trigger group_orders_no_truncate before truncate on group_orders
    for each statement execute function ministp_forbid_change();
create trigger group_order_requests_append_only before update or delete on group_order_requests
    for each row execute function ministp_forbid_change();
create trigger group_order_requests_no_truncate before truncate on group_order_requests
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('GROUP_ORDER_STATUS', '그룹 주문 상태', '그룹 공동 매수의 진행 (R-127). 묶인 계좌 요청이 모두 승인돼야 보내요.', 'group_orders_v.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('GROUP_ORDER_STATUS', 'WAITING', '승인 대기', '결재를 기다리는 계좌가 있어 아무 계좌도 보내지 않아요', 1),
    ('GROUP_ORDER_STATUS', 'READY', '전송 가능', '모든 계좌가 승인해 계좌마다 보내요', 2),
    ('GROUP_ORDER_STATUS', 'SENT', '전송', '모든 계좌 요청을 보냄', 3),
    ('GROUP_ORDER_STATUS', 'BLOCKED', '막힘', '한 계좌라도 반려·취소·만료되어 나머지도 보내지 않아요', 4),
    ('AUDIT_ACTION', 'GROUP_ORDER', '그룹 공동 매수 요청', '한 바스켓을 그룹 법인 계좌로 나눠 계좌마다 바스켓 결재 요청을 남김', 80);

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
