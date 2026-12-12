-- title: 포트폴리오 관리와 정기 리밸런싱: 자산군 안 종목 목표, 계좌별 리밸런싱 일정, 리밸런싱 실행 이력
-- erd: 2.39
-- changes-data: code_groups, common_codes
--
-- ERD v2.38 -> v2.39 (스펙 R-152, 12/12 사용자 요청 '자산별/종목별 포트폴리오 관리화면, 지정한 날마다 목표값 리밸런싱').
-- 목표 자산배분(R-122) 위에 세 가지를 더한다. 셋 다 수정·삭제·비우기 금지.
-- 1) `allocation_symbol_targets`: 지침 목표 한 벌(`allocation_target_sets`) 안에서 자산군마다 종목별 비중(자산군 안 %,
--    합계 100). 종목 목표가 있는 자산군은 대표 종목 대신 종목마다 주문안을 낸다. 현금성은 예수금이 섞여 두지 않는다.
-- 2) `rebalance_schedules`: 계좌마다 정기 리밸런싱 주기(월말·분기말·반기말·연말·매월 N일, 끔)와 대상(범위 밖만·전부)을
--    적용 시작일과 함께 쌓는다. 기준일은 주기의 마지막 영업일(매월 N일은 N일, 휴장이면 앞 영업일)이다.
-- 3) `rebalance_runs`: 정기(일 마감 뒤)·수동 리밸런싱 한 번의 결과. 결재 요청을 올렸으면 그 주문지를 가리키고,
--    계산 근거(총자산·비중·주문안)를 JSON으로 남긴다. 정기 실행은 계좌·기준일마다 한 번(실패는 다시 할 수 있음).
-- 적용 직후에는 행이 없어서 동작은 전과 같다. 기존 행은 바뀌지 않는다.
-- (#187 채권 원장이 0039~0044를 먼저 쓰면 이 파일은 0045_portfolio_rebalance, ERD v2.45로 옮긴다.)

create table if not exists allocation_symbol_targets (
    set_id      bigint not null,
    class_code  text not null,
    symbol      text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    weight_pct  numeric(5, 2) not null check (weight_pct > 0 and weight_pct <= 100),
    primary key (set_id, class_code, symbol),
    foreign key (set_id, class_code) references allocation_targets (set_id, class_code),
    check (class_code <> 'CASH')
);

-- 자산군 안 종목 비중 합계는 100 (트랜잭션 끝에 확인).
create or replace function ministp_symbol_target_total() returns trigger language plpgsql as $$
declare total numeric;
begin
    select sum(weight_pct) into total from allocation_symbol_targets
     where set_id = new.set_id and class_code = new.class_code;
    if total <> 100 then
        raise exception 'allocation target set % class %: symbol weights add up to %, not 100',
            new.set_id, new.class_code, total using errcode = 'check_violation';
    end if;
    return null;
end $$;

create table if not exists rebalance_schedules (
    schedule_id    bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    frequency      text not null check (frequency in ('OFF', 'MONTH_END', 'QUARTER_END', 'HALF_END', 'YEAR_END',
                                                      'MONTH_DAY')),
    month_day      smallint check (month_day between 1 and 31),
    scope          text not null default 'OUT_OF_RANGE' check (scope in ('OUT_OF_RANGE', 'ALL')),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check ((frequency = 'MONTH_DAY') = (month_day is not null))
);
create index if not exists rebalance_schedules_account_idx on rebalance_schedules (account_id, effective_from);

create table if not exists rebalance_runs (
    run_id        bigserial primary key,
    account_id    text not null references trading_accounts (account_id),
    base_date     date not null,
    kind          text not null check (kind in ('SCHEDULED', 'MANUAL')),
    schedule_id   bigint references rebalance_schedules (schedule_id),
    scope         text not null check (scope in ('OUT_OF_RANGE', 'ALL')),
    status        text not null check (status in ('REQUESTED', 'IN_RANGE', 'NO_LINES', 'FAILED')),
    guide_id      text,
    target_set_id bigint references allocation_target_sets (set_id),
    total_assets  bigint,
    drift_pct     numeric(6, 2),
    trade_date    date,
    request_no    integer,
    lines         integer not null default 0 check (lines >= 0),
    note          text not null default '',
    inputs        jsonb not null default '{}' check (jsonb_typeof(inputs) ~ '^object$'),
    run_by        text not null check (run_by <> ''),
    created_at    timestamptz not null default now(),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    check ((status = 'REQUESTED') = (request_no is not null)),
    check ((request_no is null) = (trade_date is null)),
    check (kind = 'MANUAL' or schedule_id is not null),
    check (trade_date is null or trade_date >= base_date)
);
-- 정기 실행은 계좌·기준일마다 한 번 (실패한 실행은 다시 할 수 있어요).
create unique index if not exists rebalance_runs_once on rebalance_runs (account_id, base_date)
    where kind = 'SCHEDULED' and status <> 'FAILED';
create index if not exists rebalance_runs_account_idx on rebalance_runs (account_id, base_date);

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_symbol_targets_total') then
        create constraint trigger allocation_symbol_targets_total after insert on allocation_symbol_targets
            deferrable initially deferred for each row execute function ministp_symbol_target_total();
    end if;
    foreach t in array array['allocation_symbol_targets', 'rebalance_schedules', 'rebalance_runs'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table allocation_symbol_targets is '종목 목표 (목표 한 벌 안에서 자산군 안 종목 비중 %, 자산군마다 합계 100, 수정·삭제 불가)';
comment on column allocation_symbol_targets.set_id is '목표 번호';
comment on column allocation_symbol_targets.class_code is '자산군';
comment on column allocation_symbol_targets.symbol is '종목코드';
comment on column allocation_symbol_targets.weight_pct is '자산군 안 비중 (%)';
comment on table rebalance_schedules is '정기 리밸런싱 일정 (계좌마다 적용 시작일이 있는 이력, 수정·삭제 불가)';
comment on column rebalance_schedules.schedule_id is '일정 번호';
comment on column rebalance_schedules.account_id is '계좌 ID';
comment on column rebalance_schedules.frequency is '주기 (OFF 끔 / MONTH_END 월말 / QUARTER_END 분기말 / HALF_END 반기말 / YEAR_END 연말 / MONTH_DAY 매월 N일)';
comment on column rebalance_schedules.month_day is '매월 날짜 (매월 N일만)';
comment on column rebalance_schedules.scope is '대상 (OUT_OF_RANGE 범위 밖만 / ALL 전부)';
comment on column rebalance_schedules.effective_from is '적용 시작일';
comment on column rebalance_schedules.reason is '사유';
comment on column rebalance_schedules.set_by is '정한 사람';
comment on column rebalance_schedules.created_at is '기록 시각';
comment on table rebalance_runs is '리밸런싱 실행 (정기·수동 한 번의 결과와 근거, 수정·삭제 불가)';
comment on column rebalance_runs.run_id is '실행 번호';
comment on column rebalance_runs.account_id is '계좌 ID';
comment on column rebalance_runs.base_date is '기준일';
comment on column rebalance_runs.kind is '구분 (SCHEDULED 정기 / MANUAL 수동)';
comment on column rebalance_runs.schedule_id is '일정 번호';
comment on column rebalance_runs.scope is '대상';
comment on column rebalance_runs.status is '결과 (REQUESTED 결재 요청 / IN_RANGE 범위 안 / NO_LINES 낼 줄 없음 / FAILED 못 함)';
comment on column rebalance_runs.guide_id is '지침 ID';
comment on column rebalance_runs.target_set_id is '목표 번호';
comment on column rebalance_runs.total_assets is '총자산';
comment on column rebalance_runs.drift_pct is '괴리 (%p)';
comment on column rebalance_runs.trade_date is '주문일';
comment on column rebalance_runs.request_no is '요청 번호';
comment on column rebalance_runs.lines is '주문 줄 수';
comment on column rebalance_runs.note is '비고';
comment on column rebalance_runs.inputs is '근거 (비중·주문안, JSON)';
comment on column rebalance_runs.run_by is '실행자';
comment on column rebalance_runs.created_at is '기록 시각';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('REBALANCE_FREQUENCY', '리밸런싱 주기', '정기 리밸런싱을 하는 날 (R-152). 기준일은 주기의 마지막 영업일이고, 매월 N일은 N일(휴장이면 앞 영업일)이에요. 계산이 프로그램에 있어 이름·설명만 고쳐요.', 'rebalance_schedules.frequency', true),
    ('REBALANCE_SCOPE', '리밸런싱 대상', '주문안에 넣는 자산군 (R-152).', 'rebalance_schedules.scope', true),
    ('REBALANCE_KIND', '리밸런싱 구분', '리밸런싱을 누가 돌렸나 (R-152).', 'rebalance_runs.kind', true),
    ('REBALANCE_STATUS', '리밸런싱 결과', '리밸런싱 한 번의 결과 (R-152).', 'rebalance_runs.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('REBALANCE_FREQUENCY', 'OFF', '끔', '정기 리밸런싱을 하지 않음 (수동은 됨)', 1),
    ('REBALANCE_FREQUENCY', 'MONTH_END', '월말', '매월 마지막 영업일', 2),
    ('REBALANCE_FREQUENCY', 'QUARTER_END', '분기말', '3·6·9·12월 마지막 영업일', 3),
    ('REBALANCE_FREQUENCY', 'HALF_END', '반기말', '6·12월 마지막 영업일', 4),
    ('REBALANCE_FREQUENCY', 'YEAR_END', '연말', '12월 마지막 영업일', 5),
    ('REBALANCE_FREQUENCY', 'MONTH_DAY', '매월 지정일', '매월 N일 (휴장이면 앞 영업일, 그 달에 없는 날이면 말일)', 6),
    ('REBALANCE_SCOPE', 'OUT_OF_RANGE', '범위 밖만', '하한·상한을 벗어난 자산군만 목표로 맞춤', 1),
    ('REBALANCE_SCOPE', 'ALL', '전부', '목표가 있는 모든 자산군을 목표로 맞춤', 2),
    ('REBALANCE_KIND', 'SCHEDULED', '정기', '기준일 일 마감 뒤 종가로 자동 계산', 1),
    ('REBALANCE_KIND', 'MANUAL', '수동', '사람이 화면이나 명령으로 돌림', 2),
    ('REBALANCE_STATUS', 'REQUESTED', '결재 요청', '주문안을 바스켓 한 건으로 결재 요청함', 1),
    ('REBALANCE_STATUS', 'IN_RANGE', '범위 안', '범위 밖 자산군이 없어 주문안이 없음', 2),
    ('REBALANCE_STATUS', 'NO_LINES', '낼 줄 없음', '조정 금액이 1주 값보다 작거나 대표·목표 종목이 없음', 3),
    ('REBALANCE_STATUS', 'FAILED', '못 함', '미분류 종목·가격 없음·묶음 검증 걸림 등. 고친 뒤 다시 돌릴 수 있어요', 4),
    ('AUDIT_ACTION', 'REBALANCE_SCHEDULE', '리밸런싱 일정 지정', '계좌의 정기 리밸런싱 주기·대상을 적용 시작일과 함께 정함', 106),
    ('AUDIT_ACTION', 'REBALANCE_RUN', '리밸런싱 실행', '정기·수동 리밸런싱을 계산하고 주문안을 결재 요청함', 107);
