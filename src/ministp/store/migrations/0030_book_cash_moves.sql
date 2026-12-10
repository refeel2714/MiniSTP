-- title: 장부 간 자금 대체: 같은 계좌의 장부 사이에 예치금을 옮기는 원장 이벤트
-- erd: 2.30
-- changes-data: common_codes
--
-- ERD v2.29 -> v2.30 (스펙 R-120 v1.85, 12/5 결함 5의 다음 단계). 입출금에 장부를 남기게 되어(v2.29) 장부마다
-- 예치금이 생겼다. 한 장부의 돈을 다른 장부로 옮기는 원장 이벤트 BookCashMoveEvent를 더한다: 증권사에서는
-- 아무것도 움직이지 않아 계좌 전표·예수금·기준가는 그대로이고, 장부별 원장에 보내는 장부(차 투자원금 / 대 증권예치금)와
-- 받는 장부(차 증권예치금 / 대 투자원금) 전표 한 쌍이 생긴다. 대체 번호는 이벤트 하나에 하나(부분 유일 인덱스),
-- 두 장부는 그 계좌의 서로 다른 장부여야 한다(트리거). 기존 행은 바뀌지 않고 공통코드 셋이 는다.

create unique index ledger_events_book_cash_move_key on ledger_events ((payload ->> 'move_id'))
    where event_type = 'BookCashMoveEvent';

-- 장부 간 자금 대체(ERD v2.30, R-120 v1.85)의 두 장부는 그 계좌의 서로 다른 장부, 금액은 0보다 커야 한다.
create or replace function ministp_book_cash_move() returns trigger language plpgsql as $$
begin
    if new.payload ->> 'from_book' = new.payload ->> 'to_book'
       or coalesce((new.payload ->> 'amount')::bigint, 0) <= 0
       or (select count(*) from ledger_books b where b.account_id = new.account_id
            and b.book_id in (new.payload ->> 'from_book', new.payload ->> 'to_book')) <> 2 then
        raise exception 'book cash move %: needs two different books of account % and a positive amount',
            new.payload ->> 'move_id', new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

create trigger ledger_events_book_cash_move before insert on ledger_events
    for each row when (new.event_type = 'BookCashMoveEvent') execute function ministp_book_cash_move();

insert into common_codes (group_id, code, name, description, sort_order) values
    ('EVENT_TYPE', 'BookCashMoveEvent', '장부 간 자금 대체', '같은 계좌의 장부 사이에 예치금을 옮김, 계좌 전표 없음 (R-120)', 19),
    ('JOURNAL_KIND', 'BOOK_CASH_MOVE', '장부 간 자금 대체', '장부별 원장에만, 보내는 장부와 받는 장부의 전표 한 쌍', 17),
    ('AUDIT_ACTION', 'BOOK_CASH_MOVE', '장부 간 자금 대체', '같은 계좌의 한 장부에서 다른 장부로 예치금을 옮김', 77);
