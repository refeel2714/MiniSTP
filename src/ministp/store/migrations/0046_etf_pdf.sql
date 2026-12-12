-- title: ETF 구성종목: KIS 구성종목시세(상위 30 + 기타)와 KRX PDF 엑셀(전체)을 기준일마다 적재
-- erd: 2.46
-- changes-data: code_groups, common_codes
--
-- ERD v2.45 -> v2.46 (스펙 R-153 v1.110, 12/12 사용자 결정 'KIS 주 출처 + KRX 엑셀 보조', '상위 30 + 기타 묶음, 필요할 때 KRX').
-- KIS "ETF 구성종목시세"는 날짜를 고를 수 없고 비중 상위 30개만 준다(12/12 실측, 069500: 201개 중 30개, 비중 합 81.91%).
-- 매일 받은 응답 파일(data/etf-pdf/날짜/종목.json)을 etf-pdf load가 적재 한 행과 구성종목 줄로 넣고, 남은 비중은 '기타' 한 줄로 둔다.
-- 리밸런싱 기준일처럼 정확해야 하는 날은 사용자가 KRX 정보데이터시스템 [13108] PDF에서 내려받은 엑셀을 etf-pdf import로 넣고,
-- 같은 ETF·기준일에 KRX가 있으면 그것을 쓴다(etf_pdf_current_v). 두 테이블 모두 수정·삭제 금지. 기존 행은 바뀌지 않고
-- 공통코드 그룹 하나(출처)와 감사 행위 코드 하나가 는다. 적용 직후에는 표가 비어 있다.
-- 번호: 다른 초안(분개모형 #191 등)이 먼저 머지되면 이 파일 번호와 ERD 버전을 뒤로 민다.

-- v2.39 ETF 구성종목 (R-153): 받은 응답 파일 하나(ETF × 기준일 × 출처)가 적재 한 행. KIS는 비중 상위 30개 + 남은 비중 '기타' 한 줄,
-- KRX [13108] PDF 엑셀은 전체 구성. 같은 날 KRX가 있으면 KRX를 쓴다(etf_pdf_current_v). 둘 다 수정·삭제 금지.
create table etf_pdf_loads (
    load_id         bigserial primary key,
    etf_symbol      text not null,
    base_date       date not null,
    source          text not null check (source in ('KIS', 'KRX')),
    file_sha256     text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
    fetched_at      timestamptz,
    reported_count  integer check (reported_count >= 0),
    nav             numeric,
    cu_units        numeric check (cu_units > 0),
    loaded_by       text not null,
    loaded_at       timestamptz not null default now(),
    constraint etf_pdf_loads_file_key unique (etf_symbol, base_date, source, file_sha256)
);
create table etf_pdf_items (
    load_id    bigint not null references etf_pdf_loads (load_id),
    line_no    integer not null check (line_no >= 1),
    comp_code  text,
    comp_name  text not null,
    shares     numeric,
    value      numeric,
    weight     numeric,
    is_other   boolean not null default false,
    primary key (load_id, line_no),
    constraint etf_pdf_items_other_check check (not is_other or comp_code is null)
);
create or replace view etf_pdf_current_v as
select distinct on (etf_symbol, base_date) load_id, etf_symbol, base_date, source, reported_count, nav, cu_units, loaded_at
  from etf_pdf_loads
 order by etf_symbol, base_date, (source = 'KRX') desc, loaded_at desc, load_id desc;

comment on table etf_pdf_loads is 'ETF 구성종목 적재 (받은 파일 하나 = ETF × 기준일 × 출처, 수정·삭제 불가, R-153)';
comment on column etf_pdf_loads.load_id is '적재 번호';
comment on column etf_pdf_loads.etf_symbol is 'ETF 종목코드';
comment on column etf_pdf_loads.base_date is '기준일 (KIS는 받은 날, KRX는 엑셀의 조회일)';
comment on column etf_pdf_loads.source is '출처 (KIS 구성종목시세 상위 30 / KRX 정보데이터시스템 PDF 전체)';
comment on column etf_pdf_loads.file_sha256 is '받은 파일의 SHA-256';
comment on column etf_pdf_loads.fetched_at is '받은 시각 (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.reported_count is 'ETF 기본의 구성종목 수 (KIS가 알려 준 값, KRX는 엑셀 줄 수)';
comment on column etf_pdf_loads.nav is 'NAV (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.cu_units is 'CU 단위 증권 수 (KIS 응답, KRX 엑셀은 비움)';
comment on column etf_pdf_loads.loaded_by is '적재한 사람 (PC 로그인)';
comment on column etf_pdf_loads.loaded_at is '적재 시각';
comment on table etf_pdf_items is 'ETF 구성종목 줄 (적재마다, 수정·삭제 불가)';
comment on column etf_pdf_items.load_id is '적재 번호';
comment on column etf_pdf_items.line_no is '줄 번호 (비중 큰 순)';
comment on column etf_pdf_items.comp_code is '구성종목 코드 (현금·기타는 비움)';
comment on column etf_pdf_items.comp_name is '구성종목명';
comment on column etf_pdf_items.shares is 'CU당 수량 (KRX 엑셀, KIS는 비움)';
comment on column etf_pdf_items.value is 'CU당 평가금액 (원)';
comment on column etf_pdf_items.weight is '비중 (%)';
comment on column etf_pdf_items.is_other is '기타 묶음 여부 (KIS 상위 30 밖의 남은 비중 한 줄)';
comment on view etf_pdf_current_v is 'ETF·기준일마다 쓰는 적재 (KRX가 있으면 KRX, 없으면 마지막 KIS)';
comment on column etf_pdf_current_v.load_id is '적재 번호';
comment on column etf_pdf_current_v.etf_symbol is 'ETF 종목코드';
comment on column etf_pdf_current_v.base_date is '기준일';
comment on column etf_pdf_current_v.source is '출처';
comment on column etf_pdf_current_v.reported_count is 'ETF 기본의 구성종목 수';
comment on column etf_pdf_current_v.nav is 'NAV';
comment on column etf_pdf_current_v.cu_units is 'CU 단위 증권 수';
comment on column etf_pdf_current_v.loaded_at is '적재 시각';

create trigger etf_pdf_loads_append_only before update or delete on etf_pdf_loads
    for each row execute function ministp_forbid_change();
create trigger etf_pdf_loads_no_truncate before truncate on etf_pdf_loads
    for each statement execute function ministp_forbid_change();
create trigger etf_pdf_items_append_only before update or delete on etf_pdf_items
    for each row execute function ministp_forbid_change();
create trigger etf_pdf_items_no_truncate before truncate on etf_pdf_items
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('ETF_PDF_SOURCE', 'ETF 구성종목 출처', 'ETF 구성종목을 어디서 받았는지 (R-153). 같은 날 KRX가 있으면 KRX를 써요.', 'etf_pdf_loads.source', true);

insert into common_codes (group_id, code, name, description, sort_order) values
    ('ETF_PDF_SOURCE', 'KIS', 'KIS 구성종목시세', '매일 받는 비중 상위 30개, 남은 비중은 ''기타'' 한 줄', 1),
    ('ETF_PDF_SOURCE', 'KRX', 'KRX PDF 엑셀', 'KRX 정보데이터시스템 [13108]에서 내려받은 전체 구성', 2),
    ('AUDIT_ACTION', 'ETF_PDF_LOAD', 'ETF 구성종목 적재', '받은 KIS 응답이나 KRX PDF 엑셀을 기준일의 구성종목으로 넣음 (R-153)', 111);
