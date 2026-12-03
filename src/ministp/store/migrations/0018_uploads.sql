-- title: 일괄 업로드: 법인이 가진 기준정보를 엑셀·CSV 한 파일로 넣은 이력
-- erd: 2.18
-- changes-data: code_groups, common_codes
--
-- ERD v2.17 -> v2.18 (스펙 R-108, 11/30 사용자: 법인이 새로 도입할 때 기준정보는 그 법인이 마스터이니 하나씩 넣지 말고
-- 엑셀·CSV로 한 번에). 법인·위탁계좌·사용자·결재 권한·한도 종류·투자 지침·지침 한도·계좌 지침을 파일 하나로 검증하고
-- 미리 본 뒤 넣는다. 넣는 일은 지금 명령과 같은 함수가 하므로 기존 테이블은 그대로이고, 업로드마다 한 행(upload_batches)과
-- 행별 결과(upload_rows)를 남긴다(둘 다 수정·삭제 금지). 적용했거나 거부된 업로드만 남고 미리보기는 남기지 않는다.
-- 기존 행은 바뀌지 않는다. code_groups는 셋(업로드 종류·행 처리·결과), common_codes는 그 코드 열넷과 감사 행위 하나가 는다.

create table upload_batches (
    batch_id     bigserial primary key,
    file_name    text not null check (file_name <> ''),
    file_sha256  text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
    kinds        text not null check (kinds <> ''),
    outcome      text not null check (outcome in ('APPLIED', 'REFUSED')),
    rows_total   integer not null check (rows_total >= 0),
    rows_new     integer not null check (rows_new >= 0),
    rows_changed integer not null check (rows_changed >= 0),
    rows_same    integer not null check (rows_same >= 0),
    rows_error   integer not null check (rows_error >= 0),
    uploaded_by  text not null check (uploaded_by <> ''),
    uploaded_at  timestamptz not null default now(),
    check (rows_total = rows_new + rows_changed + rows_same + rows_error),
    check ((outcome = 'APPLIED') = (rows_error = 0))
);

create table upload_rows (
    batch_id  bigint not null references upload_batches (batch_id),
    row_no    integer not null check (row_no > 0),
    kind      text not null check (kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE',
                                            'GUIDE_LIMIT', 'ACCOUNT_GUIDE')),
    sheet_row integer not null check (sheet_row >= 0),
    row_key   text not null,
    action    text not null check (action in ('NEW', 'CHANGE', 'SAME', 'ERROR')),
    changes   jsonb not null default '{}',
    message   text,
    primary key (batch_id, row_no),
    check ((action = 'ERROR') = (message is not null))
);
create trigger upload_batches_append_only before update or delete on upload_batches
    for each row execute function ministp_forbid_change();
create trigger upload_batches_no_truncate before truncate on upload_batches
    for each statement execute function ministp_forbid_change();
create trigger upload_rows_append_only before update or delete on upload_rows
    for each row execute function ministp_forbid_change();
create trigger upload_rows_no_truncate before truncate on upload_rows
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('UPLOAD_KIND', '업로드 종류', '일괄 업로드(R-108)로 넣는 기준정보. 엑셀 시트 이름이에요.', 'upload_rows.kind', true),
    ('UPLOAD_ACTION', '업로드 행 처리', '업로드 파일의 행을 지금 DB와 비교한 결과.', 'upload_rows.action', true),
    ('UPLOAD_OUTCOME', '업로드 결과', '일괄 업로드 파일 하나의 결과.', 'upload_batches.outcome', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'UPLOAD', '일괄 업로드', '엑셀·CSV 파일 하나로 기준정보를 넣음 (행마다 원래 명령의 행위도 함께 남음)', 44),
    ('UPLOAD_KIND', 'COMPANY', '법인', '법인·법인 정보·ERP 회사코드', 1),
    ('UPLOAD_KIND', 'ACCOUNT', '위탁계좌', '위탁계좌와 상태', 2),
    ('UPLOAD_KIND', 'USER', '사용자', '결재 사용자', 3),
    ('UPLOAD_KIND', 'RIGHT', '결재권한', '주문 작성·주문 승인(1건 한도, 셀프 승인)·권한 관리', 4),
    ('UPLOAD_KIND', 'LIMIT_KIND', '한도종류', '투자 지침 한도 종류', 5),
    ('UPLOAD_KIND', 'GUIDE', '투자지침', '투자 지침(한도 묶음)', 6),
    ('UPLOAD_KIND', 'GUIDE_LIMIT', '지침한도', '지침별 한도', 7),
    ('UPLOAD_KIND', 'ACCOUNT_GUIDE', '계좌지침', '계좌별 투자 지침 매핑', 8),
    ('UPLOAD_ACTION', 'NEW', '새로', 'DB에 없던 것을 넣음', 1),
    ('UPLOAD_ACTION', 'CHANGE', '바뀜', '있던 것의 값을 바꿈 (이력형은 새 행)', 2),
    ('UPLOAD_ACTION', 'SAME', '같음', '지금 값과 같아서 건너뜀', 3),
    ('UPLOAD_ACTION', 'ERROR', '오류', '넣을 수 없는 행 (하나라도 있으면 파일 전체를 거부)', 4),
    ('UPLOAD_OUTCOME', 'APPLIED', '적용', '오류 행이 없어 파일 전체를 넣음', 1),
    ('UPLOAD_OUTCOME', 'REFUSED', '거부', '오류 행이 있어 아무것도 넣지 않음', 2);

comment on table upload_batches is '일괄 업로드 이력 (파일마다 한 행, 적용했거나 거부된 것, 미리보기는 남기지 않음)';
comment on column upload_batches.batch_id is '업로드 번호';
comment on column upload_batches.file_name is '파일 이름';
comment on column upload_batches.file_sha256 is '파일 해시 (SHA-256)';
comment on column upload_batches.kinds is '업로드 종류 (쉼표로 이어 적음)';
comment on column upload_batches.outcome is '결과 (APPLIED 적용, REFUSED 거부)';
comment on column upload_batches.rows_total is '행 수';
comment on column upload_batches.rows_new is '새로 넣은 행 수';
comment on column upload_batches.rows_changed is '바꾼 행 수';
comment on column upload_batches.rows_same is '같아서 건너뛴 행 수';
comment on column upload_batches.rows_error is '오류 행 수';
comment on column upload_batches.uploaded_by is '올린 사람';
comment on column upload_batches.uploaded_at is '올린 시각';
comment on table upload_rows is '일괄 업로드 행별 결과';
comment on column upload_rows.batch_id is '업로드 번호';
comment on column upload_rows.row_no is '결과 순번';
comment on column upload_rows.kind is '업로드 종류';
comment on column upload_rows.sheet_row is '파일의 행 번호 (0이면 시트 전체)';
comment on column upload_rows.row_key is '행의 키 (예: 법인 ID)';
comment on column upload_rows.action is '처리 (NEW 새로, CHANGE 바뀜, SAME 같음, ERROR 오류)';
comment on column upload_rows.changes is '바뀌는 값 (항목마다 [전, 후])';
comment on column upload_rows.message is '오류 사유';
