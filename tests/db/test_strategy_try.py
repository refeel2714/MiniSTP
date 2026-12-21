"""전략 번역 써 보기 (R-166): 예시 전략 3개를 녹화 답(scripts/ai/strategy_examples.json)으로 `ai try`에 돌려요.
CI에서는 밖으로 아무것도 보내지 않아요."""
import getpass
from pathlib import Path

import pytest

from db.test_ai_ops import ai  # noqa: F401
from db.test_approval import as_, team  # noqa: F401
from db.test_erp import DAY
from db.test_ops import URL, books, broker, conn  # noqa: F401
from db.test_strategy_ops import NOW
from ministp import ai_ops, blocks, strategy_lab
from ministp import strategy_ops as so
from ministp.ops import daily_close

psycopg = pytest.importorskip("psycopg")
REPLAY = str(Path(__file__).resolve().parents[2] / "scripts" / "ai" / "strategy_examples.json")
MAX = "투자 지침 종목 한도 안에서 삼성전자 편입비를 최대로 채우고, 종가로 한도를 넘으면 다음 날 시가에 넘은 만큼 판다."
PAIR = "삼성전자와 KODEX 200의 가격 괴리가 평소보다 1% 넘게 벌어지면 비싼 쪽을 팔고 싼 쪽을 산다."
VALUE = "보유 종목과 관심 종목 가운데 PER과 PBR이 업종 평균보다 10% 이상 낮은 종목을 매수 추천해 줘."


@pytest.fixture
def cli_user(ai):  # noqa: F811
    from ministp import approval
    me = getpass.getuser()
    with as_("kim"):
        approval.add_user(ai, me, "운용역", DAY)
        approval.grant(ai, me, "ORDER_WRITE", DAY)
    return ai


def _try(capsys, *args) -> str:
    from ministp import __main__ as cli
    capsys.readouterr()
    assert cli.run(["ai", "try", *args, "--replay", REPLAY],
                   environ={"MINISTP_DATABASE_URL": URL}, now=lambda: NOW) == 0
    return capsys.readouterr().out


def test_three_example_sentences_become_a_draft_questions_then_a_draft_and_a_waiting_strategy(cli_user, capsys):
    conn = cli_user
    out = _try(capsys, "--name", "삼성전자 최대 편입", MAX)                       # 1. 바로 초안
    assert "T001 v1 작성 중" in out and "최대 편입" in out and "투자 지침 종목 비중 한도" in out
    assert '"삼성전자" → symbol = 005930' in out and "다른 승인권자" in out
    v = so.get(conn, "T001").latest
    assert (v.kind, v.status, v.written_by, v.spec["cap"]) == ("MAX_WEIGHT", "DRAFT", getpass.getuser(), "GUIDE")

    out = _try(capsys, "--name", "삼성전자·KODEX 200 페어", PAIR)                 # 2. 기간·몫을 물어요
    assert "질문:" in out and "'평소'는 최근 며칠" in out and "ai try --answer 20261120-J0002" in out
    assert so.get(conn, "T002").versions == ()
    out = _try(capsys, "--answer", "J0002", "20영업일, 총자산 20%, 가진 만큼만 팔아")
    assert "T002 v1 작성 중" in out and "페어 전환" in out and "괴리 > +1%" in out and "보유분 매도" in out
    v = so.get(conn, "T002").latest
    assert v.spec == so.normalize({"kind": "PAIR_SWITCH", "symbol_a": "005930", "symbol_b": "069500",
                                   "lookback_days": 20, "threshold_pct": "1", "weight_pct": "20"})
    assert "(답) 20영업일" in v.source_text                                      # 원문에 답도 함께 남아요

    out = _try(capsys, "--name", "PER·PBR 저평가 추천", VALUE)                      # 3. 블록이 없어 블록 대기
    assert "블록 요청 K001 per_pbr" in out and "sector_average" in out and "전략 T003: 블록 대기" in out
    s = so.get(conn, "T003")
    assert (s.status, s.waiting) == ("WAITING", ("K001", "K002", "K003"))
    assert so.get(conn, "T001").waiting == ()
    assert "FAILED" not in {j.status for j in ai_ops.jobs(conn, day_from=DAY, day_to=DAY)}
    calls = conn.execute("select count(*), bool_and(prompt_name = 'translate_v2'), bool_and(outcome = 'OK')"
                         " from ai_calls").fetchone()
    assert calls == (4, True, True)

    with as_("kim"):        # 블록이 완료·범위 밖이 되면 대기가 풀려요 (다시 번역은 사람이)
        for rid, st in (("K001", "DONE"), ("K002", "OUT_OF_SCOPE"), ("K003", "DONE")):
            blocks.set_status(conn, rid, st, "시험" if st == "OUT_OF_SCOPE" else "", DAY)
    assert (so.get(conn, "T003").status, so.get(conn, "T003").waiting) == ("DRAFT", ())


def test_try_needs_a_strategy_and_a_sentence(cli_user, capsys):  # noqa: F811
    from ministp import __main__ as cli
    kw = dict(environ={"MINISTP_DATABASE_URL": URL}, now=lambda: NOW)
    assert cli.run(["ai", "try", MAX, "--replay", REPLAY], **kw) == 1
    assert "--name" in capsys.readouterr().out
    assert cli.run(["ai", "try", "--strategy", "T999", MAX, "--replay", REPLAY], **kw) == 1
    assert "없는 전략" in capsys.readouterr().out


def test_an_approved_pair_runs_in_the_lab_on_ledger_closes(cli_user, broker, capsys):  # noqa: F811
    conn = cli_user
    daily_close(books(conn), broker, DAY)
    with as_("lee"):
        sid = so.add(conn, "A0001", "페어", DAY)
        so.save_version(conn, sid, PAIR, {"kind": "PAIR_SWITCH", "symbol_a": "069500", "symbol_b": "005930",
                                          "lookback_days": 5, "weight_pct": "20"}, DAY)
        rid = strategy_lab.run(conn, sid, DAY, date_from=DAY, date_to=DAY, capital=100_000_000)
    result = strategy_lab.get(conn, rid)[7]
    assert (result["days"], result["trades"]) == (1, 0)      # 원장 종가가 하루뿐이라 사고팔지 않아요
