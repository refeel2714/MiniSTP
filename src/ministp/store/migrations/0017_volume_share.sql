-- title: 거래량 대비 비율: 마스터 적재 때 전일 거래량을 남기고, 투자 지침의 계산 방식에 더함
-- erd: 2.17
-- changes-data: common_codes, limit_kinds
--
-- ERD v2.16 -> v2.17 (스펙 R-107, 11/30 사용자: 거래량 대비 비율은 거래량을 모은 뒤 다음 PR). KIS 종목 마스터 파일에는
-- 종목마다 전일 거래량이 있지만 0008의 이력(instrument_master)은 속성이 바뀐 날에만 한 행이라 매일 바뀌는 거래량을 담지
-- 않았다. 적재(master_loads)마다 종목별 전일 거래량을 master_volumes에 한 행씩 남긴다(수정·삭제 금지). 이 적재 전의 날은
-- 거래량이 없다.
-- 투자 지침의 계산 방식에 VOLUME_SHARE(거래량 비율, %)를 더한다: 오늘 같은 방향 수량(체결 + 미체결 + 앞 줄 + 이 줄)
-- ÷ 전일 거래량. 시장 영향을 보는 외부 계산이라 매수·매도 모두 본다. 같은 코드의 한도 종류를 하나 더하고(값은 넣지
-- 않음, 위반 기준 없음), 한도 종류의 계산 방식 CHECK와 비율 단위 CHECK, 한도 단위 트리거 함수에 넣는다.
-- 기존 행은 바뀌지 않는다. common_codes는 계산 방식 코드 하나, limit_kinds는 종류 하나가 는다.

create table master_volumes (
    load_id     bigint not null references master_loads (load_id),
    symbol      text not null,
    prev_volume bigint not null check (prev_volume >= 0),
    primary key (load_id, symbol)
);
create trigger master_volumes_append_only before update or delete on master_volumes
    for each row execute function ministp_forbid_change();
create trigger master_volumes_no_truncate before truncate on master_volumes
    for each statement execute function ministp_forbid_change();

alter table limit_kinds drop constraint limit_kinds_measure_check, drop constraint limit_kinds_check;
alter table limit_kinds
    add constraint limit_kinds_measure_check check (measure in ('SYMBOL_WEIGHT', 'TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE',
                                                              'OWNERSHIP', 'PRICE_DEVIATION', 'FLAGGED_BUY', 'VOLUME_SHARE')),
    add constraint limit_kinds_check check (measure not in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION', 'VOLUME_SHARE')
                                            or breach_value <= 100);

-- R-107: 한도 값의 단위는 종류의 계산 방식을 따른다 (비율은 100 이하, 금액은 원 단위, 주의 종목은 1=켬).
create or replace function ministp_guide_limit_unit() returns trigger language plpgsql as $$
declare m text;
begin
    select measure into m from limit_kinds where kind_code = new.limit_kind;
    if m is null or new.limit_value is null
       or (m in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION', 'VOLUME_SHARE') and new.limit_value <= 100)
       or (m in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') and new.limit_value = trunc(new.limit_value))
       or (m = 'FLAGGED_BUY' and new.limit_value = 1) then
        return new;
    end if;
    raise exception 'guide_limits: % does not fit the measure % of %', new.limit_value, m, new.limit_kind
        using errcode = 'check_violation';
end $$;

insert into limit_kinds (kind_code, name, measure, breach_value, breach_basis, sort_order, description, created_by)
    select 'VOLUME_SHARE', '거래량 대비 비율', 'VOLUME_SHARE', null, null, coalesce(max(sort_order), 0) + 1,
           '전일 거래량의 몇 %까지 사고파나 (v2.17)', 'migration'
    from limit_kinds;

insert into common_codes (group_id, code, name, description, sort_order) values
    ('LIMIT_MEASURE', 'VOLUME_SHARE', '거래량 비율', '(오늘 같은 방향 체결 + 미체결·앞 줄 + 이 줄 수량) ÷ 전일 거래량 (%), 매수·매도 모두', 8);

comment on table master_volumes is '적재별 종목 전일 거래량 (마스터 파일의 값, 수정·삭제 불가)';
comment on column master_volumes.load_id is '적재 번호';
comment on column master_volumes.symbol is '종목코드';
comment on column master_volumes.prev_volume is '전일 거래량 (주)';
