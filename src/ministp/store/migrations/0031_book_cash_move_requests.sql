-- title: 장부 간 자금 대체 승인: 요청으로 남기고 요청한 사람이 아닌 승인 권한자가 승인해야 원장에 기록
-- erd: 2.31
-- changes-data: code_groups, common_codes
--
-- ERD v2.30 -> v2.31 (스펙 R-120 v1.87, 12/5 사용자 결정 '승인 거치기'). v2.30의 장부 간 자금 대체는 명령 한 번으로
-- 원장에 바로 기록하고 감사 기록만 남겼다. 사업부 예산을 옮기는 일이라 배분 정정처럼 요청과 결정으로 나눈다:
-- book_cash_move_requests(요청), book_cash_move_decisions(승인·반려, 승인이면 기록한 원장 대체 번호). 기존 행은 바뀌지
-- 않는다. 이 마이그레이션 전에 바로 기록한 대체는 요청 없이 원장에만 있다. 코드 그룹 하나(BOOK_MOVE_STATUS)와 공통코드 다섯이 는다.

-- 장부 간 자금 대체 요청 (ERD v2.31, R-120 v1.87, 12/5 사용자 결정 '승인 거치기'): 장부 간 대체는 바로 기록하지 않고
-- 요청으로 남긴다. 요청한 사람이 아닌 승인 권한자가 승인하면 그 트랜잭션에서 원장 이벤트(BookCashMoveEvent)가 기록되고
-- 결정 행에 그 대체 번호가 남는다. 결정 전에는 그날 마감이 막힌다. 번호는 대체일마다 1부터(M0001). 둘 다 수정·삭제 금지.
create table book_cash_move_requests (
    move_date    date not null,
    move_no      integer not null check (move_no > 0),
    account_id   text not null references trading_accounts (account_id),
    from_book    text not null references ledger_books (book_id),
    to_book      text not null references ledger_books (book_id),
    amount       bigint not null check (amount > 0),
    memo         text not null check (length(btrim(memo)) > 0),
    requested_by text not null check (requested_by <> ''),
    requested_at timestamptz not null default now(),
    primary key (move_date, move_no),
    check (from_book <> to_book)
);
create index book_cash_move_requests_account_idx on book_cash_move_requests (account_id, move_date);

create table book_cash_move_decisions (
    move_date   date not null,
    move_no     integer not null,
    decision    text not null,
    decided_by  text not null check (decided_by <> ''),
    reason      text check (reason is null or length(btrim(reason)) > 0),
    move_id     bigint unique,
    decided_at  timestamptz not null default now(),
    primary key (move_date, move_no),
    foreign key (move_date, move_no) references book_cash_move_requests (move_date, move_no),
    check (decision = 'APPROVED' or reason is not null),
    check ((decision = 'APPROVED') = (move_id is not null))
);

-- 요청의 두 장부는 그 계좌의 장부, 승인은 요청한 사람이 아닌 사람만.
create or replace function ministp_book_cash_move_request() returns trigger language plpgsql as $$
begin
    if (select count(*) from ledger_books b where b.account_id = new.account_id
         and b.book_id in (new.from_book, new.to_book)) <> 2 then
        raise exception 'book cash move request %-%: books must be two books of account %', new.move_date, new.move_no,
            new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_book_cash_move_decider() returns trigger language plpgsql as $$
begin
    if new.decision not in ('APPROVED', 'REJECTED') then   -- 요청(PENDING)은 결정이 없는 상태라 행이 없어요
        raise exception 'book cash move request %-%: decision % is not APPROVED or REJECTED', new.move_date, new.move_no,
            new.decision using errcode = 'check_violation';
    end if;
    if new.decision = 'APPROVED' and new.decided_by = (select requested_by from book_cash_move_requests
                                                       where move_date = new.move_date and move_no = new.move_no) then
        raise exception 'book cash move request %-%: the requester cannot approve it', new.move_date, new.move_no
            using errcode = 'insufficient_privilege';
    end if;
    return new;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'book_cash_move_requests_books') then
        create trigger book_cash_move_requests_books before insert on book_cash_move_requests
            for each row execute function ministp_book_cash_move_request();
        create trigger book_cash_move_decisions_decider before insert on book_cash_move_decisions
            for each row execute function ministp_book_cash_move_decider();
    end if;
end $$;

-- 장부 간 자금 대체 요청의 지금 상태: 결정이 없으면 요청(PENDING).
create or replace view book_cash_move_requests_v as
select r.move_date, r.move_no, r.account_id, r.from_book, r.to_book, r.amount, r.memo, r.requested_by, r.requested_at,
       coalesce(d.decision, 'PENDING') as status, d.decided_by, d.reason as decision_reason, d.decided_at, d.move_id
  from book_cash_move_requests r left join book_cash_move_decisions d using (move_date, move_no);

create trigger book_cash_move_requests_append_only before update or delete on book_cash_move_requests
    for each row execute function ministp_forbid_change();
create trigger book_cash_move_requests_no_truncate before truncate on book_cash_move_requests
    for each statement execute function ministp_forbid_change();
create trigger book_cash_move_decisions_append_only before update or delete on book_cash_move_decisions
    for each row execute function ministp_forbid_change();
create trigger book_cash_move_decisions_no_truncate before truncate on book_cash_move_decisions
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('BOOK_MOVE_STATUS', '장부 간 대체 상태', '장부 간 자금 대체 요청의 진행 (R-120). 요청한 사람이 아닌 승인 권한자가 마감 전에 승인하거나 반려해요.', 'book_cash_move_requests_v.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('BOOK_MOVE_STATUS', 'PENDING', '요청', '승인을 기다림. 그날 마감이 막혀요', 1),
    ('BOOK_MOVE_STATUS', 'APPROVED', '승인', '원장에 장부 간 대체로 기록됨', 2),
    ('BOOK_MOVE_STATUS', 'REJECTED', '반려', '기록하지 않음', 3),
    ('AUDIT_ACTION', 'BOOK_CASH_MOVE_REQUEST', '장부 간 자금 대체 요청', '장부 사이에 예치금을 옮기자고 요청함 (승인 전에는 장부 그대로)', 78),
    ('AUDIT_ACTION', 'BOOK_CASH_MOVE_REJECT', '장부 간 자금 대체 반려', '장부 간 자금 대체 요청을 사유와 함께 반려함', 79);

comment on table book_cash_move_requests is '장부 간 자금 대체 요청 (같은 계좌의 장부 사이에 예치금을 옮기자는 요청, 승인돼야 원장에 기록, 수정·삭제 불가)';
comment on column book_cash_move_requests.move_date is '대체일';
comment on column book_cash_move_requests.move_no is '대체 요청 번호 (대체일마다 1부터)';
comment on column book_cash_move_requests.account_id is '계좌 ID';
comment on column book_cash_move_requests.from_book is '보내는 장부';
comment on column book_cash_move_requests.to_book is '받는 장부';
comment on column book_cash_move_requests.amount is '금액';
comment on column book_cash_move_requests.memo is '적요';
comment on column book_cash_move_requests.requested_by is '요청한 사람';
comment on column book_cash_move_requests.requested_at is '요청 시각';
comment on table book_cash_move_decisions is '장부 간 자금 대체 결정 (승인은 요청한 사람이 아닌 승인 권한자, 요청마다 한 번, 수정·삭제 불가)';
comment on column book_cash_move_decisions.move_date is '대체일';
comment on column book_cash_move_decisions.move_no is '대체 요청 번호';
comment on column book_cash_move_decisions.decision is '결정 (승인·반려)';
comment on column book_cash_move_decisions.decided_by is '결정한 사람';
comment on column book_cash_move_decisions.reason is '결정 사유 (반려는 필수)';
comment on column book_cash_move_decisions.move_id is '원장 대체 번호 (승인하면 기록한 BookCashMoveEvent)';
comment on column book_cash_move_decisions.decided_at is '결정 시각';
comment on view book_cash_move_requests_v is '장부 간 자금 대체 요청의 지금 상태 (결정이 없으면 요청)';
comment on column book_cash_move_requests_v.move_date is '대체일';
comment on column book_cash_move_requests_v.move_no is '대체 요청 번호';
comment on column book_cash_move_requests_v.account_id is '계좌 ID';
comment on column book_cash_move_requests_v.from_book is '보내는 장부';
comment on column book_cash_move_requests_v.to_book is '받는 장부';
comment on column book_cash_move_requests_v.amount is '금액';
comment on column book_cash_move_requests_v.memo is '적요';
comment on column book_cash_move_requests_v.requested_by is '요청한 사람';
comment on column book_cash_move_requests_v.requested_at is '요청 시각';
comment on column book_cash_move_requests_v.status is '상태 (요청·승인·반려)';
comment on column book_cash_move_requests_v.decided_by is '결정한 사람';
comment on column book_cash_move_requests_v.decision_reason is '결정 사유';
comment on column book_cash_move_requests_v.decided_at is '결정 시각';
comment on column book_cash_move_requests_v.move_id is '원장 대체 번호';
