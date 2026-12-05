-- title: 입출금 장부 지정: 입금·출금·대체·조정이 어느 장부의 돈인지 남겨 장부별 예치금을 본다
-- erd: 2.29
--
-- ERD v2.28 -> v2.29 (스펙 R-120 v1.84, 12/5 전체 리뷰 결함 5와 12/5 사용자 결정 '입출금에 장부 지정').
-- 장부별 원장은 입금·출금·계좌 간 대체·수동 조정을 계좌 공통으로 두어(12/2 결정) 장부별 시산표에 예치금이 체결 결제와
-- 배당만으로 잡혔다. 이제 그 이벤트를 원장이 기록하는 같은 트랜잭션에서 장부 하나를 cash_allocations에 남긴다:
-- 고른 장부, 고르지 않으면 계좌의 기본 장부, 조정 취소는 그 조정의 장부. 행이 있는 이벤트는 장부별 원장에 계좌 전표와
-- 같은 분개의 장부 전표를 만든다.
-- 이미 기록된 입출금·대체·조정은 고르지 않은 것과 같게 계좌의 기본 장부로 채운다(chosen = false). 기존 행은 바뀌지
-- 않는다. 그 이벤트에는 장부 전표가 없었으므로 이미 확정 저장한 장부 전표(v2.27)의 번호·내용은 그대로이고, 마감한 날의
-- 새 장부 전표는 다음 마감 때 저장된다.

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
-- 이미 기록된 입출금·대체·조정: 계좌의 기본 장부로, 금액은 그 이벤트의 계좌 전표가 움직인 증권예치금(1010).
insert into cash_allocations (event_seq, account_id, book_id, amount, chosen)
select e.seq, e.account_id, b.book_id,
       (select coalesce(sum(l.debit - l.credit), 0) from journal_entries j join journal_lines l using (entry_id)
         where j.event_seq = e.seq and l.account_code = '1010'), false
  from ledger_events e
  join ledger_books b on b.account_id = e.account_id and b.is_default
 where e.event_type in ('DepositEvent', 'WithdrawalEvent', 'TransferInEvent', 'TransferOutEvent', 'AdjustmentEvent',
                        'AdjustmentCancelEvent')
 order by e.seq;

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
