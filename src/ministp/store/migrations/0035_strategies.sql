-- title: 전략 운용: 전략, 버전(원문·명세·해시), 승인 이력, 전략 주문 근거
-- erd: 2.35
-- changes-data: code_groups, common_codes
--
-- ERD v2.34 -> v2.35 (스펙 R-128, D11, 처음 초안은 v2.26 -> v2.27이었고 12/12 통합 때 0027~0034 뒤로 옮김, 12/10 사용자 결정 '터미널 시험 뒤 바로 화면 생성'). 운용역의 전략을
-- 문장(원문)과 검증 가능한 명세(JSON)로 버전마다 쌓고, 작성자가 아닌 승인권자가 승인한 버전만 매일 신호를 계산한다.
-- 신호는 결재 요청(바스켓)으로만 나가고, 그 요청이 어느 전략 버전·명세 해시·입력에서 나왔는지를 `strategy_orders`에
-- 남긴다. LLM은 이 층 밖이다(원문을 명세로 옮기는 일은 다음 단계, 매매 루프에는 들어오지 않음). 넷 다 수정·삭제·비우기 금지.
-- 적용 직후에는 전략이 없어서 동작은 전과 같다. 기존 행은 바뀌지 않는다.

-- 전략 운용 (ERD v2.35, R-128, 스펙 D11): 전략은 계좌 하나에 딸리고(T001부터), 버전마다 원문·명세·명세 해시를 쌓는다.
-- 승인 이력의 마지막 행이 그 버전의 상태다(승인 요청 → 승인·반려, 승인 → 중지, 중지 → 승인 요청).
-- 승인·반려는 그 버전을 쓴 사람이 아닌 사람만(직무 분리). 전략 주문은 결재 요청 한 건이 어느 전략 버전에서 나왔는지다.
create table if not exists strategies (
    strategy_id  text primary key check (strategy_id ~ '^T[0-9]{3}$'),
    account_id   text not null references trading_accounts (account_id),
    name         text not null check (length(btrim(name)) between 1 and 60),
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now()
);
create index if not exists strategies_account_idx on strategies (account_id);

create table if not exists strategy_versions (
    strategy_id  text not null references strategies (strategy_id),
    version      integer not null check (version > 0),
    kind         text not null check (kind in ('MAX_WEIGHT', 'TARGET_WEIGHTS')),
    source_text  text not null check (length(btrim(source_text)) between 1 and 2000),
    spec         jsonb not null check (jsonb_typeof(spec) ~ '^object$'),
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    note         text not null default '',
    written_by   text not null check (written_by <> ''),
    written_at   timestamptz not null default now(),
    primary key (strategy_id, version),
    check (spec ->> 'kind' = kind)
);

create table if not exists strategy_events (
    id           bigserial primary key,
    strategy_id  text not null,
    version      integer not null,
    action       text not null check (action in ('REQUEST', 'APPROVE', 'REJECT', 'STOP')),
    reason       text not null default '',
    acted_by     text not null check (acted_by <> ''),
    acted_at     timestamptz not null default now(),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (action not in ('REJECT', 'STOP') or length(btrim(reason)) > 0)
);
create index if not exists strategy_events_version_idx on strategy_events (strategy_id, version, id);

create table if not exists strategy_orders (
    trade_date   date not null,
    request_no   integer not null,
    strategy_id  text not null,
    version      integer not null,
    spec_hash    text not null check (spec_hash ~ '^[0-9a-f]{64}$'),
    signal_date  date not null,
    inputs       jsonb not null check (jsonb_typeof(inputs) ~ '^object$'),
    created_at   timestamptz not null default now(),
    primary key (trade_date, request_no),
    foreign key (trade_date, request_no) references order_requests (trade_date, request_no),
    foreign key (strategy_id, version) references strategy_versions (strategy_id, version),
    check (signal_date <= trade_date)
);
create index if not exists strategy_orders_strategy_idx on strategy_orders (strategy_id, signal_date);

-- R-128: 버전 번호는 1부터 빈칸 없이, 승인 이력은 차례대로, 승인·반려는 쓴 사람이 아닌 사람만.
create or replace function ministp_strategy_version_next() returns trigger language plpgsql as $$
declare last_no integer;
begin
    select max(version) into last_no from strategy_versions where strategy_id = new.strategy_id;
    if new.version <> coalesce(last_no, 0) + 1 then
        raise exception 'strategy %: next version is %, not %', new.strategy_id, coalesce(last_no, 0) + 1, new.version
            using errcode = 'check_violation';
    end if;
    return new;
end $$;

create or replace function ministp_strategy_event_order() returns trigger language plpgsql as $$
declare
    prev text;
    author text;
begin
    select coalesce((select action from strategy_events where strategy_id = new.strategy_id and version = new.version
                     order by id desc limit 1), '') into prev;
    if not ((new.action = 'REQUEST' and prev in ('', 'STOP'))
            or (new.action in ('APPROVE', 'REJECT') and prev = 'REQUEST')
            or (new.action = 'STOP' and prev = 'APPROVE')) then
        raise exception 'strategy % v%: % cannot follow %', new.strategy_id, new.version, new.action,
            case prev when '' then 'nothing' else prev end
            using errcode = 'check_violation';
    end if;
    if new.action in ('APPROVE', 'REJECT') then
        select written_by into author from strategy_versions where strategy_id = new.strategy_id and version = new.version;
        if author = new.acted_by then
            raise exception 'strategy % v%: the author % cannot approve or reject it', new.strategy_id, new.version, author
                using errcode = 'check_violation';
        end if;
    end if;
    return new;
end $$;

-- R-128: 전략 주문은 그 버전의 명세 해시로, 전략 계좌의 결재 요청에만.
create or replace function ministp_strategy_order_match() returns trigger language plpgsql as $$
declare
    want_hash text;
    want_account text;
    got_account text;
begin
    select v.spec_hash, s.account_id into want_hash, want_account
      from strategy_versions v join strategies s using (strategy_id)
     where v.strategy_id = new.strategy_id and v.version = new.version;
    select account_id into got_account from order_requests where trade_date = new.trade_date and request_no = new.request_no;
    if new.spec_hash <> want_hash or got_account <> want_account then
        raise exception 'strategy order %-%: spec hash or account does not match strategy % v%',
            new.trade_date, new.request_no, new.strategy_id, new.version using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'strategy_versions_next') then
        create trigger strategy_versions_next before insert on strategy_versions
            for each row execute function ministp_strategy_version_next();
        create trigger strategy_events_order before insert on strategy_events
            for each row execute function ministp_strategy_event_order();
        create trigger strategy_orders_match before insert on strategy_orders
            for each row execute function ministp_strategy_order_match();
    end if;
    foreach t in array array['strategies', 'strategy_versions', 'strategy_events', 'strategy_orders'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on table strategies is '전략 (계좌 하나에 딸림, 전략 ID는 T + 순번 3자리, 수정·삭제 불가)';
comment on column strategies.strategy_id is '전략 ID';
comment on column strategies.account_id is '계좌 ID';
comment on column strategies.name is '전략명';
comment on column strategies.created_by is '만든 사람';
comment on column strategies.created_at is '만든 시각';
comment on table strategy_versions is '전략 버전 (원문·명세·명세 해시, 1부터 빈칸 없이, 수정·삭제 불가)';
comment on column strategy_versions.strategy_id is '전략 ID';
comment on column strategy_versions.version is '버전';
comment on column strategy_versions.kind is '전략 종류 (MAX_WEIGHT 최대 편입 / TARGET_WEIGHTS 목표 비중)';
comment on column strategy_versions.source_text is '원문 (운용역 문장)';
comment on column strategy_versions.spec is '명세 (검증한 규칙, JSON)';
comment on column strategy_versions.spec_hash is '명세 해시 (SHA-256)';
comment on column strategy_versions.note is '바뀐 점';
comment on column strategy_versions.written_by is '작성자';
comment on column strategy_versions.written_at is '작성 시각';
comment on table strategy_events is '전략 승인 이력 (승인 요청·승인·반려·중지, 마지막 행이 버전 상태, 수정·삭제 불가)';
comment on column strategy_events.id is '이력 번호';
comment on column strategy_events.strategy_id is '전략 ID';
comment on column strategy_events.version is '버전';
comment on column strategy_events.action is '처리 (REQUEST 승인 요청 / APPROVE 승인 / REJECT 반려 / STOP 중지)';
comment on column strategy_events.reason is '사유';
comment on column strategy_events.acted_by is '처리자';
comment on column strategy_events.acted_at is '처리 시각';
comment on table strategy_orders is '전략 주문 (결재 요청 한 건의 전략 버전·명세 해시·입력, 수정·삭제 불가)';
comment on column strategy_orders.trade_date is '주문일';
comment on column strategy_orders.request_no is '요청 번호';
comment on column strategy_orders.strategy_id is '전략 ID';
comment on column strategy_orders.version is '버전';
comment on column strategy_orders.spec_hash is '명세 해시';
comment on column strategy_orders.signal_date is '신호일';
comment on column strategy_orders.inputs is '근거 (가격·보유·총자산·한도·계산)';
comment on column strategy_orders.created_at is '기록 시각';

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('STRATEGY_KIND', '전략 종류', '전략 명세가 고르는 계산 (R-128). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요.', 'strategy_versions.kind', true),
    ('STRATEGY_EVENT', '전략 처리', '전략 버전의 승인 이력 (R-128). 승인·반려는 그 버전을 쓴 사람이 아닌 승인권자만 해요.', 'strategy_events.action', true),
    ('STRATEGY_STATUS', '전략 상태', '전략 버전의 지금 상태 (R-128). 승인 이력의 마지막 행과 더 새 승인 버전에서 정해져요.', null, true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('STRATEGY_KIND', 'MAX_WEIGHT', '최대 편입', '한 종목을 한도(지침 종목 비중 또는 직접 정한 %)에서 여유만큼 아래까지 채우고, 넘으면 다음 영업일 시가에 팔아요', 1),
    ('STRATEGY_KIND', 'TARGET_WEIGHTS', '목표 비중', '여러 종목을 목표 비중(%)에 맞추고, 허용 폭을 벗어난 종목만 다음 영업일 시가에 사고팔아요', 2),
    ('STRATEGY_EVENT', 'REQUEST', '승인 요청', '버전을 승인권자에게 올림 (처음 또는 중지 뒤)', 1),
    ('STRATEGY_EVENT', 'APPROVE', '승인', '그 버전을 쓴 사람이 아닌 승인권자가 승인. 이 버전만 신호를 계산해요', 2),
    ('STRATEGY_EVENT', 'REJECT', '반려', '승인하지 않음 (사유). 고쳐서 새 버전으로 올려요', 3),
    ('STRATEGY_EVENT', 'STOP', '중지', '운용 중인 버전을 멈춤 (사유). 다시 승인 요청할 수 있어요', 4),
    ('STRATEGY_STATUS', 'DRAFT', '작성 중', '아직 승인 요청하지 않은 버전', 1),
    ('STRATEGY_STATUS', 'REQUESTED', '승인 요청', '승인권자의 승인·반려를 기다림', 2),
    ('STRATEGY_STATUS', 'ACTIVE', '운용 중', '승인된 최신 버전. 매일 신호를 계산해요', 3),
    ('STRATEGY_STATUS', 'REJECTED', '반려', '승인하지 않은 버전', 4),
    ('STRATEGY_STATUS', 'STOPPED', '중지', '운용하다 멈춘 버전', 5),
    ('STRATEGY_STATUS', 'SUPERSEDED', '끝남', '더 새 버전이 승인되어 물러난 버전', 6),
    ('AUDIT_ACTION', 'STRATEGY_ADD', '전략 등록', '계좌에 전략을 만듦 (전략 ID는 T + 순번)', 83),
    ('AUDIT_ACTION', 'STRATEGY_VERSION', '전략 버전 저장', '원문과 명세를 새 버전으로 쌓음 (명세 해시와 함께)', 84),
    ('AUDIT_ACTION', 'STRATEGY_REQUEST', '전략 승인 요청', '전략 버전을 승인권자에게 올림', 85),
    ('AUDIT_ACTION', 'STRATEGY_APPROVE', '전략 승인', '작성자가 아닌 승인권자가 전략 버전을 승인', 86),
    ('AUDIT_ACTION', 'STRATEGY_REJECT', '전략 반려', '전략 버전을 승인하지 않음 (사유)', 87),
    ('AUDIT_ACTION', 'STRATEGY_STOP', '전략 중지', '운용 중인 전략 버전을 멈춤 (사유)', 88),
    ('AUDIT_ACTION', 'STRATEGY_ORDER', '전략 신호 결재 요청', '승인된 전략 버전의 신호를 바스켓 결재 요청으로 올리고 근거를 남김', 89);
