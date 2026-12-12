-- title: 채권 장부: 보유 목적 상각후원가(AC), 채권 주문의 장부, AC·FVOCI 채무증권 계정
-- erd: 2.42
-- changes-data: accounts_chart, common_codes
--
-- ERD v2.41 -> v2.42 (스펙 R-144~R-146 v1.104). 채권 원장의 넷째 단계다. 배분 장부의 보유 목적에 상각후원가(AC)를
-- 더하고, 채권 주문이 받을 장부를 적게 한다(비우면 기본 장부). 계정과목 4개(1320 FVOCI 채무증권, 1330 FVOCI 채무증권
-- 평가조정, 1340 상각후원가 채무증권, 3130 FVOCI 채무증권 평가손익)와 공통코드(보유 목적 AC, 전표 유형 채권 상각)를
-- 더한다. 기존 행은 바뀌지 않는다: 이미 있는 장부는 FVPL·FVOCI 그대로이고 이미 낸 채권 주문은 기본 장부 몫이다.

alter table ledger_books drop constraint ledger_books_purpose_check;
alter table ledger_books add constraint ledger_books_purpose_check check (purpose in ('FVPL', 'FVOCI', 'AC'));

alter table bond_orders add column book_id text references ledger_books (book_id);

insert into accounts_chart (code, name, normal_side) values
    ('1320', 'FVOCI 채무증권', 'D'), ('1330', 'FVOCI 채무증권 평가조정', 'D'), ('1340', '상각후원가 채무증권', 'D'),
    ('3130', 'FVOCI 채무증권 평가손익(기타포괄)', 'C');

insert into common_codes (group_id, code, name, description, sort_order) values
    ('JOURNAL_KIND', 'BOND_AMORTIZATION', '채권 상각', '상각후원가·FVOCI 장부: 유효이자와 표면이자의 차이를 장부금액에 반영 (R-145)', 24),
    ('BOOK_PURPOSE', 'AC', '상각후원가', '채권만. 유효이자율로 이자수익을 잡고 평가하지 않음 (R-144)', 3);

comment on column bond_orders.book_id is '받을 장부 (비우면 기본 장부, 보유 목적이 회계처리를 정함)';
