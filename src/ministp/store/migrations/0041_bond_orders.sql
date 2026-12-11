-- title: 채권 주문: 주문 의도·접수 결과·취소, 채권 대사 항목
-- erd: 2.41
-- changes-data: common_codes
--
-- ERD v2.40 -> v2.41 (스펙 R-140~R-142 v1.100). 채권 원장의 셋째 단계다. 채권 주문을 주식 주문과 따로 남기는 세 표
-- (bond_orders, bond_order_acks, bond_order_cancels, 모두 수정·삭제 금지)를 만들고 대사 항목 공통코드 둘을 더한다.
-- 기존 행은 바뀌지 않는다. 적용 직후 채권 주문은 없다.

-- ERD v2.41 (R-140): 채권 주문. 주식 주문(oms_orders)과 따로 둔다: 수량이 액면이고 가격이 소수(액면 10,000원당)이며
-- 당일 결제라 주문가능 금액의 계산이 다르다. 의도를 먼저 저장하고(bond_orders) 증권사 접수 결과(bond_order_acks)와
-- 미체결 잔량 취소(bond_order_cancels)를 따로 남긴다. 체결은 원장의 채권 체결 이벤트이고 체결 ID가 '주문번호-순번'이다.
create table bond_orders (
    client_id   text primary key,
    trade_date  date not null,
    symbol      text not null references instruments (symbol),
    side        text not null check (side in ('BUY', 'SELL')),
    face        bigint not null check (face > 0 and face % 1000 = 0),
    limit_price numeric(9, 2) not null check (limit_price > 0),
    created_at  timestamptz not null default now(),
    account_id  text not null references trading_accounts (account_id)
);
create index bond_orders_day_idx on bond_orders (account_id, trade_date);

create table bond_order_acks (
    client_id  text primary key references bond_orders (client_id),
    outcome    text not null check (outcome in ('ACCEPTED', 'REJECTED')),
    order_no   text,
    org_no     text,
    detail     text,
    created_at timestamptz not null default now(),
    check ((outcome = 'ACCEPTED') = (order_no is not null))
);

create table bond_order_cancels (
    client_id     text primary key references bond_orders (client_id),
    canceled_face bigint not null check (canceled_face > 0),
    created_at    timestamptz not null default now()
);

do $$
declare t text;
begin
    foreach t in array array['bond_orders', 'bond_order_acks', 'bond_order_cancels'] loop
        execute format('create trigger %I before update or delete on %I for each row execute function ministp_forbid_change()',
                       t || '_append_only', t);
        execute format('create trigger %I before truncate on %I for each statement execute function ministp_forbid_change()',
                       t || '_no_truncate', t);
    end loop;
end $$;

insert into common_codes (group_id, code, name, description, sort_order) values
    ('RECON_ITEM', 'BOND_FACE', '채권 보유 액면', '종목별 (R-142)', 6),
    ('RECON_ITEM', 'BOND_EXEC_FACE', '채권 체결 액면', '그날 체결된 액면 (R-142)', 7);

comment on table bond_orders is '채권 주문 의도 (증권사 전송 전 기록)';
comment on column bond_orders.client_id is '내부 주문번호 (B + 매매일 + 순번)';
comment on column bond_orders.trade_date is '매매일';
comment on column bond_orders.symbol is '종목번호';
comment on column bond_orders.side is '매매구분 (공통코드 ORDER_SIDE)';
comment on column bond_orders.face is '주문 액면 (1,000원 단위)';
comment on column bond_orders.limit_price is '지정가 (액면 10,000원당 원, 경과이자 포함)';
comment on column bond_orders.created_at is '기록 시각';
comment on column bond_orders.account_id is '계좌 ID';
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
