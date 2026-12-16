-- title: 저장 바스켓: 이름 붙인 종목·배분 비율 묶음(판)을 바스켓 시뮬레이션·그룹 공동 매수에서 불러옴
-- erd: 2.52
-- changes-data: common_codes
--
-- ERD v2.51 -> v2.52 (스펙 R-159). 표 둘(saved_baskets, saved_basket_lines)과 뷰 하나(saved_baskets_v),
-- 감사 행위 BASKET_SAVE 하나를 더한다. 적용 직후에는 행이 없어 동작은 전과 같다. 기존 행은 바뀌지 않는다.

-- 저장 바스켓 (ERD v2.52, R-159, 11/24 사용자 '게이트 뒤: 저장'): 자주 쓰는 종목·배분 비율 묶음에 이름을 붙여 두고
-- 바스켓 시뮬레이션(STP-1310)·그룹 공동 매수(STP-1320)의 처음 구성으로 불러온다. 법인 전체가 같이 쓰고(계좌 없음),
-- 바스켓 ID(S0001)마다 판을 쌓는다(고치면 다음 판, 삭제는 사용 안 함 판). 둘 다 수정·삭제 금지.
create table if not exists saved_baskets (
    basket_id   text not null check (basket_id ~ '^S[0-9]{4}$'),
    version     integer not null check (version > 0),
    name        text not null check (length(btrim(name)) between 1 and 40),
    note        text not null default '' check (length(note) <= 200),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (basket_id, version)
);

create table if not exists saved_basket_lines (
    basket_id   text not null,
    version     integer not null,
    symbol      text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    weight_pct  numeric(5, 2) not null check (weight_pct > 0 and weight_pct <= 100),
    primary key (basket_id, version, symbol),
    foreign key (basket_id, version) references saved_baskets (basket_id, version)
);

-- 바스켓마다 마지막 판 (삭제한 바스켓은 in_use = false인 판이 마지막이에요).
create or replace view saved_baskets_v as
select distinct on (b.basket_id) b.basket_id, b.version, b.name, b.note, b.in_use, b.set_by, b.created_at,
       (select count(*) from saved_basket_lines l where l.basket_id = b.basket_id and l.version = b.version)::integer
           as line_count
  from saved_baskets b order by b.basket_id, b.version desc;

-- 쓰는 판은 줄이 있고 배분 비율 합계가 100, 사용 안 함 판은 줄이 없다 (트랜잭션 끝에 확인).
create or replace function ministp_saved_basket_total() returns trigger language plpgsql as $$
declare total numeric; used boolean;
begin
    select in_use into used from saved_baskets where basket_id = new.basket_id and version = new.version;
    select sum(weight_pct) into total from saved_basket_lines where basket_id = new.basket_id and version = new.version;
    if used and coalesce(total, 0) <> 100 then
        raise exception 'saved basket % version %: weights add up to %, not 100', new.basket_id, new.version,
            coalesce(total, 0) using errcode = 'check_violation';
    end if;
    if not used and total is not null then
        raise exception 'saved basket % version %: a retired version has no lines', new.basket_id, new.version
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'saved_baskets_total') then
        create constraint trigger saved_baskets_total after insert on saved_baskets
            deferrable initially deferred for each row execute function ministp_saved_basket_total();
        create constraint trigger saved_basket_lines_total after insert on saved_basket_lines
            deferrable initially deferred for each row execute function ministp_saved_basket_total();
    end if;
    foreach t in array array['saved_baskets', 'saved_basket_lines'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table saved_baskets is '저장 바스켓 (이름 붙인 종목·배분 비율 묶음의 판, 고치면 다음 판, 수정·삭제 불가)';
comment on column saved_baskets.basket_id is '바스켓 ID (S + 네 자리)';
comment on column saved_baskets.version is '판';
comment on column saved_baskets.name is '바스켓 이름';
comment on column saved_baskets.note is '메모';
comment on column saved_baskets.in_use is '사용 (삭제하면 사용 안 함 판)';
comment on column saved_baskets.set_by is '저장한 사람';
comment on column saved_baskets.created_at is '기록 시각';
comment on table saved_basket_lines is '저장 바스켓의 종목 줄 (판마다 배분 비율 합계 100, 수정·삭제 불가)';
comment on column saved_basket_lines.basket_id is '바스켓 ID';
comment on column saved_basket_lines.version is '판';
comment on column saved_basket_lines.symbol is '종목코드';
comment on column saved_basket_lines.weight_pct is '배분 비율 (%)';
comment on view saved_baskets_v is '저장 바스켓 현재 (바스켓마다 마지막 판)';
comment on column saved_baskets_v.basket_id is '바스켓 ID';
comment on column saved_baskets_v.version is '판';
comment on column saved_baskets_v.name is '바스켓 이름';
comment on column saved_baskets_v.note is '메모';
comment on column saved_baskets_v.in_use is '사용';
comment on column saved_baskets_v.set_by is '저장한 사람';
comment on column saved_baskets_v.created_at is '기록 시각';
comment on column saved_baskets_v.line_count is '종목 수';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'BASKET_SAVE', '바스켓 저장', '이름 붙인 바스켓을 추가·수정·삭제함 (판을 쌓음)', 131);
