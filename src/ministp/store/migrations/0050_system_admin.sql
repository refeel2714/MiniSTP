-- title: 시스템 관리 권한: 시스템 상태 화면(STP-0700)을 보는 관리자 고유 권한
-- erd: 2.50
-- changes-data: common_codes
--
-- ERD v2.49 -> v2.50 (스펙 R-099 보강 v1.115, 12/12 사용자 '시스템 상태 화면은 시스템 관리자 고유권한으로').
-- 결재 권한(user_rights)에 시스템 관리(SYS_ADMIN)를 더한다. 모든 계좌 권한으로만 주고(계좌를 붙이면 프로그램이 거부),
-- 권한 관리자가 준다. 지금은 시스템 상태 화면(접속 DB, 마이그레이션, 화면 서버 설정, 계좌 마감 상태)을 보는 데만 쓴다.
-- 기존 행은 그대로이고 적용 직후에는 아무도 이 권한이 없어 시스템 상태 화면이 열리지 않는다(권한 관리 화면에서 준다).

alter table user_rights drop constraint if exists user_rights_right_code_check;
alter table user_rights add constraint user_rights_right_code_check
    check (right_code in ('ORDER_WRITE', 'ORDER_APPROVE', 'RIGHTS_ADMIN', 'AI_ADMIN', 'SYS_ADMIN'));
comment on column user_rights.right_code is '권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영 / SYS_ADMIN 시스템 관리)';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('USER_RIGHT', 'SYS_ADMIN', '시스템 관리', '시스템 상태(STP-0700)를 봄: 접속 DB·마이그레이션·화면 서버 설정. 모든 계좌 권한으로만 줘요', 5);
