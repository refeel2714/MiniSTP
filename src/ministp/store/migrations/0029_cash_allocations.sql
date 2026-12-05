-- title: 입출금 장부 지정: 입금·출금·대체·조정이 어느 장부의 돈인지 남겨 장부별 예치금을 본다
-- erd: 2.29
--
-- ERD v2.28 -> v2.29 (스펙 R-120 v1.84, 12/5 전체 리뷰 결함 5와 12/5 사용자 결정 '입출금에 장부 지정').
-- 장부별 원장은 입금·출금·계좌 간 대체·수동 조정을 계좌 공통으로 두어(12/2 결정) 장부별 시산표에 예치금이 체결 결제와
-- 배당만으로 잡혔다. 이제 그 이벤트를 원장이 기록하는 같은 트랜잭션에서 장부 하나를 cash_allocations에 남긴다:
-- 고른 장부, 고르지 않으면 계좌의 기본 장부, 조정 취소는 그 조정의 장부. 행이 있는 이벤트는 장부별 원장에 계좌 전표와
-- 같은 분개의 장부 전표를 만든다. 기존 행은 바뀌지 않고, 이 표가 생기기 전의 입출금·대체·조정은 행이 없어 전처럼
-- 계좌 공통(장부 미지정)으로 남는다: 이미 확정 저장한 장부 전표(v2.27)는 달라지지 않는다.

create table cash_allocations (
    event_seq   bigint primary key references ledger_events (seq),
    account_id  text not null references trading_accounts (account_id),
    book_id     text not null references ledger_books (book_id),
    amount      bigint not null check (amount <> 0),
    chosen      boolean not null,
    recorded_at timestamptz not null default now(),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id)
);
create index cash_allocations_book_idx on cash_allocations (book_id);

-- 장부는 그 계좌의 장부, 이벤트는 그 계좌의 입출금·대체·조정 이벤트여야 한다.
create or replace function ministp_cash_allocation() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from ledger_books b where b.book_id = new.book_id and b.account_id = new.account_id) then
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

create trigger cash_allocations_book before insert on cash_allocations
    for each row execute function ministp_cash_allocation();
create trigger cash_allocations_append_only before update or delete on cash_allocations
    for each row execute function ministp_forbid_change();
create trigger cash_allocations_no_truncate before truncate on cash_allocations
    for each statement execute function ministp_forbid_change();

comment on table cash_allocations is '입출금 장부 지정 (입금·출금·대체·조정 이벤트마다 어느 장부의 돈인지, 원장이 기록할 때 함께, 수정·삭제 불가)';
comment on column cash_allocations.event_seq is '원장 이벤트 순번';
comment on column cash_allocations.account_id is '계좌 ID';
comment on column cash_allocations.book_id is '장부 ID';
comment on column cash_allocations.amount is '예수금 증감 (들어오면 +, 나가면 −, 세금 뗀 뒤)';
comment on column cash_allocations.chosen is '장부를 사람이 골랐는지 (false = 기본 장부나 조정의 장부로 자동)';
comment on column cash_allocations.recorded_at is '기록 시각';
