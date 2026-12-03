-- title: 목표 자산배분: 자산군·상세분류 공통코드, 종목별 자산군 이력, 투자 지침의 자산군별 목표
-- erd: 2.25
-- changes-data: code_groups, common_codes
--
-- ERD v2.24 -> v2.25 (스펙 R-122, D10, 12/1 사용자 결정). 장부 배분(R-120, 체결을 장부에 나누는 회계 층)과 다른
-- 포트폴리오 층이다. 자산군(국내주식·해외주식·채권·대체·현금성·국내파생)과 상세분류는 법인이 정하는 공통코드이고,
-- 종목마다 자산군을 적용 시작일과 함께 쌓는다(`instrument_asset_classes`, 정하지 않은 주권은 국내주식으로 셈).
-- 목표는 계좌 단위로, 계좌에 매핑된 투자 지침(R-107)에 둔다: 지침마다 자산군별 목표·하한·상한과 대표 종목을 한 벌로
-- 쌓는다(`allocation_target_sets`, `allocation_targets`, 목표 합계 100). 셋 다 수정·삭제·비우기 금지.
-- 적용 직후에는 목표가 없어서 자산배분 현황(STP-1120)은 현재 비중만 보인다. 기존 행은 바뀌지 않는다.

-- 목표 자산배분 (ERD v2.25, R-122, 스펙 D10): 자산군·상세분류는 법인이 정하는 공통코드(ASSET_CLASS, ASSET_SUBCLASS).
-- 종목별 자산군은 적용 시작일이 있는 이력이고(주권은 정하지 않으면 국내주식으로 셈), 목표는 투자 지침마다 자산군별
-- 목표·하한·상한과 대표 종목을 한 벌로 쌓는다. 셋 다 수정·삭제·비우기 금지.
create table if not exists instrument_asset_classes (
    id             bigserial primary key,
    symbol         text not null check (symbol ~ '^[0-9A-Z]{6,12}$'),
    class_code     text not null check (class_code ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    subclass_code  text check (subclass_code ~ '^[A-Z][A-Z0-9_]{0,29}$'),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (subclass_code is null or left(subclass_code, length(class_code) + 1) = class_code || '_')
);
create index if not exists instrument_asset_classes_symbol_idx on instrument_asset_classes (symbol, effective_from);

create table if not exists allocation_target_sets (
    set_id         bigserial primary key,
    guide_id       text not null references investment_guides (guide_id),
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (guide_id <> 'G00')
);
create index if not exists allocation_target_sets_guide_idx on allocation_target_sets (guide_id, effective_from);

create table if not exists allocation_targets (
    set_id         bigint not null references allocation_target_sets (set_id),
    class_code     text not null check (class_code ~ '^[A-Z][A-Z0-9_]{0,19}$'),
    target_pct     numeric(5, 2) not null,
    lower_pct      numeric(5, 2) not null,
    upper_pct      numeric(5, 2) not null,
    over_buy       text not null default 'NONE' check (over_buy in ('NONE', 'WARN', 'BLOCK')),
    rep_symbol     text check (rep_symbol ~ '^[0-9A-Z]{6,12}$'),
    primary key (set_id, class_code),
    check (0 <= lower_pct and lower_pct <= target_pct and target_pct <= upper_pct and upper_pct <= 100)
);

-- 한 벌의 목표 합계는 100 (트랜잭션 끝에 확인).
create or replace function ministp_target_total() returns trigger language plpgsql as $$
declare total numeric;
begin
    select sum(target_pct) into total from allocation_targets where set_id = new.set_id;
    if total <> 100 then
        raise exception 'allocation target set %: targets add up to %, not 100', new.set_id, total
            using errcode = 'check_violation';
    end if;
    return null;
end $$;

do $$
begin
    if not exists (select 1 from pg_trigger where tgname = 'allocation_targets_total') then
        create constraint trigger allocation_targets_total after insert on allocation_targets
            deferrable initially deferred for each row execute function ministp_target_total();
    end if;
    if not exists (select 1 from pg_trigger where tgname = 'instrument_asset_classes_append_only') then
        create trigger instrument_asset_classes_append_only before update or delete on instrument_asset_classes
            for each row execute function ministp_forbid_change();
        create trigger instrument_asset_classes_no_truncate before truncate on instrument_asset_classes
            for each statement execute function ministp_forbid_change();
        create trigger allocation_target_sets_append_only before update or delete on allocation_target_sets
            for each row execute function ministp_forbid_change();
        create trigger allocation_target_sets_no_truncate before truncate on allocation_target_sets
            for each statement execute function ministp_forbid_change();
        create trigger allocation_targets_append_only before update or delete on allocation_targets
            for each row execute function ministp_forbid_change();
        create trigger allocation_targets_no_truncate before truncate on allocation_targets
            for each statement execute function ministp_forbid_change();
    end if;
end $$;

comment on table instrument_asset_classes is '종목별 자산군 이력 (적용 시작일, 정하지 않은 주권은 국내주식, 수정·삭제 불가)';
comment on column instrument_asset_classes.id is '이력 순번';
comment on column instrument_asset_classes.symbol is '종목코드';
comment on column instrument_asset_classes.class_code is '자산군 (공통코드 ASSET_CLASS)';
comment on column instrument_asset_classes.subclass_code is '상세분류 (공통코드 ASSET_SUBCLASS, 자산군 코드로 시작)';
comment on column instrument_asset_classes.effective_from is '적용 시작일';
comment on column instrument_asset_classes.reason is '사유';
comment on column instrument_asset_classes.set_by is '정한 사람';
comment on column instrument_asset_classes.created_at is '기록 시각';
comment on table allocation_target_sets is '목표 자산배분 (투자 지침마다 적용 시작일이 있는 한 벌, 수정·삭제 불가)';
comment on column allocation_target_sets.set_id is '목표 번호';
comment on column allocation_target_sets.guide_id is '지침 ID';
comment on column allocation_target_sets.effective_from is '적용 시작일';
comment on column allocation_target_sets.reason is '사유';
comment on column allocation_target_sets.set_by is '정한 사람';
comment on column allocation_target_sets.created_at is '기록 시각';
comment on table allocation_targets is '자산군별 목표 (목표·하한·상한 %, 목표 합계 100, 수정·삭제 불가)';
comment on column allocation_targets.set_id is '목표 번호';
comment on column allocation_targets.class_code is '자산군';
comment on column allocation_targets.target_pct is '목표 (%)';
comment on column allocation_targets.lower_pct is '하한 (%)';
comment on column allocation_targets.upper_pct is '상한 (%)';
comment on column allocation_targets.over_buy is '상한 넘는 매수 (NONE 그대로 / WARN 경고 / BLOCK 막음)';
comment on column allocation_targets.rep_symbol is '대표 종목 (리밸런싱 주문안에 쓰는 종목)';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ASSET_CLASS', '자산군', '목표 자산배분의 자산군 (R-122, D10). 법인이 정하는 값이라 코드 관리(STP-4600)에서 더하고 이름을 바꿔요. 예수금은 늘 현금성(CASH)이고, 정하지 않은 주권은 국내주식(KR_EQ)으로 세요.', 'instrument_asset_classes.class_code', false),
    ('ASSET_SUBCLASS', '자산 상세분류', '자산군 아래 상세분류 (R-122). 코드는 자산군 코드와 밑줄로 시작해요(예 BOND_KTB). 법인이 더하고 이름을 바꿔요.', 'instrument_asset_classes.subclass_code', false),
    ('TARGET_OVER_BUY', '상한 넘는 매수', '목표 자산배분 상한을 넘기는 매수를 어떻게 할지 (R-122).', 'allocation_targets.over_buy', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('ASSET_CLASS', 'KR_EQ', '국내주식', '국내 상장 주식과 국내 주식형 ETF', 1),
    ('ASSET_CLASS', 'GL_EQ', '해외주식', '해외 주식과 해외 주식형 ETF', 2),
    ('ASSET_CLASS', 'BOND', '채권', '국공채·회사채와 채권형 ETF', 3),
    ('ASSET_CLASS', 'ALT', '대체', '금·원자재·리츠', 4),
    ('ASSET_CLASS', 'CASH', '현금성', '예수금·RP·CD·CP·전단채·MMF와 단기자금 ETF', 5),
    ('ASSET_CLASS', 'KR_DRV', '국내파생', '장내·장외 파생상품과 파생형 ETF (비중은 공정가치, 명목 노출은 따로)', 6),
    ('ASSET_SUBCLASS', 'KR_EQ_COMMON', '보통주', '국내 상장 보통주', 1),
    ('ASSET_SUBCLASS', 'KR_EQ_PREF', '우선주', '국내 상장 우선주', 2),
    ('ASSET_SUBCLASS', 'KR_EQ_INDEX', '시장대표', '코스피200 등 시장대표 지수형', 3),
    ('ASSET_SUBCLASS', 'KR_EQ_SECTOR', '업종·테마', '업종·테마 지수형', 4),
    ('ASSET_SUBCLASS', 'GL_EQ_US', '미국', '미국 주식·지수형', 5),
    ('ASSET_SUBCLASS', 'GL_EQ_OTHER', '기타 해외', '미국 밖 해외 주식·지수형', 6),
    ('ASSET_SUBCLASS', 'BOND_KTB', '국고채', '국고채권', 7),
    ('ASSET_SUBCLASS', 'BOND_MSB', '통안채', '통화안정증권', 8),
    ('ASSET_SUBCLASS', 'BOND_AGENCY', '특수채', '공사채·은행채 등 특수채', 9),
    ('ASSET_SUBCLASS', 'BOND_CORP', '회사채', '회사채', 10),
    ('ASSET_SUBCLASS', 'BOND_GLOBAL', '해외채권', '해외 국채·회사채', 11),
    ('ASSET_SUBCLASS', 'ALT_GOLD', '금', '금 현물·선물', 12),
    ('ASSET_SUBCLASS', 'ALT_COMMODITY', '원자재', '금 밖의 원자재', 13),
    ('ASSET_SUBCLASS', 'ALT_REIT', '리츠', '부동산투자회사·인프라', 14),
    ('ASSET_SUBCLASS', 'CASH_DEPOSIT', '예수금', '증권계좌 예수금 (자동)', 15),
    ('ASSET_SUBCLASS', 'CASH_RP', 'RP(REPO)', '환매조건부채권', 16),
    ('ASSET_SUBCLASS', 'CASH_CD', 'CD', '양도성예금증서·CD금리형', 17),
    ('ASSET_SUBCLASS', 'CASH_CP', 'CP', '기업어음', 18),
    ('ASSET_SUBCLASS', 'CASH_STB', '전단채', '전자단기사채', 19),
    ('ASSET_SUBCLASS', 'CASH_MMF', 'MMF', '머니마켓펀드·단기자금형', 20),
    ('ASSET_SUBCLASS', 'KR_DRV_INDEX_FUT', '지수선물', '코스피200 선물 등', 21),
    ('ASSET_SUBCLASS', 'KR_DRV_INDEX_OPT', '지수옵션', '코스피200 옵션 등', 22),
    ('ASSET_SUBCLASS', 'KR_DRV_KTB_FUT', '국채선물', '3년·10년 국채선물', 23),
    ('ASSET_SUBCLASS', 'KR_DRV_IRS', 'IRS', '이자율스왑', 24),
    ('ASSET_SUBCLASS', 'KR_DRV_CRS', '통화스왑', '통화스왑(CRS)', 25),
    ('ASSET_SUBCLASS', 'KR_DRV_TRS', 'TRS', '총수익스왑', 26),
    ('ASSET_SUBCLASS', 'KR_DRV_ETF', '파생형 ETF', '레버리지·인버스 등 파생형 ETF', 27),
    ('TARGET_OVER_BUY', 'NONE', '그대로', '검사하지 않음', 1),
    ('TARGET_OVER_BUY', 'WARN', '경고', '주문은 받고 묶음 검증에 경고', 2),
    ('TARGET_OVER_BUY', 'BLOCK', '막음', '주문 전 검증에서 막음', 3),
    ('AUDIT_ACTION', 'ASSET_CLASS_SET', '종목 자산군 지정', '종목의 자산군·상세분류를 적용 시작일과 함께 정함', 67),
    ('AUDIT_ACTION', 'TARGET_SET', '목표 자산배분 지정', '투자 지침의 자산군별 목표·하한·상한·대표 종목을 한 벌로 정함', 68);
