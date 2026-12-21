# MiniSTP ERD

ERD 버전: v2.59 · 스키마 해시: `8366c99750ae`

이 문서는 `scripts/gen_erd.py`가 `src/ministp/store/schema.sql`로 만든 DB에서 읽어 생성해요. 직접 고치지 말고 스키마의 한글 주석(COMMENT)을 고친 뒤 다시 생성하세요. 모든 원장 테이블은 append-only(수정·삭제 불가)예요.

## 관계도

```mermaid
erDiagram
    accounts_chart {
        text code PK "계정코드"
        text name "계정명"
        char1 normal_side "정상잔액 방향 (D 차변 / C 대변)"
        boolean in_use "사용 여부 (사용 중지한 계정은 지난 전표만 가리키고 새 분개에 쓰지 않음)"
        text parent_code FK "상위 계정 (세목만, 기본 계정은 빈칸)"
    }
    companies {
        text company_id PK "법인 ID"
        text alias "법인 별칭"
        timestamptz created_at "등록 시각"
    }
    trading_accounts {
        text account_id PK "계좌 ID"
        text company_id FK "법인 ID (비면 법인 미지정, 거래 전까지만 바꿈)"
        text alias "계좌 별칭"
        text broker "증권사 (KIS)"
        text env "환경 (PAPER 모의 / LIVE 실전)"
        text account_type "계좌 유형 (GENERAL 위탁종합 / FUTOPT 선물옵션 / GOLD 금현물)"
        text credential_ref "인증정보 참조 (PC 환경변수 이름 머리말)"
        date opened_on "개설일"
        timestamptz created_at "등록 시각"
    }
    account_status_history {
        bigint id PK "행 번호"
        text account_id FK "계좌 ID"
        text status "상태 (OPEN 정상 / SUSPENDED 정지 / CLOSED 해지)"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    company_erp_codes {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text erp_company_code "ERP 회사코드"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    company_profiles {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text legal_name "법인명"
        text biz_reg_no "사업자등록번호 (숫자 10자리, 없으면 비움)"
        smallint fiscal_end_month "결산월"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    ledger_events {
        bigint seq PK "이벤트 순번"
        text event_type "이벤트 유형"
        jsonb payload "이벤트 내용"
        timestamptz recorded_at "기록 시각"
        text account_id FK "계좌 ID"
    }
    journal_entries {
        bigint entry_id PK "전표 번호"
        bigint event_seq FK "원장 이벤트 순번"
        date date "회계일"
        text kind "전표 유형"
        text source_id "원천 참조 (체결번호 등)"
        bigint reverses_entry_id FK "역분개 대상 전표 번호"
        text account_id FK "계좌 ID"
    }
    journal_lines {
        bigint line_id PK "라인 번호"
        bigint entry_id FK "전표 번호"
        text account_code FK "계정코드"
        bigint debit "차변 금액"
        bigint credit "대변 금액"
    }
    position_ledger {
        bigint id PK "행 번호"
        bigint event_seq FK "원장 이벤트 순번"
        date trade_date "매매일"
        text symbol "종목코드"
        text exec_id "체결 ID (계좌 안에서 유일, 기초 보유는 OPEN-종목코드, 수량 변경 권리는 CA-권리번호)"
        bigint qty_delta "수량 증감"
        bigint cost_delta "장부금액 증감"
        bigint realized_pnl "실현손익"
        text account_id FK "계좌 ID"
    }
    cash_ledger {
        bigint id PK "행 번호"
        bigint event_seq FK "원장 이벤트 순번"
        date date "일자"
        text reason "사유 (입금, 결제 등)"
        bigint amount "금액 (+입금 / −출금)"
        text ref_id "참조 ID"
        text account_id FK "계좌 ID"
    }
    day_closes {
        text account_id PK,FK "계좌 ID"
        date date PK "마감일 (이 날짜까지 장부 마감)"
        bigint event_seq FK,UK "마감 이벤트 순번"
        bigint net_assets "마감 순자산"
        bigint units "마감 좌수"
        numeric(18,2) nav_per_1000 "마감 기준가 (1,000좌당)"
        timestamptz closed_at "마감 기록 시각"
    }
    audit_log {
        bigint id PK "행 번호 (1부터 빈 번호 없이)"
        timestamptz at "기록 시각"
        text channel "경로 (CLI 명령 / UI 화면 / SYSTEM 시스템)"
        text actor "실행한 PC 계정"
        text action "행위 코드"
        text outcome "결과 (DONE 처리 / REFUSED 거부 / FAILED 실패)"
        text account_id FK "계좌 ID (계좌와 무관한 행위는 비움)"
        text target "대상 (주문번호, 대사 행 번호, 코드 등)"
        jsonb detail "입력 내용 (인증키·계좌번호 제외)"
        text message "결과 메시지 (거부·실패 사유)"
        text prev_hash "앞 행의 해시"
        text hash UK "이 행의 해시 (앞 행 해시 + 이 행 내용)"
    }
    asset_groups {
        smallint group_no PK "묶음 번호"
        text name "묶음 이름"
        text description "설명"
    }
    asset_types {
        text asset_type PK "상품 유형 코드"
        smallint group_no FK "묶음 번호"
        text name "상품 유형 이름"
        text order_route "주문 경로 (API 증권사 주문 / BOOKED 거래 등록)"
        text account_type "거래 계좌 종류"
        boolean in_use "사용 (처리 규칙을 만든 유형)"
        text description "설명"
        text[] master_groups "종목 마스터 증권그룹 구분 (이 유형인 것)"
    }
    instruments {
        text symbol PK "종목코드"
        text name "종목명"
        text market "시장 (KOSPI / KOSDAQ / KRX_BOND 일반채권시장)"
        text asset_type FK "상품 유형 (사용 중인 유형만)"
    }
    asset_rules {
        text asset_type PK "상품 유형"
        date effective_from PK "적용시작일 (매매일 기준, 1900-01-01은 처음부터)"
        integer qty_unit "수량 단위 (주식 1주, 채권 액면 1,000원)"
        integer price_base "가격 기준 수량 (주식 1주당, 채권 액면 10,000원당)"
        integer settle_days "결제 주기 (매매일 + n영업일)"
        text qty_name "수량 이름"
        text note "설명"
        timestamptz created_at "기록 시각"
    }
    bond_issues {
        text isin PK,FK "종목번호 (ISIN 12자리, 종목 테이블의 종목코드)"
        integer version PK "버전 (1부터, 가장 나중 버전을 씀)"
        text name "종목명"
        text bond_class "채권 분류 (KTB 국고채권)"
        date issue_date "발행일"
        date maturity_date "만기일"
        numeric(7,4) coupon_rate "표면이율 (연 %)"
        integer interest_months "이자 지급 주기 (개월)"
        text interest_type "이자 유형 (COUPON 이표채)"
        text day_count "일수 계산 기준 (ACT_ACT 실제일수 ÷ 이자 기간 실제일수)"
        boolean inflation_linked "물가연동 여부"
        text source "출처"
        text reason "버전을 더한 사유 (첫 버전은 비움)"
        text created_by "등록한 사람"
        timestamptz created_at "기록 시각"
    }
    bond_cashflows {
        text isin PK,FK "종목번호"
        integer version PK,FK "종목 버전"
        integer seq PK "회차"
        date period_start "이자 기간 시작일 (포함)"
        date period_end "이자 기간 끝일 (약정 지급일, 불포함)"
        numeric(18,10) interest "이자 (액면 10,000원당 원)"
        numeric(18,10) principal "원금 (액면 10,000원당 원, 마지막 회차만)"
    }
    bond_position_ledger {
        bigint id PK "행 번호"
        bigint event_seq FK,UK "원장 이벤트 순번"
        text account_id FK "계좌 ID"
        date date "일자 (체결은 매매일)"
        text symbol FK "종목번호"
        text kind "변동 유형 (공통코드 BOND_MOVE_KIND)"
        text ref_id "참조 번호 (체결 ID, 이표는 종목-지급일)"
        bigint face_delta "액면 증감"
        bigint cost_delta "장부금액 증감 (경과이자 제외)"
        bigint accrued_delta "미수수익 증감"
        bigint realized_pnl "처분손익 (매도·상환)"
        bigint interest "이자수익"
        bigint tax "원천징수세액"
    }
    corporate_actions {
        bigint action_id PK "권리 번호"
        text symbol FK "종목코드"
        text action_type "권리 유형 (CASH_DIVIDEND 현금배당 / SPLIT 분할·병합 / BONUS 무상증자·주식배당 / CANCEL 취소)"
        date record_date "기준일 (배당기준일, 신주배정기준일. 분할·병합은 비움)"
        date pay_date "지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일)"
        numeric(18,2) amount_per_share "주당 배당금 (세전, 원)"
        bigint cancels_id FK,UK "취소 대상 권리 번호 (취소 행일 때)"
        text note "메모 (취소 행은 취소 사유)"
        timestamptz registered_at "등록 시각"
        numeric(18,8) shares_from "기존 주식 수 (분할·병합: 이만큼이 shares_to주가 됨 / 무상증자·주식배당: 이만큼마다 shares_to주를 더 받음)"
        numeric(18,8) shares_to "새 주식 수 (shares_from 참고)"
    }
    master_loads {
        bigint load_id PK "적재 번호"
        date base_date UK "기준일 (파일을 받은 날)"
        timestamptz fetched_at "파일을 받은 시각"
        text kospi_sha256 "코스피 파일 해시 (SHA-256)"
        text kosdaq_sha256 "코스닥 파일 해시 (SHA-256)"
        integer rows_total "종목 수"
        integer rows_new "신규 (처음 나타난 종목 수)"
        integer rows_changed "변경 (속성이 바뀐 종목 수)"
        integer rows_delisted "빠짐 (파일에서 빠진 종목 수)"
        timestamptz loaded_at "적재 시각"
    }
    instrument_master {
        bigint master_id PK "이력 번호"
        text symbol "단축코드"
        date valid_from "적용 시작일 (이 속성이 처음 보인 기준일)"
        bigint load_id FK "적재 번호"
        boolean listed "상장 여부 (파일에서 빠지면 거짓인 행이 생김)"
        text isin "표준코드 (ISIN)"
        text name "종목명"
        text market "시장 (KOSPI / KOSDAQ)"
        text sec_group "증권그룹 구분 (ST 주권, EF ETF 등)"
        integer lot "매매수량단위"
        bigint par_value "액면가 (원)"
        date listed_on "상장일"
        bigint listed_shares_k "상장주수 (천 주)"
        text preferred "우선주 구분 (0 보통주)"
        boolean spac "스팩 여부"
        boolean halted "거래정지 여부"
        boolean liquidation "정리매매 여부"
        boolean managed "관리종목 여부"
        text warning "시장경고 구분 (00 없음, 01 투자주의, 02 투자경고, 03 투자위험)"
    }
    master_volumes {
        bigint load_id PK,FK "적재 번호"
        text symbol PK "종목코드"
        bigint prev_volume "전일 거래량 (주)"
        bigint base_price "기준가 (원, v2.34 전 적재는 비어 있음)"
        bigint market_cap_e8 "전일 기준 시가총액 (억 원, v2.34 전 적재는 비어 있음)"
        text lock_code "락구분 (00 없음, 01 권리락, 02 배당락, 03 분배락, 04 권배락, 05 중간배당락, 06 권리중간배당락, 99 기타)"
        integer margin_rate "증거금률 (%)"
    }
    instrument_master_details {
        bigint detail_id PK "상세 이력 번호"
        text symbol "종목코드"
        date valid_from "적용 시작일 (적재 기준일)"
        bigint load_id FK "적재 번호"
        text cap_size "시가총액 규모 (KIS 코드)"
        text sector_l "지수업종 대분류 (KIS 업종코드)"
        text sector_m "지수업종 중분류 (KIS 업종코드)"
        text sector_s "지수업종 소분류 (KIS 업종코드)"
        boolean manufacturing "제조업 여부 (코스피만)"
        boolean venture "벤처기업 여부 (코스닥만)"
        text k200_sector "KOSPI200 섹터업종 (KIS 코드) (코스피만)"
        text etp "ETP 상품 구분 (KIS 코드)"
        text group_company "그룹사 코드 (KIS 코드)"
        boolean kospi_member "KOSPI 편입 여부 (코스피만)"
        boolean kospi100 "KOSPI100 편입 여부 (코스피만)"
        boolean kospi50 "KOSPI50 편입 여부 (코스피만)"
        boolean kosdaq150 "KOSDAQ150 편입 여부 (코스닥만)"
        boolean krx "KRX 종목 여부"
        boolean krx100 "KRX100 편입 여부"
        boolean krx300 "KRX300 편입 여부"
        boolean governance "지배구조지수 편입 여부 (코스피만)"
        boolean sri "SRI 지수 편입 여부 (코스피만)"
        boolean krx_auto "KRX 자동차 여부"
        boolean krx_semi "KRX 반도체 여부"
        boolean krx_bio "KRX 바이오 여부"
        boolean krx_bank "KRX 은행 여부"
        boolean krx_energy "KRX 에너지화학 여부"
        boolean krx_steel "KRX 철강 여부"
        boolean krx_media "KRX 미디어통신 여부"
        boolean krx_construction "KRX 건설 여부"
        boolean krx_securities "KRX 증권 여부"
        boolean krx_ship "KRX 선박 여부"
        boolean krx_insurance "KRX 보험 여부"
        boolean krx_transport "KRX 운송 여부"
        boolean low_liquidity "저유동성 여부"
        text short_overheat "단기과열 구분 (0 해당 없음, 그 밖은 KIS 코드)"
        boolean warning_notice "시장경고 예고 여부"
        boolean unfaithful "불성실공시 여부"
        boolean caution_alert "투자주의환기 여부 (코스닥만)"
        boolean short_sell_overheat "공매도과열 여부"
        boolean abnormal_surge "이상급등 여부"
        boolean backdoor "우회상장 여부"
        boolean elw_issuer "ELW 발행 여부 (코스피만)"
        bigint odd_lot "시간외 매매수량단위 (주)"
        boolean credit_ok "신용주문 가능 여부"
        bigint credit_days "신용기간 (일)"
        boolean credit_limit_over "회사신용한도 초과 여부"
        boolean collateral_loan "담보대출 가능 여부"
        boolean stock_lending "대주 가능 여부"
        text par_change "액면변경 구분 (00 해당 없음, 01 액면분할, 02 액면병합, 99 기타)"
        text capital_change "증자 구분 (00 해당 없음, 01 유상증자, 02 무상증자, 03 유무상증자, 99 기타)"
        numeric(21,0) capital "자본금 (원, KIS 표기 그대로)"
        bigint ipo_price "공모가 (원)"
        text fiscal_month "결산월 (MM)"
        text fin_base "재무 기준년월 (KIS 재무 요약의 기준, YYYYMM)"
        bigint sales "매출액 (KIS 재무 요약, 억 원으로 보임, 실파일 확인 전)"
        bigint op_profit "영업이익 (KIS 재무 요약)"
        bigint ord_profit "경상이익 (KIS 재무 요약)"
        bigint net_income "당기순이익 (KIS 재무 요약, 폭 5자리)"
        numeric roe "ROE (KIS 재무 요약, %)"
    }
    etf_pdf_loads {
        bigint load_id PK "적재 번호"
        text etf_symbol "ETF 종목코드"
        date base_date "기준일 (KIS는 받은 날, KRX는 엑셀의 조회일)"
        text source "출처 (KIS 구성종목시세 상위 30 / KRX 정보데이터시스템 PDF 전체)"
        text file_sha256 "받은 파일의 SHA-256"
        timestamptz fetched_at "받은 시각 (KIS 응답, KRX 엑셀은 비움)"
        integer reported_count "ETF 기본의 구성종목 수 (KIS가 알려 준 값, KRX는 엑셀 줄 수)"
        numeric nav "NAV (KIS 응답, KRX 엑셀은 비움)"
        numeric cu_units "CU 단위 증권 수 (KIS 응답, KRX 엑셀은 비움)"
        text loaded_by "적재한 사람 (PC 로그인)"
        timestamptz loaded_at "적재 시각"
    }
    etf_pdf_items {
        bigint load_id PK,FK "적재 번호"
        integer line_no PK "줄 번호 (비중 큰 순)"
        text comp_code "구성종목 코드 (현금·기타는 비움)"
        text comp_name "구성종목명"
        numeric shares "CU당 수량 (KRX 엑셀, KIS는 비움)"
        numeric value "CU당 평가금액 (원)"
        numeric weight "비중 (%)"
        boolean is_other "기타 묶음 여부 (KIS 상위 30 밖의 남은 비중 한 줄)"
    }
    institutions {
        text inst_id PK "기관 ID"
        text inst_type "기관 구분"
        text inst_class "기관 상세 분류 (ID 앞 두 글자)"
        timestamptz created_at "등록 시각"
    }
    term_products {
        text product_id PK "상품 ID"
        text asset_type FK "상품 유형 (RP·발행어음·MMF·CP·전단채·CD)"
        text name "상품명"
        text inst_id FK "발행·판매 기관 ID"
        text created_by "등록자"
        timestamptz created_at "등록 시각"
    }
    term_position_ledger {
        bigint id PK "행 번호"
        bigint event_seq FK "원장 이벤트 순번"
        text account_id FK "계좌 ID"
        date date "일자"
        text holding_id "계약번호"
        text kind "변동 유형 (공통코드 TERM_MOVE_KIND)"
        bigint principal_delta "원금 증감"
        bigint accrued_delta "미수수익 증감"
        bigint interest "이자수익"
        bigint tax "원천징수세액"
        bigint units_delta "좌수 증감"
        bigint valuation_delta "평가조정 증감"
    }
    asset_recons {
        bigint id PK "행 번호"
        text account_id FK "계좌 ID"
        date base_date "기준일"
        integer round_no "회차"
        text source "출처"
        text group_code "자산 묶음"
        bigint broker_amount "증권사 금액"
        bigint ledger_amount "원장 금액"
        text created_by "입력자"
        timestamptz created_at "입력 시각"
    }
    institution_profiles {
        bigint id PK "행 번호"
        text inst_id FK "기관 ID"
        text name "기관명"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    institution_roles {
        bigint id PK "행 번호"
        text inst_id FK "기관 ID"
        text role "역할"
        boolean active "사용 여부"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    institution_loads {
        bigint load_id PK "적재 번호"
        text source "출처"
        date as_of "기준일"
        timestamptz fetched_at "받은 시각"
        text sha256 "받은 파일 SHA-256"
        integer file_rows "파일 행 수"
        timestamptz created_at "차이 저장 시각"
    }
    institution_load_items {
        bigint load_id PK,FK "적재 번호"
        integer item_no PK "줄 번호"
        text kind "차이 구분"
        text inst_id FK "기관 ID (신규는 적용 때 정해요)"
        text subject "대상"
        text field "항목"
        text before "지금 값"
        text after "받은 값"
        text note "판단"
        jsonb payload "적용할 내용"
    }
    institution_load_ends {
        bigint load_id PK,FK "적재 번호"
        text outcome "결과"
        text reason "사유"
        text ended_by "처리한 사람"
        timestamptz ended_at "처리 시각"
    }
    institution_ids {
        bigint id PK "행 번호"
        text inst_id FK "기관 ID"
        text scheme "식별자 종류"
        text value "식별자 값"
        text source "출처"
        bigint load_id FK "적재 번호 (외부 적재로 들어온 값)"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    institution_listings {
        bigint id PK "행 번호"
        text inst_id FK "기관 ID"
        text market "상장 시장"
        text stock_code "거래코드 (종목코드)"
        text event "상장 이벤트 (상장·시장 이전·상장 폐지)"
        text source "출처"
        bigint load_id FK "외부 적재 번호"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    institution_industries {
        bigint id PK "행 번호"
        text inst_id FK "기관 ID"
        text ksic_code "업종 코드 (KSIC)"
        text industry_name "업종명 (DART 기업개황은 코드만)"
        text business_type "업태 (사업자등록증, 선택)"
        text source "출처"
        bigint load_id FK "외부 적재 번호"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    instrument_issuers {
        bigint id PK "행 번호"
        text symbol FK "종목코드"
        text inst_id FK "기관 ID"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    company_institutions {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text inst_id FK "기관 ID"
        date effective_from "적용 시작일"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    oms_orders {
        text client_id PK "내부 주문번호"
        date trade_date "주문일"
        text symbol FK "종목코드"
        text side "매매구분 (BUY / SELL)"
        bigint qty "주문수량"
        bigint limit_price "지정가 (없으면 시장가)"
        timestamptz created_at "생성 시각"
        text account_id FK "계좌 ID"
    }
    oms_order_acks {
        text client_id PK,FK "내부 주문번호"
        text outcome "결과 (ACCEPTED 접수 / REJECTED 거부)"
        text order_no "증권사 주문번호 (영업일마다 다시 시작될 수 있음)"
        text org_no "주문조직번호 (취소 시 필요)"
        text detail "거부 사유"
        timestamptz created_at "기록 시각"
    }
    broker_snapshots {
        bigint snapshot_id PK "스냅샷 번호"
        date date "기준일"
        text kind "유형 (OPENING_BALANCE / DAILY_RECON / INTRADAY_RECON / FILL_NOTICE)"
        jsonb payload "응답 원본"
        timestamptz taken_at "수신 시각"
        text account_id FK "계좌 ID"
    }
    recon_results {
        bigint id PK "행 번호"
        bigint run_id FK "대사 실행 스냅샷 번호"
        date date "기준일"
        text item "대사 항목"
        text key "항목 키 (종목코드 등)"
        bigint internal_value "내부(원장) 값"
        bigint broker_value "증권사 값"
        bigint diff "차이 (절대값)"
        text status "상태 (MATCH 일치 / BREAK 불일치 / RESOLVED 해결)"
        text cause_code "원인 코드"
        text note "판단 메모"
        bigint supersedes_id FK "해결 대상 행 번호"
        timestamptz created_at "기록 시각"
        text account_id FK "계좌 ID"
    }
    app_users {
        text user_id PK "사용자 ID (지금은 PC 로그인 이름)"
        text name "이름"
        text created_by "등록한 사람"
        timestamptz created_at "등록 시각"
    }
    user_rights {
        bigint right_row_id PK "권한 행 번호"
        text user_id FK "사용자 ID"
        text account_id FK "계좌 ID (비어 있으면 모든 계좌)"
        text right_code "권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영 / SYS_ADMIN 시스템 관리 / DEV_REQUEST 개발 요청 / DEV_IT 개발 담당 / DEV_RELEASE 배포 승인)"
        boolean granted "부여 여부 (거짓이면 회수 행)"
        bigint max_order_value "1건 승인 한도 (원, 비어 있으면 한도 없음)"
        boolean self_approve "셀프 승인 허용 (자기가 쓴 요청을 승인할 수 있음)"
        date effective_from "적용 시작일"
        text granted_by "부여·회수한 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    app_user_profiles {
        bigint row_id PK "행 번호"
        text user_id FK "사용자 ID"
        text name "이름"
        text dept "부서"
        text status "상태 (ACTIVE 사용 / LOCKED 정지 / RETIRED 퇴사)"
        date effective_from "적용 시작일"
        text changed_by "바꾼 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    screen_roles {
        text role_id PK "권한 그룹 ID"
        text created_by "만든 사람"
        timestamptz created_at "만든 시각"
    }
    screen_role_versions {
        bigint row_id PK "행 번호"
        text role_id FK "권한 그룹 ID"
        text name "권한 그룹명"
        text description "설명"
        boolean in_use "사용 여부"
        text changed_by "바꾼 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    role_screens {
        bigint row_id PK "행 번호"
        text role_id FK "권한 그룹 ID"
        text screen_id "화면번호"
        text access "화면 권한 (NONE 권한 없음 / READ 조회 / WRITE 조회·처리)"
        text changed_by "바꾼 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    user_roles {
        bigint row_id PK "행 번호"
        text user_id FK "사용자 ID"
        text role_id FK "권한 그룹 ID"
        boolean granted "배정 여부 (거짓이면 해제 행)"
        text changed_by "바꾼 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    app_user_credentials {
        bigint row_id PK "행 번호"
        text user_id FK "사용자 ID"
        text pw_hash "비밀번호 해시 (scrypt, 원문은 저장하지 않음)"
        boolean must_change "변경 필요 여부 (관리자가 정한 비밀번호는 첫 로그인 때 바꿈)"
        text changed_by "정한 사람"
        text reason "사유"
        timestamptz created_at "기록 시각"
    }
    login_events {
        bigint row_id PK "행 번호"
        text user_id "사용자 ID (실패는 입력한 그대로)"
        text kind "기록 종류 (LOGIN_OK 로그인 / LOGIN_FAIL 실패 / LOGOUT 로그아웃 / UNLOCK 잠금 해제)"
        text detail "내용"
        timestamptz created_at "기록 시각"
    }
    limit_kinds {
        text kind_code PK "한도 종류 코드"
        text name "한도 종류 이름"
        text measure "계산 방식 (프로그램의 계산과 짝, 바꾸지 않음)"
        numeric(18,2) breach_value "위반 기준 (법규·거래소·내규의 선, 한도와 같은 단위, 비우면 없음)"
        text breach_basis "위반 기준 근거"
        boolean in_use "사용 여부 (끄면 지침에 넣은 값도 검증에서 빠짐)"
        integer sort_order "순서"
        text description "설명"
        text created_by "만든 사람"
        timestamptz created_at "등록 시각"
        timestamptz updated_at "마지막 변경 시각"
    }
    investment_guides {
        text guide_id PK "지침 ID"
        text name "지침 이름"
        text description "설명"
        text created_by "만든 사람"
        timestamptz created_at "등록 시각"
    }
    guide_limits {
        bigint id PK "행 번호"
        text guide_id FK "지침 ID"
        text limit_kind FK "한도 종류 코드"
        numeric(18,2) limit_value "한도 (종류의 계산 방식 단위: 비율은 %, 금액은 원, 주의 종목은 1=켬, 비우면 한도 없음)"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    account_guides {
        bigint id PK "행 번호"
        text account_id FK "계좌 ID"
        text guide_id FK "지침 ID (G00은 지침 없음)"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    order_requests {
        date trade_date PK "주문일 (요청 키, 이날 장중에만 나가고 장 마감에 만료)"
        integer request_no PK "요청 번호 (주문일마다 1부터, 계좌와 무관)"
        text account_id FK "계좌 ID"
        text order_type "주문 유형 (SINGLE 단건 / BASKET 바스켓)"
        text created_by FK "작성자"
        timestamptz created_at "작성 시각"
    }
    order_request_lines {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        integer line_no PK "줄 번호 (보내는 순서)"
        text symbol FK "종목코드"
        text side "매매 구분"
        bigint qty "수량"
        bigint limit_price "지정가 (비어 있으면 시장가)"
    }
    order_approvals {
        bigint id PK "이력 번호"
        date trade_date FK "주문일"
        integer request_no FK "요청 번호"
        text action "결재 행위 (REQUEST 요청 / APPROVE 승인 / REJECT 반려 / CANCEL 취소 / EXPIRE 만료)"
        text actor FK "처리한 사람 (만료는 비어 있음: run이 처리)"
        boolean self_approved "셀프 승인 (작성자가 승인, DB가 채움)"
        text reason "사유 (반려는 필수)"
        jsonb set_check "그때의 묶음 검증 결과 (R-98)"
        timestamptz at "처리 시각"
    }
    order_sends {
        bigint id PK "전송 이력 번호"
        date trade_date FK "주문일"
        integer request_no FK "요청 번호"
        integer line_no FK "줄 번호"
        text outcome "전송 결과 (SENT 전송 / FAILED 전송 실패)"
        text client_id FK,UK "주문 ID (전송한 주문)"
        text reason "사유 (전송 실패는 필수)"
        jsonb set_check "보내기 직전 묶음 검증 결과 (R-98)"
        timestamptz at "처리 시각"
    }
    account_allocation_history {
        bigint id PK "이력 순번"
        text account_id FK "계좌 ID"
        boolean uses_books "장부 배분 여부"
        text reason "사유"
        text actor "바꾼 사람"
        timestamptz at "기록 시각"
    }
    ledger_books {
        text book_id PK "장부 ID (B와 숫자 4자리)"
        text company_id FK "법인 ID"
        text account_id FK "처음 매핑한 계좌 ID (기본 장부는 그 계좌의 것, 지금 매핑은 ledger_books_v)"
        text purpose "보유 목적 (FVPL 당기손익 / FVOCI 기타포괄손익, 정한 뒤 바꾸지 못함)"
        text fund_source "자금 출처·사업부 (공통코드 FUND_SOURCE, 기본 GENERAL)"
        text name "장부명"
        boolean is_default "기본 장부 여부 (계좌·법인마다 하나, 장부 배분 없는 줄의 몫)"
        date opened_on "개설일"
        text created_by "만든 사람"
        timestamptz created_at "기록 시각"
    }
    valuation_prices {
        bigint price_id PK "가격 번호"
        date base_date "기준일"
        text symbol FK "종목번호"
        numeric(12,4) price "가격 (채권: 액면 10,000원당 원, 경과이자 포함)"
        text price_type "가격 유형 (공통코드 PRICE_TYPE)"
        text source "출처 (공통코드 PRICE_SOURCE)"
        smallint fv_level "공정가치 서열 (1 시장 가격 / 2 관측 가능한 투입변수 / 3 관측 불가)"
        text note "비고 (이월·정정 사유 등)"
        text received_by "받은 사람 (자동 수신은 프로그램 이름)"
        timestamptz received_at "받은 시각"
    }
    valuation_price_decisions {
        bigint price_id PK,FK "가격 번호"
        text decision "판정 (공통코드 PRICE_DECISION)"
        boolean auto "자동 채택 (검증을 통과해 받을 때 채택)"
        text decided_by "판정한 사람"
        text reason "사유 (사람의 판정은 필수)"
        timestamptz decided_at "판정 시각"
    }
    bond_order_requests {
        date trade_date PK "주문일"
        integer request_no PK "요청 번호 (주문일마다 1부터, 주식 요청 번호와 따로 셈)"
        text account_id FK "계좌 ID"
        text symbol FK "종목번호"
        text side "매매구분 (공통코드 ORDER_SIDE)"
        bigint face "주문 액면 (1,000원 단위)"
        numeric(9,2) limit_price "지정가 (액면 10,000원당 원, 경과이자 포함)"
        text book_id FK "받을 장부 (비우면 기본 장부)"
        text created_by FK "작성자"
        timestamptz created_at "작성 시각"
    }
    bond_order_approvals {
        bigint id PK "이력 번호"
        date trade_date FK "주문일"
        integer request_no FK "요청 번호"
        text action "결재 행위 (공통코드 APPROVAL_ACTION)"
        text actor FK "처리한 사람 (만료는 비어 있음)"
        boolean self_approved "셀프 승인 (작성자가 승인, DB가 채움)"
        text reason "사유 (반려는 필수)"
        timestamptz at "처리 시각"
    }
    bond_order_send_fails {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        text reason "사유"
        timestamptz at "기록 시각"
    }
    bond_orders {
        text client_id PK "내부 주문번호 (B + 매매일 + 순번)"
        date trade_date "매매일"
        text symbol FK "종목번호"
        text side "매매구분 (공통코드 ORDER_SIDE)"
        bigint face "주문 액면 (1,000원 단위)"
        numeric(9,2) limit_price "지정가 (액면 10,000원당 원, 경과이자 포함)"
        timestamptz created_at "기록 시각"
        text account_id FK "계좌 ID"
        text book_id FK "받을 장부 (비우면 기본 장부, 보유 목적이 회계처리를 정함)"
        date request_date FK "이 주문을 낸 결재 요청의 주문일 (요청 없이 나간 주문은 비어 있음)"
        integer request_no FK "이 주문을 낸 결재 요청의 번호"
    }
    bond_order_acks {
        text client_id PK,FK "내부 주문번호"
        text outcome "결과 (공통코드 ORDER_ACK)"
        text order_no "증권사 주문번호"
        text org_no "주문조직번호 (취소 시 필요)"
        text detail "거부 사유"
        timestamptz created_at "기록 시각"
    }
    bond_order_cancels {
        text client_id PK,FK "내부 주문번호"
        bigint canceled_face "취소한 액면"
        timestamptz created_at "기록 시각"
    }
    account_company_history {
        bigint id PK "이력 순번"
        text account_id FK "계좌 ID"
        text company_id FK "법인 ID (비면 법인에서 뺌)"
        text reason "사유"
        text actor "한 사람"
        timestamptz at "기록 시각"
    }
    account_book_maps {
        bigint id PK "이력 순번"
        text account_id FK "계좌 ID"
        text book_id FK "장부 ID"
        boolean mapped "매핑 여부 (거짓이면 매핑 해제)"
        text reason "사유"
        text actor "한 사람"
        timestamptz at "기록 시각"
    }
    allocation_ratios {
        text ratio_id PK "비율표 ID (P와 숫자 4자리)"
        text account_id FK "계좌 ID"
        text name "비율표명"
        text created_by "만든 사람"
        timestamptz created_at "기록 시각"
    }
    allocation_ratio_books {
        text ratio_id PK,FK "비율표 ID"
        text book_id PK,FK "장부 ID"
        numeric(5,2) pct "비율 (%)"
    }
    allocation_ratio_events {
        bigint id PK "이력 순번"
        text account_id FK "계좌 ID"
        text ratio_id FK "비율표 ID (기본 없앰이면 비움)"
        text event "비율표 이벤트 (DEFAULT 기본으로 / NO_DEFAULT 기본 없앰 / STOP 사용 중지)"
        text actor "한 사람"
        timestamptz at "기록 시각"
    }
    instrument_asset_classes {
        bigint id PK "이력 순번"
        text symbol "종목코드"
        text class_code "자산군 (공통코드 ASSET_CLASS)"
        text subclass_code "상세분류 (공통코드 ASSET_SUBCLASS, 자산군 코드로 시작)"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    allocation_target_sets {
        bigint set_id PK "목표 번호"
        text guide_id FK "지침 ID"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    allocation_targets {
        bigint set_id PK,FK "목표 번호"
        text class_code PK "자산군"
        numeric(5,2) target_pct "목표 (%)"
        numeric(5,2) lower_pct "하한 (%)"
        numeric(5,2) upper_pct "상한 (%)"
        text over_buy "상한 초과 매수 (NONE 그대로 / WARN 경고 / BLOCK 막음)"
        text rep_symbol "대표 종목 (리밸런싱 주문안에 쓰는 종목)"
    }
    order_request_allocations {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        integer line_no PK,FK "줄 번호"
        text book_id PK,FK "장부 ID"
        bigint qty "배분 수량"
        text ratio_id FK "근거 비율표 ID (비율표로 나눈 줄이면)"
    }
    execution_allocations {
        bigint event_seq FK "원장 이벤트 순번"
        text account_id PK,FK "계좌 ID"
        text exec_id PK "체결 ID"
        text book_id PK,FK "장부 ID"
        bigint qty "배분 수량"
        bigint commission "배분 수수료"
        bigint taxes "배분 세금 (거래세·농특세)"
        date trade_date FK "요청 주문일 (요청 없이 낸 주문은 비움)"
        integer request_no FK "요청 번호"
        integer line_no FK "줄 번호"
        text assigned_by "장부를 지정한 사람 (미배분 체결을 지정했을 때만, 자동 배분은 비움)"
        text assign_reason "지정 사유"
    }
    cash_allocations {
        bigint event_seq PK,FK "원장 이벤트 순번"
        text account_id FK "계좌 ID"
        text book_id FK "장부 ID"
        bigint amount "예수금 증감 (들어오면 +, 나가면 −, 세금 뗀 뒤)"
        boolean chosen "장부를 사람이 골랐는지 (false = 기본 장부나 조정의 장부로 자동)"
        timestamptz recorded_at "기록 시각"
    }
    book_cash_move_requests {
        date move_date PK "대체일"
        integer move_no PK "대체 요청 번호 (대체일마다 1부터)"
        text account_id FK "계좌 ID"
        text from_book FK "보내는 장부"
        text to_book FK "받는 장부"
        bigint amount "금액"
        text memo "적요"
        text requested_by "요청한 사람"
        timestamptz requested_at "요청 시각"
    }
    book_cash_move_decisions {
        date move_date PK,FK "대체일"
        integer move_no PK,FK "대체 요청 번호"
        text decision "결정 (승인·반려)"
        text decided_by "결정한 사람"
        text reason "결정 사유 (반려는 필수)"
        bigint move_id UK "원장 대체 번호 (승인하면 기록한 BookCashMoveEvent)"
        timestamptz decided_at "결정 시각"
    }
    group_orders {
        date group_date PK "그룹 주문일"
        integer group_no PK "그룹 주문 번호 (그룹 주문일마다 1부터)"
        text side "매매구분"
        bigint total_amount "총 주문금액"
        text created_by FK "작성자"
        timestamptz created_at "작성 시각"
    }
    group_order_requests {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        date group_date FK "그룹 주문일"
        integer group_no FK "그룹 주문 번호"
        text account_id FK "계좌 ID"
        bigint amount "계좌 금액"
    }
    unallocated_executions {
        bigint event_seq FK "원장 이벤트 순번"
        text account_id PK,FK "계좌 ID"
        text exec_id PK "체결 ID"
        date trade_date "체결일"
        text symbol "종목코드"
        text side "매매구분"
        bigint qty "체결 수량"
        timestamptz created_at "기록 시각"
    }
    allocation_fixes {
        date fix_date PK "요청일"
        integer fix_no PK "정정 번호 (요청일마다 1부터)"
        text account_id FK "계좌 ID"
        text exec_id "체결 ID"
        date trade_date "체결일"
        text from_book FK "빼는 장부"
        text to_book FK "받는 장부"
        bigint qty "옮기는 수량"
        text reason "정정 사유"
        text requested_by "요청한 사람"
        timestamptz requested_at "요청 시각"
    }
    allocation_fix_decisions {
        date fix_date PK,FK "요청일"
        integer fix_no PK,FK "정정 번호"
        text decision "결정 (승인·반려)"
        text decided_by "결정한 사람"
        text reason "결정 사유 (반려는 필수)"
        timestamptz decided_at "결정 시각"
    }
    book_guides {
        bigint id PK "행 번호"
        text book_id FK "장부 ID"
        text guide_id FK "지침 ID (G00은 장부 한도 없음)"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    book_journal_entries {
        text account_id PK,FK "계좌 ID"
        bigint event_seq PK,FK "원장 이벤트 순번"
        integer entry_no PK "전표 차례 (그 이벤트가 만든 장부 전표 중 몇 번째, 1부터)"
        text book_id FK "장부 ID"
        date entry_date "회계일"
        text kind "전표 유형"
        text source_id "원천 참조 (체결번호 등)"
        text symbol "종목코드 (종목과 무관한 전표는 빈 값)"
        bigint reverses_seq FK "되돌리는 전표의 이벤트 순번 (평가 환입)"
        integer reverses_no FK "되돌리는 전표의 차례"
        date closed_on "확정한 마감일 (이 전표를 저장한 일 마감)"
        timestamptz recorded_at "기록 시각"
    }
    book_journal_lines {
        text account_id PK,FK "계좌 ID"
        bigint event_seq PK,FK "원장 이벤트 순번"
        integer entry_no PK,FK "전표 차례"
        integer line_no PK "라인 번호"
        text account_code FK "계정코드"
        bigint debit "차변 금액"
        bigint credit "대변 금액"
    }
    erp_exports {
        bigint export_id PK "내보내기 번호"
        text account_id FK "계좌 ID (비어 있으면 모든 계좌)"
        date date_from "시작일"
        date date_to "종료일"
        text unit "전표 단위 (ENTRY 건별 / DAY 일별 합계)"
        text company_code "회사코드 (계좌 법인의 ERP 회사코드, 없으면 매핑 파일의 값, 법인이 여럿이면 쉼표로)"
        text document_type "전표유형 (매핑 파일, 없으면 빈 값)"
        text mapping_sha256 "매핑 파일 해시 (SHA-256, 비어 있으면 MiniSTP 계정 그대로)"
        integer documents "전표 수"
        integer lines "줄 수"
        bigint debit_total "차변 합계"
        bigint credit_total "대변 합계"
        text file_name "파일 이름"
        text file_sha256 "파일 해시 (SHA-256, 통제 파일에도 적음)"
        text created_by "내보낸 사람 (PC 로그인 이름)"
        timestamptz created_at "내보낸 시각"
    }
    erp_export_docs {
        bigint export_id PK,FK "내보내기 번호"
        text doc_no PK "증빙번호"
        text account_id FK "계좌 ID"
        date doc_date "전표일자"
    }
    erp_export_voids {
        bigint export_id PK,FK "내보내기 번호"
        text reason "사유"
        text voided_by "처리자 (PC 로그인 이름)"
        timestamptz voided_at "처리 시각"
    }
    close_steps {
        text step_code PK "단계 코드 (프로그램의 점검 로직과 짝)"
        text name "단계 이름"
        integer sort_order "순서"
        boolean in_use "사용 여부 (끄면 점검에서 빠짐)"
        boolean required "필수 여부 (선택 단계는 상태만 보이고 그날의 점검 완료를 막지 않음)"
        text screen "상세 화면"
        text asset_type "적용 자산 유형 (비어 있으면 모든 계좌, 있으면 그 자산을 거래·보유한 계좌에만)"
        text description "설명"
        timestamptz updated_at "마지막 변경 시각"
    }
    close_checks {
        bigint check_id PK "점검 번호"
        text account_id FK "계좌 ID"
        date check_date "영업일"
        text day_state "그날 상태 (DONE 점검 완료 / OPEN 진행 중 / ATTENTION 확인 필요)"
        integer done "끝난 필수 단계 수"
        integer steps "필수 단계 수"
        text command "점검한 명령 (daily, close, close-check)"
        text checked_by "점검한 사람 (PC 로그인 이름)"
        timestamptz checked_at "점검 시각"
    }
    close_check_steps {
        bigint check_id PK,FK "점검 번호"
        integer step_no PK "순서"
        text step_code FK "단계 코드"
        text name "단계 이름 (점검 때의 이름)"
        boolean required "필수 여부 (점검 때의 기준)"
        text state "상태 (DONE 완료 / NONE 대상 없음 / WAIT 대기 / WARN 주의 / BAD 확인 필요 / MISSING 누락)"
        text detail "내용 (그렇게 본 까닭)"
    }
    upload_batches {
        bigint batch_id PK "업로드 번호"
        text file_name "파일 이름"
        text file_sha256 "파일 해시 (SHA-256)"
        text kinds "업로드 종류 (쉼표로 이어 적음)"
        text outcome "결과 (APPLIED 적용, REFUSED 거부)"
        integer rows_total "행 수"
        integer rows_new "새로 넣은 행 수"
        integer rows_changed "바꾼 행 수"
        integer rows_same "같아서 건너뛴 행 수"
        integer rows_error "오류 행 수"
        text uploaded_by "올린 사람"
        timestamptz uploaded_at "올린 시각"
    }
    upload_rows {
        bigint batch_id PK,FK "업로드 번호"
        integer row_no PK "결과 순번"
        text kind "업로드 종류"
        integer sheet_row "파일의 행 번호 (0이면 시트 전체)"
        text row_key "행의 키 (예: 법인 ID)"
        text action "처리 (NEW 새로, CHANGE 바뀜, SAME 같음, ERROR 오류)"
        jsonb changes "바뀌는 값 (항목마다 [전, 후])"
        text message "오류 사유"
        text warning "경고 (적용은 됨, 예: 정상잔액 방향이 다른 매핑)"
    }
    company_accounts {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text code "법인 계정코드"
        text name "법인 계정명"
        char1 normal_side "정상잔액 방향 (D 차변 / C 대변)"
        boolean in_use "사용 여부 (사용 안 함이면 그날부터 새 매핑이 가리킬 수 없음)"
        date effective_from "적용 시작일"
        text reason "사유"
        text created_by "기록한 사람"
        timestamptz created_at "기록 시각"
    }
    company_account_maps {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text ministp_account FK "MiniSTP 계정코드"
        text company_account "법인 계정코드"
        date effective_from "적용 시작일"
        text reason "사유"
        text created_by "기록한 사람"
        timestamptz created_at "기록 시각"
    }
    company_template_maps {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text template_code "분개 모형 코드 (JT- + 이벤트 성격·보유 목적·순번 네 자리)"
        char1 side "차대 (D 차변 / C 대변)"
        text ministp_account FK "MiniSTP 계정코드"
        text asset_type "상품 유형 조건 (비어 있으면 모두)"
        text company_account "법인 계정코드 (비어 있으면 이 예외를 끔)"
        text memo "적요 (비어 있으면 MiniSTP 적요)"
        date effective_from "적용 시작일"
        text reason "사유"
        text created_by "기록한 사람"
        timestamptz created_at "기록 시각"
    }
    company_erp_settings {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text document_type "ERP 전표유형 (예: SA 일반전표)"
        text currency "통화"
        date effective_from "적용 시작일"
        text reason "사유"
        text created_by "기록한 사람"
        timestamptz created_at "기록 시각"
    }
    account_openings {
        text account_id PK,FK "계좌 ID"
        date opening_date "기준일 (원장 첫날)"
        bigint cash "기초 예수금"
        integer positions "기초 보유 종목 수"
        bigint first_seq "기초 잔고 첫 이벤트 번호"
        bigint last_seq "기초 잔고 마지막 이벤트 번호 (이 범위의 전표는 ERP로 내보내지 않음)"
        text created_by "올린 사람"
        timestamptz created_at "기록 시각"
    }
    account_fee_rates {
        bigint id PK "행 번호"
        text account_id FK "계좌 ID"
        date effective_from "적용시작일 (체결일 기준, 이미 체결이 있는 날 이후만)"
        numeric(10,8) commission_rate "위탁수수료율 (소수, 0.00015 = 0.015%)"
        integer commission_unit "수수료 절사 단위 (원, 1·10·100)"
        text reason "사유"
        text created_by "올린 사람"
        timestamptz created_at "기록 시각"
    }
    disclosure_rules {
        text rule_code PK "기준선 코드"
        text method "계산 방식 (CROSS_STEP 넘음·내려감 + 변동폭 / CROSS_ANY 넘음·내려감 + 수량 변동 / CROSS_UP 넘을 때만)"
        integer sort_order "순서"
        text created_by "만든 사람"
        timestamptz created_at "만든 시각"
    }
    disclosure_rule_versions {
        bigint id PK "행 번호"
        text rule_code FK "기준선 코드"
        date effective_from "적용시작일 (제도 시행일)"
        text name "보고 이름"
        numeric(7,4) threshold_pct "기준선 (지분율 %)"
        numeric(7,4) step_pct "다시 보고하는 변동폭 (%p, CROSS_STEP만)"
        text basis "근거 (법령·조문)"
        boolean in_use "사용 여부"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz created_at "기록 시각"
    }
    disclosure_dues {
        bigint id PK "행 번호"
        text rule_code FK "기준선 코드"
        text purpose "보유 목적 (ANY 목적 무관 / CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자)"
        date effective_from "적용시작일"
        text due_kind "기한 방식 (BUSINESS_DAYS N영업일 / CALENDAR_DAYS N일 / NEXT_MONTH_DAY 다음 달 N일)"
        integer due_n "기한 숫자 N"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz created_at "기록 시각"
    }
    company_hold_purposes {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text symbol "종목코드 (비우면 그 법인의 모든 종목)"
        text purpose "보유 목적 (CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자)"
        date effective_from "적용시작일"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz created_at "기록 시각"
    }
    related_holdings {
        bigint id PK "행 번호"
        text company_id FK "법인 ID"
        text symbol "종목코드"
        text holder "관계자 (예 대표이사, 계열사명)"
        bigint qty "보유 수량 (0이면 그날부터 없음)"
        date effective_from "적용시작일"
        text reason "사유"
        text set_by "입력한 사람"
        timestamptz created_at "기록 시각"
    }
    disclosure_events {
        bigint event_id PK "사건 번호"
        text company_id FK "법인 ID"
        text symbol "종목코드"
        text rule_code FK "기준선 코드"
        bigint version_id FK "계산한 기준선 이력 행"
        bigint due_id FK "계산한 기한 이력 행"
        text purpose "그날 보유 목적 (비우면 정하지 않음)"
        text kind "사건 종류 (UP 넘음 / DOWN 아래로 / STEP 변동폭 / CHANGE 수량 변동 / NONE 사유 없음)"
        date event_date "사건일 (체결일)"
        bigint before_qty "전날까지 수량 (법인 전체 + 특별관계자)"
        bigint after_qty "그날 수량 (법인 전체 + 특별관계자)"
        bigint related_qty "그중 특별관계자 수량"
        bigint listed_shares "상장주식수 (그날 종목 마스터)"
        numeric(9,4) before_pct "전 지분율 (%)"
        numeric(9,4) after_pct "후 지분율 (%)"
        numeric(9,4) base_pct "마지막 보고 지분율 (%)"
        date due_date "보고 기한"
        bigint supersedes_id FK,UK "대체한 사건 번호 (같은 날을 다시 찾음)"
        text detected_by "찾은 곳 (daily, disclose scan, 화면)"
        timestamptz detected_at "찾은 시각"
    }
    disclosure_filings {
        bigint id PK "행 번호"
        bigint event_id FK "사건 번호"
        text status "처리 (FILED 보고함 / NOT_REQUIRED 보고 불필요)"
        date filed_on "제출일"
        text dart_no "DART 접수번호 (14자리)"
        text note "메모 (보고 불필요면 까닭)"
        text recorded_by "처리 주체"
        timestamptz recorded_at "기록 시각"
    }
    strategies {
        text strategy_id PK "전략 ID"
        text account_id FK "계좌 ID"
        text name "전략명"
        text created_by "만든 사람"
        timestamptz created_at "만든 시각"
    }
    strategy_versions {
        text strategy_id PK,FK "전략 ID"
        integer version PK "버전"
        text kind "전략 종류 (MAX_WEIGHT 최대 편입 / TARGET_WEIGHTS 목표 비중 / PAIR_SWITCH 페어 전환)"
        text source_text "원문 (운용역 문장)"
        jsonb spec "명세 (검증한 규칙, JSON)"
        text spec_hash "명세 해시 (SHA-256)"
        text note "바뀐 점"
        text written_by "작성자"
        timestamptz written_at "작성 시각"
    }
    strategy_events {
        bigint id PK "이력 번호"
        text strategy_id FK "전략 ID"
        integer version FK "버전"
        text action "처리 (REQUEST 승인 요청 / APPROVE 승인 / REJECT 반려 / STOP 중지)"
        text reason "사유"
        text acted_by "처리자"
        timestamptz acted_at "처리 시각"
    }
    strategy_orders {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        text strategy_id FK "전략 ID"
        integer version FK "버전"
        text spec_hash "명세 해시"
        date signal_date "신호일"
        jsonb inputs "근거 (가격·보유·총자산·한도·계산)"
        timestamptz created_at "기록 시각"
    }
    code_groups {
        text group_id PK "코드 그룹 ID"
        text name "코드 그룹명"
        text description "코드 그룹 설명"
        text used_by "쓰는 곳 (이 코드를 저장하는 테이블.컬럼)"
        boolean fixed "코드 고정 여부 (프로그램이 정한 코드는 이름만 바꿀 수 있음)"
        timestamptz created_at "등록 시각"
    }
    common_codes {
        text group_id PK,FK "코드 그룹 ID"
        text code PK "코드"
        text name "코드명"
        text description "코드 설명"
        integer sort_order "표시 순서"
        boolean in_use "사용 여부"
        timestamptz updated_at "수정 시각"
    }
    ai_jobs {
        date job_date PK "요청일"
        integer job_no PK "LLM 요청번호"
        text kind "작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청 / DEV 개발 해석 / QUICK 간편 질문)"
        text screen_id "출발 화면"
        text account_id FK "계좌 ID"
        text strategy_id FK "전략 ID"
        text prompt "요청 (원문·질문)"
        date parent_date FK "앞 작업 요청일"
        integer parent_no FK "앞 LLM 요청번호"
        text requested_by "요청자"
        timestamptz requested_at "요청 시각"
    }
    ai_job_events {
        bigint id PK "이력 번호"
        date job_date FK "요청일"
        integer job_no FK "LLM 요청번호"
        text status "상태 (RUNNING 처리 중 / DONE 완료 / QUESTION 질문 / FAILED 실패 / CANCELED 취소)"
        text message "메시지"
        jsonb result "결과 (답·명세 초안·주문안·질문, JSON)"
        text acted_by "처리자"
        timestamptz acted_at "처리 시각"
    }
    ai_calls {
        bigint id PK "호출 번호"
        date job_date FK "요청일"
        integer job_no FK "LLM 요청번호"
        text model "모델"
        text prompt_name "프롬프트"
        text effort "노력 수준"
        integer rounds "왕복 수"
        text[] tools "도구 호출 (차례대로)"
        jsonb sent "반출 내용 (마스킹 뒤, JSON)"
        integer masked "마스킹 항목 수"
        integer input_tokens "입력 토큰"
        integer output_tokens "출력 토큰"
        integer cache_read_tokens "캐시 읽기 토큰"
        numeric(12,6) cost_usd "비용 (USD)"
        integer cost_won "비용 (원, 추정 환율)"
        integer elapsed_ms "걸린 시간 (ms)"
        text outcome "결과 (OK 완료 / ERROR 오류 / REFUSED 모델 거절 / BLOCKED 통제로 막음)"
        text error "오류"
        text worker_id "작업자"
        timestamptz called_at "호출 시각"
    }
    mcp_calls {
        bigint id PK "호출 번호"
        text session_id "MCP 세션"
        text client "클라이언트"
        text called_by "부른 사람"
        text account_id FK "계좌 ID"
        text tool "도구"
        jsonb args "입력 (JSON)"
        integer rows_out "내보낸 행 수"
        integer masked "마스킹 항목 수"
        text sent "반출 내용 (마스킹 뒤)"
        integer elapsed_ms "걸린 시간 (ms)"
        text outcome "결과 (OK 정상 / ERROR 오류 / BLOCKED 통제로 막음)"
        text error "오류"
        timestamptz called_at "호출 시각"
    }
    ai_job_reviews {
        bigint id PK "검토 번호"
        date job_date FK "요청일"
        integer job_no FK "LLM 요청번호"
        text verdict "판단 (ADOPT 채택 / HOLD 보류 / DISMISS 기각)"
        text note "메모"
        text reviewed_by "검토자"
        timestamptz reviewed_at "검토 시각"
    }
    ai_company_settings {
        bigint id PK "이력 번호"
        text company_id FK "법인 ID"
        boolean ai_enabled "AI 사용"
        boolean external_llm "외부 LLM 반출"
        boolean mask_accounts "계좌번호 가림"
        boolean mask_names "이름 가림"
        boolean attach_files "첨부 파일 반출"
        boolean mandates_allowed "자동 실행 위임 허용"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz set_at "바꾼 시각"
    }
    ai_kill_switch {
        bigint id PK "이력 번호"
        boolean active "켬"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz set_at "바꾼 시각"
    }
    ai_model_settings {
        bigint id PK "이력 번호"
        text job_kind "작업 종류"
        text model "모델"
        text effort "노력 수준"
        integer max_tokens "최대 출력 토큰"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz set_at "바꾼 시각"
    }
    ai_limits {
        bigint id PK "이력 번호"
        text scope "범위 (ALL 전체 / COMPANY 법인 / USER 사용자 / KIND 작업 종류)"
        text scope_key "범위 키"
        integer daily_calls "하루 호출 수"
        integer daily_cost_won "하루 비용 (원)"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz set_at "바꾼 시각"
    }
    ai_worker_events {
        bigint id PK "기록 번호"
        text worker_id "작업자"
        text host "PC"
        text event "기록 (START 시작 / BEAT 살아 있음 / STOP 멈춤)"
        text note "메모"
        timestamptz at "시각"
    }
    block_requests {
        text request_id PK "요청서 ID"
        text block_code UK "블록"
        text block_kind "블록 종류 (SOURCE 출처 / METRIC 지표 / CONDITION 조건 / ACTION 동작 / TIMING 실행 시점)"
        text summary "내용"
        text created_by "만든 사람"
        timestamptz created_at "만든 시각"
    }
    block_request_links {
        bigint id PK "번호"
        text request_id FK "요청서 ID"
        text strategy_id FK "전략 ID"
        date job_date FK "요청일"
        integer job_no FK "LLM 요청번호"
        text quote "원문에서"
        text linked_by "연결한 사람"
        timestamptz linked_at "연결 시각"
    }
    block_request_events {
        bigint id PK "이력 번호"
        text request_id FK "요청서 ID"
        text status "상태 (REVIEW 검토 / NEED_DATA 데이터 출처 결정 필요 / OUT_OF_SCOPE 범위 밖 / BUILDING 개발 중 / DONE 배포)"
        text note "메모"
        text acted_by "처리자"
        timestamptz acted_at "처리 시각"
    }
    strategy_mandates {
        text mandate_id PK "위임 ID"
        text strategy_id FK "전략 ID"
        integer version FK "버전"
        text account_id FK "계좌 ID"
        bigint daily_value "하루 주문금액 한도"
        integer daily_orders "하루 주문 줄 한도"
        date valid_from "시작일"
        date valid_to "종료일"
        text note "메모"
        text requested_by "요청자"
        timestamptz requested_at "요청 시각"
    }
    strategy_mandate_events {
        bigint id PK "이력 번호"
        text mandate_id FK "위임 ID"
        text action "처리 (APPROVE 승인 / REJECT 반려 / REVOKE 해제)"
        text reason "사유"
        text acted_by "처리자"
        timestamptz acted_at "처리 시각"
    }
    mandate_orders {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        text mandate_id FK "위임 ID"
        bigint amount "금액 (신호 종가 기준)"
        text approved_by "위임 승인자"
        timestamptz created_at "기록 시각"
    }
    mandate_confirmations {
        date trade_date PK,FK "주문일"
        integer request_no PK,FK "요청 번호"
        text note "메모"
        text confirmed_by "확인자"
        timestamptz confirmed_at "확인 시각"
    }
    strategy_backtests {
        text run_id PK "실험 ID"
        text strategy_id FK "전략 ID"
        integer version FK "버전"
        text spec_hash "명세 해시"
        date date_from "시작일"
        date date_to "종료일"
        bigint capital "시작 금액"
        jsonb result "결과 (지표·일별 순자산·거래, JSON)"
        text run_by "실행자"
        timestamptz run_at "실행 시각"
    }
    allocation_symbol_targets {
        bigint set_id PK,FK "목표 번호"
        text class_code PK,FK "자산군"
        text symbol PK "종목코드"
        numeric(5,2) weight_pct "자산군 안 비중 (%)"
    }
    rebalance_schedules {
        bigint schedule_id PK "일정 번호"
        text account_id FK "계좌 ID"
        text frequency "주기 (OFF 끔 / MONTH_END 월말 / QUARTER_END 분기말 / HALF_END 반기말 / YEAR_END 연말 / MONTH_DAY 매월 N일)"
        smallint month_day "매월 날짜 (매월 N일만)"
        text scope "대상 (OUT_OF_RANGE 범위 밖만 / ALL 전부)"
        date effective_from "적용 시작일"
        text reason "사유"
        text set_by "정한 사람"
        timestamptz created_at "기록 시각"
    }
    rebalance_runs {
        bigint run_id PK "실행 번호"
        text account_id FK "계좌 ID"
        date base_date "기준일"
        text kind "구분 (SCHEDULED 정기 / MANUAL 수동)"
        bigint schedule_id FK "일정 번호"
        text scope "대상"
        text status "결과 (REQUESTED 결재 요청 / IN_RANGE 범위 안 / NO_LINES 낼 줄 없음 / FAILED 못 함)"
        text guide_id "지침 ID"
        bigint target_set_id FK "목표 번호"
        bigint total_assets "총자산"
        numeric(6,2) drift_pct "괴리 (%p)"
        date trade_date FK "주문일"
        integer request_no FK "요청 번호"
        integer lines "주문 줄 수"
        text note "비고"
        jsonb inputs "근거 (비중·주문안, JSON)"
        text run_by "실행자"
        timestamptz created_at "기록 시각"
    }
    announcement_rules {
        text rule_id PK "공지 ID"
        integer version PK "판"
        text title "제목"
        text body "내용"
        text scope "대상 (COMMON 공통 / ACCOUNT 계좌)"
        text account_id FK "계좌 ID (계좌 공지만)"
        text method "방식 (DATE 특정일 / RULE 조건)"
        date on_date "날짜 (특정일)"
        date until_date "끝 날짜 (기간 공지, 31일 안)"
        text repeat "반복 (NONE 없음 / MONTHLY 매월 / YEARLY 매년)"
        text source "원천 (조건 공지: 날을 내는 기록, 공통코드 ANNOUNCE_SOURCE)"
        jsonb filters "거르기 조건 (종목·매매구분·금액 이상·보유 종목만·분기말 달만, 모두 맞아야)"
        integer shift_days "앞당김·미룸 (영업일, 음수면 앞)"
        text level "중요도 (INFO 안내 / WARN 주의 / IMPORTANT 중요)"
        boolean in_use "사용 (삭제하면 사용 안 함 판)"
        text set_by "등록한 사람"
        timestamptz created_at "기록 시각"
    }
    schema_migrations {
        integer version PK "마이그레이션 번호"
        text name "마이그레이션 이름"
        text erd_version "적용 후 ERD 버전"
        text checksum "적용한 파일의 해시"
        timestamptz applied_at "적용 시각"
    }
    accounts_chart_history {
        bigint id PK "행 번호"
        text code FK "계정코드"
        text name "계정명"
        boolean in_use "사용 여부"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz created_at "기록 시각"
    }
    journal_templates {
        text code PK "모형 코드 (JT- + 이벤트 성격·보유 목적·순번, 사용자 모형은 순번 51~99)"
        text base_code FK "바탕 기본 모형 (사용자 모형만)"
        text created_by "만든 사람"
        timestamptz created_at "기록 시각"
    }
    journal_template_versions {
        bigint id PK "버전 번호"
        text code FK "모형 코드"
        date effective_from "적용시작일"
        text name "이벤트명"
        text asset_type "자산 유형 조건 (빈칸은 전체)"
        text market "시장 조건 (빈칸은 전체)"
        text note "참고"
        boolean in_use "사용 여부"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz created_at "기록 시각"
    }
    journal_template_lines {
        bigint version_id PK,FK "버전 번호"
        integer seq PK "순번"
        char1 side "차대 (D 차변 / C 대변)"
        text base_account FK "기본 계정 (원장이 쓰는 계정, 빈칸은 원 전표를 따름)"
        text account_code FK "보여 줄 계정 (기본 계정이나 그 세목)"
        text amount "금액 산식"
        text rule "업무 규칙"
    }
    dev_requests {
        integer request_no PK "요청번호 (DR- + 네 자리)"
        date requested_on "요청일"
        text requested_by "요청자"
        timestamptz requested_at "요청 시각"
    }
    dev_request_texts {
        bigint id PK "행 번호"
        integer request_no FK "요청번호"
        integer version "판"
        text title "제목"
        text category "구분 (POLICY 제도 도입 / LEDGER 원장·회계 로직 / NEW_SCREEN 화면 신설 / SCREEN 화면 개선 / CONTROL 통제·권한 / INTERFACE 외부 연동 / OTHER 기타)"
        text body "요청 내용 (배경·근거, 요구 내용, 바라는 결과)"
        text[] related "관련 (계정·모형·화면·규칙 번호)"
        date due_date "희망 시행일"
        text written_by "쓴 사람"
        timestamptz written_at "쓴 시각"
    }
    dev_request_events {
        bigint id PK "행 번호"
        integer request_no FK "요청번호"
        text status "상태"
        text message "의견·사유"
        text assignee "IT 담당 (접수 때)"
        text tester "검수자 (테스트 요청 때)"
        date job_date FK "AI 요청일"
        integer job_no FK "LLM 요청번호"
        integer text_version "요청서 판"
        boolean same_person "개발자 배포 승인 여부 (다른 배포 승인권자가 없을 때만)"
        text acted_by "한 사람"
        timestamptz acted_at "한 시각"
    }
    dev_interpretations {
        bigint id PK "행 번호"
        integer request_no FK "요청번호"
        integer version "해석서 판"
        date job_date FK "AI 요청일"
        integer job_no FK "LLM 요청번호"
        integer text_version "읽은 요청서 판"
        text status "해석 상태 (DRAFT 해석안 / QUESTIONS 질문만)"
        text summary "요구 요약"
        text body "해석서 (요약·근거·대안·영향·질문)"
        jsonb result "해석 결과 (근거·대안·영향·질문 구조)"
        text source_commit "읽은 소스 커밋"
        text spec_version "스펙 판"
        text erd_version "ERD 판"
        timestamptz created_at "기록 시각"
    }
    dev_evidence {
        bigint id PK "행 번호"
        integer request_no FK "요청번호"
        text kind "증적 종류 (MEETING 회의록 / COMMENT 의견 / MAIL 메일 원문 / LINK 외부 링크 / FILE 첨부 파일)"
        text title "제목"
        text body "내용"
        text url "링크"
        text file_name "파일 이름"
        integer file_size "파일 크기 (바이트)"
        text file_sha256 "파일 sha256"
        bytea file_data "파일 내용"
        text written_by "남긴 사람"
        timestamptz written_at "남긴 시각"
    }
    dev_records {
        bigint id PK "행 번호"
        integer request_no FK "요청번호"
        text kind "기록 종류 (DESIGN 설계 확정 / PR 개발 PR / TEST 테스트 결과 / DEPLOY 운영 배포)"
        integer interpretation_version FK "채택한 해석서 판"
        integer option_no "채택한 대안"
        text body "내용"
        integer pr_no "PR 번호"
        text branch "브랜치"
        text commit_sha "커밋"
        text[] migrations "적용 마이그레이션"
        text spec_version "스펙 판"
        text erd_version "ERD 판"
        jsonb verify "verify 결과"
        text written_by "남긴 사람"
        timestamptz written_at "남긴 시각"
    }
    ai_source_settings {
        bigint id PK "행 번호"
        boolean allowed "반출 허용"
        text reason "사유"
        text set_by "바꾼 사람"
        timestamptz set_at "바꾼 시각"
    }
    saved_baskets {
        text basket_id PK "바스켓 ID (S + 네 자리)"
        integer version PK "판"
        text name "바스켓 이름"
        text note "메모"
        boolean in_use "사용 (삭제하면 사용 안 함 판)"
        text set_by "저장한 사람"
        timestamptz created_at "기록 시각"
    }
    saved_basket_lines {
        text basket_id PK,FK "바스켓 ID"
        integer version PK,FK "판"
        text symbol PK "종목코드"
        numeric(5,2) weight_pct "배분 비율 (%)"
    }
    market_hours {
        date trade_date PK "거래일"
        integer version PK "판"
        time_without_time_zone open_time "개장 시각"
        time_without_time_zone close_time "마감 시각"
        text note "사유"
        boolean in_use "사용 (지우면 사용 안 함 판, 평소 시간으로)"
        text set_by "등록한 사람"
        timestamptz created_at "기록 시각"
    }
    accounts_chart ||--o{ accounts_chart : "parent_code"
    companies ||--o{ trading_accounts : "company_id"
    trading_accounts ||--o{ account_status_history : "account_id"
    companies ||--o{ company_erp_codes : "company_id"
    companies ||--o{ company_profiles : "company_id"
    trading_accounts ||--o{ ledger_events : "account_id"
    ledger_events ||--o{ journal_entries : "event_seq, account_id"
    journal_entries ||--o{ journal_entries : "reverses_entry_id"
    journal_entries ||--o{ journal_lines : "entry_id"
    accounts_chart ||--o{ journal_lines : "account_code"
    ledger_events ||--o{ position_ledger : "event_seq, account_id"
    ledger_events ||--o{ cash_ledger : "event_seq, account_id"
    ledger_events ||--o{ day_closes : "event_seq, account_id"
    trading_accounts ||--o{ audit_log : "account_id"
    asset_groups ||--o{ asset_types : "group_no"
    asset_types ||--o{ instruments : "asset_type"
    instruments ||--o{ bond_issues : "isin"
    bond_issues ||--o{ bond_cashflows : "isin, version"
    ledger_events ||--o{ bond_position_ledger : "event_seq, account_id"
    instruments ||--o{ bond_position_ledger : "symbol"
    instruments ||--o{ corporate_actions : "symbol"
    corporate_actions ||--o{ corporate_actions : "cancels_id"
    master_loads ||--o{ instrument_master : "load_id"
    master_loads ||--o{ master_volumes : "load_id"
    master_loads ||--o{ instrument_master_details : "load_id"
    etf_pdf_loads ||--o{ etf_pdf_items : "load_id"
    asset_types ||--o{ term_products : "asset_type"
    institutions ||--o{ term_products : "inst_id"
    ledger_events ||--o{ term_position_ledger : "event_seq, account_id"
    trading_accounts ||--o{ asset_recons : "account_id"
    institutions ||--o{ institution_profiles : "inst_id"
    institutions ||--o{ institution_roles : "inst_id"
    institution_loads ||--o{ institution_load_items : "load_id"
    institutions ||--o{ institution_load_items : "inst_id"
    institution_loads ||--o{ institution_load_ends : "load_id"
    institutions ||--o{ institution_ids : "inst_id"
    institution_loads ||--o{ institution_ids : "load_id"
    institutions ||--o{ institution_listings : "inst_id"
    institution_loads ||--o{ institution_listings : "load_id"
    institutions ||--o{ institution_industries : "inst_id"
    institution_loads ||--o{ institution_industries : "load_id"
    instruments ||--o{ instrument_issuers : "symbol"
    institutions ||--o{ instrument_issuers : "inst_id"
    companies ||--o{ company_institutions : "company_id"
    institutions ||--o{ company_institutions : "inst_id"
    instruments ||--o{ oms_orders : "symbol"
    trading_accounts ||--o{ oms_orders : "account_id"
    oms_orders ||--o{ oms_order_acks : "client_id"
    trading_accounts ||--o{ broker_snapshots : "account_id"
    broker_snapshots ||--o{ recon_results : "run_id, account_id"
    recon_results ||--o{ recon_results : "supersedes_id"
    app_users ||--o{ user_rights : "user_id"
    trading_accounts ||--o{ user_rights : "account_id"
    app_users ||--o{ app_user_profiles : "user_id"
    screen_roles ||--o{ screen_role_versions : "role_id"
    screen_roles ||--o{ role_screens : "role_id"
    app_users ||--o{ user_roles : "user_id"
    screen_roles ||--o{ user_roles : "role_id"
    app_users ||--o{ app_user_credentials : "user_id"
    investment_guides ||--o{ guide_limits : "guide_id"
    limit_kinds ||--o{ guide_limits : "limit_kind"
    trading_accounts ||--o{ account_guides : "account_id"
    investment_guides ||--o{ account_guides : "guide_id"
    trading_accounts ||--o{ order_requests : "account_id"
    app_users ||--o{ order_requests : "created_by"
    order_requests ||--o{ order_request_lines : "trade_date, request_no"
    instruments ||--o{ order_request_lines : "symbol"
    order_requests ||--o{ order_approvals : "trade_date, request_no"
    app_users ||--o{ order_approvals : "actor"
    order_request_lines ||--o{ order_sends : "trade_date, request_no, line_no"
    oms_orders ||--o{ order_sends : "client_id"
    trading_accounts ||--o{ account_allocation_history : "account_id"
    companies ||--o{ ledger_books : "company_id"
    trading_accounts ||--o{ ledger_books : "account_id"
    instruments ||--o{ valuation_prices : "symbol"
    valuation_prices ||--o{ valuation_price_decisions : "price_id"
    trading_accounts ||--o{ bond_order_requests : "account_id"
    instruments ||--o{ bond_order_requests : "symbol"
    ledger_books ||--o{ bond_order_requests : "book_id"
    app_users ||--o{ bond_order_requests : "created_by"
    bond_order_requests ||--o{ bond_order_approvals : "trade_date, request_no"
    app_users ||--o{ bond_order_approvals : "actor"
    bond_order_requests ||--o{ bond_order_send_fails : "trade_date, request_no"
    instruments ||--o{ bond_orders : "symbol"
    trading_accounts ||--o{ bond_orders : "account_id"
    ledger_books ||--o{ bond_orders : "book_id"
    bond_order_requests ||--o{ bond_orders : "request_date, request_no"
    bond_orders ||--o{ bond_order_acks : "client_id"
    bond_orders ||--o{ bond_order_cancels : "client_id"
    trading_accounts ||--o{ account_company_history : "account_id"
    companies ||--o{ account_company_history : "company_id"
    trading_accounts ||--o{ account_book_maps : "account_id"
    ledger_books ||--o{ account_book_maps : "book_id"
    trading_accounts ||--o{ allocation_ratios : "account_id"
    allocation_ratios ||--o{ allocation_ratio_books : "ratio_id"
    ledger_books ||--o{ allocation_ratio_books : "book_id"
    trading_accounts ||--o{ allocation_ratio_events : "account_id"
    allocation_ratios ||--o{ allocation_ratio_events : "ratio_id"
    investment_guides ||--o{ allocation_target_sets : "guide_id"
    allocation_target_sets ||--o{ allocation_targets : "set_id"
    order_request_lines ||--o{ order_request_allocations : "trade_date, request_no, line_no"
    ledger_books ||--o{ order_request_allocations : "book_id"
    allocation_ratios ||--o{ order_request_allocations : "ratio_id"
    ledger_events ||--o{ execution_allocations : "event_seq, account_id"
    ledger_events ||--o{ execution_allocations : "event_seq"
    trading_accounts ||--o{ execution_allocations : "account_id"
    ledger_books ||--o{ execution_allocations : "book_id"
    order_request_lines ||--o{ execution_allocations : "trade_date, request_no, line_no"
    ledger_events ||--o{ cash_allocations : "event_seq, account_id"
    ledger_events ||--o{ cash_allocations : "event_seq"
    trading_accounts ||--o{ cash_allocations : "account_id"
    ledger_books ||--o{ cash_allocations : "book_id"
    trading_accounts ||--o{ book_cash_move_requests : "account_id"
    ledger_books ||--o{ book_cash_move_requests : "from_book"
    ledger_books ||--o{ book_cash_move_requests : "to_book"
    book_cash_move_requests ||--o{ book_cash_move_decisions : "move_date, move_no"
    app_users ||--o{ group_orders : "created_by"
    order_requests ||--o{ group_order_requests : "trade_date, request_no"
    group_orders ||--o{ group_order_requests : "group_date, group_no"
    trading_accounts ||--o{ group_order_requests : "account_id"
    ledger_events ||--o{ unallocated_executions : "event_seq, account_id"
    ledger_events ||--o{ unallocated_executions : "event_seq"
    trading_accounts ||--o{ unallocated_executions : "account_id"
    trading_accounts ||--o{ allocation_fixes : "account_id"
    ledger_books ||--o{ allocation_fixes : "from_book"
    ledger_books ||--o{ allocation_fixes : "to_book"
    allocation_fixes ||--o{ allocation_fix_decisions : "fix_date, fix_no"
    ledger_books ||--o{ book_guides : "book_id"
    investment_guides ||--o{ book_guides : "guide_id"
    trading_accounts ||--o{ book_journal_entries : "account_id"
    book_journal_entries ||--o{ book_journal_entries : "account_id, reverses_seq, reverses_no"
    ledger_events ||--o{ book_journal_entries : "event_seq, account_id"
    ledger_books ||--o{ book_journal_entries : "book_id"
    book_journal_entries ||--o{ book_journal_lines : "account_id, event_seq, entry_no"
    accounts_chart ||--o{ book_journal_lines : "account_code"
    trading_accounts ||--o{ erp_exports : "account_id"
    erp_exports ||--o{ erp_export_docs : "export_id"
    trading_accounts ||--o{ erp_export_docs : "account_id"
    erp_exports ||--o{ erp_export_voids : "export_id"
    trading_accounts ||--o{ close_checks : "account_id"
    close_checks ||--o{ close_check_steps : "check_id"
    close_steps ||--o{ close_check_steps : "step_code"
    upload_batches ||--o{ upload_rows : "batch_id"
    companies ||--o{ company_accounts : "company_id"
    companies ||--o{ company_account_maps : "company_id"
    accounts_chart ||--o{ company_account_maps : "ministp_account"
    companies ||--o{ company_template_maps : "company_id"
    accounts_chart ||--o{ company_template_maps : "ministp_account"
    companies ||--o{ company_erp_settings : "company_id"
    trading_accounts ||--o{ account_openings : "account_id"
    trading_accounts ||--o{ account_fee_rates : "account_id"
    disclosure_rules ||--o{ disclosure_rule_versions : "rule_code"
    disclosure_rules ||--o{ disclosure_dues : "rule_code"
    companies ||--o{ company_hold_purposes : "company_id"
    companies ||--o{ related_holdings : "company_id"
    companies ||--o{ disclosure_events : "company_id"
    disclosure_rules ||--o{ disclosure_events : "rule_code"
    disclosure_rule_versions ||--o{ disclosure_events : "version_id"
    disclosure_dues ||--o{ disclosure_events : "due_id"
    disclosure_events ||--o{ disclosure_events : "supersedes_id"
    disclosure_events ||--o{ disclosure_filings : "event_id"
    trading_accounts ||--o{ strategies : "account_id"
    strategies ||--o{ strategy_versions : "strategy_id"
    strategy_versions ||--o{ strategy_events : "strategy_id, version"
    order_requests ||--o{ strategy_orders : "trade_date, request_no"
    strategy_versions ||--o{ strategy_orders : "strategy_id, version"
    code_groups ||--o{ common_codes : "group_id"
    trading_accounts ||--o{ ai_jobs : "account_id"
    strategies ||--o{ ai_jobs : "strategy_id"
    ai_jobs ||--o{ ai_jobs : "parent_date, parent_no"
    ai_jobs ||--o{ ai_job_events : "job_date, job_no"
    ai_jobs ||--o{ ai_calls : "job_date, job_no"
    trading_accounts ||--o{ mcp_calls : "account_id"
    ai_jobs ||--o{ ai_job_reviews : "job_date, job_no"
    companies ||--o{ ai_company_settings : "company_id"
    block_requests ||--o{ block_request_links : "request_id"
    strategies ||--o{ block_request_links : "strategy_id"
    ai_jobs ||--o{ block_request_links : "job_date, job_no"
    block_requests ||--o{ block_request_events : "request_id"
    strategy_versions ||--o{ strategy_mandates : "strategy_id, version"
    trading_accounts ||--o{ strategy_mandates : "account_id"
    strategy_mandates ||--o{ strategy_mandate_events : "mandate_id"
    order_requests ||--o{ mandate_orders : "trade_date, request_no"
    strategy_mandates ||--o{ mandate_orders : "mandate_id"
    mandate_orders ||--o{ mandate_confirmations : "trade_date, request_no"
    strategy_versions ||--o{ strategy_backtests : "strategy_id, version"
    allocation_targets ||--o{ allocation_symbol_targets : "set_id, class_code"
    trading_accounts ||--o{ rebalance_schedules : "account_id"
    trading_accounts ||--o{ rebalance_runs : "account_id"
    rebalance_schedules ||--o{ rebalance_runs : "schedule_id"
    allocation_target_sets ||--o{ rebalance_runs : "target_set_id"
    order_requests ||--o{ rebalance_runs : "trade_date, request_no"
    trading_accounts ||--o{ announcement_rules : "account_id"
    accounts_chart ||--o{ accounts_chart_history : "code"
    journal_templates ||--o{ journal_templates : "base_code"
    journal_templates ||--o{ journal_template_versions : "code"
    journal_template_versions ||--o{ journal_template_lines : "version_id"
    accounts_chart ||--o{ journal_template_lines : "base_account"
    accounts_chart ||--o{ journal_template_lines : "account_code"
    dev_requests ||--o{ dev_request_texts : "request_no"
    dev_requests ||--o{ dev_request_events : "request_no"
    ai_jobs ||--o{ dev_request_events : "job_date, job_no"
    dev_requests ||--o{ dev_interpretations : "request_no"
    ai_jobs ||--o{ dev_interpretations : "job_date, job_no"
    dev_requests ||--o{ dev_evidence : "request_no"
    dev_requests ||--o{ dev_records : "request_no"
    dev_interpretations ||--o{ dev_records : "request_no, interpretation_version"
    saved_baskets ||--o{ saved_basket_lines : "basket_id, version"
```

## 데이터 사전

### accounts_chart — 계정과목 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `code` | 계정코드 | text | Y | PK |
| `name` | 계정명 | text | Y |  |
| `normal_side` | 정상잔액 방향 (D 차변 / C 대변) | character(1) | Y |  |
| `in_use` | 사용 여부 (사용 중지한 계정은 지난 전표만 가리키고 새 분개에 쓰지 않음) | boolean | Y |  |
| `parent_code` | 상위 계정 (세목만, 기본 계정은 빈칸) | text |  | FK → accounts_chart.code |

### companies — 법인 (장부를 가진 회사, 별칭만 관리) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `company_id` | 법인 ID | text | Y | PK |
| `alias` | 법인 별칭 | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### trading_accounts — 위탁계좌 (계좌번호·인증키는 DB에 없음) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text | Y | PK |
| `company_id` | 법인 ID (비면 법인 미지정, 거래 전까지만 바꿈) | text |  | FK → companies.company_id |
| `alias` | 계좌 별칭 | text | Y |  |
| `broker` | 증권사 (KIS) | text | Y |  |
| `env` | 환경 (PAPER 모의 / LIVE 실전) | text | Y |  |
| `account_type` | 계좌 유형 (GENERAL 위탁종합 / FUTOPT 선물옵션 / GOLD 금현물) | text | Y |  |
| `credential_ref` | 인증정보 참조 (PC 환경변수 이름 머리말) | text | Y |  |
| `opened_on` | 개설일 | date | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### account_status_history — 계좌 상태 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `status` | 상태 (OPEN 정상 / SUSPENDED 정지 / CLOSED 해지) | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_erp_codes — 법인 ERP 회사코드 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `erp_company_code` | ERP 회사코드 | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_profiles — 법인 정보 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `legal_name` | 법인명 | text | Y |  |
| `biz_reg_no` | 사업자등록번호 (숫자 10자리, 없으면 비움) | text |  |  |
| `fiscal_end_month` | 결산월 | smallint | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### ledger_events — 원장 이벤트 (모든 기록의 원천, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `seq` | 이벤트 순번 | bigint | Y | PK |
| `event_type` | 이벤트 유형 | text | Y |  |
| `payload` | 이벤트 내용 | jsonb | Y |  |
| `recorded_at` | 기록 시각 | timestamp with time zone | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |

### journal_entries — 분개 전표 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `entry_id` | 전표 번호 | bigint | Y | PK |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `date` | 회계일 | date | Y |  |
| `kind` | 전표 유형 | text | Y |  |
| `source_id` | 원천 참조 (체결번호 등) | text | Y |  |
| `reverses_entry_id` | 역분개 대상 전표 번호 | bigint |  | FK → journal_entries.entry_id |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |

### journal_lines — 분개 명세 (차변·대변 라인) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `line_id` | 라인 번호 | bigint | Y | PK |
| `entry_id` | 전표 번호 | bigint | Y | FK → journal_entries.entry_id |
| `account_code` | 계정코드 | text | Y | FK → accounts_chart.code |
| `debit` | 차변 금액 | bigint | Y |  |
| `credit` | 대변 금액 | bigint | Y |  |

### position_ledger — 보유수량 원장 (매매일 기준) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `trade_date` | 매매일 | date | Y |  |
| `symbol` | 종목코드 | text | Y |  |
| `exec_id` | 체결 ID (계좌 안에서 유일, 기초 보유는 OPEN-종목코드, 수량 변경 권리는 CA-권리번호) | text | Y |  |
| `qty_delta` | 수량 증감 | bigint | Y |  |
| `cost_delta` | 장부금액 증감 | bigint | Y |  |
| `realized_pnl` | 실현손익 | bigint |  |  |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |

### cash_ledger — 예수금 원장 (결제일 기준) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `date` | 일자 | date | Y |  |
| `reason` | 사유 (입금, 결제 등) | text | Y |  |
| `amount` | 금액 (+입금 / −출금) | bigint | Y |  |
| `ref_id` | 참조 ID | text | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |

### day_closes — 일 마감 (마감 이벤트마다 한 행, 그날의 확정 기준가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text | Y | PK, FK → ledger_events.account_id |
| `date` | 마감일 (이 날짜까지 장부 마감) | date | Y | PK |
| `event_seq` | 마감 이벤트 순번 | bigint | Y | UK, FK → ledger_events.seq |
| `net_assets` | 마감 순자산 | bigint | Y |  |
| `units` | 마감 좌수 | bigint | Y |  |
| `nav_per_1000` | 마감 기준가 (1,000좌당) | numeric(18,2) | Y |  |
| `closed_at` | 마감 기록 시각 | timestamp with time zone | Y |  |

### audit_log — 감사 로그 (누가 언제 무엇을 했고 어떻게 끝났는지, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 (1부터 빈 번호 없이) | bigint | Y | PK |
| `at` | 기록 시각 | timestamp with time zone | Y |  |
| `channel` | 경로 (CLI 명령 / UI 화면 / SYSTEM 시스템) | text | Y |  |
| `actor` | 실행한 PC 계정 | text | Y |  |
| `action` | 행위 코드 | text | Y |  |
| `outcome` | 결과 (DONE 처리 / REFUSED 거부 / FAILED 실패) | text | Y |  |
| `account_id` | 계좌 ID (계좌와 무관한 행위는 비움) | text |  | FK → trading_accounts.account_id |
| `target` | 대상 (주문번호, 대사 행 번호, 코드 등) | text |  |  |
| `detail` | 입력 내용 (인증키·계좌번호 제외) | jsonb | Y |  |
| `message` | 결과 메시지 (거부·실패 사유) | text |  |  |
| `prev_hash` | 앞 행의 해시 | text | Y |  |
| `hash` | 이 행의 해시 (앞 행 해시 + 이 행 내용) | text | Y | UK |

### asset_groups — 자산 묶음 (화면 번호의 자산 자리, 1~9) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `group_no` | 묶음 번호 | smallint | Y | PK |
| `name` | 묶음 이름 | text | Y |  |
| `description` | 설명 | text | Y |  |

### asset_types — 상품 유형 (처리 규칙이 갈리는 단위, 사용 전 유형은 종목 등록 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `asset_type` | 상품 유형 코드 | text | Y | PK |
| `group_no` | 묶음 번호 | smallint | Y | FK → asset_groups.group_no |
| `name` | 상품 유형 이름 | text | Y |  |
| `order_route` | 주문 경로 (API 증권사 주문 / BOOKED 거래 등록) | text | Y |  |
| `account_type` | 거래 계좌 종류 | text | Y |  |
| `in_use` | 사용 (처리 규칙을 만든 유형) | boolean | Y |  |
| `description` | 설명 | text | Y |  |
| `master_groups` | 종목 마스터 증권그룹 구분 (이 유형인 것) | text[] | Y |  |

### instruments — 종목 마스터 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `symbol` | 종목코드 | text | Y | PK |
| `name` | 종목명 | text | Y |  |
| `market` | 시장 (KOSPI / KOSDAQ / KRX_BOND 일반채권시장) | text | Y |  |
| `asset_type` | 상품 유형 (사용 중인 유형만) | text | Y | FK → asset_types.asset_type |

### asset_rules — 자산별 거래 규칙 (자산 유형마다 수량 단위·가격 기준 수량·결제 주기, 매매일에 적용 중인 행으로 계산) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `asset_type` | 상품 유형 | text | Y | PK |
| `effective_from` | 적용시작일 (매매일 기준, 1900-01-01은 처음부터) | date | Y | PK |
| `qty_unit` | 수량 단위 (주식 1주, 채권 액면 1,000원) | integer | Y |  |
| `price_base` | 가격 기준 수량 (주식 1주당, 채권 액면 10,000원당) | integer | Y |  |
| `settle_days` | 결제 주기 (매매일 + n영업일) | integer | Y |  |
| `qty_name` | 수량 이름 | text | Y |  |
| `note` | 설명 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### bond_issues — 채권 종목 (발행 조건 한 벌이 한 행, 고치지 않고 다음 버전을 더함) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `isin` | 종목번호 (ISIN 12자리, 종목 테이블의 종목코드) | text | Y | PK, FK → instruments.symbol |
| `version` | 버전 (1부터, 가장 나중 버전을 씀) | integer | Y | PK |
| `name` | 종목명 | text | Y |  |
| `bond_class` | 채권 분류 (KTB 국고채권) | text | Y |  |
| `issue_date` | 발행일 | date | Y |  |
| `maturity_date` | 만기일 | date | Y |  |
| `coupon_rate` | 표면이율 (연 %) | numeric(7,4) | Y |  |
| `interest_months` | 이자 지급 주기 (개월) | integer | Y |  |
| `interest_type` | 이자 유형 (COUPON 이표채) | text | Y |  |
| `day_count` | 일수 계산 기준 (ACT_ACT 실제일수 ÷ 이자 기간 실제일수) | text | Y |  |
| `inflation_linked` | 물가연동 여부 | boolean | Y |  |
| `source` | 출처 | text | Y |  |
| `reason` | 버전을 더한 사유 (첫 버전은 비움) | text | Y |  |
| `created_by` | 등록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### bond_cashflows — 채권 현금흐름표 (종목 버전의 회차별 이자 기간과 액면 10,000원당 이자·원금) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `isin` | 종목번호 | text | Y | PK, FK → bond_issues.isin |
| `version` | 종목 버전 | integer | Y | PK, FK → bond_issues.version |
| `seq` | 회차 | integer | Y | PK |
| `period_start` | 이자 기간 시작일 (포함) | date | Y |  |
| `period_end` | 이자 기간 끝일 (약정 지급일, 불포함) | date | Y |  |
| `interest` | 이자 (액면 10,000원당 원) | numeric(18,10) | Y |  |
| `principal` | 원금 (액면 10,000원당 원, 마지막 회차만) | numeric(18,10) | Y |  |

### bond_position_ledger — 채권 보유 원장 (채권 이벤트마다 한 줄, 합계가 보유) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | UK, FK → ledger_events.seq |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |
| `date` | 일자 (체결은 매매일) | date | Y |  |
| `symbol` | 종목번호 | text | Y | FK → instruments.symbol |
| `kind` | 변동 유형 (공통코드 BOND_MOVE_KIND) | text | Y |  |
| `ref_id` | 참조 번호 (체결 ID, 이표는 종목-지급일) | text | Y |  |
| `face_delta` | 액면 증감 | bigint | Y |  |
| `cost_delta` | 장부금액 증감 (경과이자 제외) | bigint | Y |  |
| `accrued_delta` | 미수수익 증감 | bigint | Y |  |
| `realized_pnl` | 처분손익 (매도·상환) | bigint |  |  |
| `interest` | 이자수익 | bigint | Y |  |
| `tax` | 원천징수세액 | bigint | Y |  |

### corporate_actions — 권리 원장 (종목에 생긴 현금배당, 수량이 바뀌는 권리, 그 취소. 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `action_id` | 권리 번호 | bigint | Y | PK |
| `symbol` | 종목코드 | text | Y | FK → instruments.symbol |
| `action_type` | 권리 유형 (CASH_DIVIDEND 현금배당 / SPLIT 분할·병합 / BONUS 무상증자·주식배당 / CANCEL 취소) | text | Y |  |
| `record_date` | 기준일 (배당기준일, 신주배정기준일. 분할·병합은 비움) | date |  |  |
| `pay_date` | 지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일) | date |  |  |
| `amount_per_share` | 주당 배당금 (세전, 원) | numeric(18,2) |  |  |
| `cancels_id` | 취소 대상 권리 번호 (취소 행일 때) | bigint |  | UK, FK → corporate_actions.action_id |
| `note` | 메모 (취소 행은 취소 사유) | text |  |  |
| `registered_at` | 등록 시각 | timestamp with time zone | Y |  |
| `shares_from` | 기존 주식 수 (분할·병합: 이만큼이 shares_to주가 됨 / 무상증자·주식배당: 이만큼마다 shares_to주를 더 받음) | numeric(18,8) |  |  |
| `shares_to` | 새 주식 수 (shares_from 참고) | numeric(18,8) |  |  |

### master_loads — 종목 마스터 적재 기록 (KIS 마스터 파일을 DB에 넣은 날마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK |
| `base_date` | 기준일 (파일을 받은 날) | date | Y | UK |
| `fetched_at` | 파일을 받은 시각 | timestamp with time zone | Y |  |
| `kospi_sha256` | 코스피 파일 해시 (SHA-256) | text | Y |  |
| `kosdaq_sha256` | 코스닥 파일 해시 (SHA-256) | text | Y |  |
| `rows_total` | 종목 수 | integer | Y |  |
| `rows_new` | 신규 (처음 나타난 종목 수) | integer | Y |  |
| `rows_changed` | 변경 (속성이 바뀐 종목 수) | integer | Y |  |
| `rows_delisted` | 빠짐 (파일에서 빠진 종목 수) | integer | Y |  |
| `loaded_at` | 적재 시각 | timestamp with time zone | Y |  |

### instrument_master — 종목 마스터 이력 (시장 전 종목, 속성이 바뀐 날에만 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `master_id` | 이력 번호 | bigint | Y | PK |
| `symbol` | 단축코드 | text | Y |  |
| `valid_from` | 적용 시작일 (이 속성이 처음 보인 기준일) | date | Y |  |
| `load_id` | 적재 번호 | bigint | Y | FK → master_loads.load_id |
| `listed` | 상장 여부 (파일에서 빠지면 거짓인 행이 생김) | boolean | Y |  |
| `isin` | 표준코드 (ISIN) | text | Y |  |
| `name` | 종목명 | text | Y |  |
| `market` | 시장 (KOSPI / KOSDAQ) | text | Y |  |
| `sec_group` | 증권그룹 구분 (ST 주권, EF ETF 등) | text | Y |  |
| `lot` | 매매수량단위 | integer | Y |  |
| `par_value` | 액면가 (원) | bigint | Y |  |
| `listed_on` | 상장일 | date |  |  |
| `listed_shares_k` | 상장주수 (천 주) | bigint | Y |  |
| `preferred` | 우선주 구분 (0 보통주) | text | Y |  |
| `spac` | 스팩 여부 | boolean | Y |  |
| `halted` | 거래정지 여부 | boolean | Y |  |
| `liquidation` | 정리매매 여부 | boolean | Y |  |
| `managed` | 관리종목 여부 | boolean | Y |  |
| `warning` | 시장경고 구분 (00 없음, 01 투자주의, 02 투자경고, 03 투자위험) | text | Y |  |

### master_volumes — 적재별 종목 일별 값 (마스터 파일의 전일 거래량·기준가·시가총액·락구분·증거금률, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK, FK → master_loads.load_id |
| `symbol` | 종목코드 | text | Y | PK |
| `prev_volume` | 전일 거래량 (주) | bigint | Y |  |
| `base_price` | 기준가 (원, v2.34 전 적재는 비어 있음) | bigint |  |  |
| `market_cap_e8` | 전일 기준 시가총액 (억 원, v2.34 전 적재는 비어 있음) | bigint |  |  |
| `lock_code` | 락구분 (00 없음, 01 권리락, 02 배당락, 03 분배락, 04 권배락, 05 중간배당락, 06 권리중간배당락, 99 기타) | text |  |  |
| `margin_rate` | 증거금률 (%) | integer |  |  |

### instrument_master_details — 종목 마스터 상세 이력 (KIS 마스터 파일의 나머지 항목, 바뀐 날에만 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `detail_id` | 상세 이력 번호 | bigint | Y | PK |
| `symbol` | 종목코드 | text | Y |  |
| `valid_from` | 적용 시작일 (적재 기준일) | date | Y |  |
| `load_id` | 적재 번호 | bigint | Y | FK → master_loads.load_id |
| `cap_size` | 시가총액 규모 (KIS 코드) | text |  |  |
| `sector_l` | 지수업종 대분류 (KIS 업종코드) | text |  |  |
| `sector_m` | 지수업종 중분류 (KIS 업종코드) | text |  |  |
| `sector_s` | 지수업종 소분류 (KIS 업종코드) | text |  |  |
| `manufacturing` | 제조업 여부 (코스피만) | boolean |  |  |
| `venture` | 벤처기업 여부 (코스닥만) | boolean |  |  |
| `k200_sector` | KOSPI200 섹터업종 (KIS 코드) (코스피만) | text |  |  |
| `etp` | ETP 상품 구분 (KIS 코드) | text |  |  |
| `group_company` | 그룹사 코드 (KIS 코드) | text |  |  |
| `kospi_member` | KOSPI 편입 여부 (코스피만) | boolean |  |  |
| `kospi100` | KOSPI100 편입 여부 (코스피만) | boolean |  |  |
| `kospi50` | KOSPI50 편입 여부 (코스피만) | boolean |  |  |
| `kosdaq150` | KOSDAQ150 편입 여부 (코스닥만) | boolean |  |  |
| `krx` | KRX 종목 여부 | boolean |  |  |
| `krx100` | KRX100 편입 여부 | boolean |  |  |
| `krx300` | KRX300 편입 여부 | boolean |  |  |
| `governance` | 지배구조지수 편입 여부 (코스피만) | boolean |  |  |
| `sri` | SRI 지수 편입 여부 (코스피만) | boolean |  |  |
| `krx_auto` | KRX 자동차 여부 | boolean |  |  |
| `krx_semi` | KRX 반도체 여부 | boolean |  |  |
| `krx_bio` | KRX 바이오 여부 | boolean |  |  |
| `krx_bank` | KRX 은행 여부 | boolean |  |  |
| `krx_energy` | KRX 에너지화학 여부 | boolean |  |  |
| `krx_steel` | KRX 철강 여부 | boolean |  |  |
| `krx_media` | KRX 미디어통신 여부 | boolean |  |  |
| `krx_construction` | KRX 건설 여부 | boolean |  |  |
| `krx_securities` | KRX 증권 여부 | boolean |  |  |
| `krx_ship` | KRX 선박 여부 | boolean |  |  |
| `krx_insurance` | KRX 보험 여부 | boolean |  |  |
| `krx_transport` | KRX 운송 여부 | boolean |  |  |
| `low_liquidity` | 저유동성 여부 | boolean |  |  |
| `short_overheat` | 단기과열 구분 (0 해당 없음, 그 밖은 KIS 코드) | text |  |  |
| `warning_notice` | 시장경고 예고 여부 | boolean |  |  |
| `unfaithful` | 불성실공시 여부 | boolean |  |  |
| `caution_alert` | 투자주의환기 여부 (코스닥만) | boolean |  |  |
| `short_sell_overheat` | 공매도과열 여부 | boolean |  |  |
| `abnormal_surge` | 이상급등 여부 | boolean |  |  |
| `backdoor` | 우회상장 여부 | boolean |  |  |
| `elw_issuer` | ELW 발행 여부 (코스피만) | boolean |  |  |
| `odd_lot` | 시간외 매매수량단위 (주) | bigint |  |  |
| `credit_ok` | 신용주문 가능 여부 | boolean |  |  |
| `credit_days` | 신용기간 (일) | bigint |  |  |
| `credit_limit_over` | 회사신용한도 초과 여부 | boolean |  |  |
| `collateral_loan` | 담보대출 가능 여부 | boolean |  |  |
| `stock_lending` | 대주 가능 여부 | boolean |  |  |
| `par_change` | 액면변경 구분 (00 해당 없음, 01 액면분할, 02 액면병합, 99 기타) | text |  |  |
| `capital_change` | 증자 구분 (00 해당 없음, 01 유상증자, 02 무상증자, 03 유무상증자, 99 기타) | text |  |  |
| `capital` | 자본금 (원, KIS 표기 그대로) | numeric(21,0) |  |  |
| `ipo_price` | 공모가 (원) | bigint |  |  |
| `fiscal_month` | 결산월 (MM) | text |  |  |
| `fin_base` | 재무 기준년월 (KIS 재무 요약의 기준, YYYYMM) | text |  |  |
| `sales` | 매출액 (KIS 재무 요약, 억 원으로 보임, 실파일 확인 전) | bigint |  |  |
| `op_profit` | 영업이익 (KIS 재무 요약) | bigint |  |  |
| `ord_profit` | 경상이익 (KIS 재무 요약) | bigint |  |  |
| `net_income` | 당기순이익 (KIS 재무 요약, 폭 5자리) | bigint |  |  |
| `roe` | ROE (KIS 재무 요약, %) | numeric |  |  |

### etf_pdf_loads — ETF 구성종목 적재 (받은 파일 하나 = ETF × 기준일 × 출처, 수정·삭제 불가, R-154) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK |
| `etf_symbol` | ETF 종목코드 | text | Y |  |
| `base_date` | 기준일 (KIS는 받은 날, KRX는 엑셀의 조회일) | date | Y |  |
| `source` | 출처 (KIS 구성종목시세 상위 30 / KRX 정보데이터시스템 PDF 전체) | text | Y |  |
| `file_sha256` | 받은 파일의 SHA-256 | text | Y |  |
| `fetched_at` | 받은 시각 (KIS 응답, KRX 엑셀은 비움) | timestamp with time zone |  |  |
| `reported_count` | ETF 기본의 구성종목 수 (KIS가 알려 준 값, KRX는 엑셀 줄 수) | integer |  |  |
| `nav` | NAV (KIS 응답, KRX 엑셀은 비움) | numeric |  |  |
| `cu_units` | CU 단위 증권 수 (KIS 응답, KRX 엑셀은 비움) | numeric |  |  |
| `loaded_by` | 적재한 사람 (PC 로그인) | text | Y |  |
| `loaded_at` | 적재 시각 | timestamp with time zone | Y |  |

### etf_pdf_items — ETF 구성종목 줄 (적재마다, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK, FK → etf_pdf_loads.load_id |
| `line_no` | 줄 번호 (비중 큰 순) | integer | Y | PK |
| `comp_code` | 구성종목 코드 (현금·기타는 비움) | text |  |  |
| `comp_name` | 구성종목명 | text | Y |  |
| `shares` | CU당 수량 (KRX 엑셀, KIS는 비움) | numeric |  |  |
| `value` | CU당 평가금액 (원) | numeric |  |  |
| `weight` | 비중 (%) | numeric |  |  |
| `is_other` | 기타 묶음 여부 (KIS 상위 30 밖의 남은 비중 한 줄) | boolean | Y |  |

### institutions — 기관 (ID는 기관 구분 앞 글자 + 상세 분류 글자 + 순번 5자리, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `inst_id` | 기관 ID | text | Y | PK |
| `inst_type` | 기관 구분 | text | Y |  |
| `inst_class` | 기관 상세 분류 (ID 앞 두 글자) | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### term_products — 단기금융 상품 (RP·발행어음·MMF·CP, 상품 ID는 M + 순번 4자리, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `product_id` | 상품 ID | text | Y | PK |
| `asset_type` | 상품 유형 (RP·발행어음·MMF·CP·전단채·CD) | text | Y | FK → asset_types.asset_type |
| `name` | 상품명 | text | Y |  |
| `inst_id` | 발행·판매 기관 ID | text |  | FK → institutions.inst_id |
| `created_by` | 등록자 | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### term_position_ledger — 단기금융 보유 원장 (단기금융 이벤트마다 계약별 한 줄, 합계가 보유) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |
| `date` | 일자 | date | Y |  |
| `holding_id` | 계약번호 | text | Y |  |
| `kind` | 변동 유형 (공통코드 TERM_MOVE_KIND) | text | Y |  |
| `principal_delta` | 원금 증감 | bigint | Y |  |
| `accrued_delta` | 미수수익 증감 | bigint | Y |  |
| `interest` | 이자수익 | bigint | Y |  |
| `tax` | 원천징수세액 | bigint | Y |  |
| `units_delta` | 좌수 증감 | bigint | Y |  |
| `valuation_delta` | 평가조정 증감 | bigint | Y |  |

### asset_recons — 증권사 자산현황 맞춰 보기 (회차마다 자산 묶음별 한 줄, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `base_date` | 기준일 | date | Y |  |
| `round_no` | 회차 | integer | Y |  |
| `source` | 출처 | text | Y |  |
| `group_code` | 자산 묶음 | text | Y |  |
| `broker_amount` | 증권사 금액 | bigint | Y |  |
| `ledger_amount` | 원장 금액 | bigint |  |  |
| `created_by` | 입력자 | text | Y |  |
| `created_at` | 입력 시각 | timestamp with time zone | Y |  |

### institution_profiles — 기관 정보 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `name` | 기관명 | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### institution_roles — 기관 역할 이력 (역할마다 켬·끔을 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `role` | 역할 | text | Y |  |
| `active` | 사용 여부 | boolean | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### institution_loads — 기관 외부 적재 (받은 파일 하나에 한 행) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK |
| `source` | 출처 | text | Y |  |
| `as_of` | 기준일 | date | Y |  |
| `fetched_at` | 받은 시각 | timestamp with time zone | Y |  |
| `sha256` | 받은 파일 SHA-256 | text | Y |  |
| `file_rows` | 파일 행 수 | integer | Y |  |
| `created_at` | 차이 저장 시각 | timestamp with time zone | Y |  |

### institution_load_items — 기관 적재 차이 (적용하면 이렇게 들어가요) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK, FK → institution_loads.load_id |
| `item_no` | 줄 번호 | integer | Y | PK |
| `kind` | 차이 구분 | text | Y |  |
| `inst_id` | 기관 ID (신규는 적용 때 정해요) | text |  | FK → institutions.inst_id |
| `subject` | 대상 | text | Y |  |
| `field` | 항목 | text | Y |  |
| `before` | 지금 값 | text |  |  |
| `after` | 받은 값 | text |  |  |
| `note` | 판단 | text |  |  |
| `payload` | 적용할 내용 | jsonb | Y |  |

### institution_load_ends — 기관 적재 끝 (적용 또는 버림, 적재마다 한 번) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint | Y | PK, FK → institution_loads.load_id |
| `outcome` | 결과 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `ended_by` | 처리한 사람 | text | Y |  |
| `ended_at` | 처리 시각 | timestamp with time zone | Y |  |

### institution_ids — 기관 식별자 이력 (종류마다 마지막 행이 그날의 값) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `scheme` | 식별자 종류 | text | Y |  |
| `value` | 식별자 값 | text | Y |  |
| `source` | 출처 | text | Y |  |
| `load_id` | 적재 번호 (외부 적재로 들어온 값) | bigint |  | FK → institution_loads.load_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### institution_listings — 기관 상장 이력 (시장·거래코드·이벤트, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `market` | 상장 시장 | text | Y |  |
| `stock_code` | 거래코드 (종목코드) | text | Y |  |
| `event` | 상장 이벤트 (상장·시장 이전·상장 폐지) | text | Y |  |
| `source` | 출처 | text | Y |  |
| `load_id` | 외부 적재 번호 | bigint |  | FK → institution_loads.load_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### institution_industries — 기관 업종 이력 (한국표준산업분류, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `ksic_code` | 업종 코드 (KSIC) | text | Y |  |
| `industry_name` | 업종명 (DART 기업개황은 코드만) | text |  |  |
| `business_type` | 업태 (사업자등록증, 선택) | text |  |  |
| `source` | 출처 | text | Y |  |
| `load_id` | 외부 적재 번호 | bigint |  | FK → institution_loads.load_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### instrument_issuers — 종목 발행사 이력 (ETF는 운용사) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `symbol` | 종목코드 | text | Y | FK → instruments.symbol |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_institutions — 법인과 기관의 연결 이력 (우리 법인도 기관 하나) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `inst_id` | 기관 ID | text | Y | FK → institutions.inst_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### oms_orders — 주문 의도 (증권사 전송 전 기록) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `client_id` | 내부 주문번호 | text | Y | PK |
| `trade_date` | 주문일 | date | Y |  |
| `symbol` | 종목코드 | text | Y | FK → instruments.symbol |
| `side` | 매매구분 (BUY / SELL) | text | Y |  |
| `qty` | 주문수량 | bigint | Y |  |
| `limit_price` | 지정가 (없으면 시장가) | bigint |  |  |
| `created_at` | 생성 시각 | timestamp with time zone | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |

### oms_order_acks — 주문 접수 결과 (증권사 응답) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `client_id` | 내부 주문번호 | text | Y | PK, FK → oms_orders.client_id |
| `outcome` | 결과 (ACCEPTED 접수 / REJECTED 거부) | text | Y |  |
| `order_no` | 증권사 주문번호 (영업일마다 다시 시작될 수 있음) | text |  |  |
| `org_no` | 주문조직번호 (취소 시 필요) | text |  |  |
| `detail` | 거부 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### broker_snapshots — 증권사 응답 원본 (대사 실행, 체결통보, 원장 시작) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `snapshot_id` | 스냅샷 번호 | bigint | Y | PK |
| `date` | 기준일 | date | Y |  |
| `kind` | 유형 (OPENING_BALANCE / DAILY_RECON / INTRADAY_RECON / FILL_NOTICE) | text | Y |  |
| `payload` | 응답 원본 | jsonb | Y |  |
| `taken_at` | 수신 시각 | timestamp with time zone | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |

### recon_results — 대사 결과 (판단은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `run_id` | 대사 실행 스냅샷 번호 | bigint | Y | FK → broker_snapshots.snapshot_id |
| `date` | 기준일 | date | Y |  |
| `item` | 대사 항목 | text | Y |  |
| `key` | 항목 키 (종목코드 등) | text | Y |  |
| `internal_value` | 내부(원장) 값 | bigint | Y |  |
| `broker_value` | 증권사 값 | bigint | Y |  |
| `diff` | 차이 (절대값) | bigint | Y |  |
| `status` | 상태 (MATCH 일치 / BREAK 불일치 / RESOLVED 해결) | text | Y |  |
| `cause_code` | 원인 코드 | text |  |  |
| `note` | 판단 메모 | text |  |  |
| `supersedes_id` | 해결 대상 행 번호 | bigint |  | FK → recon_results.id |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → broker_snapshots.account_id |

### app_users — 사용자 (주문을 쓰고 승인하는 사람, 추가만 가능) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `user_id` | 사용자 ID (지금은 PC 로그인 이름) | text | Y | PK |
| `name` | 이름 | text | Y |  |
| `created_by` | 등록한 사람 | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### user_rights — 결재 권한 이력 (부여·회수마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `right_row_id` | 권한 행 번호 | bigint | Y | PK |
| `user_id` | 사용자 ID | text | Y | FK → app_users.user_id |
| `account_id` | 계좌 ID (비어 있으면 모든 계좌) | text |  | FK → trading_accounts.account_id |
| `right_code` | 권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영 / SYS_ADMIN 시스템 관리 / DEV_REQUEST 개발 요청 / DEV_IT 개발 담당 / DEV_RELEASE 배포 승인) | text | Y |  |
| `granted` | 부여 여부 (거짓이면 회수 행) | boolean | Y |  |
| `max_order_value` | 1건 승인 한도 (원, 비어 있으면 한도 없음) | bigint |  |  |
| `self_approve` | 셀프 승인 허용 (자기가 쓴 요청을 승인할 수 있음) | boolean | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `granted_by` | 부여·회수한 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### app_user_profiles — 사용자 정보 이력 (이름·부서·상태, 적용시작일, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `user_id` | 사용자 ID | text | Y | FK → app_users.user_id |
| `name` | 이름 | text | Y |  |
| `dept` | 부서 | text |  |  |
| `status` | 상태 (ACTIVE 사용 / LOCKED 정지 / RETIRED 퇴사) | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `changed_by` | 바꾼 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### screen_roles — 권한 그룹 (화면 권한을 묶어 사용자에게 주는 단위, ID P + 2자리, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `role_id` | 권한 그룹 ID | text | Y | PK |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 만든 시각 | timestamp with time zone | Y |  |

### screen_role_versions — 권한 그룹 이력 (이름·설명·사용 여부, 바꿀 때마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `role_id` | 권한 그룹 ID | text | Y | FK → screen_roles.role_id |
| `name` | 권한 그룹명 | text | Y |  |
| `description` | 설명 | text |  |  |
| `in_use` | 사용 여부 | boolean | Y |  |
| `changed_by` | 바꾼 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### role_screens — 그룹별 화면 권한 이력 (그룹 × 대표 화면마다 마지막 행이 지금 권한, 딸린 화면은 대표 화면을 따름, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `role_id` | 권한 그룹 ID | text | Y | FK → screen_roles.role_id |
| `screen_id` | 화면번호 | text | Y |  |
| `access` | 화면 권한 (NONE 권한 없음 / READ 조회 / WRITE 조회·처리) | text | Y |  |
| `changed_by` | 바꾼 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### user_roles — 사용자 그룹 배정 이력 (배정·해제마다 한 행, 한 행이라도 있으면 화면 권한을 검사, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `user_id` | 사용자 ID | text | Y | FK → app_users.user_id |
| `role_id` | 권한 그룹 ID | text | Y | FK → screen_roles.role_id |
| `granted` | 배정 여부 (거짓이면 해제 행) | boolean | Y |  |
| `changed_by` | 바꾼 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### app_user_credentials — 비밀번호 이력 (사용자마다 마지막 행이 지금 비밀번호, 원문 없이 해시만, 한 행이라도 있으면 화면이 로그인을 요구, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `user_id` | 사용자 ID | text | Y | FK → app_users.user_id |
| `pw_hash` | 비밀번호 해시 (scrypt, 원문은 저장하지 않음) | text | Y |  |
| `must_change` | 변경 필요 여부 (관리자가 정한 비밀번호는 첫 로그인 때 바꿈) | boolean | Y |  |
| `changed_by` | 정한 사람 | text | Y |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### login_events — 로그인 기록 (성공·실패·로그아웃·잠금 해제, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `row_id` | 행 번호 | bigint | Y | PK |
| `user_id` | 사용자 ID (실패는 입력한 그대로) | text | Y |  |
| `kind` | 기록 종류 (LOGIN_OK 로그인 / LOGIN_FAIL 실패 / LOGOUT 로그아웃 / UNLOCK 잠금 해제) | text | Y |  |
| `detail` | 내용 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### limit_kinds — 투자 지침 한도 종류 (사용자가 만들고 이름·위반 기준·사용·순서를 고침, 삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `kind_code` | 한도 종류 코드 | text | Y | PK |
| `name` | 한도 종류 이름 | text | Y |  |
| `measure` | 계산 방식 (프로그램의 계산과 짝, 바꾸지 않음) | text | Y |  |
| `breach_value` | 위반 기준 (법규·거래소·내규의 선, 한도와 같은 단위, 비우면 없음) | numeric(18,2) |  |  |
| `breach_basis` | 위반 기준 근거 | text |  |  |
| `in_use` | 사용 여부 (끄면 지침에 넣은 값도 검증에서 빠짐) | boolean | Y |  |
| `sort_order` | 순서 | integer | Y |  |
| `description` | 설명 | text | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |
| `updated_at` | 마지막 변경 시각 | timestamp with time zone | Y |  |

### investment_guides — 투자 지침 (한도 묶음, 지우지 않음) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `guide_id` | 지침 ID | text | Y | PK |
| `name` | 지침 이름 | text | Y |  |
| `description` | 설명 | text |  |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### guide_limits — 투자 지침 한도 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `guide_id` | 지침 ID | text | Y | FK → investment_guides.guide_id |
| `limit_kind` | 한도 종류 코드 | text | Y | FK → limit_kinds.kind_code |
| `limit_value` | 한도 (종류의 계산 방식 단위: 비율은 %, 금액은 원, 주의 종목은 1=켬, 비우면 한도 없음) | numeric(18,2) |  |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### account_guides — 계좌 지침 매핑 이력 (변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `guide_id` | 지침 ID (G00은 지침 없음) | text | Y | FK → investment_guides.guide_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### order_requests — 주문 요청 (결재 한 건: 단건은 종목 한 줄, 바스켓은 여러 줄, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 (요청 키, 이날 장중에만 나가고 장 마감에 만료) | date | Y | PK |
| `request_no` | 요청 번호 (주문일마다 1부터, 계좌와 무관) | integer | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `order_type` | 주문 유형 (SINGLE 단건 / BASKET 바스켓) | text | Y |  |
| `created_by` | 작성자 | text | Y | FK → app_users.user_id |
| `created_at` | 작성 시각 | timestamp with time zone | Y |  |

### order_request_lines — 주문 요청 줄 (요청의 종목 줄, 결재 요청 뒤에는 더하지 못함, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → order_requests.request_no |
| `line_no` | 줄 번호 (보내는 순서) | integer | Y | PK |
| `symbol` | 종목코드 | text | Y | FK → instruments.symbol |
| `side` | 매매 구분 | text | Y |  |
| `qty` | 수량 | bigint | Y |  |
| `limit_price` | 지정가 (비어 있으면 시장가) | bigint |  |  |

### order_approvals — 결재 이력 (요청 단위: 요청·승인·반려·취소·만료마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `trade_date` | 주문일 | date | Y | FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | FK → order_requests.request_no |
| `action` | 결재 행위 (REQUEST 요청 / APPROVE 승인 / REJECT 반려 / CANCEL 취소 / EXPIRE 만료) | text | Y |  |
| `actor` | 처리한 사람 (만료는 비어 있음: run이 처리) | text |  | FK → app_users.user_id |
| `self_approved` | 셀프 승인 (작성자가 승인, DB가 채움) | boolean | Y |  |
| `reason` | 사유 (반려는 필수) | text |  |  |
| `set_check` | 그때의 묶음 검증 결과 (R-98) | jsonb | Y |  |
| `at` | 처리 시각 | timestamp with time zone | Y |  |

### order_sends — 전송 이력 (줄 단위: 승인된 요청의 줄마다 한 번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 전송 이력 번호 | bigint | Y | PK |
| `trade_date` | 주문일 | date | Y | FK → order_request_lines.trade_date |
| `request_no` | 요청 번호 | integer | Y | FK → order_request_lines.request_no |
| `line_no` | 줄 번호 | integer | Y | FK → order_request_lines.line_no |
| `outcome` | 전송 결과 (SENT 전송 / FAILED 전송 실패) | text | Y |  |
| `client_id` | 주문 ID (전송한 주문) | text |  | UK, FK → oms_orders.client_id |
| `reason` | 사유 (전송 실패는 필수) | text |  |  |
| `set_check` | 보내기 직전 묶음 검증 결과 (R-98) | jsonb | Y |  |
| `at` | 처리 시각 | timestamp with time zone | Y |  |

### account_allocation_history — 계좌 배분 여부 이력 (Y면 장부를 더하고 비율표를 둠, 행이 없으면 N, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 순번 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `uses_books` | 장부 배분 여부 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `actor` | 바꾼 사람 | text | Y |  |
| `at` | 기록 시각 | timestamp with time zone | Y |  |

### ledger_books — 배분 장부 (법인 × 보유 목적 × 자금 출처·사업부, 그 법인 계좌 하나에 매핑해 거래, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `book_id` | 장부 ID (B와 숫자 4자리) | text | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `account_id` | 처음 매핑한 계좌 ID (기본 장부는 그 계좌의 것, 지금 매핑은 ledger_books_v) | text |  | FK → trading_accounts.account_id |
| `purpose` | 보유 목적 (FVPL 당기손익 / FVOCI 기타포괄손익, 정한 뒤 바꾸지 못함) | text | Y |  |
| `fund_source` | 자금 출처·사업부 (공통코드 FUND_SOURCE, 기본 GENERAL) | text | Y |  |
| `name` | 장부명 | text | Y |  |
| `is_default` | 기본 장부 여부 (계좌·법인마다 하나, 장부 배분 없는 줄의 몫) | boolean | Y |  |
| `opened_on` | 개설일 | date | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### valuation_prices — 평가가격 원장 (받은 가격마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `price_id` | 가격 번호 | bigint | Y | PK |
| `base_date` | 기준일 | date | Y |  |
| `symbol` | 종목번호 | text | Y | FK → instruments.symbol |
| `price` | 가격 (채권: 액면 10,000원당 원, 경과이자 포함) | numeric(12,4) | Y |  |
| `price_type` | 가격 유형 (공통코드 PRICE_TYPE) | text | Y |  |
| `source` | 출처 (공통코드 PRICE_SOURCE) | text | Y |  |
| `fv_level` | 공정가치 서열 (1 시장 가격 / 2 관측 가능한 투입변수 / 3 관측 불가) | smallint | Y |  |
| `note` | 비고 (이월·정정 사유 등) | text |  |  |
| `received_by` | 받은 사람 (자동 수신은 프로그램 이름) | text | Y |  |
| `received_at` | 받은 시각 | timestamp with time zone | Y |  |

### valuation_price_decisions — 평가가격 판정 (가격마다 한 번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `price_id` | 가격 번호 | bigint | Y | PK, FK → valuation_prices.price_id |
| `decision` | 판정 (공통코드 PRICE_DECISION) | text | Y |  |
| `auto` | 자동 채택 (검증을 통과해 받을 때 채택) | boolean | Y |  |
| `decided_by` | 판정한 사람 | text | Y |  |
| `reason` | 사유 (사람의 판정은 필수) | text |  |  |
| `decided_at` | 판정 시각 | timestamp with time zone | Y |  |

### bond_order_requests — 채권 주문 결재 요청 (요청 한 건 = 채권 주문 한 건) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK |
| `request_no` | 요청 번호 (주문일마다 1부터, 주식 요청 번호와 따로 셈) | integer | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `symbol` | 종목번호 | text | Y | FK → instruments.symbol |
| `side` | 매매구분 (공통코드 ORDER_SIDE) | text | Y |  |
| `face` | 주문 액면 (1,000원 단위) | bigint | Y |  |
| `limit_price` | 지정가 (액면 10,000원당 원, 경과이자 포함) | numeric(9,2) | Y |  |
| `book_id` | 받을 장부 (비우면 기본 장부) | text |  | FK → ledger_books.book_id |
| `created_by` | 작성자 | text | Y | FK → app_users.user_id |
| `created_at` | 작성 시각 | timestamp with time zone | Y |  |

### bond_order_approvals — 채권 주문 결재 이력 (요청·승인·반려·취소·만료마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `trade_date` | 주문일 | date | Y | FK → bond_order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | FK → bond_order_requests.request_no |
| `action` | 결재 행위 (공통코드 APPROVAL_ACTION) | text | Y |  |
| `actor` | 처리한 사람 (만료는 비어 있음) | text |  | FK → app_users.user_id |
| `self_approved` | 셀프 승인 (작성자가 승인, DB가 채움) | boolean | Y |  |
| `reason` | 사유 (반려는 필수) | text |  |  |
| `at` | 처리 시각 | timestamp with time zone | Y |  |

### bond_order_send_fails — 채권 주문 전송 실패 (승인된 요청이 보내기 직전 확인에서 걸림) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → bond_order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → bond_order_requests.request_no |
| `reason` | 사유 | text | Y |  |
| `at` | 기록 시각 | timestamp with time zone | Y |  |

### bond_orders — 채권 주문 의도 (증권사 전송 전 기록) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `client_id` | 내부 주문번호 (B + 매매일 + 순번) | text | Y | PK |
| `trade_date` | 매매일 | date | Y |  |
| `symbol` | 종목번호 | text | Y | FK → instruments.symbol |
| `side` | 매매구분 (공통코드 ORDER_SIDE) | text | Y |  |
| `face` | 주문 액면 (1,000원 단위) | bigint | Y |  |
| `limit_price` | 지정가 (액면 10,000원당 원, 경과이자 포함) | numeric(9,2) | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `book_id` | 받을 장부 (비우면 기본 장부, 보유 목적이 회계처리를 정함) | text |  | FK → ledger_books.book_id |
| `request_date` | 이 주문을 낸 결재 요청의 주문일 (요청 없이 나간 주문은 비어 있음) | date |  | FK → bond_order_requests.trade_date |
| `request_no` | 이 주문을 낸 결재 요청의 번호 | integer |  | FK → bond_order_requests.request_no |

### bond_order_acks — 채권 주문 접수 결과 (증권사 응답) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `client_id` | 내부 주문번호 | text | Y | PK, FK → bond_orders.client_id |
| `outcome` | 결과 (공통코드 ORDER_ACK) | text | Y |  |
| `order_no` | 증권사 주문번호 | text |  |  |
| `org_no` | 주문조직번호 (취소 시 필요) | text |  |  |
| `detail` | 거부 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### bond_order_cancels — 채권 주문 취소 (미체결 잔량) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `client_id` | 내부 주문번호 | text | Y | PK, FK → bond_orders.client_id |
| `canceled_face` | 취소한 액면 | bigint | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### account_company_history — 계좌 법인 매핑 이력 (마지막 행이 지금 법인, 거래 전까지만 바뀜, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 순번 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `company_id` | 법인 ID (비면 법인에서 뺌) | text |  | FK → companies.company_id |
| `reason` | 사유 | text |  |  |
| `actor` | 한 사람 | text | Y |  |
| `at` | 기록 시각 | timestamp with time zone | Y |  |

### account_book_maps — 장부 계좌 매핑 이력 (장부마다 마지막 행이 지금 상태, 한 번에 계좌 하나, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 순번 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `book_id` | 장부 ID | text | Y | FK → ledger_books.book_id |
| `mapped` | 매핑 여부 (거짓이면 매핑 해제) | boolean | Y |  |
| `reason` | 사유 | text |  |  |
| `actor` | 한 사람 | text | Y |  |
| `at` | 기록 시각 | timestamp with time zone | Y |  |

### allocation_ratios — 배분 비율표 (계좌마다 여러 개, 장부를 정하지 않은 매수 줄을 기본 비율표로 나눔, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `ratio_id` | 비율표 ID (P와 숫자 4자리) | text | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `name` | 비율표명 | text | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### allocation_ratio_books — 배분 비율표의 장부별 비율 (합계 100%, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `ratio_id` | 비율표 ID | text | Y | PK, FK → allocation_ratios.ratio_id |
| `book_id` | 장부 ID | text | Y | PK, FK → ledger_books.book_id |
| `pct` | 비율 (%) | numeric(5,2) | Y |  |

### allocation_ratio_events — 배분 비율표 이력 (기본으로 정함·기본 없앰·사용 중지, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 순번 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `ratio_id` | 비율표 ID (기본 없앰이면 비움) | text |  | FK → allocation_ratios.ratio_id |
| `event` | 비율표 이벤트 (DEFAULT 기본으로 / NO_DEFAULT 기본 없앰 / STOP 사용 중지) | text | Y |  |
| `actor` | 한 사람 | text | Y |  |
| `at` | 기록 시각 | timestamp with time zone | Y |  |

### instrument_asset_classes — 종목별 자산군 이력 (적용 시작일, 정하지 않은 주권은 국내주식, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 순번 | bigint | Y | PK |
| `symbol` | 종목코드 | text | Y |  |
| `class_code` | 자산군 (공통코드 ASSET_CLASS) | text | Y |  |
| `subclass_code` | 상세분류 (공통코드 ASSET_SUBCLASS, 자산군 코드로 시작) | text |  |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### allocation_target_sets — 목표 자산배분 (투자 지침마다 적용 시작일이 있는 한 벌, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `set_id` | 목표 번호 | bigint | Y | PK |
| `guide_id` | 지침 ID | text | Y | FK → investment_guides.guide_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### allocation_targets — 자산군별 목표 (목표·하한·상한 %, 목표 합계 100, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `set_id` | 목표 번호 | bigint | Y | PK, FK → allocation_target_sets.set_id |
| `class_code` | 자산군 | text | Y | PK |
| `target_pct` | 목표 (%) | numeric(5,2) | Y |  |
| `lower_pct` | 하한 (%) | numeric(5,2) | Y |  |
| `upper_pct` | 상한 (%) | numeric(5,2) | Y |  |
| `over_buy` | 상한 초과 매수 (NONE 그대로 / WARN 경고 / BLOCK 막음) | text | Y |  |
| `rep_symbol` | 대표 종목 (리밸런싱 주문안에 쓰는 종목) | text |  |  |

### order_request_allocations — 장부 배분 (요청 줄마다 장부별 수량, 결재 요청 뒤에는 더하지 못함, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → order_request_lines.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → order_request_lines.request_no |
| `line_no` | 줄 번호 | integer | Y | PK, FK → order_request_lines.line_no |
| `book_id` | 장부 ID | text | Y | PK, FK → ledger_books.book_id |
| `qty` | 배분 수량 | bigint | Y |  |
| `ratio_id` | 근거 비율표 ID (비율표로 나눈 줄이면) | text |  | FK → allocation_ratios.ratio_id |

### execution_allocations — 체결 배분 (체결마다 장부별 수량·수수료·세금, 원장이 체결을 기록할 때 함께, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `account_id` | 계좌 ID | text | Y | PK, FK → ledger_events.account_id |
| `exec_id` | 체결 ID | text | Y | PK |
| `book_id` | 장부 ID | text | Y | PK, FK → ledger_books.book_id |
| `qty` | 배분 수량 | bigint | Y |  |
| `commission` | 배분 수수료 | bigint | Y |  |
| `taxes` | 배분 세금 (거래세·농특세) | bigint | Y |  |
| `trade_date` | 요청 주문일 (요청 없이 낸 주문은 비움) | date |  | FK → order_request_lines.trade_date |
| `request_no` | 요청 번호 | integer |  | FK → order_request_lines.request_no |
| `line_no` | 줄 번호 | integer |  | FK → order_request_lines.line_no |
| `assigned_by` | 장부를 지정한 사람 (미배분 체결을 지정했을 때만, 자동 배분은 비움) | text |  |  |
| `assign_reason` | 지정 사유 | text |  |  |

### cash_allocations — 입출금 장부 지정 (입금·출금·대체·조정 이벤트마다 어느 장부의 돈인지, 원장이 기록할 때 함께, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `event_seq` | 원장 이벤트 순번 | bigint | Y | PK, FK → ledger_events.seq |
| `account_id` | 계좌 ID | text | Y | FK → ledger_events.account_id |
| `book_id` | 장부 ID | text | Y | FK → ledger_books.book_id |
| `amount` | 예수금 증감 (들어오면 +, 나가면 −, 세금 뗀 뒤) | bigint | Y |  |
| `chosen` | 장부를 사람이 골랐는지 (false = 기본 장부나 조정의 장부로 자동) | boolean | Y |  |
| `recorded_at` | 기록 시각 | timestamp with time zone | Y |  |

### book_cash_move_requests — 장부 간 자금 대체 요청 (같은 계좌의 장부 사이에 예치금을 옮기자는 요청, 승인돼야 원장에 기록, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `move_date` | 대체일 | date | Y | PK |
| `move_no` | 대체 요청 번호 (대체일마다 1부터) | integer | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `from_book` | 보내는 장부 | text | Y | FK → ledger_books.book_id |
| `to_book` | 받는 장부 | text | Y | FK → ledger_books.book_id |
| `amount` | 금액 | bigint | Y |  |
| `memo` | 적요 | text | Y |  |
| `requested_by` | 요청한 사람 | text | Y |  |
| `requested_at` | 요청 시각 | timestamp with time zone | Y |  |

### book_cash_move_decisions — 장부 간 자금 대체 결정 (승인은 요청한 사람이 아닌 승인 권한자, 요청마다 한 번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `move_date` | 대체일 | date | Y | PK, FK → book_cash_move_requests.move_date |
| `move_no` | 대체 요청 번호 | integer | Y | PK, FK → book_cash_move_requests.move_no |
| `decision` | 결정 (승인·반려) | text | Y |  |
| `decided_by` | 결정한 사람 | text | Y |  |
| `reason` | 결정 사유 (반려는 필수) | text |  |  |
| `move_id` | 원장 대체 번호 (승인하면 기록한 BookCashMoveEvent) | bigint |  | UK |
| `decided_at` | 결정 시각 | timestamp with time zone | Y |  |

### group_orders — 그룹 공동 매수 (한 바스켓을 그룹 법인 계좌로 주문 전에 나눔, 계좌마다 바스켓 요청, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `group_date` | 그룹 주문일 | date | Y | PK |
| `group_no` | 그룹 주문 번호 (그룹 주문일마다 1부터) | integer | Y | PK |
| `side` | 매매구분 | text | Y |  |
| `total_amount` | 총 주문금액 | bigint | Y |  |
| `created_by` | 작성자 | text | Y | FK → app_users.user_id |
| `created_at` | 작성 시각 | timestamp with time zone | Y |  |

### group_order_requests — 그룹 주문의 계좌별 요청 (계좌마다 바스켓 요청 한 건, 모두 승인돼야 보냄, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → order_requests.request_no |
| `group_date` | 그룹 주문일 | date | Y | FK → group_orders.group_date |
| `group_no` | 그룹 주문 번호 | integer | Y | FK → group_orders.group_no |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `amount` | 계좌 금액 | bigint | Y |  |

### unallocated_executions — 미배분 체결 (배분 계좌에서 결재 요청 없이 낸 주문의 체결, 승인 권한자가 장부를 지정할 때까지 마감이 막힘, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `event_seq` | 원장 이벤트 순번 | bigint | Y | FK → ledger_events.seq |
| `account_id` | 계좌 ID | text | Y | PK, FK → ledger_events.account_id |
| `exec_id` | 체결 ID | text | Y | PK |
| `trade_date` | 체결일 | date | Y |  |
| `symbol` | 종목코드 | text | Y |  |
| `side` | 매매구분 | text | Y |  |
| `qty` | 체결 수량 | bigint | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### allocation_fixes — 배분 정정 요청 (체결의 장부 몫을 다른 장부로 옮김, 마감 전에만, FVOCI로는 못 옮김, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `fix_date` | 요청일 | date | Y | PK |
| `fix_no` | 정정 번호 (요청일마다 1부터) | integer | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `exec_id` | 체결 ID | text | Y |  |
| `trade_date` | 체결일 | date | Y |  |
| `from_book` | 빼는 장부 | text | Y | FK → ledger_books.book_id |
| `to_book` | 받는 장부 | text | Y | FK → ledger_books.book_id |
| `qty` | 옮기는 수량 | bigint | Y |  |
| `reason` | 정정 사유 | text | Y |  |
| `requested_by` | 요청한 사람 | text | Y |  |
| `requested_at` | 요청 시각 | timestamp with time zone | Y |  |

### allocation_fix_decisions — 배분 정정 결정 (승인은 요청한 사람이 아닌 승인 권한자, 정정마다 한 번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `fix_date` | 요청일 | date | Y | PK, FK → allocation_fixes.fix_date |
| `fix_no` | 정정 번호 | integer | Y | PK, FK → allocation_fixes.fix_no |
| `decision` | 결정 (승인·반려) | text | Y |  |
| `decided_by` | 결정한 사람 | text | Y |  |
| `reason` | 결정 사유 (반려는 필수) | text |  |  |
| `decided_at` | 결정 시각 | timestamp with time zone | Y |  |

### book_guides — 장부 지침 매핑 이력 (장부 예산, 변경은 새 행으로 추가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `book_id` | 장부 ID | text | Y | FK → ledger_books.book_id |
| `guide_id` | 지침 ID (G00은 장부 한도 없음) | text | Y | FK → investment_guides.guide_id |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### book_journal_entries — 장부 전표 (일 마감 때 확정 저장한 장부별 분개, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text | Y | PK, FK → trading_accounts.account_id |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | PK, FK → ledger_events.seq |
| `entry_no` | 전표 차례 (그 이벤트가 만든 장부 전표 중 몇 번째, 1부터) | integer | Y | PK |
| `book_id` | 장부 ID | text | Y | FK → ledger_books.book_id |
| `entry_date` | 회계일 | date | Y |  |
| `kind` | 전표 유형 | text | Y |  |
| `source_id` | 원천 참조 (체결번호 등) | text | Y |  |
| `symbol` | 종목코드 (종목과 무관한 전표는 빈 값) | text | Y |  |
| `reverses_seq` | 되돌리는 전표의 이벤트 순번 (평가 환입) | bigint |  | FK → book_journal_entries.event_seq |
| `reverses_no` | 되돌리는 전표의 차례 | integer |  | FK → book_journal_entries.entry_no |
| `closed_on` | 확정한 마감일 (이 전표를 저장한 일 마감) | date | Y |  |
| `recorded_at` | 기록 시각 | timestamp with time zone | Y |  |

### book_journal_lines — 장부 전표 명세 (차변·대변 라인, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text | Y | PK, FK → book_journal_entries.account_id |
| `event_seq` | 원장 이벤트 순번 | bigint | Y | PK, FK → book_journal_entries.event_seq |
| `entry_no` | 전표 차례 | integer | Y | PK, FK → book_journal_entries.entry_no |
| `line_no` | 라인 번호 | integer | Y | PK |
| `account_code` | 계정코드 | text | Y | FK → accounts_chart.code |
| `debit` | 차변 금액 | bigint | Y |  |
| `credit` | 대변 금액 | bigint | Y |  |

### erp_exports — ERP 전송 이력 (erp export가 만든 파일마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `export_id` | 내보내기 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID (비어 있으면 모든 계좌) | text |  | FK → trading_accounts.account_id |
| `date_from` | 시작일 | date | Y |  |
| `date_to` | 종료일 | date | Y |  |
| `unit` | 전표 단위 (ENTRY 건별 / DAY 일별 합계) | text | Y |  |
| `company_code` | 회사코드 (계좌 법인의 ERP 회사코드, 없으면 매핑 파일의 값, 법인이 여럿이면 쉼표로) | text | Y |  |
| `document_type` | 전표유형 (매핑 파일, 없으면 빈 값) | text | Y |  |
| `mapping_sha256` | 매핑 파일 해시 (SHA-256, 비어 있으면 MiniSTP 계정 그대로) | text |  |  |
| `documents` | 전표 수 | integer | Y |  |
| `lines` | 줄 수 | integer | Y |  |
| `debit_total` | 차변 합계 | bigint | Y |  |
| `credit_total` | 대변 합계 | bigint | Y |  |
| `file_name` | 파일 이름 | text | Y |  |
| `file_sha256` | 파일 해시 (SHA-256, 통제 파일에도 적음) | text | Y |  |
| `created_by` | 내보낸 사람 (PC 로그인 이름) | text | Y |  |
| `created_at` | 내보낸 시각 | timestamp with time zone | Y |  |

### erp_export_docs — ERP 전송 전표 (내보내기에 든 증빙번호마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `export_id` | 내보내기 번호 | bigint | Y | PK, FK → erp_exports.export_id |
| `doc_no` | 증빙번호 | text | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `doc_date` | 전표일자 | date | Y |  |

### erp_export_voids — ERP 전송 무효 (ERP가 받지 않은 내보내기, 그 전표는 다시 낼 수 있음, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `export_id` | 내보내기 번호 | bigint | Y | PK, FK → erp_exports.export_id |
| `reason` | 사유 | text | Y |  |
| `voided_by` | 처리자 (PC 로그인 이름) | text | Y |  |
| `voided_at` | 처리 시각 | timestamp with time zone | Y |  |

### close_steps — 마감 점검 단계 기준 (단계마다 한 행, 이름·순서·사용·필수·화면·자산 유형을 고침, 삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `step_code` | 단계 코드 (프로그램의 점검 로직과 짝) | text | Y | PK |
| `name` | 단계 이름 | text | Y |  |
| `sort_order` | 순서 | integer | Y |  |
| `in_use` | 사용 여부 (끄면 점검에서 빠짐) | boolean | Y |  |
| `required` | 필수 여부 (선택 단계는 상태만 보이고 그날의 점검 완료를 막지 않음) | boolean | Y |  |
| `screen` | 상세 화면 | text |  |  |
| `asset_type` | 적용 자산 유형 (비어 있으면 모든 계좌, 있으면 그 자산을 거래·보유한 계좌에만) | text |  |  |
| `description` | 설명 | text | Y |  |
| `updated_at` | 마지막 변경 시각 | timestamp with time zone | Y |  |

### close_checks — 마감 점검 결과 (점검할 때마다 계좌·영업일마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `check_id` | 점검 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `check_date` | 영업일 | date | Y |  |
| `day_state` | 그날 상태 (DONE 점검 완료 / OPEN 진행 중 / ATTENTION 확인 필요) | text | Y |  |
| `done` | 끝난 필수 단계 수 | integer | Y |  |
| `steps` | 필수 단계 수 | integer | Y |  |
| `command` | 점검한 명령 (daily, close, close-check) | text | Y |  |
| `checked_by` | 점검한 사람 (PC 로그인 이름) | text | Y |  |
| `checked_at` | 점검 시각 | timestamp with time zone | Y |  |

### close_check_steps — 마감 점검 단계 결과 (점검 한 번의 단계마다 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `check_id` | 점검 번호 | bigint | Y | PK, FK → close_checks.check_id |
| `step_no` | 순서 | integer | Y | PK |
| `step_code` | 단계 코드 | text | Y | FK → close_steps.step_code |
| `name` | 단계 이름 (점검 때의 이름) | text | Y |  |
| `required` | 필수 여부 (점검 때의 기준) | boolean | Y |  |
| `state` | 상태 (DONE 완료 / NONE 대상 없음 / WAIT 대기 / WARN 주의 / BAD 확인 필요 / MISSING 누락) | text | Y |  |
| `detail` | 내용 (그렇게 본 까닭) | text | Y |  |

### upload_batches — 일괄 업로드 이력 (파일마다 한 행, 적용했거나 거부된 것, 미리보기는 남기지 않음) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `batch_id` | 업로드 번호 | bigint | Y | PK |
| `file_name` | 파일 이름 | text | Y |  |
| `file_sha256` | 파일 해시 (SHA-256) | text | Y |  |
| `kinds` | 업로드 종류 (쉼표로 이어 적음) | text | Y |  |
| `outcome` | 결과 (APPLIED 적용, REFUSED 거부) | text | Y |  |
| `rows_total` | 행 수 | integer | Y |  |
| `rows_new` | 새로 넣은 행 수 | integer | Y |  |
| `rows_changed` | 바꾼 행 수 | integer | Y |  |
| `rows_same` | 같아서 건너뛴 행 수 | integer | Y |  |
| `rows_error` | 오류 행 수 | integer | Y |  |
| `uploaded_by` | 올린 사람 | text | Y |  |
| `uploaded_at` | 올린 시각 | timestamp with time zone | Y |  |

### upload_rows — 일괄 업로드 행별 결과 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `batch_id` | 업로드 번호 | bigint | Y | PK, FK → upload_batches.batch_id |
| `row_no` | 결과 순번 | integer | Y | PK |
| `kind` | 업로드 종류 | text | Y |  |
| `sheet_row` | 파일의 행 번호 (0이면 시트 전체) | integer | Y |  |
| `row_key` | 행의 키 (예: 법인 ID) | text | Y |  |
| `action` | 처리 (NEW 새로, CHANGE 바뀜, SAME 같음, ERROR 오류) | text | Y |  |
| `changes` | 바뀌는 값 (항목마다 [전, 후]) | jsonb | Y |  |
| `message` | 오류 사유 | text |  |  |
| `warning` | 경고 (적용은 됨, 예: 정상잔액 방향이 다른 매핑) | text |  |  |

### company_accounts — 법인 계정과목표 이력 (법인 ERP의 계정, 바뀌면 새 행) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `code` | 법인 계정코드 | text | Y |  |
| `name` | 법인 계정명 | text | Y |  |
| `normal_side` | 정상잔액 방향 (D 차변 / C 대변) | character(1) | Y |  |
| `in_use` | 사용 여부 (사용 안 함이면 그날부터 새 매핑이 가리킬 수 없음) | boolean | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_by` | 기록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_account_maps — 계정 매핑 이력 (MiniSTP 계정 → 법인 계정, 기본 매핑) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `ministp_account` | MiniSTP 계정코드 | text | Y | FK → accounts_chart.code |
| `company_account` | 법인 계정코드 | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_by` | 기록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_template_maps — 분개 모형 줄 매핑 이력 (모형 + 차대 + MiniSTP 계정 [+ 자산유형] → 법인 계정, 계정 매핑보다 먼저) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `template_code` | 분개 모형 코드 (JT- + 이벤트 성격·보유 목적·순번 네 자리) | text | Y |  |
| `side` | 차대 (D 차변 / C 대변) | character(1) | Y |  |
| `ministp_account` | MiniSTP 계정코드 | text | Y | FK → accounts_chart.code |
| `asset_type` | 상품 유형 조건 (비어 있으면 모두) | text |  |  |
| `company_account` | 법인 계정코드 (비어 있으면 이 예외를 끔) | text |  |  |
| `memo` | 적요 (비어 있으면 MiniSTP 적요) | text |  |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_by` | 기록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_erp_settings — 법인 ERP 설정 이력 (전표유형·통화) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `document_type` | ERP 전표유형 (예: SA 일반전표) | text | Y |  |
| `currency` | 통화 | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text |  |  |
| `created_by` | 기록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### account_openings — 기초 잔고 기록 (법인 장부가로 올린 계좌의 원장 첫날, 계좌마다 한 행) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text | Y | PK, FK → trading_accounts.account_id |
| `opening_date` | 기준일 (원장 첫날) | date | Y |  |
| `cash` | 기초 예수금 | bigint | Y |  |
| `positions` | 기초 보유 종목 수 | integer | Y |  |
| `first_seq` | 기초 잔고 첫 이벤트 번호 | bigint | Y |  |
| `last_seq` | 기초 잔고 마지막 이벤트 번호 (이 범위의 전표는 ERP로 내보내지 않음) | bigint | Y |  |
| `created_by` | 올린 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### account_fee_rates — 계좌별 수수료율 이력 (체결일에 적용 중인 행으로 위탁수수료 계산, 같은 날은 나중 행이 이김) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `effective_from` | 적용시작일 (체결일 기준, 이미 체결이 있는 날 이후만) | date | Y |  |
| `commission_rate` | 위탁수수료율 (소수, 0.00015 = 0.015%) | numeric(10,8) | Y |  |
| `commission_unit` | 수수료 절사 단위 (원, 1·10·100) | integer | Y |  |
| `reason` | 사유 | text | Y |  |
| `created_by` | 올린 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### disclosure_rules — 공시 기준선 (사용자가 만듦, 계산 방식은 바꾸지 않음, 값은 이력에) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `rule_code` | 기준선 코드 | text | Y | PK |
| `method` | 계산 방식 (CROSS_STEP 넘음·내려감 + 변동폭 / CROSS_ANY 넘음·내려감 + 수량 변동 / CROSS_UP 넘을 때만) | text | Y |  |
| `sort_order` | 순서 | integer | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 만든 시각 | timestamp with time zone | Y |  |

### disclosure_rule_versions — 공시 기준선 이력 (적용시작일마다 이름·기준선·변동폭·근거·사용, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `rule_code` | 기준선 코드 | text | Y | FK → disclosure_rules.rule_code |
| `effective_from` | 적용시작일 (제도 시행일) | date | Y |  |
| `name` | 보고 이름 | text | Y |  |
| `threshold_pct` | 기준선 (지분율 %) | numeric(7,4) | Y |  |
| `step_pct` | 다시 보고하는 변동폭 (%p, CROSS_STEP만) | numeric(7,4) |  |  |
| `basis` | 근거 (법령·조문) | text | Y |  |
| `in_use` | 사용 여부 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### disclosure_dues — 보고 기한 이력 (기준선·보유 목적마다, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `rule_code` | 기준선 코드 | text | Y | FK → disclosure_rules.rule_code |
| `purpose` | 보유 목적 (ANY 목적 무관 / CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자) | text | Y |  |
| `effective_from` | 적용시작일 | date | Y |  |
| `due_kind` | 기한 방식 (BUSINESS_DAYS N영업일 / CALENDAR_DAYS N일 / NEXT_MONTH_DAY 다음 달 N일) | text | Y |  |
| `due_n` | 기한 숫자 N | integer | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### company_hold_purposes — 법인 보유 목적 이력 (법인 전체 또는 법인·종목, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `symbol` | 종목코드 (비우면 그 법인의 모든 종목) | text |  |  |
| `purpose` | 보유 목적 (CONTROL 경영권 영향 / GENERAL 일반투자 / PASSIVE 단순투자) | text | Y |  |
| `effective_from` | 적용시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### related_holdings — 특별관계자 보유 이력 (MiniSTP 밖 계열사·임원 보유를 수기로, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `symbol` | 종목코드 | text | Y |  |
| `holder` | 관계자 (예 대표이사, 계열사명) | text | Y |  |
| `qty` | 보유 수량 (0이면 그날부터 없음) | bigint | Y |  |
| `effective_from` | 적용시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 입력한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### disclosure_events — 공시 보고 사건 (체결일 기준으로 기준선을 넘은 날, 다시 찾으면 앞 행을 대체하는 새 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `event_id` | 사건 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `symbol` | 종목코드 | text | Y |  |
| `rule_code` | 기준선 코드 | text | Y | FK → disclosure_rules.rule_code |
| `version_id` | 계산한 기준선 이력 행 | bigint | Y | FK → disclosure_rule_versions.id |
| `due_id` | 계산한 기한 이력 행 | bigint |  | FK → disclosure_dues.id |
| `purpose` | 그날 보유 목적 (비우면 정하지 않음) | text |  |  |
| `kind` | 사건 종류 (UP 넘음 / DOWN 아래로 / STEP 변동폭 / CHANGE 수량 변동 / NONE 사유 없음) | text | Y |  |
| `event_date` | 사건일 (체결일) | date | Y |  |
| `before_qty` | 전날까지 수량 (법인 전체 + 특별관계자) | bigint | Y |  |
| `after_qty` | 그날 수량 (법인 전체 + 특별관계자) | bigint | Y |  |
| `related_qty` | 그중 특별관계자 수량 | bigint | Y |  |
| `listed_shares` | 상장주식수 (그날 종목 마스터) | bigint | Y |  |
| `before_pct` | 전 지분율 (%) | numeric(9,4) | Y |  |
| `after_pct` | 후 지분율 (%) | numeric(9,4) | Y |  |
| `base_pct` | 마지막 보고 지분율 (%) | numeric(9,4) |  |  |
| `due_date` | 보고 기한 | date |  |  |
| `supersedes_id` | 대체한 사건 번호 (같은 날을 다시 찾음) | bigint |  | UK, FK → disclosure_events.event_id |
| `detected_by` | 찾은 곳 (daily, disclose scan, 화면) | text | Y |  |
| `detected_at` | 찾은 시각 | timestamp with time zone | Y |  |

### disclosure_filings — 공시 처리 기록 (보고함·보고 불필요, 마지막 행이 이김, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `event_id` | 사건 번호 | bigint | Y | FK → disclosure_events.event_id |
| `status` | 처리 (FILED 보고함 / NOT_REQUIRED 보고 불필요) | text | Y |  |
| `filed_on` | 제출일 | date |  |  |
| `dart_no` | DART 접수번호 (14자리) | text |  |  |
| `note` | 메모 (보고 불필요면 까닭) | text | Y |  |
| `recorded_by` | 처리 주체 | text | Y |  |
| `recorded_at` | 기록 시각 | timestamp with time zone | Y |  |

### strategies — 전략 (계좌 하나에 딸림, 전략 ID는 T + 순번 3자리, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `strategy_id` | 전략 ID | text | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `name` | 전략명 | text | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 만든 시각 | timestamp with time zone | Y |  |

### strategy_versions — 전략 버전 (원문·명세·명세 해시, 1부터 빈칸 없이, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `strategy_id` | 전략 ID | text | Y | PK, FK → strategies.strategy_id |
| `version` | 버전 | integer | Y | PK |
| `kind` | 전략 종류 (MAX_WEIGHT 최대 편입 / TARGET_WEIGHTS 목표 비중 / PAIR_SWITCH 페어 전환) | text | Y |  |
| `source_text` | 원문 (운용역 문장) | text | Y |  |
| `spec` | 명세 (검증한 규칙, JSON) | jsonb | Y |  |
| `spec_hash` | 명세 해시 (SHA-256) | text | Y |  |
| `note` | 바뀐 점 | text | Y |  |
| `written_by` | 작성자 | text | Y |  |
| `written_at` | 작성 시각 | timestamp with time zone | Y |  |

### strategy_events — 전략 승인 이력 (승인 요청·승인·반려·중지, 마지막 행이 버전 상태, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `strategy_id` | 전략 ID | text | Y | FK → strategy_versions.strategy_id |
| `version` | 버전 | integer | Y | FK → strategy_versions.version |
| `action` | 처리 (REQUEST 승인 요청 / APPROVE 승인 / REJECT 반려 / STOP 중지) | text | Y |  |
| `reason` | 사유 | text | Y |  |
| `acted_by` | 처리자 | text | Y |  |
| `acted_at` | 처리 시각 | timestamp with time zone | Y |  |

### strategy_orders — 전략 주문 (결재 요청 한 건의 전략 버전·명세 해시·입력, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → order_requests.request_no |
| `strategy_id` | 전략 ID | text | Y | FK → strategy_versions.strategy_id |
| `version` | 버전 | integer | Y | FK → strategy_versions.version |
| `spec_hash` | 명세 해시 | text | Y |  |
| `signal_date` | 신호일 | date | Y |  |
| `inputs` | 근거 (가격·보유·총자산·한도·계산) | jsonb | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### code_groups — 공통코드 그룹 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `group_id` | 코드 그룹 ID | text | Y | PK |
| `name` | 코드 그룹명 | text | Y |  |
| `description` | 코드 그룹 설명 | text |  |  |
| `used_by` | 쓰는 곳 (이 코드를 저장하는 테이블.컬럼) | text |  |  |
| `fixed` | 코드 고정 여부 (프로그램이 정한 코드는 이름만 바꿀 수 있음) | boolean | Y |  |
| `created_at` | 등록 시각 | timestamp with time zone | Y |  |

### common_codes — 공통코드 (코드와 코드명) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `group_id` | 코드 그룹 ID | text | Y | PK, FK → code_groups.group_id |
| `code` | 코드 | text | Y | PK |
| `name` | 코드명 | text | Y |  |
| `description` | 코드 설명 | text |  |  |
| `sort_order` | 표시 순서 | integer | Y |  |
| `in_use` | 사용 여부 | boolean | Y |  |
| `updated_at` | 수정 시각 | timestamp with time zone | Y |  |

### ai_jobs — AI 작업 (사람이 맡긴 일, 날마다 번호, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `job_date` | 요청일 | date | Y | PK |
| `job_no` | LLM 요청번호 | integer | Y | PK |
| `kind` | 작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청 / DEV 개발 해석 / QUICK 간편 질문) | text | Y |  |
| `screen_id` | 출발 화면 | text | Y |  |
| `account_id` | 계좌 ID | text |  | FK → trading_accounts.account_id |
| `strategy_id` | 전략 ID | text |  | FK → strategies.strategy_id |
| `prompt` | 요청 (원문·질문) | text | Y |  |
| `parent_date` | 앞 작업 요청일 | date |  | FK → ai_jobs.job_date |
| `parent_no` | 앞 LLM 요청번호 | integer |  | FK → ai_jobs.job_no |
| `requested_by` | 요청자 | text | Y |  |
| `requested_at` | 요청 시각 | timestamp with time zone | Y |  |

### ai_job_events — AI 작업 이력 (시작·완료·질문·실패·취소, 마지막 행이 상태, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `job_date` | 요청일 | date | Y | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer | Y | FK → ai_jobs.job_no |
| `status` | 상태 (RUNNING 처리 중 / DONE 완료 / QUESTION 질문 / FAILED 실패 / CANCELED 취소) | text | Y |  |
| `message` | 메시지 | text | Y |  |
| `result` | 결과 (답·명세 초안·주문안·질문, JSON) | jsonb | Y |  |
| `acted_by` | 처리자 | text | Y |  |
| `acted_at` | 처리 시각 | timestamp with time zone | Y |  |

### ai_calls — AI 호출 기록 (모델·도구·밖으로 나간 내용·토큰·비용, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 호출 번호 | bigint | Y | PK |
| `job_date` | 요청일 | date | Y | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer | Y | FK → ai_jobs.job_no |
| `model` | 모델 | text | Y |  |
| `prompt_name` | 프롬프트 | text | Y |  |
| `effort` | 노력 수준 | text | Y |  |
| `rounds` | 왕복 수 | integer | Y |  |
| `tools` | 도구 호출 (차례대로) | text[] | Y |  |
| `sent` | 반출 내용 (마스킹 뒤, JSON) | jsonb | Y |  |
| `masked` | 마스킹 항목 수 | integer | Y |  |
| `input_tokens` | 입력 토큰 | integer | Y |  |
| `output_tokens` | 출력 토큰 | integer | Y |  |
| `cache_read_tokens` | 캐시 읽기 토큰 | integer | Y |  |
| `cost_usd` | 비용 (USD) | numeric(12,6) | Y |  |
| `cost_won` | 비용 (원, 추정 환율) | integer | Y |  |
| `elapsed_ms` | 걸린 시간 (ms) | integer | Y |  |
| `outcome` | 결과 (OK 완료 / ERROR 오류 / REFUSED 모델 거절 / BLOCKED 통제로 막음) | text | Y |  |
| `error` | 오류 | text | Y |  |
| `worker_id` | 작업자 | text | Y |  |
| `called_at` | 호출 시각 | timestamp with time zone | Y |  |

### mcp_calls — MCP 도구 호출 기록 (부른 사람·계좌·도구·밖으로 나간 결과, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 호출 번호 | bigint | Y | PK |
| `session_id` | MCP 세션 | text | Y |  |
| `client` | 클라이언트 | text | Y |  |
| `called_by` | 부른 사람 | text | Y |  |
| `account_id` | 계좌 ID | text |  | FK → trading_accounts.account_id |
| `tool` | 도구 | text | Y |  |
| `args` | 입력 (JSON) | jsonb | Y |  |
| `rows_out` | 내보낸 행 수 | integer | Y |  |
| `masked` | 마스킹 항목 수 | integer | Y |  |
| `sent` | 반출 내용 (마스킹 뒤) | text | Y |  |
| `elapsed_ms` | 걸린 시간 (ms) | integer | Y |  |
| `outcome` | 결과 (OK 정상 / ERROR 오류 / BLOCKED 통제로 막음) | text | Y |  |
| `error` | 오류 | text | Y |  |
| `called_at` | 호출 시각 | timestamp with time zone | Y |  |

### ai_job_reviews — AI 의견 검토 (채택·보류·기각, 마지막 행이 판단, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 검토 번호 | bigint | Y | PK |
| `job_date` | 요청일 | date | Y | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer | Y | FK → ai_jobs.job_no |
| `verdict` | 판단 (ADOPT 채택 / HOLD 보류 / DISMISS 기각) | text | Y |  |
| `note` | 메모 | text | Y |  |
| `reviewed_by` | 검토자 | text | Y |  |
| `reviewed_at` | 검토 시각 | timestamp with time zone | Y |  |

### ai_company_settings — 법인별 AI 설정 이력 (마지막 행이 지금 값, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `company_id` | 법인 ID | text | Y | FK → companies.company_id |
| `ai_enabled` | AI 사용 | boolean | Y |  |
| `external_llm` | 외부 LLM 반출 | boolean | Y |  |
| `mask_accounts` | 계좌번호 가림 | boolean | Y |  |
| `mask_names` | 이름 가림 | boolean | Y |  |
| `attach_files` | 첨부 파일 반출 | boolean | Y |  |
| `mandates_allowed` | 자동 실행 위임 허용 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `set_at` | 바꾼 시각 | timestamp with time zone | Y |  |

### ai_kill_switch — AI 킬 스위치 이력 (마지막 행이 지금 값, 켜지면 모든 AI 작업·위임 멈춤, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `active` | 켬 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `set_at` | 바꾼 시각 | timestamp with time zone | Y |  |

### ai_model_settings — AI 작업 종류별 모델 이력 (종류마다 마지막 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `job_kind` | 작업 종류 | text | Y |  |
| `model` | 모델 | text | Y |  |
| `effort` | 노력 수준 | text | Y |  |
| `max_tokens` | 최대 출력 토큰 | integer | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `set_at` | 바꾼 시각 | timestamp with time zone | Y |  |

### ai_limits — AI 하루 한도 이력 (범위마다 마지막 행, 빈 값은 한도 없음, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `scope` | 범위 (ALL 전체 / COMPANY 법인 / USER 사용자 / KIND 작업 종류) | text | Y |  |
| `scope_key` | 범위 키 | text | Y |  |
| `daily_calls` | 하루 호출 수 | integer |  |  |
| `daily_cost_won` | 하루 비용 (원) | integer |  |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `set_at` | 바꾼 시각 | timestamp with time zone | Y |  |

### ai_worker_events — AI 작업자 기록 (시작·살아 있음·멈춤, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 기록 번호 | bigint | Y | PK |
| `worker_id` | 작업자 | text | Y |  |
| `host` | PC | text | Y |  |
| `event` | 기록 (START 시작 / BEAT 살아 있음 / STOP 멈춤) | text | Y |  |
| `note` | 메모 | text | Y |  |
| `at` | 시각 | timestamp with time zone | Y |  |

### block_requests — 블록 요청서 (명세에 없는 블록, K + 순번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `request_id` | 요청서 ID | text | Y | PK |
| `block_code` | 블록 | text | Y | UK |
| `block_kind` | 블록 종류 (SOURCE 출처 / METRIC 지표 / CONDITION 조건 / ACTION 동작 / TIMING 실행 시점) | text | Y |  |
| `summary` | 내용 | text | Y |  |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 만든 시각 | timestamp with time zone | Y |  |

### block_request_links — 블록을 기다리는 전략 (원문에서 그 블록이 필요한 문장, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 번호 | bigint | Y | PK |
| `request_id` | 요청서 ID | text | Y | FK → block_requests.request_id |
| `strategy_id` | 전략 ID | text |  | FK → strategies.strategy_id |
| `job_date` | 요청일 | date |  | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer |  | FK → ai_jobs.job_no |
| `quote` | 원문에서 | text | Y |  |
| `linked_by` | 연결한 사람 | text | Y |  |
| `linked_at` | 연결 시각 | timestamp with time zone | Y |  |

### block_request_events — 블록 요청서 처리 이력 (마지막 행이 상태, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `request_id` | 요청서 ID | text | Y | FK → block_requests.request_id |
| `status` | 상태 (REVIEW 검토 / NEED_DATA 데이터 출처 결정 필요 / OUT_OF_SCOPE 범위 밖 / BUILDING 개발 중 / DONE 배포) | text | Y |  |
| `note` | 메모 | text | Y |  |
| `acted_by` | 처리자 | text | Y |  |
| `acted_at` | 처리 시각 | timestamp with time zone | Y |  |

### strategy_mandates — 자동 실행 위임 (전략 버전 하나, 하루 금액·건수 한도, 기간, M + 순번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `mandate_id` | 위임 ID | text | Y | PK |
| `strategy_id` | 전략 ID | text | Y | FK → strategy_versions.strategy_id |
| `version` | 버전 | integer | Y | FK → strategy_versions.version |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `daily_value` | 하루 주문금액 한도 | bigint | Y |  |
| `daily_orders` | 하루 주문 줄 한도 | integer | Y |  |
| `valid_from` | 시작일 | date | Y |  |
| `valid_to` | 종료일 | date | Y |  |
| `note` | 메모 | text | Y |  |
| `requested_by` | 요청자 | text | Y |  |
| `requested_at` | 요청 시각 | timestamp with time zone | Y |  |

### strategy_mandate_events — 위임 승인 이력 (승인·반려·해제, 마지막 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 이력 번호 | bigint | Y | PK |
| `mandate_id` | 위임 ID | text | Y | FK → strategy_mandates.mandate_id |
| `action` | 처리 (APPROVE 승인 / REJECT 반려 / REVOKE 해제) | text | Y |  |
| `reason` | 사유 | text | Y |  |
| `acted_by` | 처리자 | text | Y |  |
| `acted_at` | 처리 시각 | timestamp with time zone | Y |  |

### mandate_orders — 위임 주문 (위임으로 결재까지 간 요청, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → order_requests.request_no |
| `mandate_id` | 위임 ID | text | Y | FK → strategy_mandates.mandate_id |
| `amount` | 금액 (신호 종가 기준) | bigint | Y |  |
| `approved_by` | 위임 승인자 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### mandate_confirmations — 위임 주문 사후 확인 (사람이 다음 영업일에 확인, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date | Y | PK, FK → mandate_orders.trade_date |
| `request_no` | 요청 번호 | integer | Y | PK, FK → mandate_orders.request_no |
| `note` | 메모 | text | Y |  |
| `confirmed_by` | 확인자 | text | Y |  |
| `confirmed_at` | 확인 시각 | timestamp with time zone | Y |  |

### strategy_backtests — 전략 실험 (버전 명세를 남은 종가로 돌린 결과, L + 순번, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `run_id` | 실험 ID | text | Y | PK |
| `strategy_id` | 전략 ID | text | Y | FK → strategy_versions.strategy_id |
| `version` | 버전 | integer | Y | FK → strategy_versions.version |
| `spec_hash` | 명세 해시 | text | Y |  |
| `date_from` | 시작일 | date | Y |  |
| `date_to` | 종료일 | date | Y |  |
| `capital` | 시작 금액 | bigint | Y |  |
| `result` | 결과 (지표·일별 순자산·거래, JSON) | jsonb | Y |  |
| `run_by` | 실행자 | text | Y |  |
| `run_at` | 실행 시각 | timestamp with time zone | Y |  |

### allocation_symbol_targets — 종목 목표 (목표 한 벌 안에서 자산군 안 종목 비중 %, 자산군마다 합계 100, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `set_id` | 목표 번호 | bigint | Y | PK, FK → allocation_targets.set_id |
| `class_code` | 자산군 | text | Y | PK, FK → allocation_targets.class_code |
| `symbol` | 종목코드 | text | Y | PK |
| `weight_pct` | 자산군 안 비중 (%) | numeric(5,2) | Y |  |

### rebalance_schedules — 정기 리밸런싱 일정 (계좌마다 적용 시작일이 있는 이력, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `schedule_id` | 일정 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `frequency` | 주기 (OFF 끔 / MONTH_END 월말 / QUARTER_END 분기말 / HALF_END 반기말 / YEAR_END 연말 / MONTH_DAY 매월 N일) | text | Y |  |
| `month_day` | 매월 날짜 (매월 N일만) | smallint |  |  |
| `scope` | 대상 (OUT_OF_RANGE 범위 밖만 / ALL 전부) | text | Y |  |
| `effective_from` | 적용 시작일 | date | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 정한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### rebalance_runs — 리밸런싱 실행 (정기·수동 한 번의 결과와 근거, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `run_id` | 실행 번호 | bigint | Y | PK |
| `account_id` | 계좌 ID | text | Y | FK → trading_accounts.account_id |
| `base_date` | 기준일 | date | Y |  |
| `kind` | 구분 (SCHEDULED 정기 / MANUAL 수동) | text | Y |  |
| `schedule_id` | 일정 번호 | bigint |  | FK → rebalance_schedules.schedule_id |
| `scope` | 대상 | text | Y |  |
| `status` | 결과 (REQUESTED 결재 요청 / IN_RANGE 범위 안 / NO_LINES 낼 줄 없음 / FAILED 못 함) | text | Y |  |
| `guide_id` | 지침 ID | text |  |  |
| `target_set_id` | 목표 번호 | bigint |  | FK → allocation_target_sets.set_id |
| `total_assets` | 총자산 | bigint |  |  |
| `drift_pct` | 괴리 (%p) | numeric(6,2) |  |  |
| `trade_date` | 주문일 | date |  | FK → order_requests.trade_date |
| `request_no` | 요청 번호 | integer |  | FK → order_requests.request_no |
| `lines` | 주문 줄 수 | integer | Y |  |
| `note` | 비고 | text | Y |  |
| `inputs` | 근거 (비중·주문안, JSON) | jsonb | Y |  |
| `run_by` | 실행자 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### announcement_rules — 공지 규칙 (사람이 등록한 공지: 특정일이나 조건, 고치면 다음 판, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `rule_id` | 공지 ID | text | Y | PK |
| `version` | 판 | integer | Y | PK |
| `title` | 제목 | text | Y |  |
| `body` | 내용 | text | Y |  |
| `scope` | 대상 (COMMON 공통 / ACCOUNT 계좌) | text | Y |  |
| `account_id` | 계좌 ID (계좌 공지만) | text |  | FK → trading_accounts.account_id |
| `method` | 방식 (DATE 특정일 / RULE 조건) | text | Y |  |
| `on_date` | 날짜 (특정일) | date |  |  |
| `until_date` | 끝 날짜 (기간 공지, 31일 안) | date |  |  |
| `repeat` | 반복 (NONE 없음 / MONTHLY 매월 / YEARLY 매년) | text | Y |  |
| `source` | 원천 (조건 공지: 날을 내는 기록, 공통코드 ANNOUNCE_SOURCE) | text |  |  |
| `filters` | 거르기 조건 (종목·매매구분·금액 이상·보유 종목만·분기말 달만, 모두 맞아야) | jsonb | Y |  |
| `shift_days` | 앞당김·미룸 (영업일, 음수면 앞) | integer | Y |  |
| `level` | 중요도 (INFO 안내 / WARN 주의 / IMPORTANT 중요) | text | Y |  |
| `in_use` | 사용 (삭제하면 사용 안 함 판) | boolean | Y |  |
| `set_by` | 등록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### schema_migrations — 스키마 마이그레이션 적용 기록 (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `version` | 마이그레이션 번호 | integer | Y | PK |
| `name` | 마이그레이션 이름 | text | Y |  |
| `erd_version` | 적용 후 ERD 버전 | text |  |  |
| `checksum` | 적용한 파일의 해시 | text | Y |  |
| `applied_at` | 적용 시각 | timestamp with time zone | Y |  |

### accounts_chart_history — 계정과목 변경 이력 (계정명·사용 여부를 고칠 때마다 한 행, 마지막 행이 현재 값, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `code` | 계정코드 | text | Y | FK → accounts_chart.code |
| `name` | 계정명 | text | Y |  |
| `in_use` | 사용 여부 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### journal_templates — 관리하는 분개 모형 (기본 모형은 처음 고칠 때, 사용자 모형은 만들 때 한 행, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `code` | 모형 코드 (JT- + 이벤트 성격·보유 목적·순번, 사용자 모형은 순번 51~99) | text | Y | PK |
| `base_code` | 바탕 기본 모형 (사용자 모형만) | text |  | FK → journal_templates.code |
| `created_by` | 만든 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### journal_template_versions — 분개 모형 이력 (적용시작일마다 이름·조건·참고·사용, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 버전 번호 | bigint | Y | PK |
| `code` | 모형 코드 | text | Y | FK → journal_templates.code |
| `effective_from` | 적용시작일 | date | Y |  |
| `name` | 이벤트명 | text | Y |  |
| `asset_type` | 자산 유형 조건 (빈칸은 전체) | text |  |  |
| `market` | 시장 조건 (빈칸은 전체) | text |  |  |
| `note` | 참고 | text | Y |  |
| `in_use` | 사용 여부 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### journal_template_lines — 분개 모형 버전의 줄 (차대·금액 산식은 기본 모형 그대로, 계정은 기본 계정이나 그 세목, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `version_id` | 버전 번호 | bigint | Y | PK, FK → journal_template_versions.id |
| `seq` | 순번 | integer | Y | PK |
| `side` | 차대 (D 차변 / C 대변) | character(1) | Y |  |
| `base_account` | 기본 계정 (원장이 쓰는 계정, 빈칸은 원 전표를 따름) | text |  | FK → accounts_chart.code |
| `account_code` | 보여 줄 계정 (기본 계정이나 그 세목) | text |  | FK → accounts_chart.code |
| `amount` | 금액 산식 | text | Y |  |
| `rule` | 업무 규칙 | text | Y |  |

### dev_requests — 개발 요청 (현업이 올린 시스템 개발 요구 한 건, 번호 DR- + 네 자리, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `request_no` | 요청번호 (DR- + 네 자리) | integer | Y | PK |
| `requested_on` | 요청일 | date | Y |  |
| `requested_by` | 요청자 | text | Y |  |
| `requested_at` | 요청 시각 | timestamp with time zone | Y |  |

### dev_request_texts — 요청서 판 (고칠 때마다 한 판, IT 접수 뒤엔 보완 요청 때만, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `request_no` | 요청번호 | integer | Y | FK → dev_requests.request_no |
| `version` | 판 | integer | Y |  |
| `title` | 제목 | text | Y |  |
| `category` | 구분 (POLICY 제도 도입 / LEDGER 원장·회계 로직 / NEW_SCREEN 화면 신설 / SCREEN 화면 개선 / CONTROL 통제·권한 / INTERFACE 외부 연동 / OTHER 기타) | text | Y |  |
| `body` | 요청 내용 (배경·근거, 요구 내용, 바라는 결과) | text | Y |  |
| `related` | 관련 (계정·모형·화면·규칙 번호) | text[] | Y |  |
| `due_date` | 희망 시행일 | date |  |  |
| `written_by` | 쓴 사람 | text | Y |  |
| `written_at` | 쓴 시각 | timestamp with time zone | Y |  |

### dev_request_events — 개발 요청 단계 이력 (마지막 행이 지금 상태, 순서·요청자·검수자·배포 승인 분리·회의록은 트리거가 지킴, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `request_no` | 요청번호 | integer | Y | FK → dev_requests.request_no |
| `status` | 상태 | text | Y |  |
| `message` | 의견·사유 | text | Y |  |
| `assignee` | IT 담당 (접수 때) | text |  |  |
| `tester` | 검수자 (테스트 요청 때) | text |  |  |
| `job_date` | AI 요청일 | date |  | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer |  | FK → ai_jobs.job_no |
| `text_version` | 요청서 판 | integer |  |  |
| `same_person` | 개발자 배포 승인 여부 (다른 배포 승인권자가 없을 때만) | boolean | Y |  |
| `acted_by` | 한 사람 | text | Y |  |
| `acted_at` | 한 시각 | timestamp with time zone | Y |  |

### dev_interpretations — AI 해석서 (AI가 소스·스펙을 읽고 쓴 판, 코드는 고치지 않음, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `request_no` | 요청번호 | integer | Y | FK → dev_requests.request_no |
| `version` | 해석서 판 | integer | Y |  |
| `job_date` | AI 요청일 | date | Y | FK → ai_jobs.job_date |
| `job_no` | LLM 요청번호 | integer | Y | FK → ai_jobs.job_no |
| `text_version` | 읽은 요청서 판 | integer | Y |  |
| `status` | 해석 상태 (DRAFT 해석안 / QUESTIONS 질문만) | text | Y |  |
| `summary` | 요구 요약 | text | Y |  |
| `body` | 해석서 (요약·근거·대안·영향·질문) | text | Y |  |
| `result` | 해석 결과 (근거·대안·영향·질문 구조) | jsonb | Y |  |
| `source_commit` | 읽은 소스 커밋 | text | Y |  |
| `spec_version` | 스펙 판 | text | Y |  |
| `erd_version` | ERD 판 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### dev_evidence — 개발 요청 증적 (회의록·의견·메일 원문·링크·첨부, 첨부는 sha256으로 묶음, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `request_no` | 요청번호 | integer | Y | FK → dev_requests.request_no |
| `kind` | 증적 종류 (MEETING 회의록 / COMMENT 의견 / MAIL 메일 원문 / LINK 외부 링크 / FILE 첨부 파일) | text | Y |  |
| `title` | 제목 | text | Y |  |
| `body` | 내용 | text | Y |  |
| `url` | 링크 | text | Y |  |
| `file_name` | 파일 이름 | text |  |  |
| `file_size` | 파일 크기 (바이트) | integer |  |  |
| `file_sha256` | 파일 sha256 | text |  |  |
| `file_data` | 파일 내용 | bytea |  |  |
| `written_by` | 남긴 사람 | text | Y |  |
| `written_at` | 남긴 시각 | timestamp with time zone | Y |  |

### dev_records — 개발 기록 (설계 확정·PR·테스트 결과·운영 배포, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `request_no` | 요청번호 | integer | Y | FK → dev_requests.request_no |
| `kind` | 기록 종류 (DESIGN 설계 확정 / PR 개발 PR / TEST 테스트 결과 / DEPLOY 운영 배포) | text | Y |  |
| `interpretation_version` | 채택한 해석서 판 | integer |  | FK → dev_interpretations.version |
| `option_no` | 채택한 대안 | integer |  |  |
| `body` | 내용 | text | Y |  |
| `pr_no` | PR 번호 | integer |  |  |
| `branch` | 브랜치 | text | Y |  |
| `commit_sha` | 커밋 | text | Y |  |
| `migrations` | 적용 마이그레이션 | text[] | Y |  |
| `spec_version` | 스펙 판 | text | Y |  |
| `erd_version` | ERD 판 | text | Y |  |
| `verify` | verify 결과 | jsonb | Y |  |
| `written_by` | 남긴 사람 | text | Y |  |
| `written_at` | 남긴 시각 | timestamp with time zone | Y |  |

### ai_source_settings — AI 소스 반출 허용 (개발 해석이 소스·스펙을 외부 LLM에 보내도 되는지, 마지막 행이 지금 값, 행이 없으면 꺼짐, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `id` | 행 번호 | bigint | Y | PK |
| `allowed` | 반출 허용 | boolean | Y |  |
| `reason` | 사유 | text | Y |  |
| `set_by` | 바꾼 사람 | text | Y |  |
| `set_at` | 바꾼 시각 | timestamp with time zone | Y |  |

### saved_baskets — 저장 바스켓 (이름 붙인 종목·배분 비율 묶음의 판, 고치면 다음 판, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `basket_id` | 바스켓 ID (S + 네 자리) | text | Y | PK |
| `version` | 판 | integer | Y | PK |
| `name` | 바스켓 이름 | text | Y |  |
| `note` | 메모 | text | Y |  |
| `in_use` | 사용 (삭제하면 사용 안 함 판) | boolean | Y |  |
| `set_by` | 저장한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### saved_basket_lines — 저장 바스켓의 종목 줄 (판마다 배분 비율 합계 100, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `basket_id` | 바스켓 ID | text | Y | PK, FK → saved_baskets.basket_id |
| `version` | 판 | integer | Y | PK, FK → saved_baskets.version |
| `symbol` | 종목코드 | text | Y | PK |
| `weight_pct` | 배분 비율 (%) | numeric(5,2) | Y |  |

### market_hours — 날짜별 거래시간 (수능일처럼 장 시간이 바뀌는 날의 판, 고치면 다음 판, 수정·삭제 불가) (테이블)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 거래일 | date | Y | PK |
| `version` | 판 | integer | Y | PK |
| `open_time` | 개장 시각 | time without time zone | Y |  |
| `close_time` | 마감 시각 | time without time zone | Y |  |
| `note` | 사유 | text | Y |  |
| `in_use` | 사용 (지우면 사용 안 함 판, 평소 시간으로) | boolean | Y |  |
| `set_by` | 등록한 사람 | text | Y |  |
| `created_at` | 기록 시각 | timestamp with time zone | Y |  |

### etf_pdf_current_v — ETF·기준일마다 쓰는 적재 (KRX가 있으면 KRX, 없으면 마지막 KIS) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint |  |  |
| `etf_symbol` | ETF 종목코드 | text |  |  |
| `base_date` | 기준일 | date |  |  |
| `source` | 출처 | text |  |  |
| `reported_count` | ETF 기본의 구성종목 수 | integer |  |  |
| `nav` | NAV | numeric |  |  |
| `cu_units` | CU 단위 증권 수 | numeric |  |  |
| `loaded_at` | 적재 시각 | timestamp with time zone |  |  |

### book_cash_move_requests_v — 장부 간 자금 대체 요청의 지금 상태 (결정이 없으면 요청) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `move_date` | 대체일 | date |  |  |
| `move_no` | 대체 요청 번호 | integer |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `from_book` | 보내는 장부 | text |  |  |
| `to_book` | 받는 장부 | text |  |  |
| `amount` | 금액 | bigint |  |  |
| `memo` | 적요 | text |  |  |
| `requested_by` | 요청한 사람 | text |  |  |
| `requested_at` | 요청 시각 | timestamp with time zone |  |  |
| `status` | 상태 (요청·승인·반려) | text |  |  |
| `decided_by` | 결정한 사람 | text |  |  |
| `decision_reason` | 결정 사유 | text |  |  |
| `decided_at` | 결정 시각 | timestamp with time zone |  |  |
| `move_id` | 원장 대체 번호 | bigint |  |  |

### allocation_fixes_v — 배분 정정의 지금 상태 (결정이 없으면 요청) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `fix_date` | 요청일 | date |  |  |
| `fix_no` | 정정 번호 | integer |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `exec_id` | 체결 ID | text |  |  |
| `trade_date` | 체결일 | date |  |  |
| `from_book` | 빼는 장부 | text |  |  |
| `to_book` | 받는 장부 | text |  |  |
| `qty` | 옮기는 수량 | bigint |  |  |
| `reason` | 정정 사유 | text |  |  |
| `requested_by` | 요청한 사람 | text |  |  |
| `requested_at` | 요청 시각 | timestamp with time zone |  |  |
| `status` | 상태 (요청·승인·반려) | text |  |  |
| `decided_by` | 결정한 사람 | text |  |  |
| `decision_reason` | 결정 사유 | text |  |  |
| `decided_at` | 결정 시각 | timestamp with time zone |  |  |

### announcement_rules_v — 공지 규칙 현재 (규칙마다 마지막 판) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `rule_id` | 공지 ID | text |  |  |
| `version` | 판 | integer |  |  |
| `title` | 제목 | text |  |  |
| `body` | 내용 | text |  |  |
| `scope` | 대상 | text |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `method` | 방식 | text |  |  |
| `on_date` | 날짜 | date |  |  |
| `until_date` | 끝 날짜 | date |  |  |
| `repeat` | 반복 | text |  |  |
| `source` | 원천 | text |  |  |
| `filters` | 거르기 조건 | jsonb |  |  |
| `shift_days` | 앞당김·미룸 (영업일) | integer |  |  |
| `level` | 중요도 | text |  |  |
| `in_use` | 사용 | boolean |  |  |
| `set_by` | 등록한 사람 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |

### account_balances_v — 계좌별·계정별 잔액 (시산표) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `code` | 계정코드 | text |  |  |
| `name` | 계정명 | text |  |  |
| `normal_side` | 정상잔액 방향 | character(1) |  |  |
| `balance` | 잔액 | numeric |  |  |

### positions_v — 계좌별·종목별 보유 현황 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `symbol` | 종목코드 | text |  |  |
| `qty` | 보유수량 | numeric |  |  |
| `book_cost` | 장부금액 (매입금액) | numeric |  |  |

### bond_positions_v — 채권 보유 (채권 보유 원장의 합) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `symbol` | 종목번호 | text |  |  |
| `face` | 보유 액면 | numeric |  |  |
| `book_cost` | 장부금액 (경과이자 제외) | numeric |  |  |
| `accrued` | 미수수익 | numeric |  |  |
| `realized_pnl` | 처분손익 누계 | numeric |  |  |
| `interest` | 이자수익 누계 | numeric |  |  |
| `tax` | 원천징수세액 누계 | numeric |  |  |

### term_holdings_v — 단기금융 계약 (단기금융 보유 원장의 합, 끝난 계약 포함) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `holding_id` | 계약번호 | text |  |  |
| `product_id` | 상품 ID | text |  |  |
| `opened_on` | 가입일 | date |  |  |
| `maturity` | 만기일 (수시 상품은 비어 있음) | date |  |  |
| `principal` | 남은 원금 | numeric |  |  |
| `accrued` | 미수수익 | numeric |  |  |
| `interest` | 이자수익 누계 | numeric |  |  |
| `tax` | 원천징수세액 누계 | numeric |  |  |
| `closed_on` | 끝난 날 (원금을 다 돌려받은 날) | date |  |  |
| `units` | 남은 좌수 (MMF) | numeric |  |  |
| `valuation` | 평가조정 (MMF) | numeric |  |  |

### cash_balance_v — 계좌별 예수금 잔액 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `balance` | 잔액 | numeric |  |  |

### account_status_v — 계좌별 현재 상태 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `company_id` | 법인 ID | text |  |  |
| `alias` | 계좌 별칭 | text |  |  |
| `status` | 현재 상태 | text |  |  |
| `effective_from` | 상태 적용 시작일 | date |  |  |

### company_positions_v — 법인별·종목별 보유 합계 (여러 계좌 합산) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `company_id` | 법인 ID | text |  |  |
| `symbol` | 종목코드 | text |  |  |
| `qty` | 보유수량 | numeric |  |  |
| `book_cost` | 장부금액 (매입금액) | numeric |  |  |

### last_close_v — 계좌별 마지막 마감 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `date` | 마지막 마감일 | date |  |  |
| `event_seq` | 마감 이벤트 순번 | bigint |  |  |
| `net_assets` | 마감 순자산 | bigint |  |  |
| `units` | 마감 좌수 | bigint |  |  |
| `nav_per_1000` | 마감 기준가 (1,000좌당) | numeric(18,2) |  |  |
| `closed_at` | 마감 기록 시각 | timestamp with time zone |  |  |

### abor_positions_v — 마지막 마감 시점의 계좌별·종목별 보유 (ABOR) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `closed_date` | 마감일 | date |  |  |
| `symbol` | 종목코드 | text |  |  |
| `qty` | 마감 보유수량 | numeric |  |  |
| `book_cost` | 마감 장부금액 (매입금액) | numeric |  |  |

### unclosed_events_v — 마지막 마감 뒤에 쌓인 이벤트 (IBOR와 ABOR의 차이) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `seq` | 이벤트 순번 | bigint |  |  |
| `event_type` | 이벤트 유형 | text |  |  |
| `recorded_at` | 기록 시각 | timestamp with time zone |  |  |

### corporate_actions_v — 권리 목록 (취소 여부 포함) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `action_id` | 권리 번호 | bigint |  |  |
| `symbol` | 종목코드 | text |  |  |
| `action_type` | 권리 유형 | text |  |  |
| `record_date` | 기준일 (분할·병합은 비움) | date |  |  |
| `pay_date` | 지급일 (분할·병합은 효력일, 무상증자·주식배당은 신주 상장일) | date |  |  |
| `amount_per_share` | 주당 배당금 (세전, 원) | numeric(18,2) |  |  |
| `note` | 메모 | text |  |  |
| `registered_at` | 등록 시각 | timestamp with time zone |  |  |
| `canceled_at` | 취소 시각 (취소되지 않았으면 비움) | timestamp with time zone |  |  |
| `cancel_reason` | 취소 사유 | text |  |  |
| `shares_from` | 기존 주식 수 | numeric(18,8) |  |  |
| `shares_to` | 새 주식 수 | numeric(18,8) |  |  |

### share_changes_v — 계좌별 수량 변경 권리 반영 내역 (분할·병합, 무상증자·주식배당) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `action_id` | 권리 번호 | bigint |  |  |
| `symbol` | 종목코드 | text |  |  |
| `kind` | 권리 유형 (SPLIT 분할·병합 / BONUS 무상증자·주식배당) | text |  |  |
| `effective` | 효력일 (새 수량으로 거래되기 시작한 날) | date |  |  |
| `booked_on` | 원장에 반영한 날 | date |  |  |
| `base_qty` | 권리 대상 수량 (분할·병합: 효력일 시작 때 보유 / 무상증자·주식배당: 기준일에 결제된 보유) | bigint |  |  |
| `qty_delta` | 수량 증감 | bigint |  |  |
| `event_seq` | 원장 이벤트 순번 | bigint |  |  |

### dividends_v — 계좌별 배당 현황 (인식, 입금, 취소) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `action_id` | 권리 번호 | bigint |  |  |
| `symbol` | 종목코드 | text |  |  |
| `qty` | 권리 수량 (기준일까지 결제된 보유) | bigint |  |  |
| `accrued_gross` | 인식한 배당금 (세전) | bigint |  |  |
| `accrued_on` | 인식일 | date |  |  |
| `paid_gross` | 입금된 배당금 (세전) | bigint |  |  |
| `tax` | 원천징수세액 | bigint |  |  |
| `paid_on` | 입금일 | date |  |  |
| `canceled_on` | 인식 취소일 | date |  |  |
| `status` | 상태 (ACCRUED 인식 / PAID 입금 / CANCELED 취소) | text |  |  |

### cash_movements_v — 입출금·대체 내역 (계좌에 넣거나 뺀 돈, 원장 이벤트에서 계산) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `event_seq` | 원장 이벤트 순번 | bigint |  |  |
| `date` | 기록일 (돈이 움직인 날짜) | date |  |  |
| `kind` | 구분 (DEPOSIT 입금 / WITHDRAWAL 출금 / TRANSFER_IN 대체 입금 / TRANSFER_OUT 대체 출금) | text |  |  |
| `amount` | 금액 (들어오면 +, 나가면 -) | bigint |  |  |
| `transfer_id` | 대체 번호 (대체일 때) | bigint |  |  |
| `counter_account` | 상대 계좌 ID (대체일 때) | text |  |  |

### transfers_v — 계좌 간 대체 (보낸 쪽과 받은 쪽을 한 행으로) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `transfer_id` | 대체 번호 | bigint |  |  |
| `date` | 대체일 | date |  |  |
| `from_account` | 보낸 계좌 ID | text |  |  |
| `to_account` | 받은 계좌 ID | text |  |  |
| `amount` | 금액 | bigint |  |  |
| `out_seq` | 보낸 쪽 원장 이벤트 순번 | bigint |  |  |
| `in_seq` | 받은 쪽 원장 이벤트 순번 | bigint |  |  |

### adjustments_v — 수동 조정 내역 (예탁금 이용료, 증권사와의 수수료·세금·배당 차이, 취소 여부 포함) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `adjustment_id` | 조정 번호 | bigint |  |  |
| `event_seq` | 원장 이벤트 순번 | bigint |  |  |
| `date` | 기록일 | date |  |  |
| `reason` | 조정 사유 (INTEREST 예탁금 이용료 / FEE 수수료 차이 / TAX 거래세 차이 / DIVIDEND 배당금 차이 / WITHHOLDING 원천징수 차이 / OTHER 기타) | text |  |  |
| `amount` | 금액 (세전, 예수금이 늘면 +, 줄면 -) | bigint |  |  |
| `tax` | 원천징수세액 (예탁금 이용료에서 뗀 세금) | bigint |  |  |
| `cash_amount` | 예수금 변동액 (금액 - 세금) | bigint |  |  |
| `memo` | 메모 (조정하는 이유) | text |  |  |
| `recon_result_id` | 이 조정으로 정리하는 대사 불일치 행 ID | bigint |  |  |
| `canceled_on` | 취소일 (취소되지 않았으면 비움) | date |  |  |
| `cancel_reason` | 취소 사유 | text |  |  |

### instrument_master_current_v — 종목 마스터 현재 (종목마다 가장 최근 이력 행) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `symbol` | 단축코드 | text |  |  |
| `listed` | 상장 여부 | boolean |  |  |
| `name` | 종목명 | text |  |  |
| `market` | 시장 | text |  |  |
| `sec_group` | 증권그룹 구분 | text |  |  |
| `isin` | 표준코드 (ISIN) | text |  |  |
| `lot` | 매매수량단위 | integer |  |  |
| `par_value` | 액면가 (원) | bigint |  |  |
| `listed_on` | 상장일 | date |  |  |
| `listed_shares_k` | 상장주수 (천 주) | bigint |  |  |
| `preferred` | 우선주 구분 | text |  |  |
| `spac` | 스팩 여부 | boolean |  |  |
| `halted` | 거래정지 여부 | boolean |  |  |
| `liquidation` | 정리매매 여부 | boolean |  |  |
| `managed` | 관리종목 여부 | boolean |  |  |
| `warning` | 시장경고 구분 | text |  |  |
| `valid_from` | 적용 시작일 | date |  |  |
| `load_id` | 적재 번호 | bigint |  |  |

### instrument_master_match_v — 등록 종목과 종목 마스터 대조 (원장이 쓰는 종목마다 한 행) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `symbol` | 종목코드 | text |  |  |
| `name` | 등록 종목명 | text |  |  |
| `market` | 등록 시장 | text |  |  |
| `asset_type` | 등록 자산 유형 | text |  |  |
| `master_name` | 마스터 종목명 | text |  |  |
| `master_market` | 마스터 시장 | text |  |  |
| `master_group` | 마스터 증권그룹 구분 | text |  |  |
| `listed` | 마스터 상장 여부 | boolean |  |  |
| `halted` | 거래정지 여부 | boolean |  |  |
| `liquidation` | 정리매매 여부 | boolean |  |  |
| `managed` | 관리종목 여부 | boolean |  |  |
| `warning` | 시장경고 구분 | text |  |  |
| `valid_from` | 마스터 적용 시작일 | date |  |  |
| `status` | 대조 결과 (MATCH 일치 / RENAMED 이름만 다름 / DIFFERENT 시장·구분 다름 / DELISTED 상장폐지 / MISSING 마스터에 없음) | text |  |  |

### user_rights_v — 현재 결재 권한 (사용자·계좌·권한마다 오늘 적용되는 최근 행, 부여된 것만) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `user_id` | 사용자 ID | text |  |  |
| `user_name` | 이름 | text |  |  |
| `account_id` | 계좌 ID (비어 있으면 모든 계좌) | text |  |  |
| `right_code` | 권한 | text |  |  |
| `max_order_value` | 1건 승인 한도 (원) | bigint |  |  |
| `self_approve` | 셀프 승인 허용 | boolean |  |  |
| `effective_from` | 적용 시작일 | date |  |  |
| `granted_by` | 부여한 사람 | text |  |  |
| `reason` | 사유 | text |  |  |
| `right_row_id` | 권한 행 번호 | bigint |  |  |

### app_users_v — 지금 사용자 (오늘 적용되는 최근 정보 행, 없으면 등록 때 이름·사용) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `user_id` | 사용자 ID | text |  |  |
| `name` | 이름 | text |  |  |
| `dept` | 부서 | text |  |  |
| `status` | 상태 | text |  |  |
| `status_from` | 상태 적용 시작일 | date |  |  |
| `created_by` | 등록한 사람 | text |  |  |
| `created_at` | 등록 시각 | timestamp with time zone |  |  |

### screen_roles_v — 지금 권한 그룹 (최근 버전 행) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `role_id` | 권한 그룹 ID | text |  |  |
| `name` | 권한 그룹명 | text |  |  |
| `description` | 설명 | text |  |  |
| `in_use` | 사용 여부 | boolean |  |  |
| `created_by` | 만든 사람 | text |  |  |
| `created_at` | 만든 시각 | timestamp with time zone |  |  |

### role_screens_v — 지금 그룹별 화면 권한 (그룹 × 화면마다 최근 행) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `role_id` | 권한 그룹 ID | text |  |  |
| `screen_id` | 화면번호 | text |  |  |
| `access` | 화면 권한 | text |  |  |
| `changed_by` | 바꾼 사람 | text |  |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |
| `row_id` | 행 번호 | bigint |  |  |

### user_roles_v — 지금 사용자 그룹 배정 (최근 행이 배정이고 그룹이 사용 중) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `user_id` | 사용자 ID | text |  |  |
| `role_id` | 권한 그룹 ID | text |  |  |
| `changed_by` | 배정한 사람 | text |  |  |
| `reason` | 사유 | text |  |  |
| `created_at` | 배정 시각 | timestamp with time zone |  |  |
| `row_id` | 행 번호 | bigint |  |  |

### login_status_v — 로그인 상태 (비밀번호 유무, 변경 필요, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤로 틀린 횟수) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `user_id` | 사용자 ID | text |  |  |
| `has_password` | 비밀번호 여부 | boolean |  |  |
| `must_change` | 변경 필요 여부 | boolean |  |  |
| `password_set_at` | 비밀번호 정한 시각 | timestamp with time zone |  |  |
| `last_login` | 마지막 로그인 | timestamp with time zone |  |  |
| `failures` | 틀린 횟수 | integer |  |  |

### order_requests_v — 주문 요청 현황 (요청마다 한 행, 상태는 결재 이력의 마지막 행과 줄별 전송 결과) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date |  |  |
| `request_no` | 요청 번호 | integer |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `order_type` | 주문 유형 | text |  |  |
| `created_by` | 작성자 | text |  |  |
| `created_at` | 작성 시각 | timestamp with time zone |  |  |
| `line_count` | 줄 수 | bigint |  |  |
| `amount` | 주문금액 합계 (지정가 줄만, 시장가 줄은 빠짐) | numeric |  |  |
| `status` | 상태 (PENDING 결재 대기 / APPROVED 승인·전송 대기 / REJECTED 반려 / CANCELED 취소 / SENT 전송 / SEND_FAILED 전송 실패 / SEND_UNKNOWN 결과 미확인 / EXPIRED 만료) | text |  |  |
| `approved_by` | 승인자 | text |  |  |
| `self_approved` | 셀프 승인 | boolean |  |  |
| `approved_at` | 승인 시각 | timestamp with time zone |  |  |
| `sent_lines` | 전송한 줄 수 | bigint |  |  |
| `failed_lines` | 전송 실패한 줄 수 | bigint |  |  |
| `last_reason` | 마지막 사유 | text |  |  |
| `status_at` | 상태 시각 | timestamp with time zone |  |  |
| `accepted_lines` | 증권사가 접수한 줄 수 | bigint |  |  |
| `rejected_lines` | 증권사가 거부한 줄 수 | bigint |  |  |
| `unknown_lines` | 보냈지만 접수 결과를 모르는 줄 수 (R-103) | bigint |  |  |

### valuation_prices_v — 평가가격 현황 (가격마다 한 행과 지금 상태) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `price_id` | 가격 번호 | bigint |  |  |
| `base_date` | 기준일 | date |  |  |
| `symbol` | 종목번호 | text |  |  |
| `price` | 가격 | numeric(12,4) |  |  |
| `price_type` | 가격 유형 | text |  |  |
| `source` | 출처 | text |  |  |
| `fv_level` | 공정가치 서열 | smallint |  |  |
| `note` | 비고 | text |  |  |
| `received_by` | 받은 사람 | text |  |  |
| `received_at` | 받은 시각 | timestamp with time zone |  |  |
| `status` | 상태 (공통코드 PRICE_STATUS) | text |  |  |
| `auto_accepted` | 자동 채택 | boolean |  |  |
| `decided_by` | 판정한 사람 | text |  |  |
| `reason` | 판정 사유 | text |  |  |
| `decided_at` | 판정 시각 | timestamp with time zone |  |  |

### bond_order_requests_v — 채권 주문 요청 현황 (요청마다 한 행, 상태는 결재 이력의 마지막 행과 주문 접수 결과) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date |  |  |
| `request_no` | 요청 번호 | integer |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `symbol` | 종목번호 | text |  |  |
| `side` | 매매구분 | text |  |  |
| `face` | 주문 액면 | bigint |  |  |
| `limit_price` | 지정가 | numeric(9,2) |  |  |
| `book_id` | 받을 장부 | text |  |  |
| `created_by` | 작성자 | text |  |  |
| `created_at` | 작성 시각 | timestamp with time zone |  |  |
| `status` | 상태 (공통코드 REQUEST_STATUS) | text |  |  |
| `approved_by` | 승인자 | text |  |  |
| `self_approved` | 셀프 승인 | boolean |  |  |
| `approved_at` | 승인 시각 | timestamp with time zone |  |  |
| `last_reason` | 마지막 사유 (반려·취소·만료·전송 실패·증권사 거부) | text |  |  |
| `client_id` | 이 요청으로 나간 채권 주문 | text |  |  |

### order_request_lines_v — 주문 요청 줄 현황 (줄마다 한 행, 전송 결과와 주문 ID) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date |  |  |
| `request_no` | 요청 번호 | integer |  |  |
| `line_no` | 줄 번호 | integer |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `order_type` | 주문 유형 | text |  |  |
| `symbol` | 종목코드 | text |  |  |
| `side` | 매매 구분 | text |  |  |
| `qty` | 수량 | bigint |  |  |
| `limit_price` | 지정가 | bigint |  |  |
| `amount` | 주문금액 (지정가 줄만) | bigint |  |  |
| `send_outcome` | 전송 결과 | text |  |  |
| `client_id` | 주문 ID | text |  |  |
| `send_reason` | 전송 실패 사유 | text |  |  |
| `sent_at` | 전송 시각 | timestamp with time zone |  |  |
| `ack_outcome` | 증권사 접수 결과 (ACCEPTED 접수 / REJECTED 거부, 비어 있으면 아직 모름) | text |  |  |
| `order_no` | 증권사 주문번호 | text |  |  |
| `ack_detail` | 접수 결과 내용 (거부 사유, 조회로 찾음 등) | text |  |  |
| `awaiting_ack` | 보냈지만 접수 결과를 모름 (R-103) | boolean |  |  |

### erp_exports_v — ERP 전송 현황 (내보내기마다 한 행, 무효 여부 포함) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `export_id` | 내보내기 번호 | bigint |  |  |
| `account_id` | 계좌 ID (비어 있으면 모든 계좌) | text |  |  |
| `date_from` | 시작일 | date |  |  |
| `date_to` | 종료일 | date |  |  |
| `unit` | 전표 단위 (ENTRY 건별 / DAY 일별 합계) | text |  |  |
| `company_code` | 회사코드 | text |  |  |
| `document_type` | 전표유형 | text |  |  |
| `mapping_sha256` | 매핑 파일 해시 | text |  |  |
| `documents` | 전표 수 | integer |  |  |
| `lines` | 줄 수 | integer |  |  |
| `debit_total` | 차변 합계 | bigint |  |  |
| `credit_total` | 대변 합계 | bigint |  |  |
| `file_name` | 파일 이름 | text |  |  |
| `file_sha256` | 파일 해시 | text |  |  |
| `created_by` | 내보낸 사람 | text |  |  |
| `created_at` | 내보낸 시각 | timestamp with time zone |  |  |
| `status` | 상태 (EXPORTED 내보냄 / VOIDED 무효) | text |  |  |
| `void_reason` | 무효 사유 | text |  |  |
| `voided_by` | 무효 처리자 | text |  |  |
| `voided_at` | 무효 처리 시각 | timestamp with time zone |  |  |

### close_checks_last_v — 계좌·영업일마다 마지막 마감 점검 결과 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `check_date` | 영업일 | date |  |  |
| `check_id` | 점검 번호 | bigint |  |  |
| `day_state` | 그날 상태 (DONE 점검 완료 / OPEN 진행 중 / ATTENTION 확인 필요) | text |  |  |
| `done` | 끝난 필수 단계 수 | integer |  |  |
| `steps` | 필수 단계 수 | integer |  |  |
| `command` | 점검한 명령 | text |  |  |
| `checked_by` | 점검한 사람 | text |  |  |
| `checked_at` | 점검 시각 | timestamp with time zone |  |  |

### institution_loads_v — 기관 외부 적재와 그 상태·차이 건수 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `load_id` | 적재 번호 | bigint |  |  |
| `source` | 출처 | text |  |  |
| `as_of` | 기준일 | date |  |  |
| `fetched_at` | 받은 시각 | timestamp with time zone |  |  |
| `sha256` | 받은 파일 SHA-256 | text |  |  |
| `file_rows` | 파일 행 수 | integer |  |  |
| `created_at` | 차이 저장 시각 | timestamp with time zone |  |  |
| `status` | 상태 | text |  |  |
| `new_count` | 신규 | bigint |  |  |
| `change_count` | 변경 | bigint |  |  |
| `unmatched_count` | 못 맞춤 | bigint |  |  |
| `ended_at` | 처리 시각 | timestamp with time zone |  |  |
| `ended_by` | 처리한 사람 | text |  |  |
| `reason` | 사유 | text |  |  |

### ledger_books_v — 장부와 지금 매핑된 계좌 (매핑 안 됐으면 계좌 비움) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `book_id` | 장부 ID | text |  |  |
| `company_id` | 법인 ID | text |  |  |
| `account_id` | 매핑 계좌 ID | text |  |  |
| `purpose` | 보유 목적 | text |  |  |
| `fund_source` | 자금 출처·사업부 | text |  |  |
| `name` | 장부명 | text |  |  |
| `is_default` | 기본 장부 여부 | boolean |  |  |
| `opened_on` | 개설일 | date |  |  |
| `created_by` | 만든 사람 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |
| `map_by` | 마지막 매핑 변경한 사람 | text |  |  |
| `map_at` | 마지막 매핑 변경 시각 | timestamp with time zone |  |  |

### order_line_books_v — 요청 줄의 장부별 수량 (장부 배분이 없으면 계좌 기본 장부에 전부) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 주문일 | date |  |  |
| `request_no` | 요청 번호 | integer |  |  |
| `line_no` | 줄 번호 | integer |  |  |
| `book_id` | 장부 ID | text |  |  |
| `qty` | 배분 수량 | bigint |  |  |
| `specified` | 장부 배분으로 정함 여부 (거짓이면 기본 장부) | boolean |  |  |

### group_orders_v — 그룹 주문의 지금 상태 (승인 대기·전송 가능·전송·막힘) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `group_date` | 그룹 주문일 | date |  |  |
| `group_no` | 그룹 주문 번호 | integer |  |  |
| `side` | 매매구분 | text |  |  |
| `total_amount` | 총 주문금액 | bigint |  |  |
| `created_by` | 작성자 | text |  |  |
| `created_at` | 작성 시각 | timestamp with time zone |  |  |
| `requests` | 계좌 수 | integer |  |  |
| `approved` | 승인 계좌 수 | integer |  |  |
| `status` | 그룹 상태 | text |  |  |

### allocation_ratios_v — 배분 비율표의 지금 상태 (구성, 사용 여부, 계좌 기본 여부) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `ratio_id` | 비율표 ID | text |  |  |
| `account_id` | 계좌 ID | text |  |  |
| `name` | 비율표명 | text |  |  |
| `books` | 구성 (장부명 비율) | text |  |  |
| `in_use` | 사용 여부 | boolean |  |  |
| `is_default` | 기본 비율표 여부 | boolean |  |  |
| `created_by` | 만든 사람 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |

### account_allocation_v — 계좌별 지금 배분 여부 (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `account_id` | 계좌 ID | text |  |  |
| `uses_books` | 장부 배분 여부 | boolean |  |  |
| `changed_at` | 마지막 변경 시각 | timestamp with time zone |  |  |
| `reason` | 마지막 변경 사유 | text |  |  |
| `actor` | 바꾼 사람 | text |  |  |

### accounts_chart_v — 계정과목 (현재 값: 변경 이력의 마지막 행) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `code` | 계정코드 | text |  |  |
| `name` | 계정명 | text |  |  |
| `normal_side` | 정상잔액 방향 (D 차변 / C 대변) | character(1) |  |  |
| `in_use` | 사용 여부 | boolean |  |  |
| `parent_code` | 상위 계정 | text |  |  |
| `changed_at` | 마지막 변경 시각 | timestamp with time zone |  |  |

### saved_baskets_v — 저장 바스켓 현재 (바스켓마다 마지막 판) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `basket_id` | 바스켓 ID | text |  |  |
| `version` | 판 | integer |  |  |
| `name` | 바스켓 이름 | text |  |  |
| `note` | 메모 | text |  |  |
| `in_use` | 사용 | boolean |  |  |
| `set_by` | 저장한 사람 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |
| `line_count` | 종목 수 | integer |  |  |

### market_hours_v — 날짜별 거래시간 현재 (날짜마다 마지막 판) (뷰)

| 컬럼 | 한글명 | 타입 | 필수 | 키 |
|---|---|---|---|---|
| `trade_date` | 거래일 | date |  |  |
| `version` | 판 | integer |  |  |
| `open_time` | 개장 시각 | time without time zone |  |  |
| `close_time` | 마감 시각 | time without time zone |  |  |
| `note` | 사유 | text |  |  |
| `in_use` | 사용 | boolean |  |  |
| `set_by` | 등록한 사람 | text |  |  |
| `created_at` | 기록 시각 | timestamp with time zone |  |  |

## 변경 이력

| 버전 | 일자 | 변경 내용 |
|---|---|---|
| v1.0 | 2026-11-21 | 최초 공개. 원장(이벤트·분개·보유·예수금), 계정과목, 종목, 주문 의도·접수, 증권사 응답 원본, 대사 결과 11개 테이블과 뷰 3개. 전 컬럼 한글 명칭. |
| v1.1 | 2026-11-21 | `oms_order_acks.order_no` 유일 제약 제거(증권사 주문번호는 영업일마다 다시 시작될 수 있음, 조회용 인덱스로 대체). 체결 ID를 `YYYYMMDD-주문번호-순번`으로 변경. |
| v2.0 | 2026-11-22 | 다계좌(스펙 D7). 고객 `customers`, 위탁계좌 `trading_accounts`, 계좌 상태 이력 `account_status_history` 신설. 원장·주문·대사 7개 테이블에 `account_id` 추가(파생 행은 이벤트와 같은 계좌만 참조하도록 복합 FK), 체결 ID 유일 범위를 계좌 안으로 변경. 뷰 3개를 계좌별로 바꾸고 `account_status_v`, `customer_positions_v` 추가. 마이그레이션 적용 기록 `schema_migrations` 포함. 기존 DB는 마이그레이션 `0001_multi_account`로 올림(기존 행 변경 없음). |
| v2.1 | 2026-11-22 | 공통코드. 코드 그룹 `code_groups`와 코드 `common_codes` 신설(마이그레이션 `0002_common_codes`). 스키마 제약과 프로그램에 흩어져 있던 코드 18개 그룹(계좌 상태, 대사 결과·항목·원인, 이벤트·전표 유형 등)에 코드명을 붙였다. 코드는 지우지 않고 이름을 바꾸거나 끄기만 한다(DB 트리거). 계정과목은 원장이 직접 참조하므로 전용 테이블 `accounts_chart`에 그대로 둔다. 기존 테이블과 기존 행은 바뀌지 않는다. |
| v2.2 | 2026-11-23 | 일 마감(스펙 D6, R-77~79). 마감 기록 `day_closes` 신설(마감 이벤트마다 한 행, 그날의 확정 순자산·좌수·기준가). 마감일과 그 이전 날짜로는 전표(`journal_entries`)·예수금 행(`cash_ledger`)·마감 행이 더 들어가지 않도록 DB 트리거 `ministp_forbid_closed_day` 추가. 뷰 `last_close_v`(계좌별 마지막 마감), `abor_positions_v`(마감 시점 보유), `unclosed_events_v`(마감 뒤 이벤트) 추가. 공통코드에 이벤트 유형 `LateExecutionEvent`·`DayClosedEvent`, 전표 유형 `LATE_EXECUTION` 추가. 기존 DB는 마이그레이션 `0003_day_close`로 올림(기존 행 변경 없음). |
| v2.3 | 2026-11-23 | 감사 로그(R-85~87). `audit_log` 신설(마이그레이션 `0004_audit_log`): 밖에서 시스템에 한 일(주문, 주문 취소, 일일 마감, 장부 마감, 불일치 판단, 종목·고객·계좌 등록, 계좌 상태와 공통코드 변경, 마이그레이션)마다 한 행, 처리된 것뿐 아니라 규칙이 거부한 요청과 실패한 요청도 남긴다. 번호·시각·해시는 DB 트리거 `ministp_audit_chain`이 채우고, 각 행은 앞 행의 해시를 이어 받아(`ministp_audit_hash`, SHA-256) 가운데 행을 고치거나 지우면 `verify`가 찾아낸다. 수정·삭제·비우기 금지 테이블 15개. 공통코드 그룹 3개(감사 로그 경로·결과·행위) 추가. 기존 데이터는 바뀌지 않는다. |
| v2.4 | 2026-11-23 | 권리처리: 현금배당(R-57~59). 권리 원장 `corporate_actions` 신설(마이그레이션 `0005_corporate_actions`): 종목별 배당기준일·지급일·주당 배당금을 한 번 등록하고, 잘못된 권리는 고치지 않고 취소 행으로 무효로 한다. 뷰 `corporate_actions_v`(취소 여부 포함), `dividends_v`(계좌별 인식·입금·취소 현황, 원장 이벤트에서 읽음) 추가. 배당 인식·입금·취소는 원장 이벤트로 남고 분개와 예수금 행은 기존 테이블에 들어간다. 수정·삭제·비우기 금지 테이블 16개. 공통코드 그룹 2개(권리 유형, 배당 상태)와 이벤트·전표·예수금 사유·감사 행위 코드 10개 추가. 기존 데이터는 바뀌지 않는다. |
| v2.5 | 2026-11-23 | 입출금·대체(R-56, R-61, R-64, R-65). 테이블은 그대로다. 뷰 `cash_movements_v`(계좌에 넣거나 뺀 돈: 입금, 출금, 대체 입금, 대체 출금), `transfers_v`(계좌 간 대체의 보낸 쪽과 받은 쪽을 한 행으로) 추가, 둘 다 원장 이벤트에서 읽는다. `ledger_events`에 부분 유일 인덱스 `ledger_events_transfer_key` 추가(대체 번호 하나에 보낸 쪽 이벤트 하나, 받은 쪽 이벤트 하나). 출금과 대체는 원장 이벤트로 남고 분개와 예수금 행은 기존 테이블에 들어간다. 공통코드에 이벤트·전표·예수금 사유·감사 행위 코드 12개 추가(마이그레이션 `0006_cash_movements`). 기존 데이터는 바뀌지 않는다. |
| v2.6 | 2026-11-23 | 수동 조정(R-66). 테이블은 그대로다. 뷰 `adjustments_v`(조정과 그 취소를 한 행으로: 사유, 금액, 세금, 예수금 변동액, 메모, 정리하는 대사 불일치 행, 취소일) 추가, 원장 이벤트에서 읽는다. `ledger_events`에 부분 유일 인덱스 `ledger_events_adjustment_key` 추가(조정 번호 하나에 조정 이벤트 하나, 취소 이벤트 하나). 계정과목 세 개 추가: 이자수익(4040), 잡이익(4090), 잡손실(5090). `accounts_chart.code`에 채번 규칙 제약 추가(첫째 자리 1~5인 숫자 4자리, 스펙 D4). 공통코드 그룹 1개(수동 조정 사유)와 이벤트·전표·예수금 사유·감사 행위·조정 사유 코드 14개 추가(마이그레이션 `0007_adjustments`). 기존 데이터는 바뀌지 않는다. |
| v2.7 | 2026-11-24 | 종목 마스터 이력(R-94, R-95). 적재 기록 `master_loads`(KIS 마스터 파일을 넣은 기준일마다 한 행, 두 파일의 SHA-256과 신규·변경·빠짐 건수)와 종목 마스터 이력 `instrument_master`(시장 전 종목, 속성이 바뀐 날에만 한 행: 종목명, 시장, 증권그룹, 매매수량단위, 액면가, 상장주수, 거래정지·정리매매·관리종목·시장경고) 신설, 둘 다 수정·삭제·비우기 금지(테이블 18개). 파일에서 빠진 종목은 상장 여부가 거짓인 행으로 남는다. 가격(기준가, 시가총액, 거래량)은 담지 않는다. 등록 종목 `instruments`와는 FK로 묶지 않고 뷰 `instrument_master_current_v`(종목마다 최근 행), `instrument_master_match_v`(등록 종목과 마스터 대조) 추가. 공통코드 그룹 2개(증권그룹 구분, 종목 마스터 대조 결과)와 감사 행위 `MASTER_LOAD` 추가(마이그레이션 `0008_instrument_master`). 기존 데이터는 바뀌지 않는다. |
| v2.8 | 2026-11-24 | (초안, 운영 적용 전에 v2.9로 바뀜) 주문 결재(스펙 D9, R-99~101). 사용자 `app_users`(지금은 PC 로그인 이름이 ID), 결재 권한 이력 `user_rights`(주문 작성·주문 승인·권한 관리, 계좌별 또는 모든 계좌, 1건 승인 한도, 셀프 승인 허용, 적용 시작일, 부여·회수마다 한 행), 주문 요청 `order_requests`(주문일, 묶음 번호와 줄 번호, 종목·매매·수량·지정가, 작성자), 결재 이력 `order_approvals`(요청·승인·반려·취소·전송·전송 실패·만료마다 한 행, 그때의 묶음 검증 결과, 전송한 주문 ID) 신설, 넷 다 수정·삭제·비우기 금지(테이블 22개). 결재 순서는 DB 트리거 `ministp_order_approval_flow`가 지킨다(요청 다음에만 승인·반려, 승인 다음에만 전송, 요청과 취소는 작성자만, 셀프 승인 표시는 DB가 채움, 같은 요청은 잠그고 처리). 주문 ID 하나에 전송 기록 하나(부분 유일 인덱스). 뷰 `user_rights_v`(오늘 적용되는 권한), `order_requests_v`(요청마다 상태) 추가. 공통코드 그룹 3개(결재 권한, 결재 행위, 주문 요청 상태)와 감사 행위 7개 추가(마이그레이션 `0009_order_approval`). 기존 데이터는 바뀌지 않는다. |
| v2.9 | 2026-11-24 | 주문 결재 요청 번호 체계(11/24 사용자 피드백, v2.8 초안을 적용 전에 고침). 요청 키를 `Q날짜-순번` 글자에서 주문일 + 요청 번호(주문일마다 1부터, 계좌와 무관)로 바꾸고, 주문 유형 `order_type`(단건 SINGLE / 바스켓 BASKET)을 따로 둔다. 바스켓은 종목마다 요청이 아니라 요청 한 건이다: 종목 줄은 새 테이블 `order_request_lines`(요청 뒤에는 줄을 더하지 못함, 트리거 `ministp_order_lines_fixed`), 묶음 번호 `batch_id`는 없앤다. 결재 이력 `order_approvals`는 요청 단위(요청·승인·반려·취소·만료), 전송은 새 테이블 `order_sends`에 줄마다 한 번(전송·전송 실패, 주문 ID 유일, 승인 다음에만: 트리거 `ministp_order_send_flow`). 한 줄이라도 나간 요청은 취소·만료하지 않는다. 뷰 `order_requests_v`(요청마다 상태, 줄 수, 금액 합계, 전송·실패 줄 수)를 바꾸고 `order_request_lines_v`(줄마다 전송 결과) 추가. 수정·삭제·비우기 금지 테이블 24개. 공통코드 그룹 2개(주문 유형, 전송 결과) 추가, 결재 행위에서 전송·전송 실패를 뺀다. 마이그레이션은 `0009_order_approval` 하나(v2.7 → v2.9). |
| v2.10 | 2026-11-24 | 주문 결과 미확인 처리(R-103). 테이블은 그대로다. 뷰 `order_requests_v`가 증권사 접수 결과(`oms_order_acks`)를 함께 읽어서 상태에 결과 미확인 `SEND_UNKNOWN`(보낸 줄 가운데 답이 없는 줄이 있음)을 더하고, 전송한 줄을 다시 증권사가 접수·거부한 줄로 나누며(접수·거부·미확인 줄 수 컬럼 추가), 모든 줄이 거부되면 전송 실패로 본다. 뷰 `order_request_lines_v`에 접수 결과·증권사 주문번호·내용·결과 대기 여부 컬럼 추가. 공통코드에 요청 상태 `SEND_UNKNOWN`과 감사 행위 `ORDER_CONFIRM`(사람이 답 없던 주문을 확인) 추가(마이그레이션 `0010_send_unknown`). 기존 데이터는 바뀌지 않는다. |
| v2.11 | 2026-11-25 | ERP 전송 이력(R-104, 초안). ERP 전송 이력 `erp_exports`(`erp export`가 만든 파일마다 한 행: 계좌, 기간, 전표 단위, 회사코드·전표유형, 매핑 파일 해시, 전표 수·줄 수·차대 합계, 파일 이름과 SHA-256, 내보낸 사람), 전송 전표 `erp_export_docs`(파일에 든 증빙번호마다 한 행: 계좌, 전표일자), 전송 무효 `erp_export_voids`(ERP가 받지 않은 파일, 사유) 신설, 셋 다 수정·삭제·비우기 금지(테이블 27개). 무효가 아닌 내보내기에 이미 든 증빙번호와, 같은 계좌·같은 날을 다른 단위(건별 ↔ 일별 합계)로 낸 전표는 DB 트리거 `ministp_erp_doc_once`가 거부한다(계좌·날마다 잠그고 읽음). 뷰 `erp_exports_v`(무효 여부 포함) 추가. 공통코드 그룹 2개(ERP 전표 단위, ERP 전송 상태)와 감사 행위 `ERP_EXPORT`, `ERP_EXPORT_VOID` 추가(마이그레이션 `0011_erp_exports`). 기존 데이터는 바뀌지 않는다. |
| v2.12 | 2026-11-25 | 마감 점검 단계 기준과 점검 결과 이력(R-105, 초안). 단계 기준 `close_steps`(단계 코드마다 한 행: 이름, 순서, 사용 여부, 필수 여부, 상세 화면, 적용 자산 유형, 설명. 고칠 수 있지만 지우거나 코드를 바꾸지 못함: 트리거 `ministp_guard_close_steps`) 신설, 기본 단계 9개(결제, 주문·체결, 배당, 시세, 기준가, 증권사 대사, 일 마감, ERP 전송(선택), 원장 내부 대사)를 넣는다. 점검 결과 `close_checks`(점검할 때마다 계좌·영업일마다 한 행: 그날 상태, 끝난 필수 단계 수, 점검한 명령과 사람)와 `close_check_steps`(그 점검의 단계마다 한 행: 그때의 이름·필수 여부, 상태, 내용) 신설, 둘 다 수정·삭제·비우기 금지(테이블 29개). 뷰 `close_checks_last_v`(계좌·영업일마다 마지막 점검) 추가. 공통코드 그룹 2개(마감 점검 단계 상태, 마감 점검 일 상태)와 감사 행위 `CLOSE_STEP_SET` 추가(마이그레이션 `0012_close_steps`). 기존 데이터는 바뀌지 않는다. (11/29 초안 수정: NAV 단계 이름 기준가 → 순자산, 구조 변경 없음) |
| v2.13 | 2026-11-25 | 계정과목표 v2: 법인 장부 기준(스펙 D4 v2, `docs/spec/05-chart-of-accounts-v2.md`, 초안). 계정과목 `accounts_chart`에 사용 여부 `in_use` 추가. 이름 변경(코드는 그대로): 1010 예수금 → 증권예치금, 1100 FVPL 주식 → FVPL 금융자산, 1110 FVPL 주식 평가조정 → FVPL 금융자산 평가조정, 3010 투자원금 → 본사 자금 대체, 4030 배당수익 → 배당금수익. 계정 추가: 1040 선납세금(원천징수 법인세, 자산), 4050 분배금수익(ETF 분배금). 5050 법인세등(원천징수)은 사용 중지(지난 전표가 가리키므로 행은 남김), 사용 중지한 계정으로는 새 분개 줄이 들어가지 않는다(트리거 `ministp_account_in_use`). 마이그레이션 `0013_chart_v2`(`changes-data: accounts_chart`, 이름과 사용 여부만 바뀌고 전표는 그대로). |
| v2.14 | 2026-11-26 | 고객을 법인으로(스펙 D7 v2, 11/26 사용자 결정, 초안). 계좌 위의 층은 리테일 위탁 고객이 아니라 장부를 가진 법인(회사)이다(D9). 이름 변경: `customers` → `companies`, `customer_id` → `company_id`(`companies`, `trading_accounts`, 뷰 `account_status_v`), 뷰 `customer_positions_v` → `company_positions_v`. 값과 규칙(C와 숫자 4자리)은 그대로이고 C는 Company로 읽는다. 법인 ERP 회사코드 이력 `company_erp_codes`(법인마다 코드와 적용시작일, 바꿀 때마다 한 행, 수정·삭제·비우기 금지, 테이블 30개) 신설. ERP 일반전표 파일의 회사코드는 줄마다 그 계좌 법인의 그날 코드, 없으면 매핑 파일의 값. 감사 행위 `COMPANY_ADD`, `COMPANY_ERP_CODE` 추가, `CUSTOMER_ADD`는 지난 기록용으로 이름만 바꿈. 마이그레이션 `0014_companies`(`renames` 머리말: 바뀐 이름으로 다시 지문을 떠서 기존 행이 그대로인지 확인, `changes-data: common_codes`). |
| v2.15 | 2026-11-29 | 법인 정보 이력(스펙 D7 v2, 11/29 사용자 결정, 초안). 법인 테이블은 등록 때의 별칭만 두고 추가 전용이라, 법인명·사업자등록번호(숫자 10자리, 없으면 비움)·결산월(1~12, 기본 12)을 적용시작일과 함께 쌓는 `company_profiles` 신설(바꿀 때마다 전체 정보 한 행, 수정·삭제·비우기 금지, 테이블 31개). 화면·명령은 그날의 법인명, 없으면 별칭. 감사 행위 `COMPANY_PROFILE` 추가. 마이그레이션 `0015_company_profiles`(`changes-data: common_codes`, 기존 행은 그대로). |
| v2.16 | 2026-11-30 | 투자 지침(스펙 R-107, D9 더할 것 2, 초안). `limit_kinds`(한도 종류: 사용자가 만들고 이름·위반 기준·근거·사용·순서·설명을 고침, 계산 방식 SYMBOL_WEIGHT·TOTAL_STOCK·DAILY_BUY·ORDER_VALUE·OWNERSHIP·PRICE_DEVIATION·FLAGGED_BUY 하나, 코드·계산 방식 변경과 삭제는 트리거가 막음, 처음 일곱은 계산 방식과 같은 코드), `investment_guides`(지침: ID G+숫자 2자리, 이름, 설명), `guide_limits`(지침의 한도 이력: 종류는 limit_kinds 참조, 값이 비면 한도 없음, 단위는 종류의 계산 방식을 따름(%는 100 이하, 금액은 원 단위, 주의 종목은 1, 트리거)), `account_guides`(계좌 매핑 이력, 지침 ID는 비지 않고 G00이 지침 없음) 신설. 뒤의 셋은 사유·정한 사람, 수정·삭제·비우기 금지(트리거). 공통코드 그룹 LIMIT_MEASURE(계산 방식, 코드 일곱)와 감사 행위 GUIDE_ADD·LIMIT_SET·GUIDE_ASSIGN·LIMIT_KIND_ADD·LIMIT_KIND_SET. G00 지침 없음(한도를 넣을 수 없음, CHECK)과 기본 지침 G01(종목당 30%)을 만들고 있던 계좌를 개설일부터 매핑하므로 동작은 전과 같다. 기존 행은 그대로. |
| v2.17 | 2026-11-30 | 거래량 대비 비율(스펙 R-107 v1.51, 초안). `master_volumes`(적재별 종목 전일 거래량: 적재 번호, 종목코드, 전일 거래량, 수정·삭제·비우기 금지) 신설. 종목 마스터 이력은 속성이 바뀐 날에만 한 행이라 매일 바뀌는 거래량은 따로 둔다. `limit_kinds.measure`에 VOLUME_SHARE(거래량 비율, %)를 더하고 비율 단위 CHECK와 한도 단위 트리거 함수에 넣음. 한도 종류 VOLUME_SHARE(값 없음)와 공통코드 LIMIT_MEASURE 코드 하나. 기존 행은 그대로. |
| v2.18 | 2026-11-30 | 일괄 업로드(R-108, 초안). 법인이 가진 기준정보(법인·위탁계좌·사용자·결재 권한·한도 종류·투자 지침·지침 한도·계좌 지침)를 엑셀·CSV 한 파일로 넣은 이력: 업로드마다 한 행 `upload_batches`(파일 이름·해시, 적용·거부, 새로·바뀜·같음·오류 건수, 올린 사람)와 행별 결과 `upload_rows`(종류, 파일 행 번호, 키, 처리, 바뀌는 값 [전, 후], 오류 사유) 신설, 둘 다 수정·삭제 금지. 공통코드 그룹 3개(업로드 종류·행 처리·결과)와 감사 행위 `UPLOAD` 추가. 넣는 일은 지금 명령과 같은 함수가 해서 기존 테이블은 바뀌지 않는다. 마이그레이션 `0018_uploads`. |
| v2.19 | 2026-11-30 | 법인 계정과목표와 분개 모형 줄 매핑(R-109, 11/30 사용자 '줄마다 법인 계정 매핑', 초안). 원장은 MiniSTP 계정으로 분개하고 ERP 전표·화면의 계정은 법인이 올린 표로 정한다. `company_accounts`(법인 계정과목표 이력: 계정코드, 계정명, 정상잔액, 사용), `company_account_maps`(계정 매핑 이력: MiniSTP 계정 → 법인 계정), `company_template_maps`(모형 줄 매핑 이력: 모형 + 차대 + MiniSTP 계정 + 자산유형 조건 → 법인 계정(비면 예외 끔), 적요), `company_erp_settings`(전표유형·통화 이력) 신설, 넷 다 적용시작일·사유·기록한 사람, 수정·삭제 금지. `upload_rows`에 경고 열(`warning`)을 더하고 업로드 종류 CHECK에 넷을 더함. 공통코드 UPLOAD_KIND 넷과 감사 행위 `COMPANY_MAPPING`. 기존 행은 그대로. 마이그레이션 `0019_company_mapping`. |
| v2.20 | 2026-11-30 | 기초 잔고(R-110, 법인 도입 마이그레이션 PR 3, 초안). 법인 장부가로 올린 계좌의 원장 첫날 기록 `account_openings`(계좌마다 한 행: 기준일, 예수금, 종목 수, 첫·마지막 이벤트 번호, 올린 사람, 수정·삭제 금지) 신설. 원장에는 기존 이벤트(입금, 기초 보유)로 들어가고 기초 보유 이벤트 payload에 증권사 매입금액(`broker_cost`, 다를 때만)이 붙는다. ERP 내보내기는 이 범위의 전표를 뺀다. 업로드 종류 CHECK에 OPENING, 공통코드 하나. 기존 행은 그대로. 마이그레이션 `0020_openings`. |
| v2.21 | 2026-11-30 | 계좌별 수수료율(R-111, 법인 도입 마이그레이션 PR 4, 초안). 계좌 수수료율 이력 `account_fee_rates`(계좌, 적용시작일, 수수료율(소수, 1% 미만), 절사 단위(1·10·100원), 사유, 올린 사람, 수정·삭제 금지) 신설. 원장은 체결일에 적용 중인 행으로 위탁수수료를 계산하고, 행이 없는 계좌나 첫 행 전에는 시스템 기본값. 같은 계좌·같은 날은 나중 행이 이기고, 이미 체결이 있는 날에는 더하지 못함(프로그램 검사). 세율은 그대로 시스템 공통. 업로드 종류 CHECK에 FEE_RATE, 공통코드 둘(업로드 종류, 감사 행위). 기존 행은 그대로. 마이그레이션 `0021_fee_rates`. |
| v2.22 | 2026-11-30 | 공통코드명 일괄 변경(R-112, 법인 도입 마이그레이션 PR 5, 초안). 테이블은 그대로다. 업로드 종류 CHECK에 COMMON_CODE, 공통코드 하나(업로드 종류). 코드명 변경은 기존 `common_codes` 행을 고치고 이전 이름은 감사 로그(CODE_RENAME)에 남는다. 기존 행은 그대로. 마이그레이션 `0022_common_code_upload`. |
| v2.23 | 2026-11-30 | 기관 마스터(스펙 R-113·R-114, 11/30 사용자: 범위는 금융기관뿐 아니라 평가사·일반기업까지, 기관 ID는 기관 구분 글자 + 상세 분류 글자 + 순번, 일반기업의 상세 분류는 업종(KSIC) 대분류, 상장은 구분과 따로 이벤트 이력, 초안). `institutions`(기관 ID 두 글자 + 순번 5자리, 기관 구분, 상세 분류: ID 앞 두 글자 = 상세 분류, 상세 분류 첫 글자 = 구분은 DB 제약), `institution_listings`(상장 이력: 시장 KOSPI·KOSDAQ·KONEX, 거래코드 = 종목코드, 이벤트 상장·시장 이전·상장 폐지), `institution_industries`(업종 KSIC 코드·업종명·업태 이력, 일반기업 ID 둘째 글자는 등록 때 업종 대분류, 모르면 BZ), `institution_profiles`(기관명 이력), `institution_roles`(역할마다 켬·끔 이력: 우리 법인·발행사·운용사·증권사·은행·평가사·신용평가사·거래상대방), `institution_ids`(식별자 종류·값·출처·적재 번호 이력: 법인등록번호, 사업자등록번호, DART 고유번호, 금감원 고유번호, 금융공동망 기관코드, LEI, 증권사 코드), `instrument_issuers`(종목의 발행사, ETF는 운용사), `company_institutions`(우리 법인과 그 기관), 외부 적재 `institution_loads`·`institution_load_items`·`institution_load_ends`와 뷰 `institution_loads_v`. 모두 수정·삭제·비우기 금지. 공통코드 그룹 열하나(기관 구분, 기관 상세 분류, 기관 역할, 기관 식별자 종류, 기관 정보 출처, 상장 시장, 상장 이벤트, 기관 적재 차이, 기관 적재 상태, 기관 적재 출처, 기관 적재 결과)과 감사 행위 열. 기존 테이블은 그대로이고, 0023이 계좌의 증권사 코드마다 증권사(FS00001부터), 법인마다 업종 미분류 일반기업(BZ00001부터) 기관을 만든다(마이그레이션 `0023_institutions`). |
| v2.24 | 2026-12-01 | 배분 장부와 주문 줄 배분(스펙 R-120, 12/1 사용자 결정: 비금융 법인의 세 가지 활용(보유 목적별, 사업부·자금 출처별, 그룹 공동 매수)을 위한 배분 층, 그룹 공동 매수는 법인별 계좌로 주문 전 분할, 초안). 장부 `ledger_books`(장부 ID B+숫자 4자리, 법인, 거래 계좌, 보유 목적 FVPL·FVOCI, 자금 출처·사업부 코드, 장부명, 기본 장부 여부, 개설일: 장부 법인 = 계좌 법인은 트리거 `ministp_book_company`, 계좌마다 기본 장부 하나는 부분 유일 인덱스, 기본 장부는 FVPL)와 장부 배분 `order_request_allocations`(요청 줄 × 장부 × 수량: 요청 계좌의 장부만(`ministp_allocation_book`), 결재 요청 뒤에는 더하지 못함(줄과 같은 `ministp_order_lines_fixed`), 결재 요청 때 장부 배분이 있는 줄은 합계 = 줄 수량(`order_approvals`의 `ministp_allocation_complete`)) 신설, 체결 배분 `execution_allocations`(체결 × 장부: 수량·수수료·세금과 근거 요청 줄, 원장이 체결 이벤트를 기록하는 같은 트랜잭션에서 누적 목표 방식으로 남김) 신설, 배분 비율표 `allocation_ratios`(비율표 ID P+숫자 4자리, 계좌, 비율표명)와 비율표 장부별 비율 `allocation_ratio_books`(장부 × %: 비율표 계좌의 장부만(`ministp_ratio_book`), 합계 100%는 트랜잭션 끝에 확인하는 지연 트리거 `ministp_ratio_total`), 비율표 이력 `allocation_ratio_events`(DEFAULT 기본으로·NO_DEFAULT 기본 없앰·STOP 사용 중지, 그 계좌의 비율표만) 신설, 장부 배분에 근거 비율표 `ratio_id`(장부를 정하지 않은 매수 줄을 결재 요청 때 비율표로 나눠 수량을 고정한 줄). 계좌 배분 여부 이력 `account_allocation_history`(계좌 × Y/N × 사유: 행이 없으면 N, 마지막 행이 지금 값, 기본 장부가 아닌 장부와 비율표는 Y 계좌에만(`ministp_allocation_on`), 뷰 `account_allocation_v`) 신설. 일곱 테이블 모두 수정·삭제·비우기 금지(테이블 61개). 뷰 `order_line_books_v`(줄마다 실제로 나눌 장부별 수량, 장부 배분이 없으면 기본 장부에 전부)와 `allocation_ratios_v`(비율표 구성, 사용 여부, 계좌 기본 여부: 그 계좌의 마지막 DEFAULT·NO_DEFAULT 이벤트). 공통코드 그룹 BOOK_PURPOSE(보유 목적)와 FUND_SOURCE(자금 출처·사업부, 법인이 코드 관리에서 더하는 그룹, 시작은 GENERAL 일반 자금)와 RATIO_EVENT(비율표 이벤트), 감사 행위 `BOOK_ADD`·`RATIO_ADD`·`RATIO_DEFAULT`·`RATIO_STOP`·`ACCOUNT_ALLOCATION`. 마이그레이션 `0024_books`가 있는 계좌마다 기본 장부(B0001부터 계좌 ID 순)를 만든다. 장부별 보유·분개는 계좌 원장 이벤트와 체결 배분에서 다시 계산하는 보기라 테이블이 없다. 기존 행은 그대로. 12/2 추가(12/2 사용자 결정, 적용 전 초안이라 같은 버전): 미배분 체결 `unallocated_executions`(배분 계좌에서 결재 요청 줄을 찾지 못한 체결, 체결 ID·체결일·종목·매매구분·수량, 수정·삭제 금지)와 체결 배분의 지정자 `assigned_by`·지정 사유 `assign_reason`(둘 다 있거나 둘 다 비고, 요청 줄과 함께 있을 수 없음), 감사 행위 `FILL_ASSIGN`. 12/2 '4번' 추가(같은 버전): 배분 정정 `allocation_fixes`(요청일·정정 번호, 체결, 빼는 장부·받는 장부, 수량, 사유, 요청한 사람: 두 장부는 그 계좌의 것, 받는 장부는 FVOCI가 아님(`ministp_fix_books`))와 배분 정정 결정 `allocation_fix_decisions`(승인·반려, 결정한 사람, 사유(반려는 필수): 승인은 요청한 사람이 아닌 사람만(`ministp_fix_decider`)) 신설, 둘 다 수정·삭제 금지(테이블 70개), 뷰 `allocation_fixes_v`(결정이 없으면 요청). 공통코드 그룹 ALLOC_FIX_STATUS와 감사 행위 `FIX_REQUEST`·`FIX_APPROVE`·`FIX_REJECT`. 마감 점검 단계 `BOOKS`(장부 배분)를 증권사 대사 다음에 더하고 뒤 단계 순서를 하나씩 민다. 12/2 '7번' 추가(같은 버전): 장부 지침 매핑 `book_guides`(장부 × 투자 지침 × 적용 시작일 × 사유 × 정한 사람, 장부 예산: 투자 합계·하루 매수 한도를 장부별로, 행이 없거나 G00이면 장부 한도 없음, 수정·삭제 금지, 테이블 71개), 감사 행위 `BOOK_GUIDE`. 12/3 주석만: ledger_books.is_default '기본 장부 여부', allocation_ratios_v.is_default '기본 비율표 여부'(화면 컬럼명 짧게). |
| v2.24 | 2026-12-01 | 배분 장부와 주문 줄 배분(스펙 R-120, 12/1 사용자 결정: 비금융 법인의 세 가지 활용(보유 목적별, 사업부·자금 출처별, 그룹 공동 매수)을 위한 배분 층, 그룹 공동 매수는 법인별 계좌로 주문 전 분할, 초안). 장부 `ledger_books`(장부 ID B+숫자 4자리, 법인, 거래 계좌, 보유 목적 FVPL·FVOCI, 자금 출처·사업부 코드, 장부명, 기본 장부 여부, 개설일: 장부 법인 = 계좌 법인은 트리거 `ministp_book_company`, 계좌마다 기본 장부 하나는 부분 유일 인덱스, 기본 장부는 FVPL)와 장부 배분 `order_request_allocations`(요청 줄 × 장부 × 수량: 요청 계좌의 장부만(`ministp_allocation_book`), 결재 요청 뒤에는 더하지 못함(줄과 같은 `ministp_order_lines_fixed`), 결재 요청 때 장부 배분이 있는 줄은 합계 = 줄 수량(`order_approvals`의 `ministp_allocation_complete`)) 신설, 체결 배분 `execution_allocations`(체결 × 장부: 수량·수수료·세금과 근거 요청 줄, 원장이 체결 이벤트를 기록하는 같은 트랜잭션에서 누적 목표 방식으로 남김) 신설, 배분 비율표 `allocation_ratios`(비율표 ID P+숫자 4자리, 계좌, 비율표명)와 비율표 장부별 비율 `allocation_ratio_books`(장부 × %: 비율표 계좌의 장부만(`ministp_ratio_book`), 합계 100%는 트랜잭션 끝에 확인하는 지연 트리거 `ministp_ratio_total`), 비율표 이력 `allocation_ratio_events`(DEFAULT 기본으로·NO_DEFAULT 기본 없앰·STOP 사용 중지, 그 계좌의 비율표만) 신설, 장부 배분에 근거 비율표 `ratio_id`(장부를 정하지 않은 매수 줄을 결재 요청 때 비율표로 나눠 수량을 고정한 줄). 계좌 배분 여부 이력 `account_allocation_history`(계좌 × Y/N × 사유: 행이 없으면 N, 마지막 행이 지금 값, 기본 장부가 아닌 장부와 비율표는 Y 계좌에만(`ministp_allocation_on`), 뷰 `account_allocation_v`) 신설. 일곱 테이블 모두 수정·삭제·비우기 금지(테이블 61개). 뷰 `order_line_books_v`(줄마다 실제로 나눌 장부별 수량, 장부 배분이 없으면 기본 장부에 전부)와 `allocation_ratios_v`(비율표 구성, 사용 여부, 계좌 기본 여부: 그 계좌의 마지막 DEFAULT·NO_DEFAULT 이벤트). 공통코드 그룹 BOOK_PURPOSE(보유 목적)와 FUND_SOURCE(자금 출처·사업부, 법인이 코드 관리에서 더하는 그룹, 시작은 GENERAL 일반 자금)와 RATIO_EVENT(비율표 이벤트), 감사 행위 `BOOK_ADD`·`RATIO_ADD`·`RATIO_DEFAULT`·`RATIO_STOP`·`ACCOUNT_ALLOCATION`. 마이그레이션 `0024_books`가 있는 계좌마다 기본 장부(B0001부터 계좌 ID 순)를 만든다. 장부별 보유·분개는 계좌 원장 이벤트와 체결 배분에서 다시 계산하는 보기라 테이블이 없다. 기존 행은 그대로. |
| v2.25 | 2026-12-01 | 목표 자산배분(스펙 R-122, D10, 12/1 사용자 결정: 목표는 계좌의 투자 지침 단위, 자산군 안에서는 대표 종목, 파생은 공정가치 비중, 초안). 장부 배분과 다른 포트폴리오 층이다. 종목별 자산군 이력 `instrument_asset_classes`(종목, 자산군, 상세분류: 상세분류 코드는 자산군 코드와 밑줄로 시작, 적용 시작일, 사유, 정한 사람, 정하지 않은 주권은 국내주식으로 셈), 목표 한 벌 `allocation_target_sets`(지침, 적용 시작일, 사유, 지침 없음 G00 금지)와 자산군별 목표 `allocation_targets`(목표·하한·상한 %, 하한 ≤ 목표 ≤ 상한, 상한 초과 매수 NONE·WARN·BLOCK, 대표 종목, 한 벌의 목표 합계 100은 트랜잭션 끝 트리거 `ministp_target_total`) 신설, 셋 다 수정·삭제·비우기 금지(테이블 63개). 공통코드 그룹 셋(ASSET_CLASS 자산군 6개·ASSET_SUBCLASS 상세분류 27개는 법인이 더하는 그룹, TARGET_OVER_BUY)과 감사 행위 둘. 기존 행은 그대로(마이그레이션 `0025_asset_allocation`). |
| v2.26 | 2026-12-01 | 공시 기준선과 보고 일정(R-123, 12/1 제도·컴플라이언스 C-2·C-3, 초안). 지분율 공시 기준선은 사용자가 만들고 바꾼다: `disclosure_rules`(기준선 코드, 계산 방식: 넘음·내려감 + 변동폭 / 넘음·내려감 + 수량 변동 / 넘을 때만), `disclosure_rule_versions`(적용시작일마다 이름·기준선 %·변동폭 %p·근거·사용·사유), `disclosure_dues`(기준선·보유 목적마다 기한 방식 N영업일·N일·다음 달 N일과 N). 법인 보유 목적 `company_hold_purposes`(법인 전체 또는 법인·종목)와 MiniSTP 밖 특별관계자 보유 `related_holdings`도 적용시작일 이력. 일 마감이 체결일 기준으로 찾은 보고 사건 `disclosure_events`(전후 수량·지분율, 상장주식수, 계산한 기준선·기한 행, 보고 기한, 같은 날을 다시 찾으면 앞 행을 대체)와 처리 기록 `disclosure_filings`(보고함 + DART 접수번호 14자리·제출일, 또는 보고 불필요 + 까닭). 일곱 다 수정·삭제 금지. 변동폭은 넘음·내려감 + 변동폭 기준선에만(트리거). 처음 기준선 셋(대량보유 5%·1%p, 주요주주 10%, 기업결합 15% 꺼 둠), 공통코드 그룹 다섯과 감사 행위 여덟. 주문은 막지 않는다(막는 한도는 R-107). 기존 행은 그대로. 마이그레이션 `0026_disclosures`. |
| v2.27 | 2026-12-05 | 장부 전표 확정 저장(스펙 R-120 v1.79, 12/5 전체 리뷰 결함 3, 12/5 사용자 결정 '일 마감 때 확정 저장', 초안). 장부 배분 계좌의 공식 전표인 장부 전표는 저장하지 않고 볼 때마다 다시 계산해서 수정 금지와 저장 = 재생 대조의 밖이었다. 장부 전표 `book_journal_entries`(계좌 + 원장 이벤트 순번 + 전표 차례가 키이고 ERP 증빙번호 MSTP-<이벤트>-<차례>와 같음, 장부, 회계일, 전표 유형, 원천 참조, 종목, 되돌리는 전표, 확정한 마감일)와 명세 `book_journal_lines`(계정코드, 차변, 대변) 신설, 둘 다 수정·삭제·비우기 금지. 일 마감 이벤트를 기록하는 트랜잭션에서 그날까지의 장부 전표 가운데 아직 저장하지 않은 것을 넣는다(마감 전에는 지금처럼 다시 계산해 배분 정정·미배분 확정이 반영됨). 대차는 커밋 때 확인(`ministp_check_book_entry_balance`), 장부는 그 계좌의 장부이고 확정한 마감일은 그 계좌가 실제로 마감한 날(`ministp_book_entry_book`). 같이: 요청 줄 장부 배분 트리거 `ministp_allocation_book`이 FVOCI 장부로 사는 ETF 줄을 거부한다(FVOCI 지정은 주식만, 프로그램 검사는 v1.75). 적용 직후에는 표가 비어 있고 이미 마감한 날의 장부 전표는 다음 마감이나 ERP 내보내기 때 저장된다. 기존 행은 그대로. 마이그레이션 `0027_book_journal`. |
| v2.28 | 2026-12-05 | 수량이 바뀌는 권리(스펙 R-126 v1.82, 12/5 전체 리뷰 결함 9, 12/5 사용자 결정 '수량만 바뀌는 권리 먼저', 초안). 권리 원장 `corporate_actions`의 권리 유형에 `SPLIT`(분할·병합)과 `BONUS`(무상증자·주식배당)를 더하고 비율 열 `shares_from`(기존 주식 수)·`shares_to`(새 주식 수)를 더함. 유형마다 채울 열은 CHECK 셋(비율은 두 유형에만, 분할·병합은 효력일만, 무상증자·주식배당은 기준일과 신주 상장일). 계좌의 반영은 원장 이벤트 `ShareChangeEvent`로 남고 분개가 없어 `position_ledger`에 수량 증감 한 행(`CA-권리번호`)만 는다. `ledger_events`에 부분 유일 인덱스(계좌마다 권리 하나에 한 번). 뷰 `corporate_actions_v`에 비율 열 둘, 새 뷰 `share_changes_v`(계좌별 반영 내역). 공통코드: 권리 유형 둘, 이벤트 유형 하나. 기존 행은 그대로(빈 열 둘이 늘 뿐). 마이그레이션 `0028_share_actions` |
| v2.29 | 2026-12-05 | 입출금 장부 지정(스펙 R-120 v1.84, 12/5 전체 리뷰 결함 5, 12/5 사용자 결정 '입출금에 장부 지정', 마이그레이션 `0029_cash_allocations`). `cash_allocations` 신설: 입금·출금·계좌 간 대체·수동 조정과 그 취소 이벤트마다 어느 장부의 돈인지 한 행(event_seq, account_id, book_id, amount 예수금 증감, chosen 사람이 골랐는지). 원장이 그 이벤트를 기록하는 같은 트랜잭션에서 남기고 고치지 못한다. 고르지 않으면 계좌의 기본 장부, 조정 취소는 그 조정의 장부. 트리거 `cash_allocations_book`이 장부가 그 계좌의 장부인지, 이벤트가 입출금·대체·조정인지 본다. 행이 있는 이벤트는 장부별 원장에 계좌 전표와 같은 분개의 장부 전표를 만들어 장부별 시산표에 예치금·투자원금이 잡히고, 이미 기록된 입출금·대체·조정은 적용 때 기본 장부로 채운다(그 이벤트들에는 장부 전표가 없었으므로 확정 저장한 장부 전표는 그대로). 기존 행은 바뀌지 않는다. |
| v2.30 | 2026-12-05 | 장부 간 자금 대체(스펙 R-120 v1.85, 결함 5의 다음 단계, 마이그레이션 `0030_book_cash_moves`). 원장 이벤트 `BookCashMoveEvent`(대체 번호 move_id, 보내는 장부, 받는 장부, 금액, 메모): 같은 계좌의 한 장부 예치금을 다른 장부로 옮긴다. 증권사에서는 움직이지 않아 계좌 전표·예수금·기준가는 그대로이고, 장부별 원장에 보내는 장부(차 3010 / 대 1010)와 받는 장부(차 1010 / 대 3010) 전표 한 쌍(분개 모형 JT-42·JT-43). 부분 유일 인덱스 `ledger_events_book_cash_move_key`(대체 번호 하나에 이벤트 하나), 트리거 `ledger_events_book_cash_move`(그 계좌의 서로 다른 두 장부, 금액 > 0). 공통코드 셋(EVENT_TYPE `BookCashMoveEvent`, JOURNAL_KIND `BOOK_CASH_MOVE`, AUDIT_ACTION `BOOK_CASH_MOVE`). 테이블 변경 없음. |
| v2.31 | 2026-12-05 | 장부 간 자금 대체 승인(스펙 R-120 v1.87, 12/5 사용자 결정 '승인 거치기', 마이그레이션 `0031_book_cash_move_requests`). v2.30의 대체는 명령 한 번으로 원장에 바로 기록됐다. 이제 요청 `book_cash_move_requests`(대체일·대체 요청 번호(대체일마다 1부터, 화면 M0001), 계좌, 보내는 장부·받는 장부, 금액, 적요, 요청한 사람: 두 장부는 그 계좌의 서로 다른 장부(`ministp_book_cash_move_request`))와 결정 `book_cash_move_decisions`(승인·반려, 결정한 사람, 사유(반려는 필수), 승인이면 기록한 원장 대체 번호 `move_id`(유일): 승인은 요청한 사람이 아닌 사람만(`ministp_book_cash_move_decider`)) 신설, 둘 다 수정·삭제 금지(테이블 86개). 뷰 `book_cash_move_requests_v`(결정이 없으면 요청). 승인하는 트랜잭션에서 `BookCashMoveEvent`가 대체일 그대로 기록되고, 결정 전에는 그날 마감이 막힌다(MOVE_PENDING). 공통코드 그룹 BOOK_MOVE_STATUS와 감사 행위 `BOOK_CASH_MOVE_REQUEST`·`BOOK_CASH_MOVE_REJECT`(`BOOK_CASH_MOVE`는 이제 승인). 기존 행은 그대로. |
| v2.32 | 2026-12-05 | 그룹 공동 매수(스펙 R-127 v1.88, 12/1 사용자 활용 ③, 12/5 사용자 결정 '전원 승인 뒤 함께 전송', 마이그레이션 `0032_group_orders`). 그룹 주문 `group_orders`(그룹 주문일·번호(화면 G0001), 매매구분, 총 주문금액, 작성자)와 계좌별 요청 `group_order_requests`(요청 키, 그룹, 계좌, 계좌 금액: 그룹·계좌마다 하나, 그 계좌의 바스켓 요청만(`ministp_group_order_request`)) 신설, 둘 다 수정·삭제 금지(테이블 88개). 뷰 `group_orders_v`(계좌 수, 승인 계좌 수, 그룹 상태: 반려·취소·만료가 있으면 막힘, 결재 대기가 있으면 승인 대기, 모두 보냈으면 전송, 그 밖은 전송 가능). 전송은 그룹이 전송 가능일 때만(프로그램). 공통코드 그룹 GROUP_ORDER_STATUS와 감사 행위 `GROUP_ORDER`. 기존 행은 그대로. |
| v2.33 | 2026-12-10 | 법인·계좌·장부 매핑(R-125, 스펙 v1.89, 마이그레이션 `0033_book_maps`, 12/12 통합 때 v2.27에서 번호를 옮김. 리뷰 보완 0027~0032의 장부 확인 트리거와 장부 전표·입출금 장부 지정·장부 간 대체가 있는 장부의 매핑 해제 금지도 지금 매핑으로 맞춤, 12/5 사용자 결정 '매핑 테이블로 바꾸기', 초안). 계좌의 법인 `trading_accounts.company_id`는 비울 수 있고, 거래(원장 기록·주문 요청·주문)가 생기기 전까지만 바뀐다. 다른 칸은 늘 그대로, 행은 지우지 않는다(추가 전용 트리거를 `trading_accounts_guard`로 대체). 바뀔 때마다 `account_company_history`(계좌, 법인 또는 없음, 사유, 처리자, 시각)에 한 행. 장부 `ledger_books.account_id`도 비울 수 있고 처음 붙은 계좌로만 남는다. 지금 계좌는 `account_book_maps`(계좌, 장부, 매핑·해제, 사유, 처리자, 시각)의 마지막 행이 정하고 `ledger_books_v`가 보여 준다. 장부는 한 번에 계좌 하나, 같은 법인 계좌에만, 배분 여부 Y 계좌에만 붙는다. 기본 장부는 (계좌, 법인)마다 하나라 법인을 바꿨다 돌아오면 그 장부를 다시 쓴다. 주문 요청 배분·체결 배분·배분 정정·사용 중인 비율표가 있으면 빼지 못한다(트리거). 법인 없는 계좌는 주문 요청·주문을 받지 않는다. 두 테이블 다 수정·삭제 금지. 감사 행위 둘(계좌 법인 매핑, 장부 계좌 매핑). 기존 계좌·장부는 지금 매핑 그대로 첫 행을 넣는다. 마이그레이션 `0033_book_maps`. 테이블 83개(수정 금지 76개). |
| v2.34 | 2026-12-10 | 종목 마스터 상세 이력(스펙 R-94 v1.90, 마이그레이션 `0034_master_details`, 12/12 통합 때 v2.27에서 번호를 옮김, 12/4 사용자: 종목정보 화면에 받을 수 있는 항목을 전부, 12/12 운영 적용 뒤). KIS 마스터 파일의 나머지 항목을 담는 `instrument_master_details`(종목마다 값이 바뀐 날에만 한 행: 시가총액 규모, 지수업종 대·중·소분류, 제조업·벤처기업, KOSPI200 섹터업종, ETP 구분, 그룹사 코드, 지수 편입(KOSPI·KOSPI100·KOSPI50·KOSDAQ150·KRX·KRX100·KRX300·지배구조·SRI), KRX 섹터지수 12개, 시장 조치(저유동성·단기과열·시장경고 예고·불성실공시·투자주의환기·공매도과열·이상급등·우회상장), 거래 조건(ELW 발행·시간외 매매수량단위·신용주문 가능·신용기간·회사신용한도 초과·담보대출·대주), 자본·재무(액면변경·증자 구분, 자본금, 공모가, 결산월, KIS 재무 요약: 기준년월·매출액·영업이익·경상이익·당기순이익·ROE), 그 시장에 없는 항목은 비움, 수정·삭제·비우기 금지) 신설. `master_volumes`에 기준가 `base_price`, 시가총액(억 원) `market_cap_e8`, 락구분 `lock_code`, 증거금률 `margin_rate` 추가(이 버전 전 적재는 비어 있음). 기존 행은 그대로. 마이그레이션 `0034_master_details`. |
| v2.35 | 2026-12-10 | 전략 운용(스펙 R-128 v1.91, 마이그레이션 `0035_strategies`, 12/12 통합 때 v2.27에서 번호를 옮김, D11, 12/10 사용자 결정 'LLM 전략 매매 S1: 터미널 시험 뒤 바로 화면 생성', 초안). 운용역의 전략을 버전으로 쌓고 승인된 버전만 매일 신호를 계산한다. LLM은 이 층 밖이다. 전략 `strategies`(전략 ID T + 순번 3자리, 계좌 하나, 전략명), 버전 `strategy_versions`(원문, 전략 종류 MAX_WEIGHT·TARGET_WEIGHTS, 명세 JSON, 명세 해시 SHA-256, 바뀐 점, 작성자: 버전은 1부터 빈칸 없이 트리거 `ministp_strategy_version_next`, 명세의 kind = 전략 종류), 승인 이력 `strategy_events`(승인 요청·승인·반려·중지, 사유: 승인 요청 → 승인·반려, 승인 → 중지, 중지 → 승인 요청 차례와 승인·반려는 그 버전 작성자가 아닌 사람만을 트리거 `ministp_strategy_event_order`로, 반려·중지는 사유 필수), 전략 주문 `strategy_orders`(결재 요청 한 건 × 전략 버전 × 명세 해시 × 신호일 × 근거 JSON: 해시는 그 버전 것, 요청 계좌는 전략 계좌만 트리거 `ministp_strategy_order_match`) 신설, 넷 다 수정·삭제·비우기 금지(테이블 85개, 보호 79개). 공통코드 그룹 셋(STRATEGY_KIND, STRATEGY_EVENT, STRATEGY_STATUS)과 감사 행위 일곱. 기존 행은 그대로(마이그레이션 `0027_strategies`). |
| v2.36 | 2026-12-10 | AI 지원(스펙 R-129~R-132 v1.92, 마이그레이션 `0036_ai_support`, 12/12 통합 때 v2.28에서 번호를 옮김, D11 S2·S3·S6, 12/10 사용자 '9천번대까지 이어서 쭉 진행', 초안). LLM은 매매 루프 밖에 둔다. AI 작업 `ai_jobs`(요청일 + 작업 번호 J0001, 종류 전략 번역·질문(사실·의견, 12/10 사용자: 추천 의견을 합침)·회귀 시험·실행 요청(12/10 사용자: 일회성 주문안, 주문은 사람이), 출발 화면, 계좌·전략, 요청 원문, 질문에 답을 달아 이어진 앞 작업)와 작업 이력 `ai_job_events`(처리 중 → 끝남·질문 있음·실패 한 번, 시작 전에만 취소: 트리거 `ministp_ai_job_event_order`), 호출 기록 `ai_calls`(모델 ID, 프롬프트 이름, 노력 수준, 도구 왕복, 부른 도구, 보낸 내용(마스킹 뒤), 마스킹 수, 토큰, 달러·원 비용, 걸린 시간, 결과 정상·오류·거절·막음), 결과 검토 `ai_job_reviews`(채택·보류·기각) 신설, MCP 도구 호출 기록 `mcp_calls`(12/10 사용자 'MCP 추가 개발 시작': 세션, 클라이언트, 부른 사람, 계좌, 도구, 입력, 내보낸 행 수, 마스킹 수, 반출 내용(마스킹 뒤), 걸린 시간, 결과 정상·오류·막음) 신설. MCP 서버도 AI 작업자와 같은 통제(계좌 권한, 킬 스위치, 법인 AI 사용·외부 반출)를 지나고 호출마다 기록을 남기며, 기록을 못 남기면 결과를 내보내지 않는다. 읽기 역할 `ministp_reader`가 있으면 `mcp_calls` 기록 권한을 준다. 통제는 법인 설정 `ai_company_settings`(AI 사용, 외부 반출, 계좌·이름 마스킹, 파일 첨부, 자동 실행 위임 허용, 사유)와 킬 스위치 `ai_kill_switch`, 운영은 작업 종류별 모델 `ai_model_settings`(정확한 모델 ID, 노력 수준, 출력 한도)·하루 한도 `ai_limits`(전체·법인·사용자·작업 종류별 호출 수·원)·작업자 기록 `ai_worker_events`. 블록 요청서 `block_requests`(K001, 블록 코드 유일, 블록 종류)·`block_request_links`(기다리는 전략·작업과 근거 문장)·`block_request_events`(처리 상태). 자동 실행 위임 `strategy_mandates`(M001, 전략 버전, 하루 금액·주문 수 한도, 기간 366일까지)와 `strategy_mandate_events`(승인·반려는 요청자·버전 작성자가 아닌 사람, 승인 뒤에만 해제: 트리거 `ministp_mandate_event_order`), 위임 주문 `mandate_orders`(승인자 = 위임 승인자, 계좌 일치: `ministp_mandate_order_match`)와 사후 확인 `mandate_confirmations`. 전략 실험 `strategy_backtests`(L0001, 버전·명세 해시·기간·시작 금액·결과). 열여덟 테이블 모두 수정·삭제·비우기 금지(테이블 103개). `user_rights.right_code`에 AI 운영 `AI_ADMIN`을 더함(모델·한도는 AI 운영, 위임·반출·킬 스위치는 권한 관리). 공통코드 그룹 열하나(AI 작업 종류·상태, 노력 수준, 호출 결과, 결과 검토, 한도 범위, 작업자 기록, 블록 종류, 블록 요청 상태, 위임 처리·상태)와 감사 행위 열여섯. 마이그레이션 `0028_ai_support`. 적용 직후에는 행이 없어 AI 작업자도 MCP 서버도 꺼져 있다(법인 설정 행이 생겨야 켜짐, MCP 서버는 그 전까지 막음으로 답함). |
| v2.37 | 2026-12-11 | 결제·배당 이벤트는 계좌마다 한 번(스펙 R-04 v1.94, 마이그레이션 `0037_event_once`, 12/11 코어 로직 점검, 초안). `ledger_events`에 부분 유일 인덱스 둘: 체결 하나에 결제 이벤트 하나(`ledger_events_settlement_key`), 권리 하나에 배당 인식·입금·취소 이벤트 하나씩(`ledger_events_dividend_key`). 테이블·컬럼은 그대로다. 메모리 원장만 지키던 규칙을 DB도 지킨다. |
| v2.38 | 2026-12-11 | 병합 장부금액 대체(스펙 R-126 v1.97, 마이그레이션 `0038_book_cost_move`, 12/11 속성 기반 시험이 찾은 것, 사용자 결정 '남은 장부로 옮기기', 초안). 공통코드 JOURNAL_KIND에 `BOOK_COST_MOVE` 하나를 더한다. 테이블·컬럼·기존 행은 그대로. |
| v2.39 | 2026-12-11 | 채권 종목과 자산별 거래 규칙(스펙 R-133·R-134 v1.99, 마이그레이션 `0039_bonds`, 12/11 사용자 결정 '다음 자산은 장내 국고채, 보유 목적 FVPL·FVOCI·AC 모두', 채권 원장의 첫 단계, 초안). 종목 `instruments`의 자산 유형에 `BOND`, 시장에 `KRX_BOND`(KRX 일반채권시장)를 더하고 채권이면 채권시장이어야 한다는 제약을 건다. 채권 종목 `bond_issues`(종목번호(ISIN)·버전마다 한 행: 종목명, 채권 분류, 발행일, 만기일, 표면이율, 이자 지급 주기, 이자 유형, 일수 계산 기준, 물가연동 여부, 출처, 사유, 등록한 사람. 고치지 않고 다음 버전을 더하며 2번째 버전부터 사유 필수), 채권 현금흐름표 `bond_cashflows`(종목 버전의 회차마다 이자 기간 시작·끝과 액면 10,000원당 이자·원금), 자산별 거래 규칙 `asset_rules`(자산 유형·적용시작일마다 수량 단위, 가격 기준 수량, 결제 주기, 수량 이름: 주식·ETF 1주·1주당·T+2, 채권 액면 1,000원·액면 10,000원당·당일) 신설. 셋 다 수정·삭제·비우기 금지. 법인 분개 매핑 `company_template_maps`의 자산 유형 조건에 `BOND`. 공통코드 그룹 셋(채권 분류, 채권 이자 유형, 채권 일수 계산)과 코드 여섯(시장 하나, 자산 유형 하나, 감사 행위 `BOND_ISSUE` 하나 포함). 기존 행은 바뀌지 않고 주식·ETF의 계산은 그대로다. 테이블 116개 |
| v2.40 | 2026-12-11 | 채권 원장 FVPL(스펙 R-135~R-139 v1.100, 마이그레이션 `0040_bond_ledger`, 채권 원장의 둘째 단계, 초안). 채권 보유 원장 `bond_position_ledger`(채권 체결·이자 발생·이자 지급·만기 상환 이벤트마다 한 줄: 액면·장부금액(경과이자 제외)·미수수익의 증감, 처분손익, 이자수익, 원천징수세액. 수정·삭제 금지, 이벤트 하나에 한 줄)와 합계 뷰 `bond_positions_v`(채권 보유)를 만든다. 주식의 `position_ledger`와 따로 둔 까닭: 수량이 액면 금액이고 미수수익이 함께 움직인다. 계정과목 1050 미수수익, 1300 FVPL 채무증권, 1310 FVPL 채무증권 평가조정, 4060 채무증권 처분이익, 5060 채무증권 처분손실과 공통코드(BOND_MOVE_KIND 그룹, 이벤트 유형 4개, 전표 유형 5개, 예수금 변동 사유 2개)를 더한다. 평가·순자산 이벤트의 저장 형식에 채권 가격(`bond_prices`)이 붙을 수 있다(채권이 없으면 예전 그대로). 기존 행은 바뀌지 않는다. |
| v2.41 | 2026-12-11 | 채권 주문(스펙 R-140~R-142 v1.102, 마이그레이션 `0041_bond_orders`, 채권 원장의 셋째 단계, 초안). 채권 주문 의도 `bond_orders`(액면·지정가는 소수), 접수 결과 `bond_order_acks`, 미체결 취소 `bond_order_cancels`를 주식 주문과 따로 둬요(모두 수정·삭제 금지). 체결은 원장의 채권 체결 이벤트이고 체결 ID가 '주문번호-순번'이에요. 대사 항목 `BOND_FACE`(채권 보유 액면)·`BOND_EXEC_FACE`(채권 체결 액면) 추가. 기존 행은 바뀌지 않아요. |
| v2.43 | 2026-12-11 | 채권 주문 결재(스펙 R-147~R-148 v1.105, 마이그레이션 `0043_bond_order_requests`, 초안). 채권 결재 요청 `bond_order_requests`(요청 한 건 = 채권 주문 한 건), 결재 이력 `bond_order_approvals`, 전송 실패 `bond_order_send_fails`(셋 다 수정·삭제 금지), 요청 현황 뷰 `bond_order_requests_v`. `bond_orders.request_date`·`request_no`로 주문과 요청을 잇고, 결재 순서(요청 → 승인·반려·취소·만료)와 "승인된 요청마다 주문 한 건, 요청과 같은 내용"을 DB 트리거가 지킨다. 테이블 123개, 추가 전용 116개. 기존 행은 그대로다. |
| v2.44 | 2026-12-12 | 평가가격 원장(스펙 R-149~R-151 v1.108, 마이그레이션 `0044_valuation_prices`, 채권 원장의 다섯째 단계, 초안). 받은 평가가격 `valuation_prices`(기준일·종목·가격·가격 유형·출처·공정가치 서열·받은 사람), 가격마다 한 번인 판정 `valuation_price_decisions`(채택·버림, 자동 채택 여부, 사유), 둘 다 수정·삭제 금지. 상태를 붙여 보는 뷰 `valuation_prices_v`(채택·버림·승인 대기). 공통코드 그룹 `PRICE_TYPE`·`PRICE_SOURCE`·`PRICE_DECISION`·`PRICE_STATUS`, 감사 로그 유형 `PRICE_ADD`·`PRICE_DECIDE`. 테이블 125개, 추가 전용 118개. 기존 행은 그대로다. |
| v2.42 | 2026-12-11 | 채권 장부(스펙 R-144~R-146 v1.104, 마이그레이션 `0042_bond_books`, 채권 원장의 넷째 단계, 초안). 배분 장부의 보유 목적에 상각후원가 `AC` 추가(`ledger_books.purpose`), 채권 주문에 받을 장부 `bond_orders.book_id`(비우면 기본 장부). 계정과목 1320 FVOCI 채무증권, 1330 FVOCI 채무증권 평가조정, 1340 상각후원가 채무증권, 3130 FVOCI 채무증권 평가손익. 공통코드 보유 목적 `AC`, 전표 유형 `BOND_AMORTIZATION`(채권 상각). 기존 행은 바뀌지 않아요. |
| v2.45 | 2026-12-12 | 포트폴리오 관리와 정기 리밸런싱(스펙 R-152 v1.109, 마이그레이션 `0045_portfolio_rebalance`, 12/12 사용자 '자산별/종목별 포트폴리오 관리화면, 지정한 날마다 목표값 리밸런싱', 초안). 종목 목표 `allocation_symbol_targets`(목표 한 벌 안에서 자산군마다 종목별 비중, 자산군 안 합계 100은 트랜잭션 끝 트리거, 현금성 제외), 리밸런싱 일정 `rebalance_schedules`(계좌마다 주기 월말·분기말·반기말·연말·매월 N일·끔과 대상 범위 밖만·전부, 적용 시작일 이력), 리밸런싱 실행 `rebalance_runs`(정기·수동 한 번의 결과 결재 요청·범위 안·낼 줄 없음·못 함, 주문지와 근거 JSON, 정기는 계좌·기준일마다 한 번)를 만들고(셋 다 수정·삭제 금지), 공통코드 그룹 넷(주기·대상·구분·결과)과 감사 행위 둘을 더한다. 기존 행은 그대로이고 적용 직후 동작은 전과 같다. 처음엔 0039·v2.39였는데 채권 원장(#187)이 먼저 머지돼 옮겼다. 테이블 128개, 추가 전용 121개. |
| v2.46 | 2026-12-12 | 분개 모형·계정과목 관리(스펙 R-153 v1.111, 마이그레이션 `0046_journal_masters`, 12/12 사용자 '5400 분개모형 CRUD, 계정코드 마스터 관리', 결정 '출력에 반영, 원장 계산은 기본 계정', 초안). 원장 엔진은 그대로 기본 계정·코드의 모형으로 분개·저장하고, 분개 조회·ERP 전표에 보여 줄 계정만 관리한다. `accounts_chart`에 상위 계정 `parent_code`(세목만, 같은 중분류·넷째 자리 1~9, 상위는 기본 계정, 정상잔액 방향 같음: 트리거 `ministp_account_parent`), 계정 변경 이력 `accounts_chart_history`(계정명·사용 여부, 마지막 행이 현재 값)와 뷰 `accounts_chart_v`, 관리하는 분개 모형 `journal_templates`(기본 모형 JT-는 처음 고칠 때, 사용자 모형 JU-는 바탕 기본 모형과 함께), 모형 이력 `journal_template_versions`(적용시작일, 이벤트명, 자산 유형·시장 조건, 참고, 사용), 버전의 줄 `journal_template_lines`(차대·금액 산식은 기본 모형 그대로, 보여 줄 계정은 기본 계정이나 그 세목: 트리거 `ministp_template_line_account`) 신설, 넷 다 수정·삭제·비우기 금지. 감사 행위 넷. 기존 행은 그대로이고 적용 직후에는 행이 없어 화면·ERP 전표는 전과 같다. 분개 모형 코드 다시 채번(12/12 사용자): 이벤트 성격·보유 목적·순번 네 자리(JT-04 → JT-2102), `company_template_maps.template_code` CHECK `^JT-[1-9][0-3][0-9]{2}$`와 옛 코드 행 변환, `journal_templates`는 사용자 모형 = 순번 51~99·바탕과 앞 두 자리 같음(CHECK), `journal_template_versions.asset_type`에 BOND. |
| v2.47 | 2026-12-12 | ETF 구성종목(스펙 R-154 v1.112, 마이그레이션 `0047_etf_pdf`, 12/12 사용자 결정 "KIS 주 출처 + KRX 엑셀 보조", "상위 30 + 기타 묶음, 필요할 때 KRX", 초안). 적재 `etf_pdf_loads`(받은 파일 하나 = ETF × 기준일 × 출처 KIS·KRX, 파일 SHA-256, ETF 기본의 구성종목 수·NAV·CU)와 구성종목 줄 `etf_pdf_items`(비중 큰 순, KIS는 상위 30 + 남은 비중 '기타' 한 줄, KRX는 CU당 수량까지 전체) 신설, 둘 다 수정·삭제 금지. 뷰 `etf_pdf_current_v`는 ETF·기준일마다 KRX가 있으면 KRX, 없으면 마지막 KIS. 공통코드 그룹 `ETF_PDF_SOURCE`와 감사 행위 `ETF_PDF_LOAD`. 기존 행은 바뀌지 않는다. |
| v2.48 | 2026-12-12 | 사용자 마스터·화면 권한과 로그인(스펙 R-155·R-156 v1.113, 마이그레이션 `0048_screen_rights`, 12/12 사용자 '사용자 마스터 및 화면별 권한 관리 화면, 결재 권한 화면을 디벨롭', '권한별 사용자로 시험할 로그인', 초안). 사용자 정보 이력 `app_user_profiles`(이름·부서·상태 ACTIVE 사용·LOCKED 정지·RETIRED 퇴사, 적용시작일), 권한 그룹 `screen_roles`(ID P + 2자리)와 이력 `screen_role_versions`(이름·설명·사용 여부), 그룹별 화면 권한 이력 `role_screens`(대표 화면 STP-ABC0마다 NONE 권한 없음·READ 조회·WRITE 조회·처리, 마지막 행이 지금), 사용자 그룹 배정 이력 `user_roles`(배정·해제), 비밀번호 이력 `app_user_credentials`(scrypt 해시만, 사용자마다 마지막 행이 지금 값, 첫 로그인 때 변경 필요 여부), 로그인 기록 `login_events`(LOGIN_OK 로그인·LOGIN_FAIL 실패·LOGOUT 로그아웃·UNLOCK 잠금 해제) 신설, 일곱 다 수정·삭제 금지. 뷰 `app_users_v`·`screen_roles_v`·`role_screens_v`·`user_roles_v`(사용 중인 그룹만)·`login_status_v`(비밀번호 유무, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤 틀린 횟수). 공통코드 그룹 USER_STATUS·SCREEN_ACCESS·LOGIN_EVENT와 감사 행위 여덟(USER_SET, ROLE_ADD, ROLE_SET, ROLE_SCREEN, ROLE_ASSIGN, ROLE_UNASSIGN, USER_PASSWORD, USER_UNLOCK, 비밀번호는 남기지 않음). 결재 권한 `user_rights`는 그대로이고, 정지·퇴사 사용자는 그날부터 결재 권한도 없다(프로그램). 사용자 그룹 배정이 한 행이라도 생기면 화면 권한을, 비밀번호가 하나라도 생기면 로그인을 요구한다(그 전에는 지금과 같다). 기존 행은 그대로. 처음엔 v2.39(0039)였고 채권 #187, 포트폴리오 #192, 분개 모형 #191, ETF 구성종목 #189가 먼저 머지돼 옮김. |
| v2.49 | 2026-12-12 | 공지 캘린더(스펙 R-157 v1.114, 마이그레이션 `0049_announcements`, 12/12 사용자 '공지사항을 캘린더 형식으로, 내 계좌 이벤트와 공통 이벤트, 화면에서 특정일이나 여러 DB 조건을 조합해 직접 등록', 초안). 사람이 등록한 공지 규칙 `announcement_rules`(공지 ID N0001마다 판을 쌓음, 대상 공통·계좌, 방식 특정일(날짜, 31일 안 기간, 매월·매년 반복)·조건(원천 열 가지 + 거르기 조건 JSON + 영업일 앞당김·미룸 ±20), 중요도 안내·주의·중요, 삭제는 사용 안 함 판, 수정·삭제·비우기 금지)와 마지막 판 뷰 `announcement_rules_v`, 공통코드 그룹 다섯(대상·방식·반복·원천·중요도)과 감사 행위 `ANNOUNCE_RULE`. 자동 공지(결제·배당·채권 지급·리밸런싱·공시 기한·휴장일·파생 만기·연말 폐장과 배당락·새해 개장 지연)는 저장하지 않고 계산한다. 적용 직후에는 행이 없어 동작은 전과 같다. 처음엔 0046·v2.46이었는데 분개 모형 #191, ETF 구성종목 #189, 화면 권한 #193이 먼저 머지돼 옮겼다. |
| v2.50 | 2026-12-12 | 시스템 관리 권한(스펙 R-99 보강 v1.115, 마이그레이션 `0050_system_admin`, 12/12 사용자 '시스템 상태 화면은 시스템 관리자 고유권한으로'). `user_rights.right_code`에 `SYS_ADMIN`(시스템 관리)을 더하고(CHECK 다시 만듦), 공통코드 USER_RIGHT에 한 행. 테이블은 그대로이고 적용 직후에는 아무도 이 권한이 없다. |
| v2.51 | 2026-12-12 | 개발 요청(스펙 R-158 v1.116, 마이그레이션 `0051_dev_requests`, 12/12 사용자 '현업 개발 요구 → IT 확인 → AI 해석 → 설계·개발 → 테스트 → 운영 배포를 회의·메일 대신 시스템에서', 결정 '추천안 그대로', 초안). 개발 요청 `dev_requests`(DR- + 네 자리, 요청일·요청자), 요청서 판 `dev_request_texts`(제목·구분·내용·관련·희망 시행일, 판은 차례로, IT 접수 뒤엔 보완 요청 때만 요청자가: 트리거 `ministp_dev_request_text`), 단계 이력 `dev_request_events`(상태 18개, 마지막 행이 지금 상태, 순서·요청은 요청자만·AI 결과는 마지막 해석 요청에·테스트 결과는 검수자만·배포 승인은 개발자 아닌 사람(다른 승인권자가 없으면 `same_person` 표시)·제도 도입·원장 로직은 회의록이 있어야 설계 확정: 트리거 `ministp_dev_request_event`), AI 해석서 `dev_interpretations`(LLM 요청번호, 읽은 요청서 판, 해석안·질문만, 요약·해석서·구조, 소스 커밋·스펙·ERD 판, 판은 차례로: 트리거 `ministp_dev_interpretation`), 증적 `dev_evidence`(회의록·의견·메일 원문·링크·첨부 파일과 sha256), 개발 기록 `dev_records`(설계 확정·PR·테스트 결과·운영 배포의 커밋·적용 마이그레이션·verify), 소스 반출 설정 `ai_source_settings`(마지막 행이 지금 값, 없으면 꺼짐) 신설, 일곱 다 수정·삭제·비우기 금지. `user_rights.right_code`에 DEV_REQUEST·DEV_IT·DEV_RELEASE, `ai_jobs.kind`·`ai_model_settings.job_kind`에 DEV(개발 해석), `ai_jobs` 계좌 조건을 CHECK·DEV로. 공통코드 그룹 다섯(구분·상태·해석서 상태·증적·기록)과 감사 행위 여섯. 기존 행은 그대로다. 테이블 139개. |
| v2.52 | 2026-12-16 | 저장 바스켓(R-159, 초안). 저장 바스켓 `saved_baskets`(바스켓 ID S+숫자 4자리마다 판: 이름 40자·메모 200자·사용 여부·저장한 사람, 삭제는 사용 안 함 판)와 종목 줄 `saved_basket_lines`(판 × 종목 × 배분 비율 %: 쓰는 판은 합계 100, 사용 안 함 판은 줄 없음은 지연 제약 트리거 `ministp_saved_basket_total`) 신설, 둘 다 수정·삭제·비우기 금지. 뷰 `saved_baskets_v`(바스켓마다 마지막 판과 종목 수). 감사 행위 `BASKET_SAVE`. 기존 행은 그대로. 마이그레이션 `0052_saved_baskets`. |
| v2.53 | 2026-12-17 | 날짜별 거래시간(스펙 R-160 v1.120, 12/12 코어 재점검 F4, 초안). `market_hours`(거래일마다 판: 개장 07:00~12:00·마감 12:00~18:00 시각, 사유 100자, 사용 여부, 등록한 사람, 평일만, 지우면 사용 안 함 판, 수정·삭제·비우기 금지)와 마지막 판 뷰 `market_hours_v`, 감사 행위 `MARKET_HOURS`. 행이 없는 날은 평소 09:00~15:30(새해 첫 거래일 10:00 개장)이라 적용 직후 동작은 전과 같다. 마이그레이션 `0053_market_hours`. |
| v2.54 | 2026-12-17 | 상품 유형과 묶음(스펙 R-162 v1.121, 12/17 사용자 결정 '9묶음 그대로 확정', 초안). 묶음 `asset_groups`(1 주식 ~ 9 금현물, 화면 번호의 자산 자리)와 상품 유형 `asset_types`(열다섯: 묶음, 주문 경로 API·BOOKED, 계좌 종류, 사용 여부, 종목 마스터 증권그룹). 등록 종목·시장 마스터 대조 뷰가 증권그룹을 이 표로 맞춰 본다(결과는 전과 같다). 지금 처리 규칙이 있는 STOCK·ETF·BOND만 사용이고 사용 전 유형은 종목 등록을 막는다(트리거 `ministp_asset_type_in_use`). 종목의 상품 유형을 `asset_types`에 묶고, 상품 유형 CHECK 넷(종목, 자산별 거래 규칙, 모형 줄 매핑, 관리 분개 모형)과 계좌 유형 CHECK(위탁종합·선물옵션·금현물)를 넓힌다. 공통코드 그룹 주문 경로와 코드 열여섯. 적용 직후 동작은 전과 같다. 마이그레이션 `0054_asset_catalog`. |
| v2.55 | 2026-12-17 | ETN과 리츠(스펙 R-163 v1.122, 도입 순서 2단계, 초안). 표는 늘지 않는다. 상품 유형 ETN을 사용으로 바꾸고 거래 규칙 한 행(1주 단위, T+2)을 더하고, 주식(STOCK)의 종목 마스터 증권그룹에 리츠 RT·증권투자회사 MF·선박투자회사 SC·인프라투융자회사 IF를 더한다. 기존 행은 그대로. 마이그레이션 `0055_etn_reits`. |
| v2.56 | 2026-12-17 | 단기금융 RP·발행어음·CP(스펙 R-164 v1.123, 도입 순서 3단계, 초안). 상품 `term_products`(상품 ID M+4자리, 유형 RP·NOTE·BILL, 기관)와 단기금융 보유 원장 `term_position_ledger`(이벤트마다 계약별 한 줄: 원금·미수수익 증감, 이자수익, 원천징수) 신설, 둘 다 수정·삭제·비우기 금지. 뷰 `term_holdings_v`(계약별 합계, 가입 조건은 첫 가입 이벤트에서). 상품 유형 RP·NOTE·BILL을 사용으로 바꾸고, 종목 등록 트리거는 단기금융 유형을 종목으로 받지 않는다. 계정 1200 단기금융상품, 공통코드 그룹 단기금융 보유 변동 유형과 이벤트·전표·예수금 사유 코드 9개 추가(마이그레이션 `0056_term_products`). 기존 행은 바뀌지 않는다. |
| v2.57 | 2026-12-21 | 간편 AI(스펙 R-165 v1.124, 12/11 사용자 결정, 초안). 표는 늘지 않는다. AI 작업과 모델 설정의 작업 종류 CHECK에 QUICK(간편 질문)을 더하고 공통코드 AI_JOB_KIND에 한 줄. 기존 행은 바뀌지 않는다. 마이그레이션 `0057_quick_ai`. |
| v2.58 | 2026-12-21 | 전략 번역 써 보기(스펙 R-166 v1.125, 12/21 사용자 결정, 초안). 표는 늘지 않는다. 전략 버전의 종류 CHECK에 PAIR_SWITCH(페어 전환)를 더하고 공통코드 STRATEGY_KIND·STRATEGY_STATUS에 한 줄씩. 블록 대기 상태는 블록 요청서에서 계산한다. 기존 행은 바뀌지 않는다. 마이그레이션 `0058_pair_switch`. |
| v2.59 | 2026-12-21 | 단기금융 마무리(스펙 R-167 v1.126, 12/21 사용자 요청, 초안). MMF를 단기금융 계약으로 받는다: 상품 `term_products`의 유형 CHECK에 MMF, 단기금융 보유 원장 `term_position_ledger`에 좌수 증감 `units_delta`·평가조정 증감 `valuation_delta` 칸과 변동 유형 PRICE(기준가 반영), 뷰 `term_holdings_v`에 좌수·평가조정 칸(끝에). 증권사 투자계좌자산현황을 회차마다 자산 묶음별로 남기는 `asset_recons`(수정·삭제·비우기 금지) 신설. 계정 1210 단기금융상품 평가조정, 상품 유형 MMF 사용, 공통코드 그룹 자산현황 묶음·출처와 이벤트·전표·변동 유형 코드 3개 추가(마이그레이션 `0059_mmf_asset_recon`). 기존 행은 바뀌지 않고 새 칸은 0이다. |
