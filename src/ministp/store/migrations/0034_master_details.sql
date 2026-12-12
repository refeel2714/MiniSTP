-- title: 종목 마스터 상세 이력: KIS 마스터 파일의 나머지 항목(지수 편입, 업종, 시장 조치, 거래 조건, 자본·재무)과 적재별 기준가·시가총액·락구분·증거금률
-- erd: 2.34
--
-- ERD v2.33 -> v2.34 (스펙 R-94, 처음 초안은 v2.26 -> v2.27이었고 12/12 통합 때 0027~0033 뒤로 옮김, 12/4 사용자: 종목정보 화면에 받을 수 있는 항목을 전부). 0008의 이력(instrument_master)은
-- 종목명·시장·증권그룹·상태 등 15개 속성만 담았다. KIS 마스터 파일 한 줄에는 그 밖에도 지수 편입(KOSPI100·50,
-- KOSDAQ150, KRX100·300 등), KRX 섹터지수, 지수업종 대·중·소분류, 시장 조치(단기과열, 공매도과열, 불성실공시 등),
-- 신용·대주 가능, 자본금·공모가·결산월, KIS 재무 요약(매출액·영업이익·경상이익·당기순이익·ROE)이 있다.
-- 이 항목들은 instrument_master_details에 같은 방식으로(종목마다 값이 바뀐 날에만 한 행) 쌓는다. 시장에 따라 없는
-- 항목(코스피의 제조업, 코스닥의 벤처기업 등)은 비운다. 매일 바뀌는 기준가·시가총액·락구분·증거금률은 전일 거래량처럼
-- 적재마다 master_volumes에 담는다(열 넷을 더하고, 이 적재 전의 행은 비어 있다). 수정·삭제 금지.
-- 기존 행은 바뀌지 않는다. 적용 직후에는 상세 이력이 비어 있고, 다음 `master load`가 모든 종목의 첫 행을 넣는다.

create table instrument_master_details (
    detail_id           bigserial primary key,
    symbol              text not null,
    valid_from          date not null,
    load_id             bigint not null references master_loads (load_id),
    cap_size            text,
    sector_l            text,
    sector_m            text,
    sector_s            text,
    manufacturing       boolean,
    venture             boolean,
    k200_sector         text,
    etp                 text,
    group_company       text,
    kospi_member        boolean,
    kospi100            boolean,
    kospi50             boolean,
    kosdaq150           boolean,
    krx                 boolean,
    krx100              boolean,
    krx300              boolean,
    governance          boolean,
    sri                 boolean,
    krx_auto            boolean,
    krx_semi            boolean,
    krx_bio             boolean,
    krx_bank            boolean,
    krx_energy          boolean,
    krx_steel           boolean,
    krx_media           boolean,
    krx_construction    boolean,
    krx_securities      boolean,
    krx_ship            boolean,
    krx_insurance       boolean,
    krx_transport       boolean,
    low_liquidity       boolean,
    short_overheat      text,
    warning_notice      boolean,
    unfaithful          boolean,
    caution_alert       boolean,
    short_sell_overheat boolean,
    abnormal_surge      boolean,
    backdoor            boolean,
    elw_issuer          boolean,
    odd_lot             bigint,
    credit_ok           boolean,
    credit_days         bigint,
    credit_limit_over   boolean,
    collateral_loan     boolean,
    stock_lending       boolean,
    par_change          text,
    capital_change      text,
    capital             numeric(21, 0),
    ipo_price           bigint,
    fiscal_month        text,
    fin_base            text,
    sales               bigint,
    op_profit           bigint,
    ord_profit          bigint,
    net_income          bigint,
    roe                 numeric,
    constraint instrument_master_details_symbol_key unique (symbol, valid_from)
);
create index instrument_master_details_load_idx on instrument_master_details (load_id);

alter table master_volumes
    add column base_price    bigint check (base_price >= 0),
    add column market_cap_e8 bigint check (market_cap_e8 >= 0),
    add column lock_code     text,
    add column margin_rate   integer check (margin_rate >= 0);

comment on table instrument_master_details is '종목 마스터 상세 이력 (KIS 마스터 파일의 나머지 항목, 바뀐 날에만 한 행, 수정·삭제 불가)';
comment on column instrument_master_details.detail_id is '상세 이력 번호';
comment on column instrument_master_details.symbol is '종목코드';
comment on column instrument_master_details.valid_from is '적용 시작일 (적재 기준일)';
comment on column instrument_master_details.load_id is '적재 번호';
comment on column instrument_master_details.cap_size is '시가총액 규모 (KIS 코드)';
comment on column instrument_master_details.sector_l is '지수업종 대분류 (KIS 업종코드)';
comment on column instrument_master_details.sector_m is '지수업종 중분류 (KIS 업종코드)';
comment on column instrument_master_details.sector_s is '지수업종 소분류 (KIS 업종코드)';
comment on column instrument_master_details.manufacturing is '제조업 여부 (코스피만)';
comment on column instrument_master_details.venture is '벤처기업 여부 (코스닥만)';
comment on column instrument_master_details.k200_sector is 'KOSPI200 섹터업종 (KIS 코드) (코스피만)';
comment on column instrument_master_details.etp is 'ETP 상품 구분 (KIS 코드)';
comment on column instrument_master_details.group_company is '그룹사 코드 (KIS 코드)';
comment on column instrument_master_details.kospi_member is 'KOSPI 편입 여부 (코스피만)';
comment on column instrument_master_details.kospi100 is 'KOSPI100 편입 여부 (코스피만)';
comment on column instrument_master_details.kospi50 is 'KOSPI50 편입 여부 (코스피만)';
comment on column instrument_master_details.kosdaq150 is 'KOSDAQ150 편입 여부 (코스닥만)';
comment on column instrument_master_details.krx is 'KRX 종목 여부';
comment on column instrument_master_details.krx100 is 'KRX100 편입 여부';
comment on column instrument_master_details.krx300 is 'KRX300 편입 여부';
comment on column instrument_master_details.governance is '지배구조지수 편입 여부 (코스피만)';
comment on column instrument_master_details.sri is 'SRI 지수 편입 여부 (코스피만)';
comment on column instrument_master_details.krx_auto is 'KRX 자동차 여부';
comment on column instrument_master_details.krx_semi is 'KRX 반도체 여부';
comment on column instrument_master_details.krx_bio is 'KRX 바이오 여부';
comment on column instrument_master_details.krx_bank is 'KRX 은행 여부';
comment on column instrument_master_details.krx_energy is 'KRX 에너지화학 여부';
comment on column instrument_master_details.krx_steel is 'KRX 철강 여부';
comment on column instrument_master_details.krx_media is 'KRX 미디어통신 여부';
comment on column instrument_master_details.krx_construction is 'KRX 건설 여부';
comment on column instrument_master_details.krx_securities is 'KRX 증권 여부';
comment on column instrument_master_details.krx_ship is 'KRX 선박 여부';
comment on column instrument_master_details.krx_insurance is 'KRX 보험 여부';
comment on column instrument_master_details.krx_transport is 'KRX 운송 여부';
comment on column instrument_master_details.low_liquidity is '저유동성 여부';
comment on column instrument_master_details.short_overheat is '단기과열 구분 (0 해당 없음, 그 밖은 KIS 코드)';
comment on column instrument_master_details.warning_notice is '시장경고 예고 여부';
comment on column instrument_master_details.unfaithful is '불성실공시 여부';
comment on column instrument_master_details.caution_alert is '투자주의환기 여부 (코스닥만)';
comment on column instrument_master_details.short_sell_overheat is '공매도과열 여부';
comment on column instrument_master_details.abnormal_surge is '이상급등 여부';
comment on column instrument_master_details.backdoor is '우회상장 여부';
comment on column instrument_master_details.elw_issuer is 'ELW 발행 여부 (코스피만)';
comment on column instrument_master_details.odd_lot is '시간외 매매수량단위 (주)';
comment on column instrument_master_details.credit_ok is '신용주문 가능 여부';
comment on column instrument_master_details.credit_days is '신용기간 (일)';
comment on column instrument_master_details.credit_limit_over is '회사신용한도 초과 여부';
comment on column instrument_master_details.collateral_loan is '담보대출 가능 여부';
comment on column instrument_master_details.stock_lending is '대주 가능 여부';
comment on column instrument_master_details.par_change is '액면변경 구분 (00 해당 없음, 01 액면분할, 02 액면병합, 99 기타)';
comment on column instrument_master_details.capital_change is '증자 구분 (00 해당 없음, 01 유상증자, 02 무상증자, 03 유무상증자, 99 기타)';
comment on column instrument_master_details.capital is '자본금 (원, KIS 표기 그대로)';
comment on column instrument_master_details.ipo_price is '공모가 (원)';
comment on column instrument_master_details.fiscal_month is '결산월 (MM)';
comment on column instrument_master_details.fin_base is '재무 기준년월 (KIS 재무 요약의 기준, YYYYMM)';
comment on column instrument_master_details.sales is '매출액 (KIS 재무 요약, 억 원으로 보임, 실파일 확인 전)';
comment on column instrument_master_details.op_profit is '영업이익 (KIS 재무 요약)';
comment on column instrument_master_details.ord_profit is '경상이익 (KIS 재무 요약)';
comment on column instrument_master_details.net_income is '당기순이익 (KIS 재무 요약, 폭 5자리)';
comment on column instrument_master_details.roe is 'ROE (KIS 재무 요약, %)';
comment on table master_volumes is '적재별 종목 일별 값 (마스터 파일의 전일 거래량·기준가·시가총액·락구분·증거금률, 수정·삭제 불가)';
comment on column master_volumes.base_price is '기준가 (원, v2.34 전 적재는 비어 있음)';
comment on column master_volumes.market_cap_e8 is '전일 기준 시가총액 (억 원, v2.34 전 적재는 비어 있음)';
comment on column master_volumes.lock_code is '락구분 (00 없음, 01 권리락, 02 배당락, 03 분배락, 04 권배락, 05 중간배당락, 06 권리중간배당락, 99 기타)';
comment on column master_volumes.margin_rate is '증거금률 (%)';

create trigger instrument_master_details_append_only before update or delete on instrument_master_details
    for each row execute function ministp_forbid_change();
create trigger instrument_master_details_no_truncate before truncate on instrument_master_details
    for each statement execute function ministp_forbid_change();
