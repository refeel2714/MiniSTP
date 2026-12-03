-- title: 기관 마스터: 기관·역할·식별자 이력, 종목 발행사, 외부 적재(DART·금융위)
-- erd: 2.23
-- changes-data: code_groups, common_codes
--
-- ERD v2.22 -> v2.23 (스펙 R-113·R-114, 11/30 사용자: 기관 범위는 금융기관뿐 아니라 평가사·일반기업까지, 기관 ID는
-- 기관 구분 글자 + 상세 분류 글자 + 순번, 일반기업의 상세 분류는 업종(KSIC) 대분류, 상장은 구분과 따로 시장·이벤트 이력). 증권사·은행·발행사·운용사·평가사·신용평가사·거래상대방과 우리 법인을 기관 하나의 표에 두고,
-- 역할과 식별자(법인등록번호·DART 고유번호·금융공동망 코드 등)는 적용시작일 이력으로 쌓는다. 종목은 발행사(ETF는 운용사),
-- 법인은 자기 기관을 가리킨다. 바깥(DART 고유번호 파일, 금융위원회 금융회사기본정보)에서 받은 값은 차이를 먼저 저장하고
-- 사람이 적용해야 들어온다. 모든 새 테이블은 수정·삭제 금지다.
-- 기존 테이블과 기존 행은 바뀌지 않는다. 계좌의 증권사 칸(trading_accounts.broker)은 그대로 두고, 그 코드를 증권사 기관의
-- 식별자(BROKER_CODE)로 옮긴다. code_groups는 기관 그룹 열하나, common_codes는 그 코드와 감사 행위 열이 는다.

create table institutions (
    inst_id    text primary key check (inst_id ~ '^[FBPX][A-Z][0-9]{5}$'),
    inst_type  text not null check (inst_type in ('FIN', 'BIZ', 'PUB', 'FOREIGN')),
    inst_class text not null check (inst_class in ('FS', 'FB', 'FA', 'FI', 'FC', 'FE', 'BA', 'BB', 'BC', 'BD', 'BE', 'BF', 'BG', 'BH', 'BI', 'BJ', 'BK', 'BL', 'BM', 'BN', 'BO', 'BP', 'BQ', 'BR', 'BS', 'BZ', 'PX', 'PD', 'PB', 'PG', 'XF', 'XB')),
    created_at timestamptz not null default now(),
    constraint institutions_class_check check (left(inst_class, 1) = case inst_type when 'FIN' then 'F'
        when 'BIZ' then 'B' when 'PUB' then 'P' else 'X' end),
    constraint institutions_prefix_check check (left(inst_id, 2) = inst_class)
);

create table institution_profiles (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    name           text not null check (length(btrim(name)) between 1 and 100),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index institution_profiles_inst_idx on institution_profiles (inst_id, effective_from);

create table institution_roles (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    role           text not null check (role in ('OWN', 'ISSUER', 'ASSET_MANAGER', 'BROKER', 'BANK', 'VALUATION',
                                                 'RATING', 'COUNTERPARTY')),
    active         boolean not null,
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index institution_roles_inst_idx on institution_roles (inst_id, role, effective_from);

create table institution_loads (
    load_id    bigserial primary key,
    source     text not null check (source in ('DART', 'FSC')),
    as_of      date not null,
    fetched_at timestamptz not null,
    sha256     text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    file_rows  integer not null check (file_rows >= 0),
    created_at timestamptz not null default now()
);

create table institution_load_items (
    load_id  bigint not null references institution_loads (load_id),
    item_no  integer not null check (item_no > 0),
    kind     text not null check (kind in ('NEW', 'CHANGE', 'UNMATCHED')),
    inst_id  text references institutions (inst_id),
    subject  text not null,
    field    text not null,
    before   text,
    after    text,
    note     text,
    payload  jsonb not null,
    primary key (load_id, item_no)
);

create table institution_load_ends (
    load_id  bigint primary key references institution_loads (load_id),
    outcome  text not null check (outcome in ('APPLIED', 'DISCARDED')),
    reason   text,
    ended_by text not null,
    ended_at timestamptz not null default now()
);

create table institution_ids (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    scheme         text not null check (scheme in ('CRNO', 'BZNO', 'DART', 'FSS', 'BANK_CODE', 'LEI', 'BROKER_CODE')),
    value          text not null check (value ~ '^[A-Z0-9]{1,20}$'),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index institution_ids_inst_idx on institution_ids (inst_id, scheme, effective_from);
create index institution_ids_value_idx on institution_ids (scheme, value);

create table institution_listings (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    market         text not null check (market in ('KOSPI', 'KOSDAQ', 'KONEX')),
    stock_code     text not null check (stock_code ~ '^[0-9A-Z]{6}$'),
    event          text not null check (event in ('LISTED', 'TRANSFER', 'DELISTED')),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    constraint institution_listings_load_check check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index institution_listings_inst_idx on institution_listings (inst_id, effective_from);
create index institution_listings_code_idx on institution_listings (stock_code);

create table institution_industries (
    id             bigserial primary key,
    inst_id        text not null references institutions (inst_id),
    ksic_code      text not null check (ksic_code ~ '^[A-Z]?[0-9]{2,5}$'),
    industry_name  text check (length(btrim(industry_name)) between 1 and 100),
    business_type  text check (length(btrim(business_type)) between 1 and 100),
    source         text not null check (source in ('DART', 'FSC', 'MANUAL', 'MIGRATION')),
    load_id        bigint references institution_loads (load_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now(),
    constraint institution_industries_load_check check ((source in ('DART', 'FSC')) = (load_id is not null))
);
create index institution_industries_inst_idx on institution_industries (inst_id, effective_from);

create table instrument_issuers (
    id             bigserial primary key,
    symbol         text not null references instruments (symbol),
    inst_id        text not null references institutions (inst_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index instrument_issuers_symbol_idx on instrument_issuers (symbol, effective_from);

create table company_institutions (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    inst_id        text not null references institutions (inst_id),
    effective_from date not null,
    reason         text,
    created_at     timestamptz not null default now()
);
create index company_institutions_company_idx on company_institutions (company_id, effective_from);

create view institution_loads_v as
select l.load_id, l.source, l.as_of, l.fetched_at, l.sha256, l.file_rows, l.created_at,
       coalesce(e.outcome, 'PREVIEW') as status,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'NEW') as new_count,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'CHANGE') as change_count,
       (select count(*) from institution_load_items i where i.load_id = l.load_id and i.kind = 'UNMATCHED') as unmatched_count,
       e.ended_at, e.ended_by, e.reason
  from institution_loads l left join institution_load_ends e using (load_id);

create trigger institutions_append_only before update or delete on institutions
    for each row execute function ministp_forbid_change();
create trigger institutions_no_truncate before truncate on institutions
    for each statement execute function ministp_forbid_change();
create trigger institution_profiles_append_only before update or delete on institution_profiles
    for each row execute function ministp_forbid_change();
create trigger institution_profiles_no_truncate before truncate on institution_profiles
    for each statement execute function ministp_forbid_change();
create trigger institution_roles_append_only before update or delete on institution_roles
    for each row execute function ministp_forbid_change();
create trigger institution_roles_no_truncate before truncate on institution_roles
    for each statement execute function ministp_forbid_change();
create trigger institution_loads_append_only before update or delete on institution_loads
    for each row execute function ministp_forbid_change();
create trigger institution_loads_no_truncate before truncate on institution_loads
    for each statement execute function ministp_forbid_change();
create trigger institution_load_items_append_only before update or delete on institution_load_items
    for each row execute function ministp_forbid_change();
create trigger institution_load_items_no_truncate before truncate on institution_load_items
    for each statement execute function ministp_forbid_change();
create trigger institution_load_ends_append_only before update or delete on institution_load_ends
    for each row execute function ministp_forbid_change();
create trigger institution_load_ends_no_truncate before truncate on institution_load_ends
    for each statement execute function ministp_forbid_change();
create trigger institution_ids_append_only before update or delete on institution_ids
    for each row execute function ministp_forbid_change();
create trigger institution_ids_no_truncate before truncate on institution_ids
    for each statement execute function ministp_forbid_change();
create trigger institution_listings_append_only before update or delete on institution_listings
    for each row execute function ministp_forbid_change();
create trigger institution_listings_no_truncate before truncate on institution_listings
    for each statement execute function ministp_forbid_change();
create trigger institution_industries_append_only before update or delete on institution_industries
    for each row execute function ministp_forbid_change();
create trigger institution_industries_no_truncate before truncate on institution_industries
    for each statement execute function ministp_forbid_change();
create trigger instrument_issuers_append_only before update or delete on instrument_issuers
    for each row execute function ministp_forbid_change();
create trigger instrument_issuers_no_truncate before truncate on instrument_issuers
    for each statement execute function ministp_forbid_change();
create trigger company_institutions_append_only before update or delete on company_institutions
    for each row execute function ministp_forbid_change();
create trigger company_institutions_no_truncate before truncate on company_institutions
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('INST_TYPE', '기관 구분', '기관 ID의 앞 글자를 정하는 구분 (R-113). 등록 때 정하고 바꾸지 않아요.', 'institutions.inst_type', true),
    ('INST_CLASS', '기관 상세 분류', '기관 구분 안의 분류. 코드가 기관 ID의 앞 두 글자예요 (R-113). 등록 때 정하고 바꾸지 않아요.', 'institutions.inst_class', true),
    ('INST_ROLE', '기관 역할', '기관이 우리와 맺는 관계. 한 기관이 여러 역할을 가질 수 있고 적용시작일 이력으로 쌓여요 (R-113).', 'institution_roles.role', true),
    ('INST_ID_SCHEME', '기관 식별자 종류', '기관마다 가진 번호가 달라서 종류와 값으로 쌓아요 (R-113).', 'institution_ids.scheme', true),
    ('INST_SOURCE', '기관 정보 출처', '기관 식별자를 어디서 받았는지 (R-113).', 'institution_ids.source', true),
    ('INST_MARKET', '상장 시장', '기관이 상장된 시장 (R-113). 상장 이력의 시장 칸.', 'institution_listings.market', true),
    ('INST_LISTING_EVENT', '상장 이벤트', '상장 이력 한 줄이 무슨 일인지 (R-113). 입력하지 않고 지금 상장 상태로 정해져요.', 'institution_listings.event', true),
    ('INST_LOAD_ITEM', '기관 적재 차이', '받은 파일과 DB의 차이 한 줄의 종류 (R-114).', 'institution_load_items.kind', true),
    ('INST_LOAD_STATUS', '기관 적재 상태', '외부 적재가 어디까지 갔는지 (R-114).', 'institution_loads_v.status', true),
    ('INST_LOAD_SOURCE', '기관 적재 출처', '외부 적재가 받은 곳 (R-114). 기관 정보 출처 가운데 바깥 둘이에요.', 'institution_loads.source', true),
    ('INST_LOAD_OUTCOME', '기관 적재 결과', '끝난 외부 적재가 어떻게 끝났는지 (R-114).', 'institution_load_ends.outcome', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('INST_TYPE', 'FIN', '금융회사', '은행·증권·자산운용·보험 등 금융위원회 인가 회사. ID 앞 글자 F', 1),
    ('INST_TYPE', 'BIZ', '일반기업', '상장사 등 일반 법인과 우리 법인, 평가사·신용평가사. ID 앞 글자 B, 둘째 글자는 업종 대분류', 2),
    ('INST_TYPE', 'PUB', '공공기관', '거래소·예탁결제원·금융결제원·한국은행 등. ID 앞 글자 P', 3),
    ('INST_TYPE', 'FOREIGN', '외국 기관', '국내 법인등록번호가 없는 외국 법인. ID 앞 글자 X', 4),
    ('INST_CLASS', 'FS', '증권사', '금융회사: 주문을 내는 증권사', 1),
    ('INST_CLASS', 'FB', '은행', '금융회사: 은행', 2),
    ('INST_CLASS', 'FA', '자산운용사', '금융회사: ETF·펀드 운용사', 3),
    ('INST_CLASS', 'FI', '보험사', '금융회사: 생명·손해보험', 4),
    ('INST_CLASS', 'FC', '여신금융회사', '금융회사: 카드·캐피탈', 5),
    ('INST_CLASS', 'FE', '기타 금융회사', '금융회사: 저축은행·신탁·금융지주 등', 6),
    ('INST_CLASS', 'BA', '농업, 임업 및 어업', '일반기업: KSIC 대분류 A', 7),
    ('INST_CLASS', 'BB', '광업', '일반기업: KSIC 대분류 B', 8),
    ('INST_CLASS', 'BC', '제조업', '일반기업: KSIC 대분류 C', 9),
    ('INST_CLASS', 'BD', '전기, 가스, 증기 및 공기 조절 공급업', '일반기업: KSIC 대분류 D', 10),
    ('INST_CLASS', 'BE', '수도, 하수 및 폐기물 처리, 원료 재생업', '일반기업: KSIC 대분류 E', 11),
    ('INST_CLASS', 'BF', '건설업', '일반기업: KSIC 대분류 F', 12),
    ('INST_CLASS', 'BG', '도매 및 소매업', '일반기업: KSIC 대분류 G', 13),
    ('INST_CLASS', 'BH', '운수 및 창고업', '일반기업: KSIC 대분류 H', 14),
    ('INST_CLASS', 'BI', '숙박 및 음식점업', '일반기업: KSIC 대분류 I', 15),
    ('INST_CLASS', 'BJ', '정보통신업', '일반기업: KSIC 대분류 J', 16),
    ('INST_CLASS', 'BK', '금융 및 보험업', '일반기업: KSIC 대분류 K', 17),
    ('INST_CLASS', 'BL', '부동산업', '일반기업: KSIC 대분류 L', 18),
    ('INST_CLASS', 'BM', '전문, 과학 및 기술 서비스업', '일반기업: KSIC 대분류 M', 19),
    ('INST_CLASS', 'BN', '사업시설 관리, 사업 지원 및 임대 서비스업', '일반기업: KSIC 대분류 N', 20),
    ('INST_CLASS', 'BO', '공공 행정, 국방 및 사회보장 행정', '일반기업: KSIC 대분류 O', 21),
    ('INST_CLASS', 'BP', '교육 서비스업', '일반기업: KSIC 대분류 P', 22),
    ('INST_CLASS', 'BQ', '보건업 및 사회복지 서비스업', '일반기업: KSIC 대분류 Q', 23),
    ('INST_CLASS', 'BR', '예술, 스포츠 및 여가관련 서비스업', '일반기업: KSIC 대분류 R', 24),
    ('INST_CLASS', 'BS', '협회 및 단체, 수리 및 기타 개인 서비스업', '일반기업: KSIC 대분류 S', 25),
    ('INST_CLASS', 'BZ', '업종 미분류', '일반기업: 등록할 때 업종을 모름 (우리 법인은 처음에 여기). 업종은 뒤에 이력으로', 26),
    ('INST_CLASS', 'PX', '거래소', '공공기관: 한국거래소', 27),
    ('INST_CLASS', 'PD', '예탁·결제기관', '공공기관: 예탁결제원·금융결제원', 28),
    ('INST_CLASS', 'PB', '중앙은행', '공공기관: 한국은행', 29),
    ('INST_CLASS', 'PG', '정부·공공기관', '공공기관: 정부 부처·공공기관', 30),
    ('INST_CLASS', 'XF', '외국 금융회사', '외국 기관: 금융회사', 31),
    ('INST_CLASS', 'XB', '외국 일반기업', '외국 기관: 일반 법인', 32),
    ('INST_ROLE', 'OWN', '우리 법인', '장부를 가진 법인 (법인 테이블과 연결)', 1),
    ('INST_ROLE', 'ISSUER', '발행사', '우리가 가진 종목을 발행한 회사', 2),
    ('INST_ROLE', 'ASSET_MANAGER', '운용사', 'ETF·펀드를 운용하는 회사 (ETF의 발행사 칸에 연결)', 3),
    ('INST_ROLE', 'BROKER', '증권사', '주문을 내고 잔고를 받아 오는 증권사', 4),
    ('INST_ROLE', 'BANK', '은행', '본사 자금 계좌가 있는 은행', 5),
    ('INST_ROLE', 'VALUATION', '평가사', '채권·비상장 가격을 주는 채권평가사', 6),
    ('INST_ROLE', 'RATING', '신용평가사', '신용등급을 주는 회사', 7),
    ('INST_ROLE', 'COUNTERPARTY', '거래상대방', '장외 거래의 상대방', 8),
    ('INST_ID_SCHEME', 'CRNO', '법인등록번호', '숫자 13자리', 1),
    ('INST_ID_SCHEME', 'BZNO', '사업자등록번호', '숫자 10자리', 2),
    ('INST_ID_SCHEME', 'DART', 'DART 고유번호', '전자공시 고유번호, 숫자 8자리', 3),
    ('INST_ID_SCHEME', 'FSS', '금감원 고유번호', '금융감독원 법인 고유번호', 4),
    ('INST_ID_SCHEME', 'BANK_CODE', '금융공동망 기관코드', '이체할 때 쓰는 숫자 3자리', 5),
    ('INST_ID_SCHEME', 'LEI', 'LEI', '국제 법인 식별자, 영문·숫자 20자리', 6),
    ('INST_ID_SCHEME', 'BROKER_CODE', '증권사 코드 (MiniSTP)', '계좌의 증권사 칸에 적는 코드 (예: KIS)', 7),
    ('INST_SOURCE', 'DART', 'DART', '전자공시 고유번호 파일', 1),
    ('INST_SOURCE', 'FSC', '금융위', '공공데이터포털 금융위원회_금융회사기본정보', 2),
    ('INST_SOURCE', 'MANUAL', '수기', '사람이 명령이나 화면으로 넣음', 3),
    ('INST_SOURCE', 'MIGRATION', '이전 값', '0023 적용 때 기존 법인·증권사 코드에서 옮김', 4),
    ('INST_MARKET', 'KOSPI', '유가증권시장', '한국거래소 유가증권시장', 1),
    ('INST_MARKET', 'KOSDAQ', '코스닥시장', '한국거래소 코스닥시장', 2),
    ('INST_MARKET', 'KONEX', '코넥스시장', '한국거래소 코넥스시장', 3),
    ('INST_LISTING_EVENT', 'LISTED', '상장', '상장돼 있지 않던 기관이 상장 (신규·재상장)', 1),
    ('INST_LISTING_EVENT', 'TRANSFER', '시장 이전·코드 변경', '상장된 채로 시장이나 거래코드가 바뀜', 2),
    ('INST_LISTING_EVENT', 'DELISTED', '상장 폐지', '상장 폐지', 3),
    ('INST_LOAD_ITEM', 'NEW', '신규', '없는 기관을 만들어요', 1),
    ('INST_LOAD_ITEM', 'CHANGE', '변경', '있는 기관에 이름·식별자·종목 연결을 더해요', 2),
    ('INST_LOAD_ITEM', 'UNMATCHED', '못 맞춤', '넣지 않아요. 사람이 기관 정보 화면에서 연결해요', 3),
    ('INST_LOAD_STATUS', 'PREVIEW', '차이 확인 중', '차이를 저장했고 아직 넣지 않음', 1),
    ('INST_LOAD_STATUS', 'APPLIED', '적용', '차이를 DB에 넣음', 2),
    ('INST_LOAD_STATUS', 'DISCARDED', '버림', '넣지 않고 끝냄', 3),
    ('INST_LOAD_SOURCE', 'DART', 'DART 고유번호', '전자공시 고유번호 파일 (corpCode.xml)과 등록 종목 회사의 기업개황 (company.json)', 1),
    ('INST_LOAD_SOURCE', 'FSC', '금융위 금융회사기본정보', '공공데이터포털 금융위원회_금융회사기본정보', 2),
    ('INST_LOAD_OUTCOME', 'APPLIED', '적용', '차이를 DB에 넣음', 1),
    ('INST_LOAD_OUTCOME', 'DISCARDED', '버림', '넣지 않고 끝냄', 2),
    ('AUDIT_ACTION', 'INST_ADD', '기관 등록', '기관을 구분·이름·첫 역할과 함께 등록 (ID는 구분 앞 글자 + 순번)', 47),
    ('AUDIT_ACTION', 'INST_PROFILE', '기관 정보 변경', '기관명을 적용시작일과 함께 기록', 48),
    ('AUDIT_ACTION', 'INST_ROLE', '기관 역할 지정', '기관의 역할을 켜거나 끔', 49),
    ('AUDIT_ACTION', 'INST_ID', '기관 식별자 추가', '법인등록번호·DART 고유번호 등 식별자를 적용시작일과 함께 기록', 50),
    ('AUDIT_ACTION', 'INST_LINK', '기관 연결', '종목의 발행사 또는 법인과 기관을 연결', 51),
    ('AUDIT_ACTION', 'INST_LISTING', '기관 상장 정보', '상장·시장 이전·상장 폐지를 시장·거래코드와 함께 적용시작일로 기록', 52),
    ('AUDIT_ACTION', 'INST_INDUSTRY', '기관 업종', '업종(KSIC 코드·업종명)과 업태를 적용시작일과 함께 기록', 53),
    ('AUDIT_ACTION', 'INST_LOAD', '기관 외부 적재', '받은 파일과 DB의 차이를 저장 (아직 넣지 않음)', 54),
    ('AUDIT_ACTION', 'INST_LOAD_APPLY', '기관 적재 적용', '저장한 차이를 한 트랜잭션으로 넣음', 55),
    ('AUDIT_ACTION', 'INST_LOAD_DISCARD', '기관 적재 버림', '저장한 차이를 넣지 않고 끝냄', 56);

-- 이미 있는 것을 기관으로 옮긴다 (R-113). 계좌의 증권사 코드마다 증권사 하나(FS00001부터, 코드 순),
-- 법인마다 업종 미분류 일반기업 하나(BZ00001부터, 법인 ID 순, 업종·상장은 뒤에 이력으로). 이름은 공통코드의 증권사 이름과 그날의 법인명(없으면 별칭).
insert into institutions (inst_id, inst_type, inst_class)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'FIN', 'FS'
      from (select distinct broker from trading_accounts) b;
insert into institution_profiles (inst_id, name, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by b.broker)::text, 5, '0'), coalesce(c.name, b.broker), b.since,
           '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b
      left join common_codes c on c.group_id = 'BROKER' and c.code = b.broker;
insert into institution_roles (inst_id, role, active, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'BROKER', true, since, '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b;
insert into institution_ids (inst_id, scheme, value, source, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'BROKER_CODE', broker, 'MIGRATION', since,
           '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b;

insert into institutions (inst_id, inst_type, inst_class)
    select 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), 'BIZ', 'BZ' from companies;
insert into institution_profiles (inst_id, name, effective_from, reason)
    select 'BZ' || lpad(row_number() over (order by c.company_id)::text, 5, '0'),
           coalesce((select p.legal_name from company_profiles p where p.company_id = c.company_id
                      order by p.effective_from desc, p.id desc limit 1), c.alias),
           c.created_at::date, '0023 적용: 법인'
      from companies c;
insert into institution_roles (inst_id, role, active, effective_from, reason)
    select 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), 'OWN', true, created_at::date,
           '0023 적용: 법인'
      from companies;
insert into company_institutions (company_id, inst_id, effective_from, reason)
    select company_id, 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), created_at::date,
           '0023 적용: 법인'
      from companies;

comment on table institutions is '기관 (ID는 기관 구분 앞 글자 + 상세 분류 글자 + 순번 5자리, 수정·삭제 불가)';
comment on column institutions.inst_id is '기관 ID';
comment on column institutions.inst_type is '기관 구분';
comment on column institutions.inst_class is '기관 상세 분류 (ID 앞 두 글자)';
comment on column institutions.created_at is '등록 시각';
comment on table institution_industries is '기관 업종 이력 (한국표준산업분류, 수정·삭제 불가)';
comment on column institution_industries.id is '행 번호';
comment on column institution_industries.inst_id is '기관 ID';
comment on column institution_industries.ksic_code is '업종 코드 (KSIC)';
comment on column institution_industries.industry_name is '업종명 (DART 기업개황은 코드만)';
comment on column institution_industries.business_type is '업태 (사업자등록증, 선택)';
comment on column institution_industries.source is '출처';
comment on column institution_industries.load_id is '외부 적재 번호';
comment on column institution_industries.effective_from is '적용 시작일';
comment on column institution_industries.reason is '사유';
comment on column institution_industries.created_at is '기록 시각';
comment on table institution_listings is '기관 상장 이력 (시장·거래코드·이벤트, 수정·삭제 불가)';
comment on column institution_listings.id is '행 번호';
comment on column institution_listings.inst_id is '기관 ID';
comment on column institution_listings.market is '상장 시장';
comment on column institution_listings.stock_code is '거래코드 (종목코드)';
comment on column institution_listings.event is '상장 이벤트 (상장·시장 이전·상장 폐지)';
comment on column institution_listings.source is '출처';
comment on column institution_listings.load_id is '외부 적재 번호';
comment on column institution_listings.effective_from is '적용 시작일';
comment on column institution_listings.reason is '사유';
comment on column institution_listings.created_at is '기록 시각';
comment on table institution_profiles is '기관 정보 이력 (변경은 새 행으로 추가)';
comment on column institution_profiles.id is '행 번호';
comment on column institution_profiles.inst_id is '기관 ID';
comment on column institution_profiles.name is '기관명';
comment on column institution_profiles.effective_from is '적용 시작일';
comment on column institution_profiles.reason is '사유';
comment on column institution_profiles.created_at is '기록 시각';
comment on table institution_roles is '기관 역할 이력 (역할마다 켬·끔을 새 행으로 추가)';
comment on column institution_roles.id is '행 번호';
comment on column institution_roles.inst_id is '기관 ID';
comment on column institution_roles.role is '역할';
comment on column institution_roles.active is '사용 여부';
comment on column institution_roles.effective_from is '적용 시작일';
comment on column institution_roles.reason is '사유';
comment on column institution_roles.created_at is '기록 시각';
comment on table institution_ids is '기관 식별자 이력 (종류마다 마지막 행이 그날의 값)';
comment on column institution_ids.id is '행 번호';
comment on column institution_ids.inst_id is '기관 ID';
comment on column institution_ids.scheme is '식별자 종류';
comment on column institution_ids.value is '식별자 값';
comment on column institution_ids.source is '출처';
comment on column institution_ids.load_id is '적재 번호 (외부 적재로 들어온 값)';
comment on column institution_ids.effective_from is '적용 시작일';
comment on column institution_ids.reason is '사유';
comment on column institution_ids.created_at is '기록 시각';
comment on table instrument_issuers is '종목 발행사 이력 (ETF는 운용사)';
comment on column instrument_issuers.id is '행 번호';
comment on column instrument_issuers.symbol is '종목코드';
comment on column instrument_issuers.inst_id is '기관 ID';
comment on column instrument_issuers.effective_from is '적용 시작일';
comment on column instrument_issuers.reason is '사유';
comment on column instrument_issuers.created_at is '기록 시각';
comment on table company_institutions is '법인과 기관의 연결 이력 (우리 법인도 기관 하나)';
comment on column company_institutions.id is '행 번호';
comment on column company_institutions.company_id is '법인 ID';
comment on column company_institutions.inst_id is '기관 ID';
comment on column company_institutions.effective_from is '적용 시작일';
comment on column company_institutions.reason is '사유';
comment on column company_institutions.created_at is '기록 시각';
comment on table institution_loads is '기관 외부 적재 (받은 파일 하나에 한 행)';
comment on column institution_loads.load_id is '적재 번호';
comment on column institution_loads.source is '출처';
comment on column institution_loads.as_of is '기준일';
comment on column institution_loads.fetched_at is '받은 시각';
comment on column institution_loads.sha256 is '받은 파일 SHA-256';
comment on column institution_loads.file_rows is '파일 행 수';
comment on column institution_loads.created_at is '차이 저장 시각';
comment on table institution_load_items is '기관 적재 차이 (적용하면 이렇게 들어가요)';
comment on column institution_load_items.load_id is '적재 번호';
comment on column institution_load_items.item_no is '줄 번호';
comment on column institution_load_items.kind is '차이 구분';
comment on column institution_load_items.inst_id is '기관 ID (신규는 적용 때 정해요)';
comment on column institution_load_items.subject is '대상';
comment on column institution_load_items.field is '항목';
comment on column institution_load_items.before is '지금 값';
comment on column institution_load_items.after is '받은 값';
comment on column institution_load_items.note is '판단';
comment on column institution_load_items.payload is '적용할 내용';
comment on table institution_load_ends is '기관 적재 끝 (적용 또는 버림, 적재마다 한 번)';
comment on column institution_load_ends.load_id is '적재 번호';
comment on column institution_load_ends.outcome is '결과';
comment on column institution_load_ends.reason is '사유';
comment on column institution_load_ends.ended_by is '처리한 사람';
comment on column institution_load_ends.ended_at is '처리 시각';
comment on view institution_loads_v is '기관 외부 적재와 그 상태·차이 건수';
comment on column institution_loads_v.load_id is '적재 번호';
comment on column institution_loads_v.source is '출처';
comment on column institution_loads_v.as_of is '기준일';
comment on column institution_loads_v.fetched_at is '받은 시각';
comment on column institution_loads_v.sha256 is '받은 파일 SHA-256';
comment on column institution_loads_v.file_rows is '파일 행 수';
comment on column institution_loads_v.created_at is '차이 저장 시각';
comment on column institution_loads_v.status is '상태';
comment on column institution_loads_v.new_count is '신규';
comment on column institution_loads_v.change_count is '변경';
comment on column institution_loads_v.unmatched_count is '못 맞춤';
comment on column institution_loads_v.ended_at is '처리 시각';
comment on column institution_loads_v.ended_by is '처리한 사람';
comment on column institution_loads_v.reason is '사유';
