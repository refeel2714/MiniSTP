-- title: 날짜별 거래시간: 수능일처럼 장 시간이 바뀌는 날의 개장·마감 시각
-- erd: 2.53
-- changes-data: common_codes
--
-- ERD v2.52 -> v2.53 (스펙 R-160). 표 하나(market_hours)와 뷰 하나(market_hours_v), 감사 행위 MARKET_HOURS 하나를
-- 더한다. 적용 직후에는 행이 없어 모든 날이 평소 시간(09:00~15:30, 새해 첫 거래일 10:00 개장)이라 동작은 전과 같다.

-- 날짜별 거래시간 (ERD v2.53, R-160, 12/12 코어 재점검 F4): 수능일처럼 거래소가 장 시간을 바꾸는 날을 날짜마다 적어 둔다.
-- 적은 날은 그 시간으로 주문을 받고(개장 ~ 마감 10분 전), 장중 run은 마감까지, 일 마감(daily)은 마감 10분 뒤부터 돈다.
-- 적지 않은 날은 평소 09:00~15:30(새해 첫 거래일은 10:00 개장, 코드에 있는 거래소 관례). 날짜마다 판을 쌓는다
-- (고치면 다음 판, 지우면 사용 안 함 판 = 평소 시간으로). 수정·삭제 금지.
create table if not exists market_hours (
    trade_date  date not null,
    version     integer not null check (version > 0),
    open_time   time not null,
    close_time  time not null,
    note        text not null check (length(btrim(note)) between 1 and 100),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (trade_date, version),
    check (extract(isodow from trade_date) < 6),
    check (open_time between '07:00' and '12:00' and close_time between '12:00' and '18:00')
);

-- 날짜마다 마지막 판 (지운 날은 in_use = false인 판이 마지막이에요).
create or replace view market_hours_v as
select distinct on (trade_date) trade_date, version, open_time, close_time, note, in_use, set_by, created_at
  from market_hours order by trade_date, version desc;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'market_hours_append_only') then
        create trigger market_hours_append_only before update or delete on market_hours
            for each row execute function ministp_forbid_change();
        create trigger market_hours_no_truncate before truncate on market_hours
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

comment on table market_hours is '날짜별 거래시간 (수능일처럼 장 시간이 바뀌는 날의 판, 고치면 다음 판, 수정·삭제 불가)';
comment on column market_hours.trade_date is '거래일';
comment on column market_hours.version is '판';
comment on column market_hours.open_time is '개장 시각';
comment on column market_hours.close_time is '마감 시각';
comment on column market_hours.note is '사유';
comment on column market_hours.in_use is '사용 (지우면 사용 안 함 판, 평소 시간으로)';
comment on column market_hours.set_by is '등록한 사람';
comment on column market_hours.created_at is '기록 시각';
comment on view market_hours_v is '날짜별 거래시간 현재 (날짜마다 마지막 판)';
comment on column market_hours_v.trade_date is '거래일';
comment on column market_hours_v.version is '판';
comment on column market_hours_v.open_time is '개장 시각';
comment on column market_hours_v.close_time is '마감 시각';
comment on column market_hours_v.note is '사유';
comment on column market_hours_v.in_use is '사용';
comment on column market_hours_v.set_by is '등록한 사람';
comment on column market_hours_v.created_at is '기록 시각';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'MARKET_HOURS', '거래시간 저장', '날짜별 거래시간을 등록하거나 지움 (판을 쌓음)', 132);
