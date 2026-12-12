-- title: 공지 캘린더: 사람이 등록하는 공지 규칙(특정일·조건)
-- erd: 2.49
-- changes-data: code_groups, common_codes
--
-- ERD v2.48 -> v2.49 (스펙 R-157, 12/12 사용자 요청 '공지사항을 캘린더 형식으로, 내 계좌 이벤트와 공통 이벤트,
-- 화면에서 특정일이나 여러 DB 조건을 조합해 직접 등록').
-- 자동 공지(결제 예정, 배당, 채권 지급, 리밸런싱 기준일, 공시 기한, 휴장일, 파생 만기, 연말 폐장·배당락, 새해 개장 지연)는
-- 원장과 기록에서 그때그때 계산하고 저장하지 않는다. 여기는 사람이 등록한 공지만 쌓는다.
-- `announcement_rules`: 공지 ID(N0001)마다 판을 쌓고(고치면 다음 판, 삭제는 사용 안 함 판) 수정·삭제·비우기 금지.
-- 특정일(날짜, 31일 안 기간, 매월·매년 반복) 또는 조건(원천 + 거르기 조건 JSON + 영업일 앞당김·미룸).
-- 적용 직후에는 행이 없어 동작은 전과 같다. 기존 행은 바뀌지 않는다.

create table if not exists announcement_rules (
    rule_id     text not null check (rule_id ~ '^N[0-9]{4}$'),
    version     integer not null check (version > 0),
    title       text not null check (length(btrim(title)) between 1 and 60),
    body        text not null default '' check (length(body) <= 1000),
    scope       text not null check (scope in ('COMMON', 'ACCOUNT')),
    account_id  text references trading_accounts (account_id),
    method      text not null check (method in ('DATE', 'RULE')),
    on_date     date,
    until_date  date,
    repeat      text not null default 'NONE' check (repeat in ('NONE', 'MONTHLY', 'YEARLY')),
    source      text check (source in ('SETTLEMENT', 'DIVIDEND_RECORD', 'DIVIDEND_EX', 'DIVIDEND_PAY', 'BOND_PAYMENT',
                                       'REBALANCE', 'DISCLOSURE', 'DERIV_EXPIRY', 'HOLIDAY', 'MONTH_END')),
    filters     jsonb not null default '{}' check (jsonb_typeof(filters) ~ '^object$'),
    shift_days  integer not null default 0 check (abs(shift_days) <= 20),
    level       text not null check (level in ('INFO', 'WARN', 'IMPORTANT')),
    in_use      boolean not null default true,
    set_by      text not null check (set_by <> ''),
    created_at  timestamptz not null default now(),
    primary key (rule_id, version),
    check ((scope = 'ACCOUNT') = (account_id is not null)),
    check (method <> 'DATE' or (on_date is not null and source is null and shift_days = 0 and filters = '{}')),
    check (method <> 'RULE' or (source is not null and on_date is null and until_date is null and repeat = 'NONE')),
    check (until_date is null or (until_date >= on_date and until_date < on_date + 31))
);

-- 규칙마다 마지막 판 (삭제한 규칙은 in_use = false인 판이 마지막이에요).
create or replace view announcement_rules_v as
select distinct on (rule_id) rule_id, version, title, body, scope, account_id, method, on_date, until_date, repeat,
       source, filters, shift_days, level, in_use, set_by, created_at
  from announcement_rules order by rule_id, version desc;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'announcement_rules_append_only') then
        create trigger announcement_rules_append_only before update or delete on announcement_rules
            for each row execute function ministp_forbid_change();
        create trigger announcement_rules_no_truncate before truncate on announcement_rules
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

comment on table announcement_rules is '공지 규칙 (사람이 등록한 공지: 특정일이나 조건, 고치면 다음 판, 수정·삭제 불가)';
comment on column announcement_rules.rule_id is '공지 ID';
comment on column announcement_rules.version is '판';
comment on column announcement_rules.title is '제목';
comment on column announcement_rules.body is '내용';
comment on column announcement_rules.scope is '대상 (COMMON 공통 / ACCOUNT 계좌)';
comment on column announcement_rules.account_id is '계좌 ID (계좌 공지만)';
comment on column announcement_rules.method is '방식 (DATE 특정일 / RULE 조건)';
comment on column announcement_rules.on_date is '날짜 (특정일)';
comment on column announcement_rules.until_date is '끝 날짜 (기간 공지, 31일 안)';
comment on column announcement_rules.repeat is '반복 (NONE 없음 / MONTHLY 매월 / YEARLY 매년)';
comment on column announcement_rules.source is '원천 (조건 공지: 날을 내는 기록, 공통코드 ANNOUNCE_SOURCE)';
comment on column announcement_rules.filters is '거르기 조건 (종목·매매구분·금액 이상·보유 종목만·분기말 달만, 모두 맞아야)';
comment on column announcement_rules.shift_days is '앞당김·미룸 (영업일, 음수면 앞)';
comment on column announcement_rules.level is '중요도 (INFO 안내 / WARN 주의 / IMPORTANT 중요)';
comment on column announcement_rules.in_use is '사용 (삭제하면 사용 안 함 판)';
comment on column announcement_rules.set_by is '등록한 사람';
comment on column announcement_rules.created_at is '기록 시각';
comment on view announcement_rules_v is '공지 규칙 현재 (규칙마다 마지막 판)';
comment on column announcement_rules_v.rule_id is '공지 ID';
comment on column announcement_rules_v.version is '판';
comment on column announcement_rules_v.title is '제목';
comment on column announcement_rules_v.body is '내용';
comment on column announcement_rules_v.scope is '대상';
comment on column announcement_rules_v.account_id is '계좌 ID';
comment on column announcement_rules_v.method is '방식';
comment on column announcement_rules_v.on_date is '날짜';
comment on column announcement_rules_v.until_date is '끝 날짜';
comment on column announcement_rules_v.repeat is '반복';
comment on column announcement_rules_v.source is '원천';
comment on column announcement_rules_v.filters is '거르기 조건';
comment on column announcement_rules_v.shift_days is '앞당김·미룸 (영업일)';
comment on column announcement_rules_v.level is '중요도';
comment on column announcement_rules_v.in_use is '사용';
comment on column announcement_rules_v.set_by is '등록한 사람';
comment on column announcement_rules_v.created_at is '기록 시각';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ANNOUNCE_SCOPE', '공지 대상', '등록 공지를 누가 보나 (R-157).', 'announcement_rules.scope', true),
    ('ANNOUNCE_METHOD', '공지 방식', '등록 공지의 날을 정하는 방법 (R-157).', 'announcement_rules.method', true),
    ('ANNOUNCE_REPEAT', '공지 반복', '특정일 공지의 반복 (R-157).', 'announcement_rules.repeat', true),
    ('ANNOUNCE_SOURCE', '공지 원천', '조건 공지의 날을 내는 기록 (R-157). 계산이 프로그램에 있어 이름·설명만 고쳐요.', 'announcement_rules.source', true),
    ('ANNOUNCE_LEVEL', '공지 중요도', '달력 칸의 색 (R-157).', 'announcement_rules.level', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('ANNOUNCE_SCOPE', 'COMMON', '공통', '모든 계좌에서 보임', 1),
    ('ANNOUNCE_SCOPE', 'ACCOUNT', '계좌', '그 계좌를 볼 때만 보임', 2),
    ('ANNOUNCE_METHOD', 'DATE', '특정일', '날짜(기간·매월·매년 반복)를 직접 정함', 1),
    ('ANNOUNCE_METHOD', 'RULE', '조건', '원천이 내는 날에 거르기 조건과 앞당김을 더함', 2),
    ('ANNOUNCE_REPEAT', 'NONE', '반복 없음', '그날 한 번', 1),
    ('ANNOUNCE_REPEAT', 'MONTHLY', '매월', '매월 같은 날 (그 달에 없으면 말일)', 2),
    ('ANNOUNCE_REPEAT', 'YEARLY', '매년', '매년 같은 날', 3),
    ('ANNOUNCE_SOURCE', 'SETTLEMENT', '결제 예정', '결제되지 않은 체결의 결제일 (계좌)', 1),
    ('ANNOUNCE_SOURCE', 'DIVIDEND_RECORD', '배당 기준일', '등록된 현금배당의 기준일 (계좌)', 2),
    ('ANNOUNCE_SOURCE', 'DIVIDEND_EX', '배당락일', '배당 기준일의 한 영업일 전 (결제 T+2, 계좌)', 3),
    ('ANNOUNCE_SOURCE', 'DIVIDEND_PAY', '배당 지급일', '등록된 현금배당의 지급일 (계좌)', 4),
    ('ANNOUNCE_SOURCE', 'BOND_PAYMENT', '채권 이자·원금 지급일', '보유 채권 현금흐름표의 지급일 (계좌)', 5),
    ('ANNOUNCE_SOURCE', 'REBALANCE', '정기 리밸런싱 기준일', '계좌의 리밸런싱 일정이 정한 기준일 (계좌)', 6),
    ('ANNOUNCE_SOURCE', 'DISCLOSURE', '공시 보고 기한', '보고하지 않은 지분 공시 사건의 기한 (계좌의 법인)', 7),
    ('ANNOUNCE_SOURCE', 'DERIV_EXPIRY', '파생상품 만기일', '매월 둘째 목요일 (휴장이면 앞 영업일)', 8),
    ('ANNOUNCE_SOURCE', 'HOLIDAY', '휴장일', '거래소 휴장일 (거래 기준 STP-4300)', 9),
    ('ANNOUNCE_SOURCE', 'MONTH_END', '월말 영업일', '매월 마지막 영업일', 10),
    ('ANNOUNCE_LEVEL', 'INFO', '안내', '알아 두면 되는 일', 1),
    ('ANNOUNCE_LEVEL', 'WARN', '주의', '그날 할 일이나 확인할 일', 2),
    ('ANNOUNCE_LEVEL', 'IMPORTANT', '중요', '놓치면 안 되는 일 (장 운영 변경, 기한)', 3),
    ('AUDIT_ACTION', 'ANNOUNCE_RULE', '공지 규칙 저장', '공지를 추가·수정·삭제함 (판을 쌓음)', 124);
