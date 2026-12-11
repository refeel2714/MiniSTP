-- title: 평가가격 원장: 받은 가격과 판정, 공통코드
-- erd: 2.44
-- changes-data: code_groups, common_codes
--
-- ERD v2.43 -> v2.44 (스펙 R-149~R-151 v1.106). 채권 원장의 다섯째 단계다. 평가와 기준가에 쓰는 채권 가격을 출처와 함께
-- 남기는 평가가격 원장(valuation_prices)과 그 판정(valuation_price_decisions)을 만든다. 둘 다 수정·삭제 금지다.
-- 공통코드 그룹 넷(가격 유형·출처·판정·상태)과 감사 로그 행위 둘을 더한다. 기존 행은 바뀌지 않는다.

-- ERD v2.44 (R-149): 평가가격 원장. 평가와 기준가에 쓰는 가격을 출처·기준일·가격 유형·공정가치 서열과 함께 받은 대로
-- 남긴다(수정·삭제 금지). 같은 종목·기준일에 여러 출처의 가격이 있을 수 있고, 채택은 판정(valuation_price_decisions)과
-- 출처 우선순위로 정한다. 지금은 채권 가격(액면 10,000원당 원)만 받는다.
create table valuation_prices (
    price_id    bigserial primary key,
    base_date   date not null,
    symbol      text not null references instruments (symbol),
    price       numeric(12, 4) not null check (price > 0),
    price_type  text not null check (price_type in ('CLOSE', 'QUOTE', 'MODEL', 'CARRIED')),
    source      text not null check (source in ('MANUAL', 'FSC_KRX', 'FILE', 'BROKER')),
    fv_level    smallint not null check (fv_level in (1, 2, 3)),
    note        text,
    received_by text not null check (received_by <> ''),
    received_at timestamptz not null default now()
);
create index valuation_prices_day_idx on valuation_prices (symbol, base_date);

-- R-150: 가격마다 판정은 한 번. 검증을 통과한 가격은 받을 때 자동 채택(auto)되고, 걸린 가격은 사람이 사유와 함께
-- 채택하거나 버릴 때까지 승인 대기다(판정 행이 없음).
create table valuation_price_decisions (
    price_id   bigint primary key references valuation_prices (price_id),
    decision   text not null check (decision in ('ACCEPT', 'REJECT')),
    auto       boolean not null default false,
    decided_by text not null check (decided_by <> ''),
    reason     text,
    decided_at timestamptz not null default now(),
    check (auto or coalesce(reason, '') <> '')
);

do $$
declare t text;
begin
    foreach t in array array['valuation_prices', 'valuation_price_decisions'] loop
        execute format('create trigger %I before update or delete on %I for each row execute function ministp_forbid_change()',
                       t || '_append_only', t);
        execute format('create trigger %I before truncate on %I for each statement execute function ministp_forbid_change()',
                       t || '_no_truncate', t);
    end loop;
end $$;

-- ERD v2.44 (R-149·R-150): 평가가격과 지금 상태. 판정 행이 없으면 승인 대기(HOLD).
create or replace view valuation_prices_v as
select p.price_id, p.base_date, p.symbol, p.price, p.price_type, p.source, p.fv_level, p.note, p.received_by, p.received_at,
       case d.decision when 'ACCEPT' then 'ACCEPTED' when 'REJECT' then 'REJECTED' else 'HOLD' end as status,
       coalesce(d.auto, false) as auto_accepted, d.decided_by, d.reason, d.decided_at
  from valuation_prices p left join valuation_price_decisions d using (price_id);

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('PRICE_TYPE', '평가가격 유형', '평가가격이 어떤 값인지 (R-149).', 'valuation_prices.price_type', true),
    ('PRICE_SOURCE', '평가가격 출처', '평가가격을 어디서 받았는지 (R-149). 같은 날 여러 출처가 있으면 위에서부터 채택해요.', 'valuation_prices.source', true),
    ('PRICE_DECISION', '평가가격 판정', '평가가격을 쓸지에 대한 판정 (R-150).', 'valuation_price_decisions.decision', true),
    ('PRICE_STATUS', '평가가격 상태', '판정으로 정해지는 평가가격의 상태 (R-150).', 'valuation_prices_v.status', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('PRICE_TYPE', 'CLOSE', '종가', '시장의 그날 종가', 1),
    ('PRICE_TYPE', 'QUOTE', '현재가', '받은 시각의 시장 가격', 2),
    ('PRICE_TYPE', 'MODEL', '평가사·이론가', '시장에서 직접 관측하지 않은 값 (민평 수익률로 계산한 가격 등)', 3),
    ('PRICE_TYPE', 'CARRIED', '전일 가격 이월', '그날 가격이 없어 직전 채택 가격을 사람이 그대로 쓰기로 함', 4),
    ('PRICE_SOURCE', 'MANUAL', '손 입력', '사람이 넣거나 바로잡은 값. 다른 출처보다 앞서요', 1),
    ('PRICE_SOURCE', 'FSC_KRX', '금융위 채권시세', '공공데이터포털 금융위원회 채권시세정보 (한국거래소 종가, 다음 영업일 제공)', 2),
    ('PRICE_SOURCE', 'FILE', '파일', 'CSV 파일로 올린 값', 3),
    ('PRICE_SOURCE', 'BROKER', '증권사', '증권사 연결이 준 값', 4),
    ('PRICE_DECISION', 'ACCEPT', '채택', '평가에 쓸 수 있음', 1),
    ('PRICE_DECISION', 'REJECT', '버림', '평가에 쓰지 않음', 2),
    ('PRICE_STATUS', 'ACCEPTED', '채택', null, 1),
    ('PRICE_STATUS', 'REJECTED', '버림', null, 2),
    ('PRICE_STATUS', 'HOLD', '승인 대기', '검증에 걸려 사람의 판정을 기다림', 3),
    ('AUDIT_ACTION', 'PRICE_ADD', '평가가격 입력', '평가가격을 넣거나 파일로 올리거나 전일 가격을 이월함', 107),
    ('AUDIT_ACTION', 'PRICE_DECIDE', '평가가격 판정', '승인 대기인 평가가격을 채택하거나 버림', 108);

comment on table valuation_prices is '평가가격 원장 (받은 가격마다 한 행, 수정·삭제 불가)';
comment on column valuation_prices.price_id is '가격 번호';
comment on column valuation_prices.base_date is '기준일';
comment on column valuation_prices.symbol is '종목번호';
comment on column valuation_prices.price is '가격 (채권: 액면 10,000원당 원, 경과이자 포함)';
comment on column valuation_prices.price_type is '가격 유형 (공통코드 PRICE_TYPE)';
comment on column valuation_prices.source is '출처 (공통코드 PRICE_SOURCE)';
comment on column valuation_prices.fv_level is '공정가치 서열 (1 시장 가격 / 2 관측 가능한 투입변수 / 3 관측 불가)';
comment on column valuation_prices.note is '비고 (이월·정정 사유 등)';
comment on column valuation_prices.received_by is '받은 사람 (자동 수신은 프로그램 이름)';
comment on column valuation_prices.received_at is '받은 시각';
comment on table valuation_price_decisions is '평가가격 판정 (가격마다 한 번, 수정·삭제 불가)';
comment on column valuation_price_decisions.price_id is '가격 번호';
comment on column valuation_price_decisions.decision is '판정 (공통코드 PRICE_DECISION)';
comment on column valuation_price_decisions.auto is '자동 채택 (검증을 통과해 받을 때 채택)';
comment on column valuation_price_decisions.decided_by is '판정한 사람';
comment on column valuation_price_decisions.reason is '사유 (사람의 판정은 필수)';
comment on column valuation_price_decisions.decided_at is '판정 시각';
comment on view valuation_prices_v is '평가가격 현황 (가격마다 한 행과 지금 상태)';
comment on column valuation_prices_v.price_id is '가격 번호';
comment on column valuation_prices_v.base_date is '기준일';
comment on column valuation_prices_v.symbol is '종목번호';
comment on column valuation_prices_v.price is '가격';
comment on column valuation_prices_v.price_type is '가격 유형';
comment on column valuation_prices_v.source is '출처';
comment on column valuation_prices_v.fv_level is '공정가치 서열';
comment on column valuation_prices_v.note is '비고';
comment on column valuation_prices_v.received_by is '받은 사람';
comment on column valuation_prices_v.received_at is '받은 시각';
comment on column valuation_prices_v.status is '상태 (공통코드 PRICE_STATUS)';
comment on column valuation_prices_v.auto_accepted is '자동 채택';
comment on column valuation_prices_v.decided_by is '판정한 사람';
comment on column valuation_prices_v.reason is '판정 사유';
comment on column valuation_prices_v.decided_at is '판정 시각';
