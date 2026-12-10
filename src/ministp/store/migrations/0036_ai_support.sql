-- title: AI 지원: AI 작업·호출 기록·통제·모델·한도, 블록 요청서, 자동 실행 위임, 전략 실험
-- erd: 2.36
-- changes-data: code_groups, common_codes
--
-- ERD v2.35 -> v2.36 (스펙 R-129~R-132, 처음 초안은 v2.27 -> v2.28이었고 12/12 통합 때 번호를 옮김, D11 S2·S3·S6, 12/10 사용자 '9천번대까지 이어서 쭉 진행'). LLM은 매매 루프
-- 밖에 둔다: 사람이 맡긴 일(AI 작업)을 별도 작업자 프로세스가 읽기 전용 도구로 처리하고, 호출마다 무엇이 밖으로
-- 나갔는지 남긴다. 쓰기는 전략 초안 저장 하나뿐이고 승인은 사람이 한다. 법인별 AI 사용·반출·마스킹, 킬 스위치,
-- 작업 종류별 모델과 호출·비용 한도는 모두 이력으로 쌓는다. 전략 명세가 쓸 블록이 없으면 블록 요청서로 모으고,
-- 전략 버전 단위 자동 실행 위임(작성자 아닌 승인권자, 한도·기간, 사후 확인)과 전략 실험(백테스트) 결과도 남긴다.
-- MCP 서버(`ministp mcp`)의 도구 호출도 같은 통제를 거치고 호출마다 남긴다(12/10 사용자).
-- 모두 수정·삭제·비우기 금지. 적용 직후에는 행이 없어 AI 작업자와 MCP 서버 모두 꺼져 있다(법인 설정 행이 생겨야 켜진다).

-- AI 작업 (R-129): 사람이 맡긴 일 한 건. 날마다 번호(J0001)를 매기고, 상태는 작업 이력의 마지막 행이다.
create table if not exists ai_jobs (
    job_date      date not null,
    job_no        integer not null check (job_no > 0),
    kind          text not null check (kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION')),
    screen_id     text not null default '' check (screen_id ~ '^(|STP-[0-9]{4})$'),
    account_id    text references trading_accounts (account_id),
    strategy_id   text references strategies (strategy_id),
    prompt        text not null check (length(btrim(prompt)) between 1 and 4000),
    parent_date   date,
    parent_no     integer,
    requested_by  text not null check (requested_by <> ''),
    requested_at  timestamptz not null default now(),
    primary key (job_date, job_no),
    foreign key (parent_date, parent_no) references ai_jobs (job_date, job_no),
    check (kind = 'CHECK' or account_id is not null)
);
create index if not exists ai_jobs_account_idx on ai_jobs (account_id, job_date);

create table if not exists ai_job_events (
    id         bigserial primary key,
    job_date   date not null,
    job_no     integer not null,
    status     text not null check (status in ('RUNNING', 'DONE', 'QUESTION', 'FAILED', 'CANCELED')),
    message    text not null default '',
    result     jsonb not null default '{}' check (jsonb_typeof(result) ~ '^object$'),
    acted_by   text not null check (acted_by <> ''),
    acted_at   timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);
create index if not exists ai_job_events_job_idx on ai_job_events (job_date, job_no, id);

create table if not exists ai_calls (
    id                bigserial primary key,
    job_date          date not null,
    job_no            integer not null,
    model             text not null check (model ~ '^[a-z0-9][a-z0-9.:-]*$'),
    prompt_name       text not null,
    effort            text not null check (effort in ('low', 'medium', 'high', 'xhigh', 'max')),
    rounds            integer not null check (rounds >= 0),
    tools             text[] not null default '{}',
    sent              jsonb not null check (jsonb_typeof(sent) ~ '^object$'),
    masked            integer not null default 0 check (masked >= 0),
    input_tokens      integer not null default 0 check (input_tokens >= 0),
    output_tokens     integer not null default 0 check (output_tokens >= 0),
    cache_read_tokens integer not null default 0 check (cache_read_tokens >= 0),
    cost_usd          numeric(12, 6) not null default 0 check (cost_usd >= 0),
    cost_won          integer not null default 0 check (cost_won >= 0),
    elapsed_ms        integer not null default 0 check (elapsed_ms >= 0),
    outcome           text not null check (outcome in ('OK', 'ERROR', 'REFUSED', 'BLOCKED')),
    error             text not null default '',
    worker_id         text not null default '',
    called_at         timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);
create index if not exists ai_calls_day_idx on ai_calls (job_date, job_no);

-- MCP 도구 호출 (R-116·R-130, 12/10 사용자 "MCP 서버를 AI 통제 안으로"): Claude 데스크톱·Claude Code 같은 MCP 클라이언트가
-- `ministp mcp` 서버의 읽기 도구를 부를 때마다 한 행. 킬 스위치·법인 AI 설정이 막으면 막음으로 남고 아무것도 나가지 않는다.
create table if not exists mcp_calls (
    id          bigserial primary key,
    session_id  text not null check (session_id <> ''),
    client      text not null default '',
    called_by   text not null check (called_by <> ''),
    account_id  text references trading_accounts (account_id),
    tool        text not null check (tool ~ '^[a-z][a-z_]*$'),
    args        jsonb not null default '{}' check (jsonb_typeof(args) ~ '^object$'),
    rows_out    integer not null default 0 check (rows_out >= 0),
    masked      integer not null default 0 check (masked >= 0),
    sent        text not null default '',
    elapsed_ms  integer not null default 0 check (elapsed_ms >= 0),
    outcome     text not null check (outcome in ('OK', 'ERROR', 'BLOCKED')),
    error       text not null default '',
    called_at   timestamptz not null default now()
);
create index if not exists mcp_calls_at_idx on mcp_calls (called_at);

create table if not exists ai_job_reviews (
    id           bigserial primary key,
    job_date     date not null,
    job_no       integer not null,
    verdict      text not null check (verdict in ('ADOPT', 'HOLD', 'DISMISS')),
    note         text not null default '',
    reviewed_by  text not null check (reviewed_by <> ''),
    reviewed_at  timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

-- AI 통제 (R-130): 법인별 사용·반출·마스킹·위임 허용, 전체 킬 스위치. 마지막 행이 지금 값이다.
create table if not exists ai_company_settings (
    id                bigserial primary key,
    company_id        text not null references companies (company_id),
    ai_enabled        boolean not null,
    external_llm      boolean not null,
    mask_accounts     boolean not null default true,
    mask_names        boolean not null default true,
    attach_files      boolean not null default false,
    mandates_allowed  boolean not null default false,
    reason            text not null check (length(btrim(reason)) > 0),
    set_by            text not null check (set_by <> ''),
    set_at            timestamptz not null default now(),
    check (ai_enabled or not external_llm)
);
create index if not exists ai_company_settings_company_idx on ai_company_settings (company_id, id);

create table if not exists ai_kill_switch (
    id      bigserial primary key,
    active  boolean not null,
    reason  text not null check (length(btrim(reason)) > 0),
    set_by  text not null check (set_by <> ''),
    set_at  timestamptz not null default now()
);

-- AI 운영 (R-130): 작업 종류별 모델(정확한 모델 ID로 고정)과 노력 수준, 하루 호출·비용 한도.
create table if not exists ai_model_settings (
    id          bigserial primary key,
    job_kind    text not null check (job_kind in ('TRANSLATE', 'ASK', 'CHECK', 'ACTION')),
    model       text not null check (model ~ '^[a-z0-9][a-z0-9.:-]*$'),
    effort      text not null check (effort in ('low', 'medium', 'high', 'xhigh', 'max')),
    max_tokens  integer not null check (max_tokens between 1024 and 64000),
    reason      text not null check (length(btrim(reason)) > 0),
    set_by      text not null check (set_by <> ''),
    set_at      timestamptz not null default now()
);

create table if not exists ai_limits (
    id              bigserial primary key,
    scope           text not null check (scope in ('ALL', 'COMPANY', 'USER', 'KIND')),
    scope_key       text not null default '',
    daily_calls     integer check (daily_calls > 0),
    daily_cost_won  integer check (daily_cost_won > 0),
    reason          text not null check (length(btrim(reason)) > 0),
    set_by          text not null check (set_by <> ''),
    set_at          timestamptz not null default now(),
    check ((scope = 'ALL') = (scope_key = ''))
);

create table if not exists ai_worker_events (
    id         bigserial primary key,
    worker_id  text not null check (worker_id <> ''),
    host       text not null default '',
    event      text not null check (event in ('START', 'BEAT', 'STOP')),
    note       text not null default '',
    at         timestamptz not null default now()
);
create index if not exists ai_worker_events_worker_idx on ai_worker_events (worker_id, id);

-- 블록 요청서 (R-131): 명세 블록이 없어 번역하지 못한 문장을 블록마다 모은다. 기다리는 전략 수가 우선순위다.
create table if not exists block_requests (
    request_id  text primary key check (request_id ~ '^K[0-9]{3}$'),
    block_code  text not null unique check (block_code ~ '^[a-z][a-z0-9_]{1,39}$'),
    block_kind  text not null check (block_kind in ('SOURCE', 'METRIC', 'CONDITION', 'ACTION', 'TIMING')),
    summary     text not null check (length(btrim(summary)) between 1 and 200),
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table if not exists block_request_links (
    id          bigserial primary key,
    request_id  text not null references block_requests (request_id),
    strategy_id text references strategies (strategy_id),
    job_date    date,
    job_no      integer,
    quote       text not null check (length(btrim(quote)) between 1 and 400),
    linked_by   text not null check (linked_by <> ''),
    linked_at   timestamptz not null default now(),
    foreign key (job_date, job_no) references ai_jobs (job_date, job_no)
);

create table if not exists block_request_events (
    id          bigserial primary key,
    request_id  text not null references block_requests (request_id),
    status      text not null check (status in ('REVIEW', 'NEED_DATA', 'OUT_OF_SCOPE', 'BUILDING', 'DONE')),
    note        text not null default '',
    acted_by    text not null check (acted_by <> ''),
    acted_at    timestamptz not null default now()
);

-- 자동 실행 위임 (R-132, D11 S6): 전략 버전 하나에 한도·기간을 붙여 승인권자가 위임한다. 위임된 신호는 그
-- 승인권자 이름으로 결재까지 가고, 다음 영업일에 사람이 사후 확인한다.
create table if not exists strategy_mandates (
    mandate_id     text primary key check (mandate_id ~ '^M[0-9]{3}$'),
    strategy_id    text not null,
    version        integer not null,
    account_id     text not null references trading_accounts (account_id),
    daily_value    bigint not null check (daily_value > 0),
    daily_orders   integer not null check (daily_orders between 1 and 50),
    valid_from     date not null,
    valid_to       date not null,
    note           text not null default '',
    requested_by   text not null check (requested_by <> ''),
    requested_at   timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (valid_from <= valid_to and valid_to <= valid_from + 366)
);

create table if not exists strategy_mandate_events (
    id          bigserial primary key,
    mandate_id  text not null references strategy_mandates (mandate_id),
    action      text not null check (action in ('APPROVE', 'REJECT', 'REVOKE')),
    reason      text not null default '',
    acted_by    text not null check (acted_by <> ''),
    acted_at    timestamptz not null default now(),
    check (action = 'APPROVE' or length(btrim(reason)) > 0)
);

create table if not exists mandate_orders (
    trade_date   date not null,
    request_no   integer not null,
    mandate_id   text not null references strategy_mandates (mandate_id),
    amount       bigint not null check (amount >= 0),
    approved_by  text not null check (approved_by <> ''),
    created_at   timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no)
);

create table if not exists mandate_confirmations (
    trade_date    date not null,
    request_no    integer not null,
    note          text not null default '',
    confirmed_by  text not null check (confirmed_by <> ''),
    confirmed_at  timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references mandate_orders (trade_date, request_no)
);

-- 전략 실험 (R-131, D11 S3): 버전의 명세를 원장에 남은 종가로 돌려 본 결과. 주문·원장과는 상관없다.
create table if not exists strategy_backtests (
    run_id       text primary key check (run_id ~ '^L[0-9]{4}$'),
    strategy_id  text not null,
    version      integer not null,
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    date_from    date not null,
    date_to      date not null,
    capital      bigint not null check (capital > 0),
    result       jsonb not null check (jsonb_typeof(result) ~ '^object$'),
    run_by       text not null check (run_by <> ''),
    run_at       timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (date_from <= date_to)
);

-- R-129: 작업 이력은 차례대로(시작 → 끝 한 번, 시작 전에만 취소). R-132: 위임은 요청자·버전 작성자가 아닌 사람이
-- 승인·반려하고, 승인된 위임만 거둬들인다. 위임 주문의 승인자는 위임을 승인한 사람이다.
create or replace function ministp_ai_job_event_order() returns trigger language plpgsql as $$
declare prev text;
begin
    select coalesce((select status from ai_job_events where job_date = new.job_date and job_no = new.job_no
                     order by id desc limit 1), '') into prev;
    if not ((new.status in ('RUNNING', 'CANCELED') and prev = '')
            or (new.status in ('DONE', 'QUESTION', 'FAILED') and prev = 'RUNNING')) then
        raise exception 'ai job % %: % cannot follow %', new.job_date, new.job_no, new.status,
            case prev when '' then 'nothing' else prev end using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_mandate_event_order() returns trigger language plpgsql as $$
declare
    prev text;
    asker text;
    author text;
begin
    select coalesce((select action from strategy_mandate_events where mandate_id = new.mandate_id
                     order by id desc limit 1), '') into prev;
    if not ((new.action in ('APPROVE', 'REJECT') and prev = '') or (new.action = 'REVOKE' and prev = 'APPROVE')) then
        raise exception 'mandate %: % cannot follow %', new.mandate_id, new.action,
            case prev when '' then 'nothing' else prev end using errcode = 'check_violation';
    end if;
    if new.action in ('APPROVE', 'REJECT') then
        select m.requested_by, v.written_by into asker, author
          from strategy_mandates m join strategy_versions v using (strategy_id, version)
         where m.mandate_id = new.mandate_id;
        if new.acted_by in (asker, author) then
            raise exception 'mandate %: % asked for it or wrote the version and cannot approve or reject it',
                new.mandate_id, new.acted_by using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

create or replace function ministp_mandate_order_match() returns trigger language plpgsql as $$
declare
    approver text;
    want_account text;
    got_account text;
begin
    select e.acted_by, m.account_id into approver, want_account
      from strategy_mandates m join strategy_mandate_events e using (mandate_id)
     where m.mandate_id = new.mandate_id and e.action = 'APPROVE';
    select account_id into got_account from order_requests where trade_date = new.trade_date and request_no = new.request_no;
    if approver is null or new.approved_by <> approver or got_account <> want_account then
        raise exception 'mandate order %-%: mandate % is not approved, or approver or account does not match',
            new.trade_date, new.request_no, new.mandate_id using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'ai_job_events_order') then
        create trigger ai_job_events_order before insert on ai_job_events
            for each row execute function ministp_ai_job_event_order();
        create trigger strategy_mandate_events_order before insert on strategy_mandate_events
            for each row execute function ministp_mandate_event_order();
        create trigger mandate_orders_match before insert on mandate_orders
            for each row execute function ministp_mandate_order_match();
    end if;
    foreach t in array array['ai_jobs', 'ai_job_events', 'ai_calls', 'mcp_calls', 'ai_job_reviews', 'ai_company_settings',
                             'ai_kill_switch', 'ai_model_settings', 'ai_limits', 'ai_worker_events', 'block_requests',
                             'block_request_links', 'block_request_events', 'strategy_mandates',
                             'strategy_mandate_events', 'mandate_orders', 'mandate_confirmations',
                             'strategy_backtests'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table ai_jobs is 'AI 작업 (사람이 맡긴 일, 날마다 번호, 수정·삭제 불가)';
comment on column ai_jobs.job_date is '요청일';
comment on column ai_jobs.job_no is 'LLM 요청번호';
comment on column ai_jobs.kind is '작업 종류 (TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험 / ACTION 실행 요청)';
comment on column ai_jobs.screen_id is '출발 화면';
comment on column ai_jobs.account_id is '계좌 ID';
comment on column ai_jobs.strategy_id is '전략 ID';
comment on column ai_jobs.prompt is '요청 (원문·질문)';
comment on column ai_jobs.parent_date is '앞 작업 요청일';
comment on column ai_jobs.parent_no is '앞 LLM 요청번호';
comment on column ai_jobs.requested_by is '요청자';
comment on column ai_jobs.requested_at is '요청 시각';
comment on table ai_job_events is 'AI 작업 이력 (시작·완료·질문·실패·취소, 마지막 행이 상태, 수정·삭제 불가)';
comment on column ai_job_events.id is '이력 번호';
comment on column ai_job_events.job_date is '요청일';
comment on column ai_job_events.job_no is 'LLM 요청번호';
comment on column ai_job_events.status is '상태 (RUNNING 처리 중 / DONE 완료 / QUESTION 질문 / FAILED 실패 / CANCELED 취소)';
comment on column ai_job_events.message is '메시지';
comment on column ai_job_events.result is '결과 (답·명세 초안·주문안·질문, JSON)';
comment on column ai_job_events.acted_by is '처리자';
comment on column ai_job_events.acted_at is '처리 시각';
comment on table ai_calls is 'AI 호출 기록 (모델·도구·밖으로 나간 내용·토큰·비용, 수정·삭제 불가)';
comment on column ai_calls.id is '호출 번호';
comment on column ai_calls.job_date is '요청일';
comment on column ai_calls.job_no is 'LLM 요청번호';
comment on column ai_calls.model is '모델';
comment on column ai_calls.prompt_name is '프롬프트';
comment on column ai_calls.effort is '노력 수준';
comment on column ai_calls.rounds is '왕복 수';
comment on column ai_calls.tools is '도구 호출 (차례대로)';
comment on column ai_calls.sent is '반출 내용 (마스킹 뒤, JSON)';
comment on column ai_calls.masked is '마스킹 항목 수';
comment on column ai_calls.input_tokens is '입력 토큰';
comment on column ai_calls.output_tokens is '출력 토큰';
comment on column ai_calls.cache_read_tokens is '캐시 읽기 토큰';
comment on column ai_calls.cost_usd is '비용 (USD)';
comment on column ai_calls.cost_won is '비용 (원, 추정 환율)';
comment on column ai_calls.elapsed_ms is '걸린 시간 (ms)';
comment on column ai_calls.outcome is '결과 (OK 완료 / ERROR 오류 / REFUSED 모델 거절 / BLOCKED 통제로 막음)';
comment on column ai_calls.error is '오류';
comment on column ai_calls.worker_id is '작업자';
comment on column ai_calls.called_at is '호출 시각';
comment on table mcp_calls is 'MCP 도구 호출 기록 (부른 사람·계좌·도구·밖으로 나간 결과, 수정·삭제 불가)';
comment on column mcp_calls.id is '호출 번호';
comment on column mcp_calls.session_id is 'MCP 세션';
comment on column mcp_calls.client is '클라이언트';
comment on column mcp_calls.called_by is '부른 사람';
comment on column mcp_calls.account_id is '계좌 ID';
comment on column mcp_calls.tool is '도구';
comment on column mcp_calls.args is '입력 (JSON)';
comment on column mcp_calls.rows_out is '내보낸 행 수';
comment on column mcp_calls.masked is '마스킹 항목 수';
comment on column mcp_calls.sent is '반출 내용 (마스킹 뒤)';
comment on column mcp_calls.elapsed_ms is '걸린 시간 (ms)';
comment on column mcp_calls.outcome is '결과 (OK 정상 / ERROR 오류 / BLOCKED 통제로 막음)';
comment on column mcp_calls.error is '오류';
comment on column mcp_calls.called_at is '호출 시각';
comment on table ai_job_reviews is 'AI 의견 검토 (채택·보류·기각, 마지막 행이 판단, 수정·삭제 불가)';
comment on column ai_job_reviews.id is '검토 번호';
comment on column ai_job_reviews.job_date is '요청일';
comment on column ai_job_reviews.job_no is 'LLM 요청번호';
comment on column ai_job_reviews.verdict is '판단 (ADOPT 채택 / HOLD 보류 / DISMISS 기각)';
comment on column ai_job_reviews.note is '메모';
comment on column ai_job_reviews.reviewed_by is '검토자';
comment on column ai_job_reviews.reviewed_at is '검토 시각';
comment on table ai_company_settings is '법인별 AI 설정 이력 (마지막 행이 지금 값, 수정·삭제 불가)';
comment on column ai_company_settings.id is '이력 번호';
comment on column ai_company_settings.company_id is '법인 ID';
comment on column ai_company_settings.ai_enabled is 'AI 사용';
comment on column ai_company_settings.external_llm is '외부 LLM 반출';
comment on column ai_company_settings.mask_accounts is '계좌번호 가림';
comment on column ai_company_settings.mask_names is '이름 가림';
comment on column ai_company_settings.attach_files is '첨부 파일 반출';
comment on column ai_company_settings.mandates_allowed is '자동 실행 위임 허용';
comment on column ai_company_settings.reason is '사유';
comment on column ai_company_settings.set_by is '바꾼 사람';
comment on column ai_company_settings.set_at is '바꾼 시각';
comment on table ai_kill_switch is 'AI 킬 스위치 이력 (마지막 행이 지금 값, 켜지면 모든 AI 작업·위임 멈춤, 수정·삭제 불가)';
comment on column ai_kill_switch.id is '이력 번호';
comment on column ai_kill_switch.active is '켬';
comment on column ai_kill_switch.reason is '사유';
comment on column ai_kill_switch.set_by is '바꾼 사람';
comment on column ai_kill_switch.set_at is '바꾼 시각';
comment on table ai_model_settings is 'AI 작업 종류별 모델 이력 (종류마다 마지막 행, 수정·삭제 불가)';
comment on column ai_model_settings.id is '이력 번호';
comment on column ai_model_settings.job_kind is '작업 종류';
comment on column ai_model_settings.model is '모델';
comment on column ai_model_settings.effort is '노력 수준';
comment on column ai_model_settings.max_tokens is '최대 출력 토큰';
comment on column ai_model_settings.reason is '사유';
comment on column ai_model_settings.set_by is '바꾼 사람';
comment on column ai_model_settings.set_at is '바꾼 시각';
comment on table ai_limits is 'AI 하루 한도 이력 (범위마다 마지막 행, 빈 값은 한도 없음, 수정·삭제 불가)';
comment on column ai_limits.id is '이력 번호';
comment on column ai_limits.scope is '범위 (ALL 전체 / COMPANY 법인 / USER 사용자 / KIND 작업 종류)';
comment on column ai_limits.scope_key is '범위 키';
comment on column ai_limits.daily_calls is '하루 호출 수';
comment on column ai_limits.daily_cost_won is '하루 비용 (원)';
comment on column ai_limits.reason is '사유';
comment on column ai_limits.set_by is '바꾼 사람';
comment on column ai_limits.set_at is '바꾼 시각';
comment on table ai_worker_events is 'AI 작업자 기록 (시작·살아 있음·멈춤, 수정·삭제 불가)';
comment on column ai_worker_events.id is '기록 번호';
comment on column ai_worker_events.worker_id is '작업자';
comment on column ai_worker_events.host is 'PC';
comment on column ai_worker_events.event is '기록 (START 시작 / BEAT 살아 있음 / STOP 멈춤)';
comment on column ai_worker_events.note is '메모';
comment on column ai_worker_events.at is '시각';
comment on table block_requests is '블록 요청서 (명세에 없는 블록, K + 순번, 수정·삭제 불가)';
comment on column block_requests.request_id is '요청서 ID';
comment on column block_requests.block_code is '블록';
comment on column block_requests.block_kind is '블록 종류 (SOURCE 출처 / METRIC 지표 / CONDITION 조건 / ACTION 동작 / TIMING 실행 시점)';
comment on column block_requests.summary is '내용';
comment on column block_requests.created_by is '만든 사람';
comment on column block_requests.created_at is '만든 시각';
comment on table block_request_links is '블록을 기다리는 전략 (원문에서 그 블록이 필요한 문장, 수정·삭제 불가)';
comment on column block_request_links.id is '번호';
comment on column block_request_links.request_id is '요청서 ID';
comment on column block_request_links.strategy_id is '전략 ID';
comment on column block_request_links.job_date is '요청일';
comment on column block_request_links.job_no is 'LLM 요청번호';
comment on column block_request_links.quote is '원문에서';
comment on column block_request_links.linked_by is '연결한 사람';
comment on column block_request_links.linked_at is '연결 시각';
comment on table block_request_events is '블록 요청서 처리 이력 (마지막 행이 상태, 수정·삭제 불가)';
comment on column block_request_events.id is '이력 번호';
comment on column block_request_events.request_id is '요청서 ID';
comment on column block_request_events.status is '상태 (REVIEW 검토 / NEED_DATA 데이터 출처 결정 필요 / OUT_OF_SCOPE 범위 밖 / BUILDING 개발 중 / DONE 배포)';
comment on column block_request_events.note is '메모';
comment on column block_request_events.acted_by is '처리자';
comment on column block_request_events.acted_at is '처리 시각';
comment on table strategy_mandates is '자동 실행 위임 (전략 버전 하나, 하루 금액·건수 한도, 기간, M + 순번, 수정·삭제 불가)';
comment on column strategy_mandates.mandate_id is '위임 ID';
comment on column strategy_mandates.strategy_id is '전략 ID';
comment on column strategy_mandates.version is '버전';
comment on column strategy_mandates.account_id is '계좌 ID';
comment on column strategy_mandates.daily_value is '하루 주문금액 한도';
comment on column strategy_mandates.daily_orders is '하루 주문 줄 한도';
comment on column strategy_mandates.valid_from is '시작일';
comment on column strategy_mandates.valid_to is '종료일';
comment on column strategy_mandates.note is '메모';
comment on column strategy_mandates.requested_by is '요청자';
comment on column strategy_mandates.requested_at is '요청 시각';
comment on table strategy_mandate_events is '위임 승인 이력 (승인·반려·해제, 마지막 행, 수정·삭제 불가)';
comment on column strategy_mandate_events.id is '이력 번호';
comment on column strategy_mandate_events.mandate_id is '위임 ID';
comment on column strategy_mandate_events.action is '처리 (APPROVE 승인 / REJECT 반려 / REVOKE 해제)';
comment on column strategy_mandate_events.reason is '사유';
comment on column strategy_mandate_events.acted_by is '처리자';
comment on column strategy_mandate_events.acted_at is '처리 시각';
comment on table mandate_orders is '위임 주문 (위임으로 결재까지 간 요청, 수정·삭제 불가)';
comment on column mandate_orders.trade_date is '주문일';
comment on column mandate_orders.request_no is '요청 번호';
comment on column mandate_orders.mandate_id is '위임 ID';
comment on column mandate_orders.amount is '금액 (신호 종가 기준)';
comment on column mandate_orders.approved_by is '위임 승인자';
comment on column mandate_orders.created_at is '기록 시각';
comment on table mandate_confirmations is '위임 주문 사후 확인 (사람이 다음 영업일에 확인, 수정·삭제 불가)';
comment on column mandate_confirmations.trade_date is '주문일';
comment on column mandate_confirmations.request_no is '요청 번호';
comment on column mandate_confirmations.note is '메모';
comment on column mandate_confirmations.confirmed_by is '확인자';
comment on column mandate_confirmations.confirmed_at is '확인 시각';
comment on table strategy_backtests is '전략 실험 (버전 명세를 남은 종가로 돌린 결과, L + 순번, 수정·삭제 불가)';
comment on column strategy_backtests.run_id is '실험 ID';
comment on column strategy_backtests.strategy_id is '전략 ID';
comment on column strategy_backtests.version is '버전';
comment on column strategy_backtests.spec_hash is '명세 해시';
comment on column strategy_backtests.date_from is '시작일';
comment on column strategy_backtests.date_to is '종료일';
comment on column strategy_backtests.capital is '시작 금액';
comment on column strategy_backtests.result is '결과 (지표·일별 순자산·거래, JSON)';
comment on column strategy_backtests.run_by is '실행자';
comment on column strategy_backtests.run_at is '실행 시각';

-- AI 운영 권한 (R-130): 모델·한도를 정하는 사람은 업무 통제(권한 관리)와 따로 둔다.
alter table user_rights drop constraint if exists user_rights_right_code_check;
alter table user_rights add constraint user_rights_right_code_check
    check (right_code in ('ORDER_WRITE', 'ORDER_APPROVE', 'RIGHTS_ADMIN', 'AI_ADMIN'));
comment on column user_rights.right_code is '권한 (ORDER_WRITE 주문 작성 / ORDER_APPROVE 주문 승인 / RIGHTS_ADMIN 권한 관리 / AI_ADMIN AI 운영)';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('AI_JOB_KIND', 'AI 작업 종류', '사람이 AI에게 맡기는 일 (R-129). 처리는 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요.', 'ai_jobs.kind', true),
    ('AI_JOB_STATUS', 'AI 작업 상태', 'AI 작업의 지금 상태 (R-129). 작업 이력의 마지막 행이고, 행이 없으면 대기예요.', null, true),
    ('AI_EFFORT', 'AI 노력 수준', '모델이 얼마나 깊이 생각할지 (R-130). 높을수록 느리고 비싸요.', 'ai_calls.effort', true),
    ('AI_CALL_OUTCOME', 'AI 호출 결과', '모델 호출 한 번의 결과 (R-129).', 'ai_calls.outcome', true),
    ('AI_REVIEW', 'AI 결과 검토', 'AI의 답·주문안에 대한 사람의 판단 (R-129).', 'ai_job_reviews.verdict', true),
    ('AI_LIMIT_SCOPE', 'AI 한도 범위', '하루 호출 수·비용 한도를 거는 범위 (R-130). 걸린 한도 중 하나라도 넘으면 막아요.', 'ai_limits.scope', true),
    ('AI_WORKER_EVENT', 'AI 작업자 기록', '작업자 프로세스의 시작·살아 있음·멈춤 (R-130).', 'ai_worker_events.event', true),
    ('BLOCK_KIND', '블록 종류', '전략 명세를 이루는 블록의 갈래 (R-131).', 'block_requests.block_kind', true),
    ('BLOCK_REQUEST_STATUS', '블록 요청 상태', '블록 요청서의 지금 상태 (R-131). 처리 이력의 마지막 행이고, 행이 없으면 접수예요.', null, true),
    ('MANDATE_EVENT', '위임 처리', '자동 실행 위임의 승인 이력 (R-132). 요청자·버전 작성자가 아닌 승인권자만 승인·반려해요.', 'strategy_mandate_events.action', true),
    ('MANDATE_STATUS', '위임 상태', '자동 실행 위임의 지금 상태 (R-132). 승인 이력·기간·전략 버전·사후 확인에서 정해져요.', null, true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('AI_JOB_KIND', 'TRANSLATE', '전략 번역', '운용역 문장을 전략 명세 초안으로 옮김. 모르는 말은 질문으로 돌려주고, 없는 블록은 요청서로 모아요', 1),
    ('AI_JOB_KIND', 'ASK', '질문', '원장·대사·보유·지침을 읽기 도구로 찾아 답함. 사실도 판단(의견)도 묻고, 주문은 만들지 않아요. 사람이 채택·보류·기각해요', 2),
    ('AI_JOB_KIND', 'CHECK', '회귀 시험', '모델을 바꾸기 전 승인된 원문을 다시 번역해 명세가 같은지 봄', 3),
    ('AI_JOB_KIND', 'ACTION', '실행 요청', '일회성 주문·편입비 조정을 주문안으로 옮김. 수량·지침 검사는 시스템이 하고, 사람이 주문 화면으로 넘겨 결재 요청해요', 4),
    ('AI_JOB_STATUS', 'QUEUED', '대기', '작업자가 아직 집지 않음', 1),
    ('AI_JOB_STATUS', 'RUNNING', '처리 중', '작업자가 처리하고 있음', 2),
    ('AI_JOB_STATUS', 'DONE', '완료', '결과가 나옴', 3),
    ('AI_JOB_STATUS', 'QUESTION', '질문 있음', '문장이 모호해 AI가 되물음. 답을 달면 이어서 새 작업이 돼요', 4),
    ('AI_JOB_STATUS', 'FAILED', '실패', '호출 오류, 한도 초과, 킬 스위치 등으로 끝내지 못함', 5),
    ('AI_JOB_STATUS', 'CANCELED', '취소', '시작 전에 맡긴 사람이 거둠', 6),
    ('AI_EFFORT', 'low', '낮음', '짧은 요약·분류', 1),
    ('AI_EFFORT', 'medium', '보통', '질문 답 (기본)', 2),
    ('AI_EFFORT', 'high', '높음', '전략 번역·실행 요청', 3),
    ('AI_EFFORT', 'xhigh', '매우 높음', '어려운 번역', 4),
    ('AI_EFFORT', 'max', '최대', '가장 어려운 일. 비용이 가장 커요', 5),
    ('AI_CALL_OUTCOME', 'OK', '정상', '답을 받음', 1),
    ('AI_CALL_OUTCOME', 'ERROR', '오류', '연결·한도·서버 오류로 답을 못 받음', 2),
    ('AI_CALL_OUTCOME', 'REFUSED', '거절', '모델이 안전 사유로 답하지 않음', 3),
    ('AI_CALL_OUTCOME', 'BLOCKED', '막음', '보내기 전에 우리 통제(킬 스위치·법인 설정·한도)가 막음. 밖으로 나간 것 없음', 4),
    ('AI_REVIEW', 'ADOPT', '채택', '의견대로 하기로 함 (주문은 사람이 따로 써요)', 1),
    ('AI_REVIEW', 'HOLD', '보류', '더 보기로 함', 2),
    ('AI_REVIEW', 'DISMISS', '기각', '받아들이지 않음', 3),
    ('AI_LIMIT_SCOPE', 'ALL', '전체', '모든 호출 합계', 1),
    ('AI_LIMIT_SCOPE', 'COMPANY', '법인', '법인 하나의 호출 합계', 2),
    ('AI_LIMIT_SCOPE', 'USER', '사용자', '사용자 한 명이 맡긴 일의 호출 합계', 3),
    ('AI_LIMIT_SCOPE', 'KIND', '작업 종류', '작업 종류 하나의 호출 합계', 4),
    ('AI_WORKER_EVENT', 'START', '시작', '작업자가 떴음', 1),
    ('AI_WORKER_EVENT', 'BEAT', '살아 있음', '1분마다 남기는 신호', 2),
    ('AI_WORKER_EVENT', 'STOP', '멈춤', '작업자가 내려감', 3),
    ('BLOCK_KIND', 'SOURCE', '데이터 출처', '가격·재무·외부 파일 같은 입력', 1),
    ('BLOCK_KIND', 'METRIC', '지표', '입력으로 계산하는 값 (비중, 괴리율, PER 등)', 2),
    ('BLOCK_KIND', 'CONDITION', '조건', '지표를 비교하는 규칙', 3),
    ('BLOCK_KIND', 'ACTION', '동작', '사기·팔기·맞추기', 4),
    ('BLOCK_KIND', 'TIMING', '실행 시점', '언제 계산하고 언제 주문하나', 5),
    ('BLOCK_REQUEST_STATUS', 'OPEN', '접수', '아직 검토 전', 1),
    ('BLOCK_REQUEST_STATUS', 'REVIEW', '검토 중', '만들지 보는 중', 2),
    ('BLOCK_REQUEST_STATUS', 'NEED_DATA', '데이터 필요', '데이터를 먼저 들여야 함', 3),
    ('BLOCK_REQUEST_STATUS', 'OUT_OF_SCOPE', '범위 밖', '규제·구조상 만들지 않음 (사유)', 4),
    ('BLOCK_REQUEST_STATUS', 'BUILDING', '개발 중', '사람이 만들고 리뷰하는 중', 5),
    ('BLOCK_REQUEST_STATUS', 'DONE', '완료', '블록이 생겨 기다리던 전략을 다시 번역할 수 있음', 6),
    ('MANDATE_EVENT', 'APPROVE', '승인', '위임함. 이 버전의 신호가 승인자 이름으로 결재까지 가요', 1),
    ('MANDATE_EVENT', 'REJECT', '반려', '위임하지 않음 (사유)', 2),
    ('MANDATE_EVENT', 'REVOKE', '해제', '위임을 거둠 (사유)', 3),
    ('MANDATE_STATUS', 'REQUESTED', '승인 대기', '승인권자의 승인·반려를 기다림', 1),
    ('MANDATE_STATUS', 'PENDING', '시작 전', '승인됐지만 시작일 전', 2),
    ('MANDATE_STATUS', 'ACTIVE', '위임 중', '신호가 결재까지 자동으로 가요', 3),
    ('MANDATE_STATUS', 'SUSPENDED', '정지', '사후 확인 안 한 위임 주문이 쌓였거나 법인이 위임을 껐거나 킬 스위치가 켜짐', 4),
    ('MANDATE_STATUS', 'RELEASED', '버전 바뀜', '위임한 버전이 운용 중이 아님. 새 버전은 다시 위임받아요', 5),
    ('MANDATE_STATUS', 'EXPIRED', '만료', '끝일이 지남', 6),
    ('MANDATE_STATUS', 'REVOKED', '해제', '승인권자가 거둠', 7),
    ('MANDATE_STATUS', 'REJECTED', '반려', '승인하지 않음', 8),
    ('AUDIT_ACTION', 'AI_REQUEST', 'AI 작업 요청', '사람이 AI에게 일을 맡김 (LLM 요청번호는 날마다 J + 순번)', 90),
    ('AUDIT_ACTION', 'AI_CANCEL', 'AI 작업 취소', '작업자가 시작하기 전에 맡긴 일을 거둠', 91),
    ('AUDIT_ACTION', 'AI_REVIEW', 'AI 결과 검토', 'AI의 답·주문안을 채택·보류·기각함', 92),
    ('AUDIT_ACTION', 'AI_SETTING', 'AI 법인 설정', '법인의 AI 사용·외부 반출·마스킹·위임 허용을 바꿈 (사유)', 93),
    ('AUDIT_ACTION', 'AI_KILL', 'AI 킬 스위치', '모든 AI 호출과 자동 실행을 멈추거나 다시 켬 (사유)', 94),
    ('AUDIT_ACTION', 'AI_MODEL', 'AI 모델 지정', '작업 종류별 모델·노력 수준·출력 한도를 바꿈 (사유)', 95),
    ('AUDIT_ACTION', 'AI_LIMIT', 'AI 한도 지정', '하루 호출 수·비용 한도를 바꿈 (사유)', 96),
    ('AUDIT_ACTION', 'BLOCK_REQUEST', '블록 요청', '명세에 없는 블록을 요청서로 모으거나 문장을 잇댐', 97),
    ('AUDIT_ACTION', 'BLOCK_STATUS', '블록 요청 처리', '블록 요청서의 검토 결과를 남김', 98),
    ('AUDIT_ACTION', 'MANDATE_REQUEST', '자동 실행 위임 요청', '승인된 전략 버전에 한도·기간을 붙여 위임을 올림', 99),
    ('AUDIT_ACTION', 'MANDATE_APPROVE', '자동 실행 위임 승인', '요청자·버전 작성자가 아닌 승인권자가 위임함', 100),
    ('AUDIT_ACTION', 'MANDATE_REJECT', '자동 실행 위임 반려', '위임하지 않음 (사유)', 101),
    ('AUDIT_ACTION', 'MANDATE_REVOKE', '자동 실행 위임 해제', '위임을 거둠 (사유)', 102),
    ('AUDIT_ACTION', 'MANDATE_ORDER', '위임 결재', '위임된 전략 신호를 위임 승인자 이름으로 결재까지 올림', 103),
    ('AUDIT_ACTION', 'MANDATE_CONFIRM', '위임 주문 사후 확인', '위임으로 나간 주문을 다음 영업일에 사람이 확인함', 104),
    ('AUDIT_ACTION', 'STRATEGY_BACKTEST', '전략 실험', '전략 버전을 원장 종가로 돌려 보고 결과를 남김', 105),
    ('USER_RIGHT', 'AI_ADMIN', 'AI 운영', 'AI 모델·노력 수준·호출·비용 한도를 정함 (R-130). 업무 통제(위임·반출·킬 스위치)는 권한 관리가 해요', 4);

-- 조회 전용 DB 역할(README의 ministp_reader)이 있으면 새 표를 읽고, MCP 호출 기록만 남길 수 있게 (그 밖의 쓰기는 없음)
do $$
begin
    if exists (select 1 from pg_roles where rolname = 'ministp_reader') then
        execute 'grant select on all tables in schema public to ministp_reader';
        execute 'grant insert on mcp_calls to ministp_reader';
        execute 'grant usage on sequence mcp_calls_id_seq to ministp_reader';
    end if;
end $$;
