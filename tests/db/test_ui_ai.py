"""AI 지원 화면 (STP-9100 작업함, 9200 도구·블록, 9300 AI 통제, 9310 호출 기록, 9400 AI 운영) 과
전략 운용의 실험실(8200) (R-129~R-132).

버튼은 CLI `ai`·`block`·`mandate`·`strategy lab`과 같은 함수를 불러요. 샘플은 녹화 답으로 작업자를 한 번 돌려 둬서
번역 초안·질문·블록 요청·의견·회귀 시험·위임·실험이 들어 있어요. 화면은 기다리지 않고, 일은 작업자가 따로 해요.
"""
import json
import os
import re

import pytest

from ministp import ai_ops, audit, mandates
from ministp.sample import build_sample
from ministp.ui import app as ui_app
from ministp.ui.definitions import load_menu, load_screens, menu_path
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
ME = audit.os_user()


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


@pytest.fixture
def ctx(conn, sample):
    with audit.acting_as("UI"):
        yield TxContext(conn, CAL, FEES, sample.last_day)


def writer(sample) -> TestClient:
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day,
                                          allowed_hosts=["testserver"], write_dsn=URL))
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get("/screen/STP-9100").text, re.DOTALL).group(1))
    client.headers["X-STPUI-Token"] = data["token"]
    return client


def rows(res, name="main") -> list[dict]:
    return res.datasets[name].records()


def press(client, tx: str, **params):
    return client.post(f"/api/action/{tx}", json={"params": {k: str(v) for k, v in params.items()}})


def test_the_screens_sit_in_their_menus_with_their_buttons():
    screens, menu = load_screens(), load_menu()
    assert menu_path(menu, "STP-9100") == ["AI 지원", "작업함"]
    assert menu_path(menu, "STP-9310") == ["AI 지원", "AI 통제·기록"]
    assert menu_path(menu, "STP-9400") == ["AI 지원", "AI 운영"]
    assert menu_path(menu, "STP-8200") == ["전략 운용", "실험"]
    assert "STP-8400" not in screens          # 12/10 사용자: 추천 의견은 질문에 합쳐 9100에서 (따로 고를 이유가 약해요)
    labels = {sid: [b.label for g in screens[sid].grids for b in g.actions]
              for sid in ("STP-9100", "STP-9200", "STP-9300", "STP-9400", "STP-8200")}
    assert labels == {"STP-9100": ["보내기", "답 달기", "검토", "요청 취소"], "STP-9200": ["상태 수정"],
                      "STP-9300": ["수정", "중지", "재개", "허용", "차단", "추가", "승인", "반려", "해제", "사후 확인"],
                      "STP-9400": ["수정", "추가", "추가", "수정", "삭제"], "STP-8200": ["추가"]}
    # 요청은 그리드 위 큰 글 상자에서 줄글로 (12/10 사용자): 입력 창이나 새 행 칸이 아니에요
    g = screens["STP-9100"].grids[0]
    ask = next(b for b in g.actions if b.id == g.compose["button"])
    assert g.compose["text"] == "prompt" and g.compose["max"] == 4000 and g.load == "open"
    assert next(f for f in ask.fields if f.name == "prompt").type == "textarea"
    # 종류는 사람이 바라는 것으로 (12/10 사용자): 판단을 돕길(질문) / 시킨 일을 해 주길(실행 요청) / 전략 번역
    assert next(f for f in ask.fields if f.name == "kind").options == ["질문", "실행 요청", "전략 번역"]
    assert not any(g.actions for g in screens["STP-9310"].grids)      # 호출 기록은 읽기만


def test_the_sample_jobs_show_a_draft_a_question_a_block_and_opinions(ctx):
    jobs = {j["job_text"]: j for j in rows(run_tx("STP9100R01", ctx, {}))}
    assert {k: (j["kind_name"], j["status"]) for k, j in jobs.items()} == {
        "J0001": ("전략 번역", "완료"), "J0002": ("전략 번역", "완료"), "J0003": ("질문", "완료"),
        "J0004": ("질문", "완료"), "J0005": ("질문", "완료"), "J0006": ("전략 번역", "질문 있음"),
        "J0007": ("회귀 시험", "완료"), "J0008": ("실행 요청", "완료"), "J0009": ("질문", "완료"),
        "J0010": ("개발 해석", "완료"),                 # 개발 요청 DR-0004의 해석 (R-158, 개발 관리에서 봐요)
        "J0011": ("전략 번역", "질문 있음"), "J0012": ("전략 번역", "완료")}   # 페어: 묻고, 김운용이 답해 초안 (R-166)
    assert jobs["J0012"]["parent_text"] == "J0011" and jobs["J0011"]["can_answer"] is False
    assert jobs["J0010"]["can_answer"] is False and not jobs["J0010"]["account_id"]
    assert jobs["J0006"]["can_answer"] is True and jobs["J0006"]["requested_by"] == ME   # 이 PC 사용자가 답해 볼 수 있어요
    assert jobs["J0001"]["can_answer"] is False and jobs["J0005"]["can_review"] is True
    assert jobs["J0004"]["verdict"] == "보류"
    # 결과는 표가 아니라 대화처럼 읽는 문서 (12/10 사용자): 요청(사람) → AI 답 → 결과(시스템) 차례
    one = run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 1})
    doc = rows(one)
    assert [d["who"] for d in doc] == ["person", "ai", "system"] and one.meta["title"].endswith("J0001 전략 번역")
    assert doc[0]["head"].startswith("J0001 요청 · kim.trader") and "편입비를 최대로" in doc[0]["text"]
    assert doc[1]["head"] == "AI · claude-opus-5-5" and "- **삼성전자** → 종목 `005930`" in doc[1]["text"]
    assert "**저장한 버전** T003 v1" in doc[2]["text"] and "| 지표 | 종목 | 005930 |" in doc[2]["text"]
    assert "| “삼성전자” | symbol | 005930 |" in doc[2]["text"]                       # 대응표도 마크다운 표
    blocked = " ".join(d["text"] for d in rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 2})))
    assert "K001" in blocked and "`per_pbr`" in blocked and "K003" in blocked
    pair = " ".join(d["text"] for d in rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 12})))
    # 결과 아래 바로가기 (12/21 사용자: 효력이 생기는 일은 업무 화면에서): 저장한 버전·블록 대기는 그 전략(STP-8100)으로
    go = lambda no: [d["links"] for d in rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": no})) if d["links"]]
    assert go(12) == [[{"screen": "STP-8100", "label": "전략 T005 v1 확인·승인 요청",
                        "params": {"account": "A0001", "row": "T005"}}]]
    assert go(2)[0][0]["label"] == "전략 T004 블록 대기 보기" and go(11) == [] and go(3) == []
    assert "T005 v1" in pair and "PAIR_SWITCH" in pair
    asked = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 6}))
    assert asked[1]["who"] == "ai" and asked[1]["head"].endswith("· 질문") and "- '적당히 줄인다'는" in asked[1]["text"]
    calls = rows(run_tx("STP9100R03", ctx, {"job_date": ctx.today, "job_no": 3}))
    assert len(calls) == 1 and calls[0]["tool_count"] == 2 and calls[0]["outcome"] == "정상"


def test_a_question_for_an_excel_gets_tables_copied_from_the_tools(ctx):
    """엑셀 자료 뽑기 (12/10 사용자): 샘플 J0009. 표는 도구 결과 행 그대로라 보유 현황(STP-1100)과 같은 숫자예요."""
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 9}))
    result = next(d for d in doc if d["head"] == "결과")
    assert all(d["sheets"] is None for d in doc if d is not result)
    sheets = result["sheets"]
    assert [s["name"] for s in sheets] == ["보유 종목", "지침 한도"]
    held = rows(run_tx("STP1100R01", ctx, {}))
    assert sheets[0]["head"] == ["종목코드", "종목명", "수량", "장부금액", "현재가", "평가금액", "평가손익", "비중"]
    assert sheets[0]["percent"] == [False] * 7 + [True] and sheets[0]["note"].startswith(f"기준일 {ctx.today.isoformat()}")
    assert [r[0] for r in sheets[0]["rows"]] == [h["symbol"] for h in held]
    assert [r[5] for r in sheets[0]["rows"]] == [str(h["market_value"]) if not isinstance(h["market_value"], (int, float))
                                                 else h["market_value"] for h in held]
    assert sheets[0]["number"] == [False, False, True, True, True, True, True, True]
    assert sheets[1]["source"] == "STP-5300 guide_limits" and sheets[1]["number"] == [False, False, True, False]
    assert "**표** 보유 종목 ·" in result["text"] and "| 종목코드 | 종목명 | 수량 |" in result["text"]
    ai = next(d for d in doc if d["who"] == "ai")
    assert "내보내기 → 엑셀" in ai["text"]


def test_the_call_log_shows_what_went_out_after_masking(ctx):
    calls = rows(run_tx("STP9310R01", ctx, {}))
    assert len(calls) == 12 and {c["outcome"] for c in calls} == {"정상"}
    opinion = next(c for c in calls if c["job_text"] == "J0003")
    assert opinion["masked"] >= 1
    sent = [r["text"] for r in rows(run_tx("STP9310R02", ctx, {"call_id": opinion["call_id"]}))]
    assert any("C0001 보유 종목" in t for t in sent) and not any("기본 법인" in t for t in sent)
    tools = {t["name"]: t["access"] for t in rows(run_tx("STP9310R03", ctx, {"call_id": opinion["call_id"]}))}
    assert tools == {"guide_limits": "읽기", "holdings": "읽기"}
    assert rows(run_tx("STP9310R01", ctx, {"outcome": "막음"})) == []


def test_the_mcp_tab_shows_each_tool_call_and_what_went_out(ctx, conn, sample):
    calls = rows(run_tx("STP9310R04", ctx, {}))
    assert [(c["called_by"], c["tool"], c["outcome"]) for c in calls] == [
        ("lee.viewer", "holdings", "막음"), ("kim.trader", "pair_spread", "정상"), ("kim.trader", "guide_limits", "정상"),
        ("kim.trader", "trial_balance", "정상"), ("kim.trader", "holdings", "정상"), ("kim.trader", "accounts", "정상")]
    held, blocked = calls[4], calls[0]
    pair = [(r["part"], r["text"]) for r in rows(run_tx("STP9310R05", ctx, {"call_id": calls[1]["call_id"]}))]
    assert ("도구", "페어 괴리 (pair_spread)") in pair and any(p.startswith("STP2300R02 pair") for p, _ in pair)
    assert (held["account_id"], held["client"], held["tool_title"]) == ("A0001", "claude-ai", "보유 현황")
    assert held["rows_out"] > 0 and "권한이 없어요" in blocked["error"] and blocked["rows_out"] == 0
    sent = [(r["part"], r["text"]) for r in rows(run_tx("STP9310R05", ctx, {"call_id": held["call_id"]}))]
    assert sent[:2] == [("도구", "보유 현황 (holdings)"), ("계좌", "A0001")]
    head = next(t for p, t in sent if p == "STP1100R01 main")
    assert "행 · " in head and "symbol" in head                  # 표마다 머리 한 줄, 행마다 한 줄
    gone = [(r["part"], r["text"]) for r in rows(run_tx("STP9310R05", ctx, {"call_id": blocked["call_id"]}))]
    assert ("내보낸 결과", "없음 (밖으로 나간 것이 없어요)") in gone and any(p == "까닭" for p, _ in gone)
    assert [c["tool"] for c in rows(run_tx("STP9310R04", ctx, {"outcome": "막음"}))] == ["holdings"]
    with audit.acting_as("UI", "nobody"):
        c = TxContext(conn, CAL, FEES, sample.last_day)
        assert rows(run_tx("STP9310R04", c, {})) == []
        assert rows(run_tx("STP9310R05", c, {"call_id": held["call_id"]})) == []
    with audit.acting_as("UI", "lee.viewer"):           # 계좌 권한이 없어도 내가 부른 호출은 보여요
        c = TxContext(conn, CAL, FEES, sample.last_day)
        assert [r["call_id"] for r in rows(run_tx("STP9310R04", c, {}))] == [blocked["call_id"]]


def test_a_person_without_rights_sees_only_their_own_jobs(conn, sample):
    with audit.acting_as("UI", "nobody"):
        c = TxContext(conn, CAL, FEES, sample.last_day)
        assert rows(run_tx("STP9100R01", c, {})) == [] and rows(run_tx("STP9310R01", c, {})) == []
    with audit.acting_as("UI", "kim.trader"):       # 계좌 권한이 있으면 그 계좌의 일은 보여요 (회귀 시험은 계좌 없음)
        c = TxContext(conn, CAL, FEES, sample.last_day)
        assert {j["job_text"] for j in rows(run_tx("STP9100R01", c, {}))} == {f"J{n:04d}" for n in (1, 2, 3, 4, 5, 6, 8, 9, 11, 12)}


def test_tools_blocks_and_the_block_request(ctx, sample, conn):
    tools = {t["name"]: t for t in rows(run_tx("STP9200R01", ctx, {}))}
    assert tools["submit_translation"]["used_where"] == "AI 작업자 전용"
    assert {n: (t["state"], t["used_where"]) for n, t in tools.items() if n in ("price_history", "pair_spread",
            "financials", "excel_sheet", "integrity_check")} == {
        "price_history": ("운영", "MCP 서버·AI 작업자"), "pair_spread": ("운영", "MCP 서버·AI 작업자"),
        "financials": ("운영", "MCP 서버 (DART 인터넷)"), "excel_sheet": ("운영", "MCP 서버 (첨부 폴더)"),
        "integrity_check": ("운영", "MCP 서버")}                          # 예정이던 넷은 12/11 운영으로
    assert "예정" not in {t["state"] for t in tools.values()}
    assert tools["holdings"]["state"] == "운영" and tools["holdings"]["kinds"] == 4   # 번역·질문·실행 요청·간편 질문(R-165)
    assert tools["submit_order_plan"]["used_where"] == "AI 작업자 전용" and tools["submit_order_plan"]["kinds"] == 1
    assert tools["open_screen"]["used_where"] == "AI 작업자 전용" and tools["open_screen"]["kinds"] == 1
    assert (tools["accounts"]["used_where"], tools["accounts"]["kinds"]) == ("MCP 서버 전용", 0)   # 부른 사람의 계좌
    given = {r["user"]: r["given"] for r in rows(run_tx("STP9200R02", ctx, {"name": "submit_translation"}))}
    assert given["AI 작업자 · 전략 번역"] is True and given["MCP 읽기 서버 (Claude 데스크톱·Claude Code)"] is False
    assert given["AI 작업자 · 실행 요청"] is False
    given = {r["user"]: r["given"] for r in rows(run_tx("STP9200R02", ctx, {"name": "submit_order_plan"}))}
    assert [u for u, g in given.items() if g] == ["AI 작업자 · 실행 요청"]
    blocks = {b["block_code"]: b for b in rows(run_tx("STP9200R03", ctx, {}))}
    assert blocks["price_close"]["active"] == 1
    users = {u["strategy_id"] for u in rows(run_tx("STP9200R04", ctx, {"block_code": "guide_symbol_cap"}))}
    assert users == {"T003"}                                          # AI 초안이 지침 종목 한도를 써요
    req = rows(run_tx("STP9200R05", ctx, {}))
    assert [(r["request_id"], r["status"], r["strategies"]) for r in req] == [
        ("K001", "데이터 필요", 1), ("K002", "접수", 1), ("K003", "접수", 1)]          # PER·PBR 문장이 기다리는 블록 셋
    assert rows(run_tx("STP9200R06", ctx, {"request_id": "K001"}))[0]["job_text"].endswith("J0002")
    assert blocks["pair_ratio_gap"]["versions"] == 1                    # 페어 전환 초안 T005 (R-166)
    client = writer(sample)
    r = press(client, "STP9200U01", request_id="K002", status="범위 밖")
    assert r.status_code == 400 and "사유" in r.json()["error"]
    r = press(client, "STP9200U01", request_id="K002", status="데이터 필요", note="업종 분류 출처 먼저")
    assert r.status_code == 200, r.json()
    assert rows(run_tx("STP9200R07", ctx, {"request_id": "K002"}))[0]["status"] == "데이터 필요"


def test_a_question_is_answered_and_a_job_is_queued_then_canceled(ctx, sample, conn):
    client = writer(sample)
    r = press(client, "STP9100U02", job_date=ctx.today, job_no=6, text="10%를 넘으면 8%까지 줄여요")
    assert r.status_code == 200 and "J0013" in r.json()["message"], r.json()
    jobs = {j["job_text"]: j for j in rows(run_tx("STP9100R01", ctx, {}))}
    assert jobs["J0013"]["status"] == "대기" and jobs["J0013"]["parent_text"] == "J0006"
    assert jobs["J0006"]["can_answer"] is False                       # 한 번만 답해요
    talk = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 13}))
    assert [(t["who"], t["head"].split(" · ")[0]) for t in talk] == [
        ("person", "J0006 요청"), ("ai", "J0006 AI 질문"), ("person", "J0013 답"), ("wait", "AI")]
    assert talk[2]["text"] == "10%를 넘으면 8%까지 줄여요"
    # 답 자리에 차례 기다림 (12/10 사용자 "AI 관련 트랜지션은 AI 친화적 UI"): 앞에 몇 건, 작업자가 떠 있는지, 답은 저절로
    assert talk[3]["head"] == "AI · 차례 기다림" and "저절로" in talk[3]["text"], talk[3]
    assert "다음 차례" in talk[3]["text"] or "앞에 기다리는 일이" in talk[3]["text"]
    assert press(client, "STP9100U03", job_date=ctx.today, job_no=13).status_code == 200
    long = "삼성전자 비중이 한도에 얼마나 가까운지 봐 줘.\n\n넘을 것 같으면 얼마나 팔아야 하는지,\n근거와 화면 번호도 같이."
    r = press(client, "STP9100U01", kind="질문", prompt=long)               # 요청 상자의 줄글: 줄바꿈 그대로
    assert r.status_code == 200, r.json()
    assert ai_ops.jobs(conn, kind="ASK")[0].prompt == long
    r = press(client, "STP9100U01", kind="전략 번역", prompt="아무 말")       # 번역은 전략을 골라야 해요
    assert r.status_code == 400 and "STP-8100" in r.json()["error"]
    r = press(client, "STP9100U04", job_date=ctx.today, job_no=5, verdict="채택")
    assert r.status_code == 200 and "주문은 사람이 따로" in r.json()["message"]
    r = press(client, "STP8100U07", strategy_id="T002", source_text="삼성전자 10%를 지킨다")
    assert r.status_code == 200 and "전략 번역" in r.json()["message"], r.json()
    assert ai_ops.jobs(conn, kind="TRANSLATE")[0].screen_id == "STP-8100"


def test_controls_kill_switch_and_a_mandate(ctx, sample, conn, monkeypatch):
    settings = run_tx("STP9300R01", ctx, {})
    assert settings.meta["lock"] == "" and settings.meta["kill"] is None
    c1 = rows(settings)[0]
    assert (c1["company_id"], c1["state"], c1["external_llm"], c1["mandates_allowed"]) == ("C0001", "켜짐", True, True)
    m = rows(run_tx("STP9300R04", ctx, {}))
    assert [(x["mandate_id"], x["status"], x["approved_by"]) for x in m] == [("M001", "위임 중", "choi.cfo")]
    assert [h["action_name"] for h in rows(run_tx("STP9300R05", ctx, {"mandate_id": "M001"}))] == ["승인", "요청"]
    client = writer(sample)
    assert run_tx("STP9300R03", ctx, {}).meta["off_lock"] == "멈춰 있지 않아요"
    assert press(client, "STP9300U02", reason="이상 응답").status_code == 200
    kill = run_tx("STP9300R03", ctx, {})
    assert kill.meta["now"] == "멈춤" and kill.meta["on_lock"] == "이미 멈춰 있어요"
    assert mandates.get(conn, "M001", ctx.today).status == "SUSPENDED"   # 킬 스위치가 위임도 멈춰요
    assert press(client, "STP9300U03", reason="확인 끝").status_code == 200
    r = press(client, "STP9300U01", company_id="C0001", ai_enabled="true", external_llm="false", mask_accounts="true",
              mask_names="true", mandates_allowed="true", reason="외부 반출 잠시 끔")
    assert r.status_code == 200, r.json()
    assert ai_ops.company_setting(conn, "C0001").external_llm is False
    assert len(rows(run_tx("STP9300R02", ctx, {"company_id": "C0001"}))) == 2
    r = press(client, "STP9300U07", mandate_id="M001", reason="시범 끝")
    assert r.status_code == 200 and "해제" in r.json()["message"]
    monkeypatch.setattr(audit, "os_user", lambda: "nobody")
    r = press(client, "STP9300U02", reason="x")                    # 권한 관리 권한이 없으면 막아요
    assert r.status_code == 400


def test_operations_models_checks_limits_and_workers(ctx, sample, conn):
    models = {m["kind"]: m for m in rows(run_tx("STP9400R01", ctx, {}))}
    assert models["ASK"]["model"] == "claude-sonnet-5-5" and models["TRANSLATE"]["model"] == "claude-opus-5-5"
    assert str(models["TRANSLATE"]["input_usd"]) == "4" or float(models["TRANSLATE"]["input_usd"]) == 4.0
    checks = rows(run_tx("STP9400R03", ctx, {}))
    assert checks[0]["model"] == "claude-sonnet-5-5" and checks[0]["status"] == "완료"
    result = rows(run_tx("STP9400R04", ctx, {"job_date": checks[0]["job_date"], "job_no": checks[0]["job_no"]}))
    assert [(r["strategy_id"], r["result"]) for r in result] == [("T001", "같음")]
    assert models["TRANSLATE"]["last_check"] == ""                     # 지금 번역 모델(opus)로 한 시험은 없어요
    client = writer(sample)
    r = press(client, "STP9400U01", kind="전략 번역", model="claude-sonnet-5-5", effort="높음", max_tokens="16000",
              reason="시험 통과한 모델로")
    assert r.status_code == 200, r.json()
    r = press(client, "STP9400U01", kind="전략 번역", model="claude-haiku-5-5", effort="높음", max_tokens="16000",
              reason="회귀 시험 없이")
    assert r.status_code == 400 and "회귀 시험" in r.json()["error"]
    assert press(client, "STP9400U02", prompt="claude-haiku-5-5").status_code == 200
    lims = rows(run_tx("STP9400R05", ctx, {}))
    assert [(x["scope_name"], x["daily_calls"], x["used_calls"]) for x in lims] == [("전체", 200, 12)]
    assert press(client, "STP9400U03", scope="사용자", scope_key="kim.trader", daily_cost_won="1000",
                 reason="시범").status_code == 200
    assert press(client, "STP9400U04", scope="사용자", scope_key="kim.trader", daily_calls="5",
                 reason="호출로").status_code == 200
    assert press(client, "STP9400U05", scope="전체", reason="풀기").status_code == 200
    lims = rows(run_tx("STP9400R05", ctx, {}))
    assert [(x["scope_name"], x["scope_key"], x["daily_calls"]) for x in lims] == [("사용자", "kim.trader", 5)]
    usage = {u["kind_name"]: u for u in rows(run_tx("STP9400R06", ctx, {}))}
    assert usage["전략 번역"]["calls"] == 5 and usage["회귀 시험"]["blocked"] == 0
    workers = rows(run_tx("STP9400R07", ctx, {}))
    assert workers[0]["worker_id"] == "sample-worker" and workers[0]["alive"] == "멈춤" and workers[0]["done"] == 12
    keys = {k["item"]: k["state"] for k in rows(run_tx("STP9400R08", ctx, {}))}
    assert set(keys) == {"ANTHROPIC_API_KEY", "ant auth login", "anthropic SDK"}


def test_the_lab_and_questions_that_ask_for_an_opinion(ctx, sample, conn):
    runs = rows(run_tx("STP8200R01", ctx, {}))
    assert runs and runs[0]["run_id"] == "L0001" and runs[0]["strategy_id"] == "T001"
    navs = run_tx("STP8200R02", ctx, {"run_id": "L0001"})
    assert rows(navs) and navs.meta["fill"].startswith("신호 다음 영업일 종가")
    client = writer(sample)
    r = press(client, "STP8200U01", strategy_id="T001", date_from=sample.first_day, date_to=sample.last_day,
              capital="50000000", cost_bps="5")
    assert r.status_code == 200 and "L0002" in r.json()["message"], r.json()
    # 의견을 묻는 질문 (12/10 사용자: 추천 의견은 질문에 합침): 결론·확신·할 일로 답하고, 채택·보류·기각이 문서에 남아요
    text = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 3}))
    assert text[1]["who"] == "ai" and "지침 종목 비중 한도" in text[1]["text"] and "| 의견 | 확신 |" in text[1]["text"]
    r = press(client, "STP9100U04", job_date=ctx.today, job_no=3, verdict="기각")
    assert r.status_code == 400 and "사유" in r.json()["error"]
    r = press(client, "STP9100U04", job_date=ctx.today, job_no=3, verdict="기각", note="이미 본 내용")
    assert r.status_code == 200
    text = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 3}))
    assert text[-1]["head"] == "검토" and text[-1]["text"].startswith("- **기각**") and "이미 본 내용" in text[-1]["text"]
    r = press(client, "STP9100U01", kind="질문", prompt="현금 비중 점검")
    assert r.status_code == 200 and "채택·보류·기각" in r.json()["message"]


def test_an_action_request_shows_a_plan_worked_out_now_and_hands_it_to_the_order_screen(ctx, sample, conn):
    """실행 요청 (12/10 사용자): AI는 주문안의 모양만, 수량·묶음 검증은 화면이 지금 모습으로. 사람이 1210으로 넘겨요."""
    jobs = {j["job_text"]: j for j in rows(run_tx("STP9100R01", ctx, {}))}
    assert jobs["J0008"]["can_review"] is True and jobs["J0008"]["account_id"] == "A0001"
    result = rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 8}))[-1]["text"]
    assert "**주문안** 비중 맞추기 · 삼성전자 10%, TIGER 미국S&P500 5%" in result and "STP-1210" in result
    plan = run_tx("STP9100R04", ctx, {"job_date": ctx.today, "job_no": 8})
    lines = rows(plan)
    want = {"005930": 10.0, "360750": 5.0}
    assert {x["symbol"] for x in lines} == set(want) and all(float(x["target"]) == want[x["symbol"]] for x in lines)
    sides = [x["side"] for x in lines if x["side"]]
    assert sides and sides == sorted(sides, key=lambda v: v != "SELL")                        # 매도 먼저
    for x in lines:
        if x["side"]:                                                     # 허용 폭 0: 목표에 1주 단위로 붙어요
            assert x["line"] == f'{x["symbol"]}:{x["side"]}:{x["qty"]}::BK' and x["qty"] > 0
            assert abs(float(x["after"]) - want[x["symbol"]]) < abs(float(x["weight"]) - want[x["symbol"]])
    assert plan.meta["check"] and plan.meta["problem"] is None and plan.meta["basis"]
    screen = load_screens()["STP-9100"]
    g = next(x for x in screen.grids if x.id == "plan")
    assert g.handoff == {"label": "주문 줄로 보내기", "screen": "STP-1210", "column": "line", "param": "lines"}
    picked = [x for x in lines if x["line"]]
    keys = [f"N{i}" for i in range(1, len(picked) + 1)]
    sent = ",".join(f"{k}:{x['line']}" for k, x in zip(keys, picked))  # 1210이 받는 모양 (줄 번호는 화면이 붙여요)
    order = run_tx("STP1210R01", ctx, {"lines": sent, "picked": ",".join(keys)})
    drafted = [x for x in rows(order) if x["key"] in keys]
    assert [(x["symbol"], x["side"], x["kind"], x["group"]) for x in drafted] == [
        (x["symbol"], x["side"], "시장가", "BK") for x in picked]          # 바스켓 한 건, 주문가는 사람이 정해요
    if plan.meta["check"] == "통과":
        assert order.meta["request_lock"] == ""
    assert rows(run_tx("STP9100R04", ctx, {"job_date": ctx.today, "job_no": 5})) == []          # 질문에는 주문안이 없어요
    other = TxContext(conn, CAL, FEES, ctx.today, "A0002")
    moved = run_tx("STP9100R04", other, {"job_date": ctx.today, "job_no": 8})
    assert rows(moved) == [] and "A0001" in moved.meta["problem"]                               # 위쪽 계좌가 다르면
    client = writer(sample)
    r = press(client, "STP9100U01", kind="실행 요청", prompt="KODEX 200 10주만 사 줘")
    assert r.status_code == 200 and "주문 줄로 보내기" in r.json()["message"], r.json()
    assert ai_ops.jobs(conn, kind="ACTION")[0].prompt == "KODEX 200 10주만 사 줘"



def test_while_the_ai_works_the_answer_spot_shows_waiting_then_thinking_then_the_answer(ctx, sample, conn):
    """12/10 사용자 "AI 관련 트랜지션은 AI 친화적 UI": 답 자리에 차례 기다림 → 생각 중 → 답. 화면은 기다리지 않아요."""
    client = writer(sample)
    for j in ai_ops.jobs(conn, status="QUEUED"):                        # 앞 시험이 남긴 대기는 거둬요
        assert press(client, "STP9100U03", job_date=j.job_date, job_no=j.job_no).status_code == 200
    assert press(client, "STP9100U01", kind="질문", prompt="오늘 순자산이 왜 바뀌었는지 알려 줘").status_code == 200
    assert press(client, "STP9100U01", kind="질문", prompt="지침 한도에 가까운 종목은?").status_code == 200
    b, a = ai_ops.jobs(conn, status="QUEUED")                             # 새 것부터
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": b.job_date, "job_no": b.job_no}))
    assert [d["who"] for d in doc] == ["person", "wait"]                  # 결과·검토 대신 기다림 하나
    assert doc[1]["head"] == "AI · 차례 기다림" and "앞에 기다리는 일이 1건" in doc[1]["text"]
    assert "떠 있는 AI 작업자가 없어요" in doc[1]["text"] and "저절로" in doc[1]["text"]   # 샘플 작업자는 멈춰 있어요
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": a.job_date, "job_no": a.job_no}))
    assert "다음 차례예요" in doc[1]["text"]
    got = ai_ops.claim(conn, "test-worker")
    assert (got.job_no, got.status) == (a.job_no, "RUNNING")
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": a.job_date, "job_no": a.job_no}))
    assert [d["who"] for d in doc] == ["person", "think"]
    assert doc[1]["head"] == "AI · 생각 중" and "읽기 도구" in doc[1]["text"] and "시작했어요" in doc[1]["text"]
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": b.job_date, "job_no": b.job_no}))
    assert "다음 차례예요" in doc[1]["text"]                               # 처리 중인 일은 앞에 세지 않아요
    jobs = {j["job_text"]: j for j in rows(run_tx("STP9100R01", ctx, {}))}
    assert jobs[a.label]["status"] == "처리 중"
    ai_ops.finish(conn, got, "DONE", "평가손익 때문에 바뀌었어요", {"text": "순자산은 **평가손익** 때문에 바뀌었어요."},
                  "test-worker")
    doc = rows(run_tx("STP9100R02", ctx, {"job_date": a.job_date, "job_no": a.job_no}))
    assert [(d["who"], d["head"]) for d in doc][1:] == [("ai", "AI"), ("system", "결과")]
    assert press(client, "STP9100U03", job_date=b.job_date, job_no=b.job_no).status_code == 200


def test_the_quick_ai_panel_asks_from_any_screen_and_shows_only_my_answer(ctx, sample, conn):
    """간편 AI (R-165): 버튼 하나(STP9100U05)로 묻고, 답 자리(STP9100R05)는 맡긴 사람만 봐요."""
    client = writer(sample)
    r = press(client, "STP9100U05", question="결재 기다리는 주문 있어?", screen="STP-5100",
              context="[자산 탭] 전체")
    assert r.status_code == 200, r.json()
    got = r.json()["data"]
    assert got["kind"] == "QUICK" and got["heavy"] == "" and "간편 질문" in r.json()["message"]
    j = ai_ops.get_job(conn, ctx.today, got["job_no"])
    assert j.screen_id == "STP-5100" and j.prompt.endswith("[지금 화면] STP-5100\n[자산 탭] 전체")
    [row] = rows(run_tx("STP9100R05", ctx, {"job_date": got["job_date"], "job_no": got["job_no"]}))
    assert (row["kind"], row["status"], row["text"], json.loads(row["links"])) == ("QUICK", "QUEUED", "", [])
    r = press(client, "STP9100U05", question="지난 6개월 손익을 엑셀로 뽑아 줘", screen="STP-3100")
    heavy = r.json()["data"]
    assert heavy["kind"] == "ASK" and heavy["heavy"] == "엑셀·파일을 만드는 일" and "AI 작업함" in r.json()["message"]
    for d in (got, heavy):
        assert press(client, "STP9100U03", job_date=d["job_date"], job_no=d["job_no"]).status_code == 200
    with audit.acting_as("UI", "someone-else"), pytest.raises(Exception, match="내가 맡긴 작업만"):
        run_tx("STP9100R05", ctx, {"job_date": got["job_date"], "job_no": got["job_no"]})
