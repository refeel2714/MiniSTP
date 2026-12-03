-- title: 공통코드명 일괄 변경: 업로드 종류에 공통코드 시트
-- erd: 2.22
-- changes-data: common_codes
--
-- ERD v2.21 -> v2.22 (스펙 R-112, 11/30 법인 도입 마이그레이션 PR 5). 법인이 자기 용어로 코드명을 바꾸는 일을 `code rename`
-- 하나씩이 아니라 일괄 업로드의 공통코드 시트(그룹ID, 코드, 코드명, 설명, 사용) 한 파일로 한다. 테이블은 그대로다.
-- 행마다 기존 명령과 같은 감사 로그(CODE_RENAME·CODE_ADD·CODE_USE)가 이전 이름과 함께 남는다.
-- 업로드 종류 CHECK에 COMMON_CODE를 더하고 공통코드 하나를 더한다. 기존 행은 바뀌지 않는다.

alter table upload_rows drop constraint upload_rows_kind_check;
alter table upload_rows add constraint upload_rows_kind_check check (
    kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE', 'GUIDE_LIMIT', 'ACCOUNT_GUIDE',
             'COMPANY_ACCOUNT', 'ACCOUNT_MAP', 'TEMPLATE_MAP', 'ERP_SETTING', 'OPENING', 'FEE_RATE', 'COMMON_CODE'));

insert into common_codes (group_id, code, name, description, sort_order) values
    ('UPLOAD_KIND', 'COMMON_CODE', '공통코드', '공통코드명·설명 (운영자 그룹은 코드 추가·사용 여부도)', 15);
