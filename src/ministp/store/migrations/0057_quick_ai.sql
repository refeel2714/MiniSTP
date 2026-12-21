-- title: 간편 AI: AI 작업 종류에 간편 질문(QUICK)
-- erd: 2.57
-- changes-data: common_codes
--
-- ERD v2.56 -> v2.57 (스펙 R-165 v1.124, 12/11 사용자 결정 '간편 AI'). 화면 옆 간편 AI에 물은 짧은 질문을 AI 작업의 새 종류
-- QUICK(간편 질문)으로 남긴다. 표는 늘지 않고, AI 작업과 모델 설정의 작업 종류 CHECK를 넓히고 공통코드 하나를 더한다.
-- 기존 행은 바뀌지 않고, 적용 직후에는 간편 질문이 없다.

alter table ai_jobs drop constraint if exists ai_jobs_kind_check;
alter table ai_jobs add constraint ai_jobs_kind_check
    check (kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV', 'QUICK'));
comment on column ai_jobs.kind is '작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청 / DEV 개발 해석 / QUICK 간편 질문)';
alter table ai_model_settings drop constraint if exists ai_model_settings_job_kind_check;
alter table ai_model_settings add constraint ai_model_settings_job_kind_check
    check (job_kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV', 'QUICK'));

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AI_JOB_KIND', 'QUICK', '간편 질문', '화면 옆 간편 AI에 물은 짧은 질문 (R-165). 읽기만 하고 답과 함께 처리할 화면을 열어 줘요. 무거운 질문은 질문(ASK)으로 AI 작업함에 맡겨요', 6);
