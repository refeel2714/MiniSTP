-- title: 장부 전표 확정 저장: 일 마감 때 장부별 분개를 수정 금지 표에 남김, FVOCI 장부 매수는 주식만(DB)
-- erd: 2.27
--
-- ERD v2.26 -> v2.27 (스펙 R-120 v1.79, 12/5 전체 리뷰 결함 3과 12/5 사용자 결정 '일 마감 때 확정 저장').
-- 장부 배분 계좌의 공식 전표인 장부 전표는 지금까지 저장하지 않고 볼 때마다 다시 계산했다. 수정 금지와 저장 = 재생
-- 대조의 밖이었고, ERP로 내보낸 전표가 나중에 달라져도 알 수 없었다. 이제 일 마감 이벤트를 기록하는 트랜잭션에서
-- 그날까지의 장부 전표 가운데 아직 저장하지 않은 것을 `book_journal_entries`·`book_journal_lines`에 확정한다.
-- 마감 전에는 지금처럼 다시 계산한다(배분 정정·미배분 확정 반영). 둘 다 수정·삭제·비우기 금지, 대차는 커밋 때 확인,
-- 장부는 그 계좌의 장부만. 적용 직후에는 표가 비어 있고, 이미 마감한 날의 장부 전표는 다음 마감 때 함께 저장된다.
-- 같이: 요청 줄의 장부 배분 트리거 `ministp_allocation_book`이 FVOCI 장부로 사는 ETF 줄을 거부한다(프로그램 검사는
-- v1.75부터). 기존 행은 바뀌지 않는다.

-- 장부 전표 확정 저장 (ERD v2.27, R-120, 12/5 사용자 결정 '일 마감 때 확정 저장'). 장부별 원장의 분개는 계좌 원장
-- 이벤트와 체결 배분에서 다시 계산하는 값이라, 마감 전에는 배분 정정·미배분 확정이 그대로 반영된다. 일 마감 이벤트를
-- 기록하는 트랜잭션에서 그날까지의 장부 전표 가운데 아직 저장하지 않은 것을 여기에 확정해 남긴다. 전표 번호는 계좌 원장
-- 이벤트 번호 + 그 이벤트가 만든 장부 전표의 차례(ERP 증빙번호 MSTP-<이벤트>-<차례>와 같음). 저장한 뒤에는 다시 계산한
-- 값과 같아야 하고(verify, 다음 마감, ERP 내보내기가 대조), ERP 장부 단위 전표는 저장한 것만 내보낸다. 수정·삭제 금지.
create table book_journal_entries (
    account_id   text not null references trading_accounts (account_id),
    event_seq    bigint not null,
    entry_no     integer not null check (entry_no > 0),
    book_id      text not null references ledger_books (book_id),
    entry_date   date not null,
    kind         text not null check (kind <> ''),
    source_id    text not null,
    symbol       text not null default '',
    reverses_seq bigint,
    reverses_no  integer,
    closed_on    date not null,
    recorded_at  timestamptz not null default now(),
    primary key (account_id, event_seq, entry_no),
    foreign key (event_seq, account_id) references ledger_events (seq, account_id),
    foreign key (account_id, reverses_seq, reverses_no)
        references book_journal_entries (account_id, event_seq, entry_no),
    check ((reverses_seq is null) = (reverses_no is null)),
    check (entry_date <= closed_on)
);
create index book_journal_entries_date_idx on book_journal_entries (account_id, entry_date);
create index book_journal_entries_book_idx on book_journal_entries (book_id, entry_date);

create table book_journal_lines (
    account_id   text not null,
    event_seq    bigint not null,
    entry_no     integer not null,
    line_no      integer not null check (line_no > 0),
    account_code text not null references accounts_chart (code),
    debit        bigint not null default 0 check (debit >= 0),
    credit       bigint not null default 0 check (credit >= 0),
    primary key (account_id, event_seq, entry_no, line_no),
    foreign key (account_id, event_seq, entry_no)
        references book_journal_entries (account_id, event_seq, entry_no),
    check ((debit = 0) <> (credit = 0))
);

-- 장부 전표의 장부는 그 계좌의 장부, 확정한 마감일은 그 계좌가 실제로 마감한 날이어야 한다.
create or replace function ministp_book_entry_book() returns trigger language plpgsql as $$
begin
    if not exists (select 1 from day_closes c where c.account_id = new.account_id and c.date = new.closed_on) then
        raise exception 'book journal entry %-%: account % has no day close on %', new.event_seq, new.entry_no,
            new.account_id, new.closed_on using errcode = 'check_violation';
    end if;
    if not exists (select 1 from ledger_books b where b.book_id = new.book_id and b.account_id = new.account_id) then
        raise exception 'book journal entry %-%: book % is not a book of account %', new.event_seq, new.entry_no,
            new.book_id, new.account_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

-- 장부 전표도 줄이 있고 차변 합 = 대변 합이어야 한다 (커밋 때 확인, 계좌 전표의 R-50과 같음).
create or replace function ministp_check_book_entry_balance() returns trigger language plpgsql as $$
declare
    dr bigint; cr bigint; n int;
begin
    select coalesce(sum(debit), 0), coalesce(sum(credit), 0), count(*) into dr, cr, n
      from book_journal_lines
     where account_id = new.account_id and event_seq = new.event_seq and entry_no = new.entry_no;
    if n = 0 or dr <> cr then
        raise exception 'book journal entry %-% unbalanced: % lines, debit %, credit %', new.event_seq,
            new.entry_no, n, dr, cr using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'book_journal_entries_book') then
        create trigger book_journal_entries_book before insert on book_journal_entries
            for each row execute function ministp_book_entry_book();
        create constraint trigger book_journal_entries_balanced after insert on book_journal_entries
            deferrable initially deferred for each row execute function ministp_check_book_entry_balance();
        create constraint trigger book_journal_lines_balanced after insert on book_journal_lines
            deferrable initially deferred for each row execute function ministp_check_book_entry_balance();
    end if;
end $$;

comment on table book_journal_entries is '장부 전표 (일 마감 때 확정 저장한 장부별 분개, 수정·삭제 불가)';
comment on column book_journal_entries.account_id is '계좌 ID';
comment on column book_journal_entries.event_seq is '원장 이벤트 순번';
comment on column book_journal_entries.entry_no is '전표 차례 (그 이벤트가 만든 장부 전표 중 몇 번째, 1부터)';
comment on column book_journal_entries.book_id is '장부 ID';
comment on column book_journal_entries.entry_date is '회계일';
comment on column book_journal_entries.kind is '전표 유형';
comment on column book_journal_entries.source_id is '원천 참조 (체결번호 등)';
comment on column book_journal_entries.symbol is '종목코드 (종목과 무관한 전표는 빈 값)';
comment on column book_journal_entries.reverses_seq is '되돌리는 전표의 이벤트 순번 (평가 환입)';
comment on column book_journal_entries.reverses_no is '되돌리는 전표의 차례';
comment on column book_journal_entries.closed_on is '확정한 마감일 (이 전표를 저장한 일 마감)';
comment on column book_journal_entries.recorded_at is '기록 시각';
comment on table book_journal_lines is '장부 전표 명세 (차변·대변 라인, 수정·삭제 불가)';
comment on column book_journal_lines.account_id is '계좌 ID';
comment on column book_journal_lines.event_seq is '원장 이벤트 순번';
comment on column book_journal_lines.entry_no is '전표 차례';
comment on column book_journal_lines.line_no is '라인 번호';
comment on column book_journal_lines.account_code is '계정코드';
comment on column book_journal_lines.debit is '차변 금액';
comment on column book_journal_lines.credit is '대변 금액';

create trigger book_journal_entries_append_only before update or delete on book_journal_entries
    for each row execute function ministp_forbid_change();
create trigger book_journal_entries_no_truncate before truncate on book_journal_entries
    for each statement execute function ministp_forbid_change();
create trigger book_journal_lines_append_only before update or delete on book_journal_lines
    for each row execute function ministp_forbid_change();
create trigger book_journal_lines_no_truncate before truncate on book_journal_lines
    for each statement execute function ministp_forbid_change();

-- 장부 배분의 장부는 요청 계좌의 장부여야 한다. FVOCI 장부로 사는 줄은 주식(지분상품)만 (v2.27, R-120:
-- ETF 같은 수익증권은 FVOCI로 지정할 수 없다, K-IFRS 1109 4.1.4·5.7.5. 프로그램 검사 `check_fvoci_eligible`의 DB 쪽).
create or replace function ministp_allocation_book() returns trigger language plpgsql as $$
declare kind text;
begin
    if not exists (select 1 from order_requests q join ledger_books b on b.account_id = q.account_id
                    where q.trade_date = new.trade_date and q.request_no = new.request_no and b.book_id = new.book_id) then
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
