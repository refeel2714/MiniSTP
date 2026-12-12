-- title: 개발 요청: 현업 요청서, 단계 이력, AI 해석서, 증적, 개발 기록, 소스 반출 설정
-- erd: 2.51
-- changes-data: code_groups, common_codes
--
-- ERD v2.50 -> v2.51 (스펙 R-158 v1.116, 12/12 사용자 '현업 개발 요구를 회의·메일 대신 시스템에서, AI가 1차 해석').
-- 현업이 개발 요청을 쓰면(STP-9500) IT가 확인해 접수하고, AI에게 해석을 맡기면 AI가 지금 소스·스펙·화면 정의를 읽고
-- 해석서(요구 요약, 지금 근거 파일:줄, 대안과 추천, 영향 범위, 확인 질문)를 쓴다(STP-9510). AI는 해석까지만 하고
-- 설계 확정·개발·테스트 요청·배포 승인은 사람이 단계마다 남긴다. 회의록·메일 원문·첨부는 증적으로 쌓는다.
-- * 표 일곱(dev_requests, dev_request_texts, dev_request_events, dev_interpretations, dev_evidence, dev_records,
--   ai_source_settings), 모두 수정·삭제·비우기 금지. 지금 상태는 단계 이력의 마지막 행이다.
-- * 트리거: 단계 순서, 요청은 요청자만, 테스트 결과는 검수자만, 배포 승인은 개발자가 아닌 사람(다른 승인권자가 없으면
--   표시하고 허용), 제도 도입·원장·회계 로직 요청은 회의록이 있어야 설계 확정(12/12 사용자 결정), 판 번호는 차례로.
-- * 업무 권한 셋을 더한다: DEV_REQUEST 개발 요청, DEV_IT 개발 담당, DEV_RELEASE 배포 승인 (계좌 없이).
-- * AI 작업 종류 DEV(개발 해석)를 더한다. 계좌가 없는 작업이라 ai_jobs의 계좌 조건을 CHECK·DEV로 넓힌다.
-- * 소스 반출(ai_source_settings): 외부 LLM에 소스를 보내는지 따로 켜고 끈다. 적용 직후엔 행이 없어 꺼져 있다.
-- 기존 행은 바뀌지 않는다. 공통코드는 그룹 넷(구분·상태·증적·기록)과 권한 셋, 작업 종류 하나, 감사 행위 여섯이 는다.

-- 개발 요청 (ERD v2.51, R-158, 12/12 사용자 "현업 개발 요구 → IT 확인 → AI 해석 → 설계·개발 → 테스트 → 운영 배포"):
-- 회의·메일·협업 툴에 흩어지던 개발안과 판단 근거를 요청 한 건에 쌓는다. AI는 해석서까지만 쓰고(코드를 고치지 않음),
-- 단계는 사람이 넘긴다. 일곱 표 모두 수정·삭제 금지이고, 지금 상태는 단계 이력의 마지막 행이다.
create table if not exists dev_requests (
    request_no    integer primary key check (request_no between 1 and 9999),
    requested_on  date not null,
    requested_by  text not null check (requested_by <> ''),
    requested_at  timestamptz not null default now()
);

create table if not exists dev_request_texts (
    id          bigserial primary key,
    request_no  integer not null references dev_requests (request_no),
    version     integer not null check (version > 0),
    title       text not null check (length(btrim(title)) between 1 and 100),
    category    text not null check (category in ('POLICY', 'LEDGER', 'NEW_SCREEN', 'SCREEN', 'CONTROL', 'INTERFACE',
                                                  'OTHER')),
    body        text not null check (length(btrim(body)) between 1 and 4000),
    related     text[] not null default '{}' check (cardinality(related) <= 20),
    due_date    date,
    written_by  text not null check (written_by <> ''),
    written_at  timestamptz not null default now(),
    unique (request_no, version)
);

create table if not exists dev_request_events (
    id            bigserial primary key,
    request_no    integer not null references dev_requests (request_no),
    status        text not null check (status in ('SUBMITTED', 'RETURNED', 'REJECTED', 'ACCEPTED', 'AI_REQUESTED',
                                                    'AI_DONE', 'AI_QUESTION', 'AI_FAILED', 'AI_SKIPPED', 'DESIGNED',
                                                    'DEVELOPING', 'TEST_REQUESTED', 'TEST_FAILED', 'TESTED',
                                                    'RELEASE_APPROVED', 'DEPLOYED', 'CLOSED', 'CANCELED')),
    message       text not null default '' check (length(message) <= 2000),
    assignee      text check (assignee <> ''),
    tester        text check (tester <> ''),
    job_date      date,
    job_no        integer,
    text_version  integer check (text_version > 0),
    same_person   boolean not null default false,
    acted_by      text not null check (acted_by <> ''),
    acted_at      timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no),
    check (status not in ('RETURNED', 'REJECTED', 'AI_SKIPPED', 'TEST_FAILED', 'CANCELED')
           or length(btrim(message)) > 0),
    check ((status in ('AI_REQUESTED', 'AI_DONE', 'AI_QUESTION', 'AI_FAILED')) = (job_no is not null)),
    check ((status = 'TEST_REQUESTED') = (tester is not null)),
    check (assignee is null or status = 'ACCEPTED'),
    check (not same_person or status = 'RELEASE_APPROVED')
);
create index if not exists dev_request_events_request_idx on dev_request_events (request_no, id);
create index if not exists dev_request_events_job_idx on dev_request_events (job_date, job_no);

create table if not exists dev_interpretations (
    id             bigserial primary key,
    request_no     integer not null references dev_requests (request_no),
    version        integer not null check (version > 0),
    job_date       date not null,
    job_no         integer not null,
    text_version   integer not null check (text_version > 0),
    status         text not null check (status in ('DRAFT', 'QUESTIONS')),
    summary        text not null check (length(btrim(summary)) > 0),
    body           text not null check (length(btrim(body)) > 0),
    result         jsonb not null check (jsonb_typeof(result) ~ '^object$'),
    source_commit  text not null default '',
    spec_version   text not null default '',
    erd_version    text not null default '',
    created_at     timestamptz not null default now(),
    unique (request_no, version),
    unique (job_date, job_no),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

create table if not exists dev_evidence (
    id           bigserial primary key,
    request_no   integer not null references dev_requests (request_no),
    kind         text not null check (kind in ('MEETING', 'COMMENT', 'MAIL', 'LINK', 'FILE')),
    title        text not null default '' check (length(title) <= 200),
    body         text not null default '' check (length(body) <= 20000),
    url          text not null default '',
    file_name    text,
    file_size    integer check (file_size between 1 and 10485760),
    file_sha256  text check (file_sha256 ~ '^[0-9a-f]{64}$'),
    file_data    bytea,
    written_by   text not null check (written_by <> ''),
    written_at   timestamptz not null default now(),
    check (kind not in ('MEETING', 'COMMENT', 'MAIL') or length(btrim(body)) > 0),
    check (kind <> 'LINK' or url ~ '^https?://\S+$'),
    check ((kind = 'FILE') = (file_data is not null)),
    check ((file_data is null) = (file_name is null) and (file_data is null) = (file_size is null)
           and (file_data is null) = (file_sha256 is null))
);
create index if not exists dev_evidence_request_idx on dev_evidence (request_no, id);

create table if not exists dev_records (
    id                      bigserial primary key,
    request_no              integer not null references dev_requests (request_no),
    kind                    text not null check (kind in ('DESIGN', 'PR', 'TEST', 'DEPLOY')),
    interpretation_version  integer,
    option_no               integer check (option_no > 0),
    body                    text not null default '',
    pr_no                   integer check (pr_no > 0),
    branch                  text not null default '',
    commit_sha              text not null default '' check (commit_sha ~ '^([0-9a-f]{7,40})?$'),
    migrations              text[] not null default '{}',
    spec_version            text not null default '',
    erd_version             text not null default '',
    verify                  jsonb not null default '{}' check (jsonb_typeof(verify) ~ '^object$'),
    written_by              text not null check (written_by <> ''),
    written_at              timestamptz not null default now(),
    foreign key (request_no, interpretation_version) references dev_interpretations (request_no, version),
    check (kind = 'DESIGN' or (interpretation_version is null and option_no is null)),
    check (option_no is null or interpretation_version is not null),
    check (kind <> 'DESIGN' or length(btrim(body)) > 0),
    check (kind <> 'PR' or pr_no is not null or branch <> ''),
    check (kind <> 'DEPLOY' or commit_sha <> '')
);
create index if not exists dev_records_request_idx on dev_records (request_no, id);

-- 소스 반출 (R-158, 12/12 사용자 결정): AI 해석이 시스템 소스·스펙을 밖(외부 LLM)으로 보내도 되는지. 법인 AI 설정과 따로,
-- 권한 관리자가 켜고 끈다. 마지막 행이 지금 값이고 행이 없으면 꺼져 있다.
create table if not exists ai_source_settings (
    id       bigserial primary key,
    allowed  boolean not null,
    reason   text not null check (length(btrim(reason)) > 0),
    set_by   text not null check (set_by <> ''),
    set_at   timestamptz not null default now()
);

create or replace function ministp_dev_request_text() returns trigger language plpgsql as $$
declare
    last_version integer;
    requester text;
    now_status text;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select coalesce(max(version), 0) into last_version from dev_request_texts where request_no = new.request_no;
    if new.version <> last_version + 1 then
        raise exception 'dev_request_texts DR-%: the next version is %, not %', lpad(new.request_no::text, 4, '0'),
            last_version + 1, new.version using errcode = 'check_violation';
    end if;
    select requested_by into requester from dev_requests where request_no = new.request_no;
    if new.written_by <> requester then
        raise exception 'dev_request_texts DR-%: only the requester % writes the request', lpad(new.request_no::text, 4, '0'),
            requester using errcode = 'check_violation';
    end if;
    if new.version > 1 then
        select status into now_status from dev_request_events where request_no = new.request_no order by id desc limit 1;
        if now_status is null or now_status not in ('SUBMITTED', 'RETURNED') then
            raise exception 'dev_request_texts DR-%: the request is locked once IT accepts it (now %)',
                lpad(new.request_no::text, 4, '0'), coalesce(now_status, '(none)') using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_dev_request_event() returns trigger language plpgsql as $$
declare
    prev text;
    ok boolean;
    who text;
    last_date date;
    last_no integer;
    cat text;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select status into prev from dev_request_events where request_no = new.request_no order by id desc limit 1;
    ok := case coalesce(prev, '')
        when '' then new.status = 'SUBMITTED'
        when 'SUBMITTED' then new.status in ('ACCEPTED', 'RETURNED', 'REJECTED', 'CANCELED')
        when 'RETURNED' then new.status in ('SUBMITTED', 'CANCELED')
        when 'ACCEPTED' then new.status in ('AI_REQUESTED', 'AI_SKIPPED', 'RETURNED', 'CANCELED')
        when 'AI_REQUESTED' then new.status in ('AI_DONE', 'AI_QUESTION', 'AI_FAILED', 'CANCELED')
        when 'AI_DONE' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'AI_QUESTION' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'AI_FAILED' then new.status in ('AI_REQUESTED', 'AI_SKIPPED', 'RETURNED', 'CANCELED')
        when 'AI_SKIPPED' then new.status in ('AI_REQUESTED', 'DESIGNED', 'RETURNED', 'CANCELED')
        when 'DESIGNED' then new.status in ('DEVELOPING', 'CANCELED')
        when 'DEVELOPING' then new.status in ('TEST_REQUESTED', 'CANCELED')
        when 'TEST_REQUESTED' then new.status in ('TESTED', 'TEST_FAILED')
        when 'TEST_FAILED' then new.status in ('DEVELOPING', 'TEST_REQUESTED', 'CANCELED')
        when 'TESTED' then new.status in ('RELEASE_APPROVED', 'DEVELOPING', 'CANCELED')
        when 'RELEASE_APPROVED' then new.status = 'DEPLOYED'
        when 'DEPLOYED' then new.status = 'CLOSED'
        else false end;
    if not ok then
        raise exception 'dev_request_events DR-%: cannot go from % to %', lpad(new.request_no::text, 4, '0'),
            coalesce(prev, '(none)'), new.status using errcode = 'check_violation';
    end if;
    if new.status = 'SUBMITTED' then
        select requested_by into who from dev_requests where request_no = new.request_no;
        if new.acted_by <> who then
            raise exception 'dev_request_events DR-%: only the requester % submits', lpad(new.request_no::text, 4, '0'),
                who using errcode = 'check_violation';
        end if;
    elsif new.status in ('AI_DONE', 'AI_QUESTION', 'AI_FAILED') then
        select job_date, job_no into last_date, last_no from dev_request_events
         where request_no = new.request_no and status = 'AI_REQUESTED' order by id desc limit 1;
        if new.job_date is distinct from last_date or new.job_no is distinct from last_no then
            raise exception 'dev_request_events DR-%: the AI result must answer the job asked last',
                lpad(new.request_no::text, 4, '0') using errcode = 'check_violation';
        end if;
    elsif new.status in ('TESTED', 'TEST_FAILED') then
        select tester into who from dev_request_events
         where request_no = new.request_no and status = 'TEST_REQUESTED' order by id desc limit 1;
        if new.acted_by <> who then
            raise exception 'dev_request_events DR-%: only the tester % records the test result',
                lpad(new.request_no::text, 4, '0'), who using errcode = 'check_violation';
        end if;
    elsif new.status = 'RELEASE_APPROVED' and not new.same_person then
        select acted_by into who from dev_request_events
         where request_no = new.request_no and status = 'DEVELOPING' order by id desc limit 1;
        if new.acted_by = who then
            raise exception 'dev_request_events DR-%: the developer % cannot approve the release',
                lpad(new.request_no::text, 4, '0'), who using errcode = 'check_violation';
        end if;
    elsif new.status = 'DESIGNED' then
        select category into cat from dev_request_texts where request_no = new.request_no order by version desc limit 1;
        if cat in ('POLICY', 'LEDGER') and not exists (
                select 1 from dev_evidence where request_no = new.request_no and kind = 'MEETING') then
            raise exception 'dev_request_events DR-%: a % request needs meeting minutes before the design is fixed',
                lpad(new.request_no::text, 4, '0'), cat using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_dev_interpretation() returns trigger language plpgsql as $$
declare
    last_version integer;
begin
    perform pg_advisory_xact_lock(hashtext('ministp.dev_request:' || new.request_no));
    select coalesce(max(version), 0) into last_version from dev_interpretations where request_no = new.request_no;
    if new.version <> last_version + 1 then
        raise exception 'dev_interpretations DR-%: the next version is %, not %', lpad(new.request_no::text, 4, '0'),
            last_version + 1, new.version using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'dev_request_texts_order') then
        create trigger dev_request_texts_order before insert on dev_request_texts
            for each row execute function ministp_dev_request_text();
        create trigger dev_request_events_order before insert on dev_request_events
            for each row execute function ministp_dev_request_event();
        create trigger dev_interpretations_order before insert on dev_interpretations
            for each row execute function ministp_dev_interpretation();
    end if;
    foreach t in array array['dev_requests', 'dev_request_texts', 'dev_request_events', 'dev_interpretations',
                             'dev_evidence', 'dev_records', 'ai_source_settings'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

alter table user_rights drop constraint if exists user_rights_right_code_check;
alter table user_rights add constraint user_rights_right_code_check
    check (right_code in ('ORDER_WRITE', 'ORDER_APPROVE', 'RIGHTS_ADMIN', 'AI_ADMIN', 'SYS_ADMIN', 'DEV_REQUEST',
                          'DEV_IT', 'DEV_RELEASE'));
comment on column user_rights.right_code is '권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영 / SYS_ADMIN 시스템 관리 / DEV_REQUEST 개발 요청 / DEV_IT 개발 담당 / DEV_RELEASE 배포 승인)';
alter table ai_jobs drop constraint if exists ai_jobs_kind_check;
alter table ai_jobs add constraint ai_jobs_kind_check check (kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV'));
alter table ai_jobs drop constraint if exists ai_jobs_check;
alter table ai_jobs add constraint ai_jobs_check check (kind in ('CHECK', 'DEV') or account_id is not null);
comment on column ai_jobs.kind is '작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청 / DEV 개발 해석)';
alter table ai_model_settings drop constraint if exists ai_model_settings_job_kind_check;
alter table ai_model_settings add constraint ai_model_settings_job_kind_check
    check (job_kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION', 'DEV'));

comment on table dev_requests is '개발 요청 (현업이 올린 시스템 개발 요구 한 건, 번호 DR- + 네 자리, 수정·삭제 불가)';
comment on column dev_requests.request_no is '요청번호 (DR- + 네 자리)';
comment on column dev_requests.requested_on is '요청일';
comment on column dev_requests.requested_by is '요청자';
comment on column dev_requests.requested_at is '요청 시각';
comment on table dev_request_texts is '요청서 판 (고칠 때마다 한 판, IT 접수 뒤엔 보완 요청 때만, 수정·삭제 불가)';
comment on column dev_request_texts.id is '행 번호';
comment on column dev_request_texts.request_no is '요청번호';
comment on column dev_request_texts.version is '판';
comment on column dev_request_texts.title is '제목';
comment on column dev_request_texts.category is '구분 (POLICY 제도 도입 / LEDGER 원장·회계 로직 / NEW_SCREEN 화면 신설 / SCREEN 화면 개선 / CONTROL 통제·권한 / INTERFACE 외부 연동 / OTHER 기타)';
comment on column dev_request_texts.body is '요청 내용 (배경·근거, 요구 내용, 바라는 결과)';
comment on column dev_request_texts.related is '관련 (계정·모형·화면·규칙 번호)';
comment on column dev_request_texts.due_date is '희망 시행일';
comment on column dev_request_texts.written_by is '쓴 사람';
comment on column dev_request_texts.written_at is '쓴 시각';
comment on table dev_request_events is '개발 요청 단계 이력 (마지막 행이 지금 상태, 순서·요청자·검수자·배포 승인 분리·회의록은 트리거가 지킴, 수정·삭제 불가)';
comment on column dev_request_events.id is '행 번호';
comment on column dev_request_events.request_no is '요청번호';
comment on column dev_request_events.status is '상태';
comment on column dev_request_events.message is '의견·사유';
comment on column dev_request_events.assignee is 'IT 담당 (접수 때)';
comment on column dev_request_events.tester is '검수자 (테스트 요청 때)';
comment on column dev_request_events.job_date is 'AI 요청일';
comment on column dev_request_events.job_no is 'LLM 요청번호';
comment on column dev_request_events.text_version is '요청서 판';
comment on column dev_request_events.same_person is '개발자 배포 승인 여부 (다른 배포 승인권자가 없을 때만)';
comment on column dev_request_events.acted_by is '한 사람';
comment on column dev_request_events.acted_at is '한 시각';
comment on table dev_interpretations is 'AI 해석서 (AI가 소스·스펙을 읽고 쓴 판, 코드는 고치지 않음, 수정·삭제 불가)';
comment on column dev_interpretations.id is '행 번호';
comment on column dev_interpretations.request_no is '요청번호';
comment on column dev_interpretations.version is '해석서 판';
comment on column dev_interpretations.job_date is 'AI 요청일';
comment on column dev_interpretations.job_no is 'LLM 요청번호';
comment on column dev_interpretations.text_version is '읽은 요청서 판';
comment on column dev_interpretations.status is '해석 상태 (DRAFT 해석안 / QUESTIONS 질문만)';
comment on column dev_interpretations.summary is '요구 요약';
comment on column dev_interpretations.body is '해석서 (요약·근거·대안·영향·질문)';
comment on column dev_interpretations.result is '해석 결과 (근거·대안·영향·질문 구조)';
comment on column dev_interpretations.source_commit is '읽은 소스 커밋';
comment on column dev_interpretations.spec_version is '스펙 판';
comment on column dev_interpretations.erd_version is 'ERD 판';
comment on column dev_interpretations.created_at is '기록 시각';
comment on table dev_evidence is '개발 요청 증적 (회의록·의견·메일 원문·링크·첨부, 첨부는 sha256으로 묶음, 수정·삭제 불가)';
comment on column dev_evidence.id is '행 번호';
comment on column dev_evidence.request_no is '요청번호';
comment on column dev_evidence.kind is '증적 종류 (MEETING 회의록 / COMMENT 의견 / MAIL 메일 원문 / LINK 외부 링크 / FILE 첨부 파일)';
comment on column dev_evidence.title is '제목';
comment on column dev_evidence.body is '내용';
comment on column dev_evidence.url is '링크';
comment on column dev_evidence.file_name is '파일 이름';
comment on column dev_evidence.file_size is '파일 크기 (바이트)';
comment on column dev_evidence.file_sha256 is '파일 sha256';
comment on column dev_evidence.file_data is '파일 내용';
comment on column dev_evidence.written_by is '남긴 사람';
comment on column dev_evidence.written_at is '남긴 시각';
comment on table dev_records is '개발 기록 (설계 확정·PR·테스트 결과·운영 배포, 수정·삭제 불가)';
comment on column dev_records.id is '행 번호';
comment on column dev_records.request_no is '요청번호';
comment on column dev_records.kind is '기록 종류 (DESIGN 설계 확정 / PR 개발 PR / TEST 테스트 결과 / DEPLOY 운영 배포)';
comment on column dev_records.interpretation_version is '채택한 해석서 판';
comment on column dev_records.option_no is '채택한 대안';
comment on column dev_records.body is '내용';
comment on column dev_records.pr_no is 'PR 번호';
comment on column dev_records.branch is '브랜치';
comment on column dev_records.commit_sha is '커밋';
comment on column dev_records.migrations is '적용 마이그레이션';
comment on column dev_records.spec_version is '스펙 판';
comment on column dev_records.erd_version is 'ERD 판';
comment on column dev_records.verify is 'verify 결과';
comment on column dev_records.written_by is '남긴 사람';
comment on column dev_records.written_at is '남긴 시각';
comment on table ai_source_settings is 'AI 소스 반출 허용 (개발 해석이 소스·스펙을 외부 LLM에 보내도 되는지, 마지막 행이 지금 값, 행이 없으면 꺼짐, 수정·삭제 불가)';
comment on column ai_source_settings.id is '행 번호';
comment on column ai_source_settings.allowed is '반출 허용';
comment on column ai_source_settings.reason is '사유';
comment on column ai_source_settings.set_by is '바꾼 사람';
comment on column ai_source_settings.set_at is '바꾼 시각';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('DEV_CATEGORY', '개발 요청 구분', '현업 개발 요청의 갈래 (R-158). 제도 도입·원장·회계 로직은 설계 확정 때 회의록이 있어야 해요.', 'dev_request_texts.category', true),
    ('DEV_STATUS', '개발 요청 상태', '개발 요청의 지금 상태 (R-158). 단계 이력의 마지막 행이고 순서는 DB가 지켜요.', 'dev_request_events.status', true),
    ('DEV_INTERPRETATION', 'AI 해석서 상태', 'AI 해석서 한 판의 모양 (R-158).', 'dev_interpretations.status', true),
    ('DEV_EVIDENCE', '개발 증적 종류', '개발 요청에 쌓는 판단 근거 (R-158). 고치거나 지울 수 없어요.', 'dev_evidence.kind', true),
    ('DEV_RECORD', '개발 기록 종류', '단계마다 남는 개발 기록 (R-158).', 'dev_records.kind', true);

insert into common_codes (group_id, code, name, description, sort_order) values
    ('DEV_CATEGORY', 'POLICY', '제도 도입', '법령·회계기준·세법 같은 제도가 바뀌어 처리 방식이 달라짐 (회의록 필수)', 1),
    ('DEV_CATEGORY', 'LEDGER', '원장·회계 로직', '원장 계산·분개·평가·마감 로직을 바꿈 (회의록 필수)', 2),
    ('DEV_CATEGORY', 'NEW_SCREEN', '화면 신설', '없던 화면을 만듦', 3),
    ('DEV_CATEGORY', 'SCREEN', '화면 개선', '있는 화면의 칸·버튼·조회를 고침', 4),
    ('DEV_CATEGORY', 'CONTROL', '통제·권한', '결재·권한·지침 같은 통제를 더하거나 바꿈', 5),
    ('DEV_CATEGORY', 'INTERFACE', '외부 연동', '증권사·ERP·공공 데이터와 주고받는 것', 6),
    ('DEV_CATEGORY', 'OTHER', '기타', '위에 없는 요청', 7),
    ('DEV_STATUS', 'SUBMITTED', '요청', '① 현업이 요청서를 올림 (IT 접수 전엔 고칠 수 있어요)', 1),
    ('DEV_STATUS', 'RETURNED', '보완 요청', '① IT가 사유와 함께 돌려보냄. 요청자가 고쳐 다시 요청해요', 2),
    ('DEV_STATUS', 'REJECTED', '반려', '② IT가 하지 않기로 함 (사유)', 3),
    ('DEV_STATUS', 'ACCEPTED', '접수', '② IT가 확인하고 담당을 정함. 요청서는 잠겨요', 4),
    ('DEV_STATUS', 'AI_REQUESTED', 'AI 해석 중', '③ IT가 AI에게 해석을 맡김 (LLM 요청번호)', 5),
    ('DEV_STATUS', 'AI_DONE', 'AI 해석 완료', '③ AI가 해석서를 씀 (요약·근거·대안·영향·질문)', 6),
    ('DEV_STATUS', 'AI_QUESTION', 'AI 질문', '③ AI가 대안을 쓰기 전에 확인할 것을 물음', 7),
    ('DEV_STATUS', 'AI_FAILED', 'AI 해석 실패', '③ 호출 오류·킬 스위치·소스 반출 꺼짐·취소로 해석서가 없음', 8),
    ('DEV_STATUS', 'AI_SKIPPED', '해석 생략', '③ IT가 사유를 남기고 AI 해석을 건너뜀', 9),
    ('DEV_STATUS', 'DESIGNED', '설계 확정', '④ IT가 채택한 대안과 설계 요지를 남김', 10),
    ('DEV_STATUS', 'DEVELOPING', '개발 중', '④ IT가 개발함 (PR·브랜치)', 11),
    ('DEV_STATUS', 'TEST_REQUESTED', '테스트 요청', '⑤ IT가 검수자(기본 요청자)에게 테스트를 맡김', 12),
    ('DEV_STATUS', 'TEST_FAILED', '테스트 반려', '⑤ 검수자가 사유와 함께 돌려보냄', 13),
    ('DEV_STATUS', 'TESTED', '테스트 완료', '⑤ 검수자가 통과시킴', 14),
    ('DEV_STATUS', 'RELEASE_APPROVED', '배포 승인', '⑥ 개발한 사람이 아닌 배포 승인권자가 승인함', 15),
    ('DEV_STATUS', 'DEPLOYED', '배포 완료', '⑥ 운영 폴더의 dev deploy가 커밋·마이그레이션·verify를 남김', 16),
    ('DEV_STATUS', 'CLOSED', '종료', '요청자가 운영에서 확인하고 끝냄', 17),
    ('DEV_STATUS', 'CANCELED', '취소', '요청자(접수 전)나 IT가 거둠 (사유)', 18),
    ('DEV_INTERPRETATION', 'DRAFT', '해석안', '요구 요약·근거·대안과 추천·영향 범위·확인 질문을 모두 씀', 1),
    ('DEV_INTERPRETATION', 'QUESTIONS', '질문만', '확인할 것이 있어 대안을 쓰기 전에 물음. 답을 넣어 다시 맡겨요', 2),
    ('DEV_EVIDENCE', 'MEETING', '회의록', '회의 참석자·결정 사항 (제도 도입·원장 로직은 설계 확정 전에 꼭)', 1),
    ('DEV_EVIDENCE', 'COMMENT', '의견', '요청자·IT·검수자의 의견 한 줄', 2),
    ('DEV_EVIDENCE', 'MAIL', '메일 원문', '주고받은 메일·협업 툴 글을 그대로 붙임', 3),
    ('DEV_EVIDENCE', 'LINK', '외부 링크', '협업 툴·문서의 주소', 4),
    ('DEV_EVIDENCE', 'FILE', '첨부 파일', '파일 내용과 sha256 (10MB까지, 명령 dev evidence --file)', 5),
    ('DEV_RECORD', 'DESIGN', '설계 확정', '채택한 해석서 판·대안과 설계 요지', 1),
    ('DEV_RECORD', 'PR', '개발 PR', 'PR 번호·브랜치·커밋', 2),
    ('DEV_RECORD', 'TEST', '테스트 결과', '검수자의 통과·반려와 의견', 3),
    ('DEV_RECORD', 'DEPLOY', '운영 배포', '운영 커밋·적용 마이그레이션·스펙·ERD 판·verify 결과', 4),
    ('USER_RIGHT', 'DEV_REQUEST', '개발 요청', '현업이 시스템 개발 요청을 쓰고 고침 (R-158, 계좌 없이)', 6),
    ('USER_RIGHT', 'DEV_IT', '개발 담당', 'IT가 개발 요청을 접수·보완 요청·반려하고 AI 해석을 맡기고 설계·개발·테스트 요청을 남김 (R-158)', 7),
    ('USER_RIGHT', 'DEV_RELEASE', '배포 승인', '운영 배포를 승인함. 개발한 사람은 못 해요 (R-158)', 8),
    ('AI_JOB_KIND', 'DEV', '개발 해석', 'IT가 맡긴 개발 요청을 지금 소스·스펙·화면 정의로 읽고 해석서를 씀 (R-158). 코드는 고치지 않고 계좌가 없어요', 5),
    ('AUDIT_ACTION', 'DEV_REQUEST', '개발 요청', '현업이 개발 요청서 1판을 올림 (요청번호 DR- + 네 자리)', 125),
    ('AUDIT_ACTION', 'DEV_EDIT', '개발 요청 수정', '요청자가 요청서를 고쳐 새 판을 쌓음 (IT 접수 전이나 보완 요청 때)', 126),
    ('AUDIT_ACTION', 'DEV_STEP', '개발 요청 단계', '접수·보완 요청·AI 해석·설계 확정·테스트·배포 승인 같은 단계 이력 한 행', 127),
    ('AUDIT_ACTION', 'DEV_EVIDENCE', '개발 증적', '회의록·의견·메일 원문·링크·첨부 파일이나 PR을 요청에 남김', 128),
    ('AUDIT_ACTION', 'DEV_DEPLOY', '운영 배포 기록', '운영 폴더의 dev deploy가 커밋·적용 마이그레이션·verify 결과를 남김', 129),
    ('AUDIT_ACTION', 'AI_SOURCE', 'AI 소스 반출 설정', '개발 해석이 소스·스펙을 외부 LLM에 보내도 되는지 켜거나 끔 (권한 관리)', 130);

-- 조회 전용 DB 역할(README의 ministp_reader)이 있으면 새 표도 읽게
do $$
begin
    if exists (select 1 from pg_roles where rolname = 'ministp_reader') then
        execute 'grant select on all tables in schema public to ministp_reader';
    end if;
end $$;
