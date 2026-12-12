"""개발 요청 화면 (STP-9500 현업 요청 · STP-9510 개발 관리, R-154)과 AI 통제의 소스 반출 탭(STP-9300).

샘플에는 다섯 단계의 요청이 있어요: DR-0001 종료, DR-0002 보완 요청, DR-0003 테스트 요청(검수자 김운용), DR-0004 제도 도입
(녹화 답으로 받은 AI 해석서와 회의록, 설계 확정 전), DR-0005 접수 대기. 이 PC 사용자가 IT(개발 담당)이고 최재무가 배포
승인권자예요. 버튼은 `dev` 명령과 같은 함수를 불러요.
"""
import json
import os
import re

import pytest

from ministp import audit, dev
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
STEPS = ["요청", "확인", "해석", "개발", "테스트", "배포"]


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
                                client.get("/screen/STP-9500").text, re.DOTALL).group(1))
    client.headers["X-STPUI-Token"] = data["token"]
    return client


def rows(res, name="main") -> list[dict]:
    return res.datasets[name].records()


def press(client, tx: str, **params):
    return client.post(f"/api/action/{tx}", json={"params": {k: str(v) for k, v in params.items()}})


def listed(ctx, tx="STP9510R01", **p) -> dict:
    return {r["request_text"]: r for r in rows(run_tx(tx, ctx, p))}


def test_the_screens_sit_under_ai_support_with_their_buttons():
    screens, menu = load_screens(), load_menu()
    assert menu_path(menu, "STP-9500") == ["AI 지원", "개발 요청"]
    assert menu_path(menu, "STP-9510") == ["AI 지원", "개발 요청"]
    labels = {sid: {g.id: [b.label for b in g.actions] for g in screens[sid].grids} for sid in ("STP-9500", "STP-9510")}
    assert labels["STP-9500"] == {"requests": ["수정", "삭제", "테스트 통과", "테스트 반려", "종료", "요청"],
                                  "request": [], "trail": ["증적 추가"]}
    assert labels["STP-9510"] == {"requests": ["접수", "보완 요청", "반려", "요청 취소"], "request": [],
                                  "interpretation": ["AI 해석", "해석 생략", "설계 확정"],
                                  "trail": ["증적 추가", "개발 시작", "테스트 요청", "배포 승인"]}
    s = screens["STP-9500"]
    assert s.right == "tabs" and s.grids[0].compose["button"] == "add"      # 요청은 큰 글 상자에서 줄글로
    assert [c.steps for c in s.grids[0].columns if c.name == "progress"] == [STEPS]


def test_the_sample_shows_a_request_at_every_step(ctx):
    found = listed(ctx)
    assert {k: (r["title"], r["category_name"], r["status"]) for k, r in found.items()} == {
        "DR-0001": ("시산표 월말 잔액 엑셀", "화면 개선", "종료"),
        "DR-0002": ("배당 입금 원천징수 직접 수정", "화면 개선", "보완 요청"),
        "DR-0003": ("ERP 전표에 부서코드 열", "외부 연동", "테스트 요청"),
        "DR-0004": ("수입배당금 익금불산입 구분", "제도 도입", "AI 해석 완료"),
        "DR-0005": ("장부 간 자금 대체 결재 추가", "통제·권한", "요청")}
    assert found["DR-0001"]["progress"] == ["done"] * 6
    assert found["DR-0002"]["progress"] == ["stop"] + ["wait"] * 5          # 보완 요청은 요청 단계에서 멈춤
    assert found["DR-0003"]["progress"] == ["done"] * 4 + ["now", "wait"]
    assert found["DR-0004"]["progress"] == ["done"] * 3 + ["wait"] * 3
    assert found["DR-0005"]["progress"] == ["now"] + ["wait"] * 5
    assert found["DR-0003"]["tester"] == "kim.trader" and found["DR-0004"]["interpretations"] == 1
    assert found["DR-0004"]["job_text"].endswith("J0010")
    # 현업 화면은 상태 열여덟 가지 대신 '지금' 한 줄: 누구 차례인지 (이 PC 사용자는 IT)
    assert {k: r["now"] for k, r in listed(ctx, "STP9500R01").items()} == {
        "DR-0001": "완료", "DR-0002": "요청자 보완 중", "DR-0003": "테스트 중", "DR-0004": "IT 검토 중",
        "DR-0005": "IT 확인 대기"}
    with audit.acting_as("SYSTEM", "lee.fin"):
        assert listed(ctx, "STP9500R01")["DR-0002"]["now"] == "보완해 주세요"             # 내 차례
    with audit.acting_as("SYSTEM", "kim.trader"):
        assert listed(ctx, "STP9500R01")["DR-0003"]["now"] == "테스트해 주세요"
    queue = run_tx("STP9510R01", ctx, {})
    assert queue.meta["waiting"] == "1건"
    can = {r["request_text"]: (r["can_accept"], r["can_return"], r["can_reject"], r["can_cancel"]) for r in rows(queue)}
    assert can["DR-0005"] == (True, True, True, True) and can["DR-0001"] == (False, False, False, False)
    assert can["DR-0003"] == (False, False, False, False)                  # 테스트 중에는 거두지 않아요
    # 현업 화면: 내 차례인 행에서만 버튼이 켜져요 (이 PC 사용자는 요청자가 아니에요)
    mine = run_tx("STP9500R01", ctx, {})
    assert mine.meta["add_lock"] == "" and "개발 담당" in mine.meta["rights"]
    assert not any(r["can_edit"] or r["can_test"] for r in rows(mine))
    assert rows(run_tx("STP9500R01", ctx, {"mine": True})) == []


def test_the_request_and_its_trail_read_as_documents(ctx):
    doc = run_tx("STP9500R02", ctx, {"request_no": 4})
    assert doc.meta["title"] == "개발 요청 DR-0004 수입배당금 익금불산입 구분"
    first, state = rows(doc)[:2]
    assert first["who"] == "person" and first["head"].startswith("DR-0004 요청서 1판 (지금) · lee.fin")
    assert "구분  제도 도입 · 희망 시행일 2027-01-01" in first["text"] and " · JT-6001 · " in first["text"]
    assert "**" not in first["text"]                                            # 사람이 쓴 글은 쓴 그대로
    assert state["who"] == "system" and state["head"] == "지금" and state["text"].startswith("**IT 검토 중**")
    assert "**AI 해석 완료** (3 AI 해석)" in rows(run_tx("STP9510R02", ctx, {"request_no": 4}))[1]["text"]   # IT는 상태 그대로
    trail = run_tx("STP9510R04", ctx, {"request_no": 4})
    heads = [r["head"].split(" · ", 2)[-1] for r in rows(trail)]
    assert heads == ["요청 · 요청", "증적 · 의견 · 참고 조문", "IT 확인 · 접수", "AI 해석 · AI 해석 중",
                     "AI 해석 · AI 해석 완료", "증적 · 회의록 · 익금불산입 구분 방향 회의"]
    assert not any("**" in r["text"] for r in rows(trail) if r["who"] == "person")   # 사람이 쓴 글은 쓴 그대로
    assert trail.meta["evidence_lock"] == "" and trail.meta["developing_lock"] == "DR-0004은 지금 AI 해석 완료이에요"
    done = " ".join(r["text"] for r in rows(run_tx("STP9510R04", ctx, {"request_no": 1})))
    assert "PR #150" in done and "운영 커밋 `3e0865e1`" in done and "verify 이상 없음 (18개 점검)" in done
    plain = " ".join(r["head"] + " " + r["text"] for r in rows(run_tx("STP9500R03", ctx, {"request_no": 1})))
    assert "운영에 반영했어요 · 반영 뒤 점검 이상 없음" in plain                        # 현업에게는 쉬운 말로
    assert not any(x in plain for x in ("PR #", "커밋", "마이그레이션", "LLM 요청번호", "sha256", "verify"))


def test_the_ai_tab_shows_the_interpretation_in_five_sections_with_real_references(ctx):
    res = run_tx("STP9510R03", ctx, {"request_no": 4})
    doc = rows(res)
    assert [d["who"] for d in doc] == ["ai"]
    text = doc[0]["text"]
    for sec in ("## 1. 요구 요약", "## 2. 지금 시스템이 하는 것 (근거)", "## 3. 방향 설계 (대안)", "## 4. 영향 범위",
                "## 5. 확인 질문"):
        assert sec in text
    assert re.search(r"`src/ministp/journal_templates\.py:\d+`", text)        # 녹화 답이 그때 소스에서 찾은 줄
    assert "### 대안 1. 지분율 구간 기준정보 + 사용자 모형 조건" in text and "추천" in text
    assert doc[0]["head"].startswith("AI 해석서 1판 · ") and "요청서 1판 · 해석안" in doc[0]["head"]
    assert res.meta["latest"] == "1판" and res.meta["designed_lock"] == "" and res.meta["ai_requested_lock"] == ""
    assert res.meta["ai_skipped_lock"] == "DR-0004은 지금 AI 해석 완료이에요"
    it = dev.interpretations(ctx.conn, 4)[0]
    assert it.source_commit and it.result["options"][0]["recommended"] is True
    # 작업함(9100)에서도 이 작업은 해석서가 어디 있는지만 알려 줘요 (답 달기는 개발 관리에서)
    job = " ".join(d["text"] for d in rows(run_tx("STP9100R02", ctx, {"job_date": ctx.today, "job_no": 10})))
    assert "**해석서** DR-0004" in job and "STP-9510" in job


def test_it_designs_develops_and_the_requester_tests_then_it_ships(ctx, conn, sample):
    client = writer(sample)
    r = press(client, "STP9510U07", request_no=4, body="대안 1: 지분율 이력 표 + 사용자 모형 구간 조건, 원장은 4030 그대로")
    assert r.status_code == 200 and "설계를 확정" in r.json()["message"], r.json()
    design = dev.records(conn, 4)[-1]
    assert design[1] == "DESIGN" and (design[2], design[3]) == (1, 1)       # 비우면 가장 새 판의 추천 대안
    assert press(client, "STP9510U09", request_no=4, pr_no=201, branch="claude/dividend-exclusion").status_code == 200
    r = press(client, "STP9510U10", request_no=4, message="구간별 세목과 연말 명세를 봐 주세요")
    assert r.status_code == 200 and "lee.fin" in r.json()["message"], r.json()   # 검수자를 비우면 요청자
    r = press(client, "STP9500U04", request_no=4)
    assert r.status_code == 400 and "검수자 lee.fin만" in r.json()["error"]
    with audit.acting_as("SYSTEM", "lee.fin"):
        assert {x["request_text"]: x["can_test"] for x in rows(run_tx("STP9500R01", ctx, {}))}["DR-0004"] is True
        dev.test_result(conn, 4, True, "구간별 세목이 맞아요", ctx.today)
    r = press(client, "STP9510U11", request_no=4)
    assert r.status_code == 400 and "배포 승인을 못 해요" in r.json()["error"] and "choi.cfo" in r.json()["error"]
    with audit.acting_as("SYSTEM", "choi.cfo"):
        dev.approve_release(conn, 4, ctx.today)
    assert listed(ctx)["DR-0004"]["status"] == "배포 승인"
    with audit.acting_as("SYSTEM", ME):
        dev.deploy(conn, 4, ctx.today, commit="abcdef12", migrations=["0047_dev_requests"], spec_version="1.112",
                   erd_version="2.47", verify={"ok": True, "checks": 18, "bad": 0})
    with audit.acting_as("SYSTEM", "lee.fin"):
        assert {x["request_text"]: x["can_close"] for x in rows(run_tx("STP9500R01", ctx, {}))}["DR-0004"] is True
    assert listed(ctx)["DR-0004"]["progress"] == ["done"] * 6


def test_a_request_is_written_edited_and_withdrawn_from_the_screen(ctx, conn, sample):
    client = writer(sample)
    r = press(client, "STP9500U01", title="공시 보고 일정 알림", category="화면 개선",
              body="공시 보고 기한 하루 전에 알림을 받고 싶어요.\n\n지금은 달력을 따로 봐요.", related="STP-5400")
    assert r.status_code == 200 and r.json()["message"].startswith("DR-0006로 요청했어요"), r.json()
    mine = {x["request_text"]: x for x in rows(run_tx("STP9500R01", ctx, {"mine": True}))}
    assert list(mine) == ["DR-0006"] and mine["DR-0006"]["can_edit"] is True and mine["DR-0006"]["related"] == "STP-5400"
    assert mine["DR-0006"]["body"].endswith("지금은 달력을 따로 봐요.")                # 수정 창이 지금 내용으로 열려요
    r = press(client, "STP9500U02", request_no=6, title="공시 보고 기한 알림", category="화면 개선",
              body="기한 하루 전과 당일 아침에 알림을 받고 싶어요.")
    assert r.status_code == 200 and "2판" in r.json()["message"], r.json()
    doc = rows(run_tx("STP9500R02", ctx, {"request_no": 6}))
    assert [d["head"].split(" · ")[0] for d in doc if d["who"] == "person"] == [
        "DR-0006 요청서 2판 (지금)", "DR-0006 요청서 1판 (고치기 전)"]
    r = press(client, "STP9500U01", title="빈 구분", category="아무거나", body="본문")
    assert r.status_code == 400 and "구분은" in r.json()["error"]
    r = press(client, "STP9500U07", request_no=6, kind="첨부 파일", title="캡처")
    assert r.status_code == 400 and "dev evidence" in r.json()["error"]
    r = press(client, "STP9500U07", request_no=6, kind="외부 링크", url="https://example.com/notice")
    assert r.status_code == 200, r.json()
    r = press(client, "STP9500U03", request_no=6, reason="공지 캘린더에서 하기로")
    assert r.status_code == 200
    got = listed(ctx, "STP9500R01")["DR-0006"]
    assert got["status"] == "취소" and got["now"] == "취소됨" and got["progress"] == ["stop"] + ["wait"] * 5
    assert got["can_edit"] is False and got["evidence"] == 1


def test_it_returns_rejects_and_skips_from_the_list(ctx, conn, sample):
    client = writer(sample)
    r = press(client, "STP9510U01", request_no=5, assignee="nobody")
    assert r.status_code == 400 and "nobody" in r.json()["error"]
    r = press(client, "STP9510U01", request_no=5)
    assert r.status_code == 200 and f"담당 {ME}" in r.json()["message"], r.json()
    r = press(client, "STP9510U06", request_no=5, reason="결재 흐름이 이미 있어 그대로 붙여요")
    assert r.status_code == 200
    lock = run_tx("STP9510R03", ctx, {"request_no": 5}).meta
    assert lock["designed_lock"] == "" and lock["ai_requested_lock"] == ""      # 생략한 뒤에도 해석을 맡길 수 있어요
    assert "IT가 해석을 건너뛰었어요" in rows(run_tx("STP9510R03", ctx, {"request_no": 5}))[0]["text"]
    r = press(client, "STP9510U07", request_no=5, interpretation=1, body="해석서 없이")
    assert r.status_code == 400 and "해석서 1판이 없어요" in r.json()["error"]
    r = press(client, "STP9510U02", request_no=2, reason="또")
    assert r.status_code == 400                                                # 보완 요청 중에 또 돌려주지 않아요
    r = press(client, "STP9510U03", request_no=5, reason="")
    assert r.status_code == 400


def test_source_export_is_its_own_switch_on_the_controls_screen(ctx, sample):
    client = writer(sample)
    now = run_tx("STP9300R07", ctx, {})
    assert rows(now) == [] and now.meta["now"] == "차단" and now.meta["off_lock"] == "허용돼 있지 않아요"
    r = press(client, "STP9300U09", reason="개발 해석 시범")
    assert r.status_code == 200 and "소스 반출을 켰어요" in r.json()["message"], r.json()
    now = run_tx("STP9300R07", ctx, {})
    assert [x["state"] for x in rows(now)] == ["허용"] and now.meta["on_lock"] == "이미 허용돼 있어요"
    assert press(client, "STP9300U10", reason="시범 끝").status_code == 200
    assert [x["state"] for x in rows(run_tx("STP9300R07", ctx, {}))] == ["차단", "허용"]


def test_a_dev_step_moves_the_live_head(conn):
    before = ui_app.read_head(conn)["ai"]
    with audit.acting_as("SYSTEM", "lee.fin"):
        dev.add_evidence(conn, 2, "COMMENT", dt_today(conn), body="증권사 원천징수 오류 때만 고쳐요")
        dev.edit(conn, 2, "배당 입금 원천징수 직접 수정", "SCREEN", "증권사 원천징수 오류 때만 고치고 최재무가 확인해요.",
                 dt_today(conn))
    assert ui_app.read_head(conn)["ai"] != before


def dt_today(conn):
    return conn.execute("select max(requested_on) from dev_requests").fetchone()[0]
