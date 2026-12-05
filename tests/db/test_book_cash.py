"""입출금 장부 지정 (R-120 v1.84, ERD v2.29, 12/5 사용자 결정 '입출금에 장부 지정'): 입금·출금·대체·조정을 기록할 때
장부 하나를 남기고, 장부별 원장이 그 전표를 장부 전표로 만들어 장부별 예치금이 나와요."""
import datetime as dt

import psycopg
import pytest

from db.test_allocation import _close, _three_books, _trade
from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import SAMSUNG, books, broker, conn  # noqa: F401
from ministp import accounts, adjustments, allocation, cash, erp
from ministp.ledger import Side
from ministp.ops import OpsError, add_instrument
from ministp.store import integrity

psycopg = pytest.importorskip("psycopg")
BUY = Side.BUY


def rows(conn):
    return conn.execute("select e.event_type, c.book_id, c.amount, c.chosen from cash_allocations c"
                        " join ledger_events e on e.seq = c.event_seq order by c.event_seq").fetchall()


def state(conn):
    led = books(conn).ledger
    return led, allocation.book_cash(led, allocation.book_ledger(conn, led, "A0001"))


def test_cash_is_recorded_for_the_chosen_book_or_the_default_book(team):
    _three_books(team)
    led, c0 = state(team)
    opening = led.cash_balance()
    assert rows(team) == [("DepositEvent", "B0001", opening, False)]       # 계좌를 열 때의 입금은 기본 장부
    assert c0.books == {"B0001": opening, "B0002": 0, "B0003": 0} and c0.unassigned == 0 and c0.ok

    cash.deposit(books(team), DAY, 3_000_000, "신사업 자금", DAY, book="b0003 ")
    cash.withdraw(books(team), DAY, 1_000_000, "", DAY, book="B0003")
    cash.deposit(books(team), DAY, 500_000, "", DAY)                       # 고르지 않으면 기본 장부
    assert rows(team)[1:] == [("DepositEvent", "B0003", 3_000_000, True), ("WithdrawalEvent", "B0003", -1_000_000, True),
                              ("DepositEvent", "B0001", 500_000, False)]
    led, c = state(team)
    assert c.books == {"B0001": opening + 500_000, "B0002": 0, "B0003": 2_000_000} and c.ok
    bl = allocation.book_ledger(team, led, "A0001")
    assert bl.balances(book_id="B0003") == {("B0003", "1010"): 2_000_000, ("B0003", "3010"): -2_000_000}   # 장부 시산표
    kinds = [(e.book_id, e.kind) for e in bl.entries if e.kind in allocation.CASH_KINDS]
    assert kinds == [("B0001", "DEPOSIT"), ("B0003", "DEPOSIT"), ("B0003", "WITHDRAWAL"), ("B0001", "DEPOSIT")]
    detail = team.execute("select detail from audit_log where action = 'CASH_DEPOSIT' order by id").fetchall()
    assert detail[-2][0]["book"] == "B0003" and "book" not in detail[-1][0]

    with pytest.raises(OpsError, match="B0009는 계좌 A0001의 장부가 아니에요"):   # 기록 전에 거절, 아무것도 남지 않아요
        cash.deposit(books(team), DAY, 1, "", DAY, book="B0009")
    assert len(rows(team)) == 4 and len(books(team).ledger.cash_movements()) == 4
    assert books(team).store.cash_book is None
    ties = integrity.check_ties(team, books(team).ledger, "A0001")
    assert ties.ok and "계정 5개" in ties.detail
    items = [r[0] for r in integrity.tie_rows(team, books(team).ledger, "A0001")]
    assert items[-2:] == ["1010 증권예치금 (장부별)", "1010 증권예치금 장부 지정 4건"]


def test_a_book_buys_and_sells_out_of_its_own_cash(team, broker):
    add_instrument(team, SAMSUNG)
    _three_books(team)
    opening = books(team).ledger.cash_balance()
    cash.deposit(books(team), DAY, 1_000_000, "", DAY, book="B0003")
    _trade(team, broker, BUY, 10, 80_000, {"B0001": 6, "B0003": 4}, "005930")
    led = books(team).ledger
    for d in range(1, 6):                                # 결제일까지
        led.settle_due(DAY + dt.timedelta(days=d))
    bl = allocation.book_ledger(team, led, "A0001")
    c = allocation.book_cash(led, bl)
    paid = {f.book_id: f.qty * f.price + f.commission for f in bl.fills}
    assert c.books == {"B0001": opening - paid["B0001"], "B0002": 0, "B0003": 1_000_000 - paid["B0003"]}
    assert c.ok and c.account == led.cash_balance() == opening + 1_000_000 - sum(paid.values())
    assert allocation.close_blocker(team, led, "A0001", DAY) is None


def test_an_adjustment_keeps_its_book_and_its_cancellation_follows_it(team):
    _three_books(team)
    a = adjustments.add(books(team), DAY, "INTEREST", 1_000, 154, "예탁금 이용료", None, DAY, book="B0003")
    adjustments.add(books(team), DAY, "FEE", -10, 0, "수수료 차이", None, DAY)
    adjustments.cancel(books(team), a.adjustment_id, DAY, "잘못 넣음", DAY)
    assert rows(team)[1:] == [("AdjustmentEvent", "B0003", 846, True), ("AdjustmentEvent", "B0001", -10, False),
                              ("AdjustmentCancelEvent", "B0003", -846, False)]
    led = books(team).ledger
    v = {x.entry.kind: x for x in allocation.book_vouchers(team, led, "A0001") if x.entry.book_id == "B0003"}
    assert [(ln.code, ln.debit, ln.credit) for ln in v["ADJUSTMENT"].entry.lines] == [
        ("1010", 846, 0), ("1040", 154, 0), ("4040", 0, 1_000)]
    assert v["ADJUSTMENT_CANCEL"].reverses == v["ADJUSTMENT"].key        # 취소는 같은 장부의 그 조정 전표를 되돌려요
    c = allocation.book_cash(led, allocation.book_ledger(team, led, "A0001"))
    assert c.books["B0003"] == 0 and c.ok
    assert team.execute("select detail ->> 'book' from audit_log where action = 'ADJUSTMENT_ADD' order by id"
                        ).fetchall() == [("B0003",), (None,)]


def test_a_transfer_names_a_book_on_each_side(team, broker):
    from db.test_ops import CAL, FEES
    from ministp.ops import load_books, open_books
    _three_books(team)
    accounts.add_account(team, "A0002", "C0001", "둘째", credential_ref="KIS_2", opened_on=DAY)   # 기본 장부 B0004
    other = lambda: load_books(team, CAL, FEES, "A0002")       # noqa: E731
    open_books(other(), broker, DAY)
    n = len(rows(team))
    with pytest.raises(OpsError, match="B0003는 계좌 A0002의 장부가 아니에요"):
        cash.transfer(books(team), other(), DAY, 100_000, "", DAY, to_book="B0003")
    assert len(rows(team)) == n
    cash.transfer(books(team), other(), DAY, 100_000, "", DAY, from_book="B0003")
    assert rows(team)[n:] == [("TransferOutEvent", "B0003", -100_000, True), ("TransferInEvent", "B0004", 100_000, False)]
    d = team.execute("select detail from audit_log where action = 'CASH_TRANSFER'").fetchone()[0]
    assert d["from_book"] == "B0003" and "to_book" not in d
    for acct, led in (("A0001", books(team).ledger), ("A0002", other().ledger)):
        assert allocation.book_cash(led, allocation.book_ledger(team, led, acct)).ok
        assert integrity.check_ties(team, led, acct).ok


def test_cash_recorded_before_books_were_named_stays_common_to_the_account(team, monkeypatch):
    """장부를 남기지 않은 입출금(0029 적용 때 기존 기록은 기본 장부로 채우므로 보통은 없어요)은 장부 전표를 만들지 않고
    '장부 미지정'으로 남아 계좌 예치금과 맞아요."""
    _three_books(team)
    opening = books(team).ledger.cash_balance()
    with monkeypatch.context() as m:
        m.setattr(allocation, "allocate_cash", lambda *a, **k: None)
        cash.deposit(books(team), DAY, 700_000, "옛 기록", DAY)
        old = adjustments.add(books(team), DAY, "OTHER", 300, 0, "옛 조정", None, DAY)
    cash.deposit(books(team), DAY, 200_000, "", DAY, book="B0003")
    adjustments.cancel(books(team), old.adjustment_id, DAY, "되돌림", DAY)      # 장부 없는 조정의 취소도 계좌 공통
    assert rows(team)[1:] == [("DepositEvent", "B0003", 200_000, True)]
    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    c = allocation.book_cash(led, bl)
    assert c.unassigned == 700_000 and c.books == {"B0001": opening, "B0002": 0, "B0003": 200_000} and c.ok
    assert [e.book_id for e in bl.entries if e.kind in allocation.CASH_KINDS] == ["B0001", "B0003"]
    assert integrity.check_ties(team, led, "A0001").ok
    assert allocation.close_blocker(team, led, "A0001", DAY) is None

    _close(team, DAY, {"069500": 80_540})                 # ERP: 장부를 남긴 것은 그 장부 줄, 아닌 것은 장부 칸 빈칸
    r = erp.export(team, None, DAY, DAY, "entry", "A0001", ledger_of=lambda a: books(team).ledger)
    team.rollback()
    assert r.debit == r.credit
    by_amount = {ln.debit: ln.book_id for ln in r.lines if ln.ministp_accounts == "1010" and ln.debit}
    assert by_amount[700_000] == "" and by_amount[200_000] == "B0003" and by_amount[opening] == "B0001"
    stored = allocation.stored_book_journal(team, "A0001")
    assert stored == {v.key: v.content for v in allocation.book_vouchers(team, books(team).ledger, "A0001")}
    assert sorted(c[2] for c in stored.values() if c[2] in allocation.CASH_KINDS) == ["DEPOSIT", "DEPOSIT"]


def test_the_database_keeps_cash_allocations(team):
    _three_books(team)
    accounts.add_account(team, "A0002", "C0001", "둘째", credential_ref="KIS_2", opened_on=DAY)   # B0004
    for change in ("update cash_allocations set book_id = 'B0003'", "delete from cash_allocations",
                   "truncate cash_allocations"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            team.execute(change)
    seq, other = team.execute("select max(seq) filter (where event_type = 'DepositEvent'),"
                              " max(seq) filter (where event_type <> 'DepositEvent') from ledger_events"
                              " where account_id = 'A0001'").fetchone()
    with pytest.raises(psycopg.errors.UniqueViolation):                    # 이벤트 하나 = 장부 하나
        team.execute("insert into cash_allocations (event_seq, account_id, book_id, amount, chosen)"
                     " values (%s, 'A0001', 'B0003', 1, true)", (seq,))
    with pytest.raises(psycopg.errors.CheckViolation, match="not a deposit, withdrawal"):
        team.execute("insert into cash_allocations (event_seq, account_id, book_id, amount, chosen)"
                     " values (%s, 'A0001', 'B0001', 1, true)", (other,))
    cash_seq = seq
    with monkeypatch_free(team) as free_seq:                               # 다른 계좌의 장부로는 남기지 못해요
        with pytest.raises(psycopg.errors.CheckViolation, match="not a book of account"):
            team.execute("insert into cash_allocations (event_seq, account_id, book_id, amount, chosen)"
                         " values (%s, 'A0001', 'B0004', 1, true)", (free_seq,))
    assert cash_seq == seq


class monkeypatch_free:
    """장부 지정이 없는 입금 이벤트 하나를 만들어 그 순번을 줘요 (트리거 시험용)."""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        real = allocation.allocate_cash
        allocation.allocate_cash = lambda *a, **k: None
        try:
            cash.deposit(books(self.conn), DAY, 1_000, "", DAY)
        finally:
            allocation.allocate_cash = real
        return self.conn.execute("select max(seq) from ledger_events where account_id = 'A0001'").fetchone()[0]

    def __exit__(self, *exc):
        return False


def test_book_cash_command(team, broker, capsys):
    from db.test_ops import URL
    ENV = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    from ministp import __main__ as cli
    _three_books(team)
    opening = books(team).ledger.cash_balance()
    kw = dict(environ=ENV, client_factory=lambda cfg: broker, sleep=lambda s: None,
              now=lambda: dt.datetime(DAY.year, DAY.month, DAY.day, 10, 0))
    assert cli.run(["cash", "deposit", "250000", "--book", "B0003"], **kw) == 0
    capsys.readouterr()
    assert cli.run(["book", "cash"], **kw) == 0
    out = capsys.readouterr().out
    assert "B0003 단기 운용: 예치금 250,000원" in out and f"B0001 기본 장부: 예치금 {opening:,}원" in out
    assert f"계좌 A0001 예치금 {opening + 250_000:,}원" in out and "장부 미지정" not in out
    assert cli.run(["cash", "deposit", "1", "--book", "B0009"], **kw) == 1
    io = capsys.readouterr()
    assert "장부가 아니에요" in io.out + io.err
    assert cli.run(["adjust", "add", "OTHER", "500", "--memo", "잡이익", "--book", "B0002"], **kw) == 0
    assert rows(team)[-1] == ("AdjustmentEvent", "B0002", 500, True)
