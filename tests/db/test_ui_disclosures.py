"""공시 보고 일정 화면 (STP-5400, R-113)과 disclose 명령, 주문 작성의 '공시 보고 대상', 알림."""
import os

import pytest

from ministp import __main__ as cli
from ministp import approval, audit, disclosures as ds
from ministp.ledger import Side
from ministp.ops import load_books
from ministp.precheck import Proposed, check_set
from ministp.sample import build_sample
from ministp.store import DEFAULT_ACCOUNT
from ministp.ui import notices
from ministp.ui.actions import ActionContext, run_action
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
ENV = {"MINISTP_DATABASE_URL": URL or ""}


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5, accounts=1)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def rows(res) -> list[dict]:
    return res.datasets["main"].records()


def test_the_sample_has_a_filed_and_an_open_event(conn, sample):
    ctx = TxContext(conn, CAL, FEES, sample.last_day)
    events = rows(run_tx("STP5400R01", ctx, {}))
    assert [(e["title"], e["state"]) for e in events] == [("대량보유 5% 변동", "보고 대기"), ("대량보유 5% 넘음", "보고함")]
    assert events[0]["purpose"] == "일반투자" and events[0]["due_text"] == "10영업일"
    basis = rows(run_tx("STP5400R02", ctx, {"event_no": events[0]["event_no"]}))
    assert basis[0]["change"].startswith("전날까지 (마지막 보고") and basis[-1]["change"] == "특별관계자 보유 변경"
    hist = rows(run_tx("STP5400R03", ctx, {"event_no": events[1]["event_no"]}))
    assert [h["action"] for h in hist] == ["찾음", "보고함"] and hist[1]["actor"] == "choi.cfo"
    rules = rows(run_tx("STP5400R04", ctx, {}))
    assert [r["rule_code"] for r in rules] == ["LARGE_HOLDING", "MAJOR_HOLDER", "MERGER_FILING"]
    assert rules[0]["dues"] == "목적 무관 5영업일, 일반투자 10영업일, 단순투자 다음 달 10일"
    assert len(rows(run_tx("STP5400R06", ctx, {"rule_code": "LARGE_HOLDING"}))) == 3
    assert rows(run_tx("STP5400R07", ctx, {}))[0]["purpose_name"] == "일반투자"
    assert rows(run_tx("STP5400R08", ctx, {}))[0]["qty"] == 63_000
    shown = [n for n in notices.recent(conn) if n["kind"] == "공시"]
    assert len(shown) == 2 and shown[0]["screen"] == "STP-5400" and shown[0]["level"] == "warn"


def test_buttons_close_an_event_and_change_a_rule(conn, sample):
    ctx = ActionContext(conn, CAL, FEES, sample.last_day)
    (open_ev,) = [e for e in ds.events(conn) if e.open]
    with audit.acting_as("UI", "choi.cfo"), conn.transaction(force_rollback=True):
        said = run_action("STP5400U01", ctx, {"event_no": open_ev.no, "dart_no": "20261231000999",
                                              "filed_on": sample.last_day})
        assert "보고함으로 닫았어요" in said and not ds.event(conn, open_ev.event_id).open
        said = run_action("STP5400U05", ctx, {"rule_code": "MERGER_FILING", "in_use": "사용", "reason": "규모 요건 확인"})
        assert "MERGER_FILING" in said and ds.rule(conn, "MERGER_FILING", sample.last_day).in_use
        assert "보유 목적" in run_action("STP5400U07", ctx, {"company_id": "C0001", "purpose": "PASSIVE",
                                                            "reason": "단순투자로 변경"})
    with audit.acting_as("UI", "kim.trader"), pytest.raises(Exception, match="권한"):
        run_action("STP5400U06", ctx, {"rule_code": "LARGE_HOLDING", "purpose": "CONTROL", "due_kind": "BUSINESS_DAYS",
                                       "due_n": 5, "reason": "권한 없는 사람"})


def test_order_lines_show_the_disclosure_mark_without_blocking(conn, sample):
    books = load_books(conn, CAL, FEES, DEFAULT_ACCOUNT)
    state = approval.account_state(books, sample.last_day)
    assert state.watch is not None and state.watch.related["005930"] == 63_000
    held = state.company_held.get("005930", 0) + state.held_qty.get("005930", 0) + 63_000
    need = 74_000 - held                                      # 7.4%가 되는 매수: 마지막 보고 6.3%대에서 1%p 넘게 변동
    res = check_set(state, [Proposed("005930", Side.BUY, need, 1, key="1")])
    assert res.lines[0].marks and res.lines[0].marks[0].startswith("대량보유 5% 변동")
    assert "MARKS" not in res.lines[0].together


def test_disclose_command(conn, sample, capsys):
    assert cli.run(["disclose", "list", "--all"], environ=ENV) == 0
    out = capsys.readouterr().out
    assert "보고 대기" in out and "보고함" in out and "DART" in out
    assert cli.run(["disclose", "rules"], environ=ENV) == 0
    assert "LARGE_HOLDING" in capsys.readouterr().out
    assert cli.run(["disclose", "file", "E99999", "20261231000999", "--filed-on", "2026-09-01"], environ=ENV) == 1
    assert "없는 사건" in capsys.readouterr().out
    assert conn.execute("select outcome from audit_log where action = 'DISCLOSE_FILE' order by id desc limit 1"
                        ).fetchone()[0] == "REFUSED"
