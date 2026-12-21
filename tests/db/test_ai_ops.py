"""AI 지원 (R-129~R-132): 작업·호출 기록·통제·모델·한도, 작업자(녹화 답), 블록 요청서, 자동 실행 위임, 실험실."""
import datetime as dt

import pytest

from db.test_approval import as_, team  # noqa: F401
from db.test_erp import DAY
from db.test_ops import CAL, FEES, URL, books, broker, conn  # noqa: F401
from db.test_strategy_ops import NOW, TEXT, _approved
from ministp import ai_ops, ai_worker, blocks, codes, mandates, strategy_lab
from ministp import strategy_ops as so
from ministp.agent_tools import ReadTools
from ministp.ai_ops import AiError
from ministp.basket import load_portfolio
from ministp.ops import daily_close

psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def ai(team):  # noqa: F811
    """team + kim에게 AI 운영 권한, C0001은 AI 사용·외부 반출 켬."""
    conn = team  # noqa: F811
    with as_("kim"):
        from ministp import approval
        approval.grant(conn, "kim", "AI_ADMIN", DAY)
        ai_ops.set_company(conn, "C0001", DAY, reason="시범 운영", ai_enabled=True, external_llm=True)
    return conn


def tool(name, args, i=1):
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": args}


def text(t):
    return {"type": "text", "text": t}


class External(ai_worker.ReplayProvider):
    external = True


def _run(conn, provider, user="lee"):
    job = ai_ops.claim(conn, "w1")
    assert job is not None
    return ai_worker.run_job(conn, job, provider, read_tools=ReadTools(URL, CAL, FEES, today=lambda: DAY),
                             worker_id="w1", today=DAY, environ={})


def test_controls_need_their_own_rights_and_keep_history(team):  # noqa: F811
    conn = team  # noqa: F811
    assert ai_ops.company_setting(conn, "C0001").ai_enabled is False     # 행이 없으면 꺼짐
    with as_("lee"), pytest.raises(Exception, match="권한 관리 권한이 없어요"):
        ai_ops.set_company(conn, "C0001", DAY, reason="x", ai_enabled=True)
    with as_("kim"):
        with pytest.raises(AiError, match="사유"):
            ai_ops.set_company(conn, "C0001", DAY, reason=" ", ai_enabled=True)
        with pytest.raises(AiError, match="외부 반출도 끈 채로"):
            ai_ops.set_company(conn, "C0001", DAY, reason="x", external_llm=True)
        s = ai_ops.set_company(conn, "C0001", DAY, reason="시범", ai_enabled=True)
        assert (s.ai_enabled, s.external_llm, s.mask_names, s.mandates_allowed) == (True, False, True, False)
        assert ai_ops.set_kill(conn, True, "이상 응답", DAY).active
        with pytest.raises(AiError, match="이미 켜져"):
            ai_ops.set_kill(conn, True, "또", DAY)
        with pytest.raises(Exception, match="AI 운영 권한이 없어요"):     # 모델·한도는 AI 운영 권한
            ai_ops.set_model(conn, "ASK", "claude-sonnet-5-5", "low", 4000, "비용", DAY)
    assert len(ai_ops.setting_history(conn, "C0001")) == 1 and ai_ops.kill_history(conn)[0][0] is True
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("insert into ai_company_settings (company_id, ai_enabled, external_llm, reason, set_by)"
                     " values ('C0001', false, true, 'x', 'kim')")


def test_a_translation_becomes_a_draft_of_the_requester_and_the_call_log_shows_what_went_out(ai):
    conn = ai
    alias = conn.execute("select alias from companies where company_id = 'C0001'").fetchone()[0]
    with as_("lee"):
        sid = so.add(conn, "A0001", "KODEX 최대 편입", DAY)
        job = ai_ops.submit(conn, "TRANSLATE", f"{alias} 기준으로 " + TEXT, DAY, strategy_id=sid, screen_id="STP-8100")
    assert (job.label, job.status, job.account_id) == ("J0001", "QUEUED", "A0001")
    seen = []

    def script(system, messages, tools):
        seen.append(messages[0]["content"])
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return {"content": [text("종목부터 찾을게요"), tool("find_instrument", {"query": "KODEX 200"})]}
        if n == 1:   # 모르는 항목은 오류로 돌아와요
            assert "069500" in messages[-1]["content"][0]["content"]
            return {"content": [tool("submit_translation", {"status": "draft", "spec": {
                "kind": "MAX_WEIGHT", "symbol": "069500", "cap": "GUIDE", "pair": "x"}}, 2)]}
        assert messages[-1]["content"][0].get("is_error") is True
        return {"content": [tool("submit_translation", {"status": "draft", "spec": {
            "kind": "MAX_WEIGHT", "symbol": "069500", "cap": "GUIDE"},
            "mapping": [{"quote": "가이드 선 내", "field": "cap", "value": "GUIDE"}]}, 3)],
            "input_tokens": 3000, "output_tokens": 500}

    done = _run(conn, ai_worker.ReplayProvider(script))
    assert done.status == "DONE" and "v1 초안을 저장했어요" in done.message
    v = so.get(conn, sid).latest
    assert (v.version, v.status, v.written_by, v.spec["cap"]) == (1, "DRAFT", "lee", "GUIDE")
    assert v.note == "AI 초안 (20261120-J0001)" and alias in v.source_text      # 저장하는 원문은 가리지 않아요
    assert alias not in seen[0] and "C0001" in seen[0]                         # 보낸 글은 가려요
    [call] = ai_ops.calls(conn)
    assert call[6:10] == ("claude-opus-5-5", "translate_v2", "high", 3) and set(call[10]) == {
        "find_instrument", "submit_translation"}
    assert call[11] >= 1 and call[18] == "OK" and call[16] > 0                 # 마스킹 수, 결과, 원
    assert alias not in str(call[22]) and call[22]["provider"] == "녹화 답"
    with as_("lee"), pytest.raises(so.StrategyError, match="쓴 사람"):          # AI 초안도 맡긴 사람이 쓴 것
        so.request(conn, sid, DAY)
        so.approve(conn, sid, DAY)
    assert codes.check(conn) == []


def test_a_vague_sentence_comes_back_as_questions_and_the_answer_continues_it(ai):
    conn = ai
    with as_("lee"):
        sid = so.add(conn, "A0001", "모호", DAY)
        first = ai_ops.submit(conn, "TRANSLATE", "삼성전자를 적당히 담아줘", DAY, strategy_id=sid)
    asked = _run(conn, ai_worker.ReplayProvider([{"content": [tool("submit_translation", {
        "status": "questions", "questions": ["'적당히'는 총자산의 몇 %인가요?"]})]}]))
    assert asked.status == "QUESTION" and "몇 %" in asked.message
    with as_("park"), pytest.raises(AiError, match="맡긴 사람"):
        ai_ops.answer(conn, first.job_date, first.job_no, "10%", DAY)
    with as_("lee"):
        follow = ai_ops.answer(conn, first.job_date, first.job_no, "10%까지, 넘으면 팔아", DAY)
        with pytest.raises(AiError, match="이미 답을 달았어요"):
            ai_ops.answer(conn, first.job_date, first.job_no, "다시", DAY)
    assert (follow.kind, follow.strategy_id, follow.parent_label) == ("TRANSLATE", sid, "J0001")

    def script(system, messages, tools):
        assert [m["role"] for m in messages] == ["user", "assistant", "user"] and "[운용역 답]" in messages[2]["content"]
        return {"content": [tool("submit_translation", {"status": "draft", "spec": {
            "kind": "MAX_WEIGHT", "symbol": "069500", "cap": "10"}})]}

    assert _run(conn, ai_worker.ReplayProvider(script)).status == "DONE"
    assert so.get(conn, sid).latest.source_text == "삼성전자를 적당히 담아줘\n(답) 10%까지, 넘으면 팔아"


def test_a_missing_block_is_requested_not_invented_and_waiting_strategies_rank_it(ai):
    conn = ai
    with as_("lee"):
        t1 = so.add(conn, "A0001", "페어", DAY)
        t2 = so.add(conn, "A0001", "페어 2", DAY)
        for sid in (t1, t2):
            ai_ops.submit(conn, "TRANSLATE", "삼성전자와 우선주 괴리가 1% 넘으면 롱숏", DAY, strategy_id=sid)
    miss = {"status": "blocked", "missing_blocks": [{"block_code": "pair_spread", "block_kind": "METRIC",
                                                     "summary": "두 종목 가격 괴리율", "quote": "괴리가 1% 넘으면"}]}
    for _ in (t1, t2):
        done = _run(conn, ai_worker.ReplayProvider([{"content": [tool("submit_translation", miss)]}]))
        assert done.status == "DONE" and "K001" in done.message
    [req] = blocks.requests(conn)
    assert (req.request_id, req.block_code, req.status, req.links, req.strategies) == ("K001", "pair_spread", "OPEN", 2, 2)
    assert so.get(conn, t1).latest is None                                    # 초안을 만들지 않아요
    with as_("lee"), pytest.raises(Exception, match="AI 운영 권한"):
        blocks.set_status(conn, "K001", "REVIEW", "", DAY)
    with as_("kim"):
        with pytest.raises(blocks.BlockError, match="사유"):
            blocks.set_status(conn, "K001", "OUT_OF_SCOPE", "", DAY)
        assert blocks.set_status(conn, "K001", "NEED_DATA", "페어 테이블 필요", DAY).status == "NEED_DATA"
    with as_("lee"), pytest.raises(blocks.BlockError, match="이미 카탈로그"):
        blocks.request(conn, "price_close", "SOURCE", "", "종가", DAY)
    assert blocks.usage(conn)["price_close"] == (0, 0)


def test_the_gate_blocks_before_anything_goes_out_and_records_it(ai):
    conn = ai
    with as_("lee"):
        ai_ops.submit(conn, "ASK", "오늘 예수금은?", DAY, account_id="A0001")
    with as_("kim"):
        ai_ops.set_kill(conn, True, "점검", DAY)
    failed = _run(conn, External([]))
    assert failed.status == "FAILED" and "킬 스위치" in failed.message
    [call] = ai_ops.calls(conn)
    assert call[18] == "BLOCKED" and call[22] == {} and call[12] == 0
    with as_("kim"):
        ai_ops.set_kill(conn, False, "끝", DAY)
        ai_ops.set_company(conn, "C0001", DAY, reason="반출 막음", external_llm=False)
    with as_("lee"):
        ai_ops.submit(conn, "ASK", "오늘 예수금은?", DAY, account_id="A0001")
    assert "외부 LLM 반출" in _run(conn, External([])).message
    with as_("lee"):                                                         # 녹화 답은 밖으로 보내지 않아 돼요
        ai_ops.submit(conn, "ASK", "오늘 예수금은?", DAY, account_id="A0001")
    ok = _run(conn, ai_worker.ReplayProvider([
        {"content": [tool("account_overview", {})]},
        {"content": [text("예수금은 STP-3400에서 확인하세요.")], "stop_reason": "end_turn"}]))
    assert ok.status == "DONE" and ok.result["text"].startswith("예수금은")
    with as_("kim"):
        ai_ops.set_limit(conn, "USER", "lee", 1, None, "시범 한도", DAY)    # 막은 호출은 세지 않아요
    with as_("lee"):
        ai_ops.submit(conn, "ASK", "또", DAY, account_id="A0001")
    assert "하루 호출 한도 1회" in _run(conn, ai_worker.ReplayProvider([])).message
    assert ai_ops.used(conn, DAY, "USER", "lee") == (1, ai_ops.used(conn, DAY, "ALL", "")[1])


def test_refusal_and_runaway_loops_end_as_failures(ai):
    conn = ai
    with as_("lee"):
        ai_ops.submit(conn, "ASK", "의견", DAY, account_id="A0001")
        ai_ops.submit(conn, "ASK", "질문", DAY, account_id="A0001")
    refused = _run(conn, ai_worker.ReplayProvider([{"content": [], "stop_reason": "refusal"}]))
    assert refused.status == "FAILED" and ai_ops.calls(conn)[0][18] == "REFUSED"
    loop = _run(conn, ai_worker.ReplayProvider(lambda s, m, t: {"content": [tool("holdings", {})]}))
    assert loop.status == "FAILED" and "왕복" in loop.message and ai_ops.calls(conn)[0][9] == ai_worker.MAX_ROUNDS


def test_an_action_request_leaves_only_a_plan_and_a_person_hands_it_to_the_order_screen(ai):
    """실행 요청 (12/10 사용자: 주문·편입비 조정을 지정한 대로): AI는 주문안의 모양만 내고 주문·결재 요청은 만들지 않아요."""
    conn = ai
    requests_before = conn.execute("select count(*) from order_requests").fetchone()[0]
    with as_("nobody"), pytest.raises(Exception, match="권한"):
        ai_ops.submit(conn, "ACTION", "KODEX 200 10주 사 줘", DAY, account_id="A0001")
    with as_("lee"):
        with pytest.raises(AiError, match="계좌를 골라"):
            ai_ops.submit(conn, "ACTION", "KODEX 200 10주 사 줘", DAY)
        job = ai_ops.submit(conn, "ACTION", "KODEX 200을 총자산의 10%로 맞춰 줘", DAY, account_id="A0001",
                            strategy_id="T999")
    assert (job.kind, job.strategy_id) == ("ACTION", None)

    def script(system, messages, tools):
        assert "submit_order_plan" in {t["name"] for t in tools} and "submit_translation" not in {t["name"] for t in tools}
        assert messages[0]["content"].startswith("[실행 요청]") and "STP-1210" in system
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:   # 없는 종목·둘 다 적은 주문안은 오류로 돌아와요
            return {"content": [tool("submit_order_plan", {"status": "plan", "orders": [
                {"symbol": "999999", "side": "BUY", "qty": 10}]})]}
        if n == 1:
            assert "종목 마스터에 없는 종목이에요: 999999" in messages[-1]["content"][0]["content"]
            return {"content": [tool("submit_order_plan", {"status": "plan", "orders": [
                {"symbol": "069500", "side": "BUY", "qty": 10}], "spec": {"kind": "TARGET_WEIGHTS",
                                                                           "weights": {"069500": "10"}}}, 2)]}
        assert "하나만" in messages[-1]["content"][0]["content"]
        return {"content": [text("주문안이에요."), tool("submit_order_plan", {
            "status": "plan", "spec": {"kind": "TARGET_WEIGHTS", "weights": {"069500": "10"}},
            "summary": "KODEX 200 10%로", "note": "허용 폭 0"}, 3)]}

    done = _run(conn, ai_worker.ReplayProvider(script))
    assert done.status == "DONE" and done.message == "주문안: KODEX 200 10%로"
    assert done.result["plan"]["spec"]["band_pp"] == "0" and done.result["text"] == "주문안이에요."
    assert conn.execute("select count(*) from order_requests").fetchone()[0] == requests_before   # 주문은 사람이
    [call] = ai_ops.calls(conn)
    assert call[7] == "action_v2" and call[10] == ["submit_order_plan"]
    with as_("park"):                                                         # 끝난 실행 요청도 검토를 남겨요
        assert ai_ops.review(conn, done.job_date, done.job_no, "ADOPT", "1210으로 넘김", DAY).verdict == "ADOPT"
    with as_("lee"):
        for prompt in ("좀 줄여 줘", "공매도로 KODEX 200 100주", "그냥 끝"):
            ai_ops.submit(conn, "ACTION", prompt, DAY, account_id="A0001")
    asked = _run(conn, ai_worker.ReplayProvider([{"content": [tool("submit_order_plan", {
        "status": "questions", "questions": ["어느 종목을 몇 %까지 줄일까요?"]})]}]))
    assert asked.status == "QUESTION" and asked.result["questions"] == ["어느 종목을 몇 %까지 줄일까요?"]
    with as_("lee"):
        follow = ai_ops.answer(conn, asked.job_date, asked.job_no, "삼성전자 5%까지", DAY)
    assert (follow.kind, follow.account_id) == ("ACTION", "A0001")
    blocked = _run(conn, ai_worker.ReplayProvider([
        {"content": [tool("submit_order_plan", {"status": "blocked"})]},          # 까닭 없이는 안 받아요
        {"content": [tool("submit_order_plan", {"status": "blocked", "reason": "공매도는 할 수 없어요. 보유분 매도는 STP-1210에서"}, 2)]}]))
    assert blocked.status == "DONE" and blocked.message.startswith("주문안으로 옮기지 못했어요: 공매도")
    silent = _run(conn, ai_worker.ReplayProvider([{"content": [text("알겠어요")]}]))
    assert silent.status == "FAILED" and "submit_order_plan" in silent.message


def test_a_table_for_excel_is_copied_from_a_tool_result_never_typed_by_the_model(ai):
    """엑셀 자료 (12/10 사용자): attach_table은 이미 부른 도구의 결과 표에서 열만 골라요. 행은 시스템이 그대로 붙여요."""
    conn = ai
    with as_("lee"):
        ai_ops.submit(conn, "ASK", "보유를 엑셀로", DAY, account_id="A0001")
    cols = [{"key": "symbol", "label": "종목코드"}, {"key": "qty", "label": "수량"}]
    steps = [
        {"content": [tool("attach_table", {"title": "보유", "tool": "holdings", "columns": cols})]},     # 아직 안 부름
        {"content": [tool("ledger_events", {"limit": 1}, 2)]},
        {"content": [tool("attach_table", {"title": "원장", "tool": "ledger_events",                  # 1행에서 잘림
                                           "columns": [{"key": "seq", "label": "순번"}]}, 3)]},
        {"content": [tool("holdings", {}, 4)]},
        {"content": [tool("attach_table", {"title": "보유", "tool": "holdings",
                                           "columns": [{"key": "nope", "label": "x"}]}, 5)]},
        {"content": [tool("attach_table", {"title": "보유", "tool": "holdings",                        # 코드는 %가 안 돼요
                                           "columns": [{"key": "symbol", "label": "코드", "as": "percent"}]}, 6)]},
        {"content": [tool("attach_table", {"title": "보유", "tool": "holdings", "columns": cols,
                                           "note": "기준일 종가"}, 7)]},
        {"content": [text("붙였어요")]},
    ]
    done = _run(conn, External(steps))
    assert done.status == "DONE" and done.result["text"] == "붙였어요"
    [call] = ai_ops.calls(conn, job=(done.job_date, done.job_no))
    errors = [t["text"] for t in call[-1]["turns"] if t.get("error")]
    assert len(errors) == 4, errors
    assert ["아직 부르지 않은" in errors[0], "잘렸어요" in errors[1], "nope" in errors[2], "text만" in errors[3]] == [True] * 4
    (t,) = done.result["tables"]
    held = ReadTools(URL, CAL, FEES, today=lambda: DAY, account_id="A0001").holdings()["results"][0]["data"]["main"]
    assert t["title"] == "보유" and t["note"] == "기준일 종가" and t["screen"] == "STP-1100"
    assert t["rows"] == [[r["symbol"], r["qty"]] for r in held["rows"]] and t["rows"]
    assert [c["number"] for c in t["columns"]] == [False, True]                  # 엑셀에서 수량은 숫자, 종목코드는 글자


def test_jobs_cancel_only_while_waiting_and_answers_are_reviewed(ai):
    conn = ai
    with as_("lee"):
        j1 = ai_ops.submit(conn, "ASK", "보유 점검", DAY, account_id="A0001")
        j2 = ai_ops.submit(conn, "ASK", "취소할 질문", DAY, account_id="A0001")
        with pytest.raises(AiError, match="계좌를 골라"):
            ai_ops.submit(conn, "ASK", "계좌 없음", DAY)
        with pytest.raises(Exception, match="AI 운영 권한이 없어요"):
            ai_ops.submit(conn, "CHECK", "claude-sonnet-5-5", DAY)
        assert ai_ops.cancel(conn, j2.job_date, j2.job_no, DAY).status == "CANCELED"
    with as_("nobody"), pytest.raises(Exception, match="권한"):
        ai_ops.submit(conn, "ASK", "x", DAY, account_id="A0001")
    done = _run(conn, ai_worker.ReplayProvider([{"content": [text("의견 1. 현금 비중 유지 / 근거 STP-1100")]}]))
    assert done.job_no == j1.job_no and done.status == "DONE"
    with as_("lee"):
        with pytest.raises(AiError, match="취소하지 않아요"):
            ai_ops.cancel(conn, j1.job_date, j1.job_no, DAY)
        with pytest.raises(AiError, match="기각 사유"):
            ai_ops.review(conn, j1.job_date, j1.job_no, "DISMISS", "", DAY)
    with as_("park"):
        assert ai_ops.review(conn, j1.job_date, j1.job_no, "ADOPT", "다음 주 반영", DAY).verdict == "ADOPT"
    assert ai_ops.claim(conn, "w1") is None                                     # 취소한 작업은 집지 않아요
    for sql in ("insert into ai_job_events (job_date, job_no, status, acted_by) values (%s, %s, 'DONE', 'w')",
                "insert into ai_job_events (job_date, job_no, status, acted_by) values (%s, %s, 'RUNNING', 'w')"):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(sql, (j2.job_date, j2.job_no))


def test_the_translation_model_changes_only_after_a_regression_check(ai):
    conn = ai
    _approved(conn)                                                             # 운용 중인 T001 v1 (cap 20)
    with as_("kim"):
        with pytest.raises(AiError, match="회귀 시험을 먼저"):
            ai_ops.set_model(conn, "TRANSLATE", "claude-sonnet-5-5", "high", 16000, "비용", DAY)
        ai_ops.submit(conn, "CHECK", "claude-sonnet-5-5", DAY)
    spec = so.get(conn, "T001").active.spec
    check = _run(conn, ai_worker.ReplayProvider([{"content": [tool("submit_translation", {"status": "draft",
                                                                                          "spec": spec})]}]))
    assert check.status == "DONE" and check.result["same"] == 1 and check.result["different"] == []
    assert ai_ops.calls(conn)[0][6] == "claude-sonnet-5-5"
    with as_("kim"):
        m = ai_ops.set_model(conn, "TRANSLATE", "claude-sonnet-5-5", "high", 16000, "비용", DAY)
        assert (m.model, m.set_by) == ("claude-sonnet-5-5", "kim")
        with pytest.raises(AiError, match="같아요"):
            ai_ops.set_model(conn, "TRANSLATE", "claude-sonnet-5-5", "high", 16000, "다시", DAY)
        with pytest.raises(AiError, match="고를 수 있는 모델"):
            ai_ops.set_model(conn, "ASK", "gpt-x", "high", 16000, "x", DAY)
    assert so.get(conn, "T001").active.spec == spec                             # 승인된 명세는 그대로


def test_a_mandate_needs_another_approver_and_sends_its_signal_through_approval(ai, broker):  # noqa: F811
    conn = ai
    daily_close(books(conn), broker, DAY)
    sid = _approved(conn)                                                       # lee가 쓰고 park이 승인
    with as_("lee"):
        with pytest.raises(mandates.MandateError, match="위임을 허용하지 않아요"):
            mandates.request(conn, sid, DAY, daily_value=50_000_000, daily_orders=1, valid_from=DAY,
                             valid_to=DAY + dt.timedelta(days=30))
    with as_("kim"):
        ai_ops.set_company(conn, "C0001", DAY, reason="위임 시범", mandates_allowed=True)
    with as_("lee"):
        with pytest.raises(mandates.MandateError, match="366일"):
            mandates.request(conn, sid, DAY, daily_value=1, daily_orders=1, valid_from=DAY,
                             valid_to=DAY + dt.timedelta(days=400))
        m = mandates.request(conn, sid, DAY, daily_value=50_000_000, daily_orders=1, valid_from=DAY,
                             valid_to=DAY + dt.timedelta(days=30), note="시범")
        assert (m.mandate_id, m.status, m.version) == ("M001", "REQUESTED", 1)
        with pytest.raises(mandates.MandateError, match="요청한 사람"):
            mandates.approve(conn, "M001", DAY)
    with as_("kim"), pytest.raises(mandates.MandateError, match="1건 승인 한도"):  # 내 한도보다 큰 위임은 못 함
        mandates.approve(conn, "M001", DAY)
    with as_("park"):
        assert mandates.approve(conn, "M001", DAY).status == "ACTIVE"
    with pytest.raises(psycopg.errors.CheckViolation):                         # DB도 차례를 지켜요
        conn.execute("insert into strategy_mandate_events (mandate_id, action, acted_by) values ('M001', 'APPROVE', 'kim')")
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    [res] = mandates.run(b, pf, DAY, CAL, NOW)
    assert res.outcome == "승인" and "park 이름으로" in res.message
    [req] = so.orders(conn, strategy_id=sid)
    assert req[6] == "APPROVED"
    [row] = mandates.orders(conn, DAY)
    assert row[2] == "M001" and row[5] == "park" and row[8] is None
    [again] = mandates.run(b, pf, DAY, CAL, NOW)                               # 같은 신호일은 한 번
    assert again.outcome == "건너뜀"
    later = DAY + dt.timedelta(days=4)
    assert mandates.get(conn, "M001", later).unconfirmed == 1
    with as_("lee"), pytest.raises(Exception, match="주문 승인 권한"):
        mandates.confirm(conn, row[0], row[1], "확인", later)
    with as_("kim"):
        mandates.confirm(conn, row[0], row[1], "체결 확인", later)
        with pytest.raises(mandates.MandateError, match="이미"):
            mandates.confirm(conn, row[0], row[1], "또", later)
    assert mandates.get(conn, "M001", later).unconfirmed == 0
    with as_("kim"):
        ai_ops.set_kill(conn, True, "점검", later)
    assert mandates.get(conn, "M001", later).status == "SUSPENDED"
    with as_("park"):
        assert mandates.revoke(conn, "M001", "시범 끝", later).status == "REVOKED"
    assert mandates.get(conn, "M001", DAY + dt.timedelta(days=60)).status == "REVOKED"
    assert [h[0] for h in mandates.history(conn, "M001")] == ["REVOKE", "APPROVE"]


def test_the_lab_runs_a_version_on_ledger_closes_and_keeps_the_result(ai, broker):  # noqa: F811
    conn = ai
    daily_close(books(conn), broker, DAY)
    sid = _approved(conn)
    with as_("nobody"), pytest.raises(strategy_lab.LabError, match="권한"):
        strategy_lab.run(conn, sid, DAY, date_from=DAY, date_to=DAY, capital=100_000_000)
    with as_("lee"):
        with pytest.raises(strategy_lab.LabError, match="종가가 원장에 없어요"):
            strategy_lab.run(conn, sid, DAY, date_from=DAY - dt.timedelta(days=30), date_to=DAY - dt.timedelta(days=20),
                             capital=100_000_000)
        rid = strategy_lab.run(conn, sid, DAY, date_from=DAY - dt.timedelta(days=5), date_to=DAY, capital=100_000_000)
    run = strategy_lab.get(conn, rid)
    assert rid == "L0001" and run[1:4] == (sid, so.get(conn, sid).name, 1) and run[7]["days"] == 1
    assert run[8] == so.get(conn, sid).active.spec_hash


def test_ai_mandate_block_and_lab_commands(ai, broker, capsys, tmp_path):  # noqa: F811
    import getpass
    import json

    from ministp import __main__ as cli
    from ministp import approval
    conn = ai
    daily_close(books(conn), broker, DAY)
    me = getpass.getuser()
    with as_("kim"):
        approval.add_user(conn, me, "운영자", DAY)
        for right in ("ORDER_WRITE", "ORDER_APPROVE"):
            approval.grant(conn, me, right, DAY)
    kw = dict(environ={"MINISTP_DATABASE_URL": URL}, now=lambda: NOW)
    sid = _approved(conn)                                                       # lee가 쓰고 park이 승인
    assert cli.run(["ai", "submit", "ASK", "오늘 보유는?"], **kw) == 0
    assert "20261120-J0001 질문을 맡겼어요" in capsys.readouterr().out
    assert cli.run(["ai", "submit", "TRANSLATE", "삼성전자 10%"], **kw) == 1     # 전략 ID가 있어야 해요
    assert conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone() == (
        "AI_REQUEST", "REFUSED")
    replay = tmp_path / "replay.json"
    replay.write_text(json.dumps([{"content": [{"type": "text", "text": "069500 1주를 보유해요 (STP-1100)."}]}]),
                      encoding="utf-8")
    capsys.readouterr()
    assert cli.run(["ai", "worker", "--once", "--replay", str(replay)], **kw) == 0
    out = capsys.readouterr().out
    assert "녹화 답" in out and "J0001 질문: 완료" in out and "처리한 작업 1건" in out
    assert cli.run(["ai", "show", "J0001"], **kw) == 0
    assert "069500 1주를 보유해요" in capsys.readouterr().out
    assert cli.run(["ai", "jobs"], **kw) == 0 and cli.run(["ai", "calls"], **kw) == 0
    assert "J0001" in capsys.readouterr().out
    assert cli.run(["ai", "status"], **kw) == 0
    out = capsys.readouterr().out
    assert "킬 스위치: 꺼짐" in out and "C0001 AI Y" in out and "ANTHROPIC_API_KEY" in out
    assert cli.run(["ai", "kill", "on", "--reason", "점검"], **kw) == 1             # 권한 관리가 아니에요
    assert cli.run(["block", "list"], **kw) == 0
    assert "price_close" in capsys.readouterr().out
    assert cli.run(["strategy", "lab", sid, "--from", "2026-11-01", "--to", "2026-11-20"], **kw) == 0
    assert "실험 L0001: 1일" in capsys.readouterr().out
    with as_("kim"):
        ai_ops.set_company(conn, "C0001", DAY, reason="위임 시범", mandates_allowed=True)
    with as_("lee"):
        mandates.request(conn, sid, DAY, daily_value=50_000_000, daily_orders=1, valid_from=DAY,
                         valid_to=DAY + dt.timedelta(days=30))
    assert cli.run(["mandate", "approve", "M001"], **kw) == 0
    assert "M001: 위임 중." in capsys.readouterr().out
    assert cli.run(["mandate", "run"], **kw) == 0
    assert "M001 T001: 승인" in capsys.readouterr().out
    assert cli.run(["mandate", "list"], **kw) == 0
    assert "사후 확인 대기: 20261123-1" in capsys.readouterr().out
    assert cli.run(["mandate", "confirm", "20261123-1", "--note", "확인"], **kw) == 0
    assert cli.run(["mandate", "revoke", "M001", "--reason", "시범 끝"], **kw) == 0
    assert "M001: 해제 (시범 끝)." in capsys.readouterr().out


def test_a_quick_question_answers_with_screens_to_open_and_a_heavy_one_goes_to_the_work_box(ai):
    """간편 AI (R-165, 12/11 사용자): 짧게 답하고 처리할 화면을 열어 줘요. 무거운 질문은 질문(ASK)으로 AI 작업함에."""
    from ministp import quick_ai
    conn = ai
    assert quick_ai.heavy_reason("결재 대기가 몇 건이야?") == ""
    assert quick_ai.heavy_reason("지난 3개월 매매를 엑셀로 줘") == "엑셀·파일을 만드는 일"
    assert quick_ai.heavy_reason("전체 종목 손익을 비교 분석해 줘") == "분석·검토 의견"
    with as_("lee"):
        with pytest.raises(AiError, match="물어볼 것"):
            quick_ai.ask(conn, "  ", DAY, account_id="A0001")
        with pytest.raises(AiError, match="1,000자까지"):
            quick_ai.ask(conn, "가" * 1001, DAY, account_id="A0001")
        heavy = quick_ai.ask(conn, "올해 월별 손익을 표로 정리해 줘", DAY, account_id="A0001", screen_id="STP-3100")
        short = quick_ai.ask(conn, "올해 월별 손익을 표로 정리해 줘", DAY, account_id="A0001", screen_id="STP-3100",
                             short=True)
        quick = quick_ai.ask(conn, "결재 기다리는 주문이 있어?", DAY, account_id="A0001", screen_id="STP-5100",
                             context="[자산 탭] 전체\n[조회조건] 매매일=2026-11-20")
    assert (heavy.job.kind, heavy.heavy) == ("ASK", "문서로 정리하는 일") and (short.job.kind, short.heavy) == ("QUICK", "")
    assert quick.job.kind == "QUICK" and quick.job.screen_id == "STP-5100"
    assert quick.job.prompt == "결재 기다리는 주문이 있어?\n\n[지금 화면] STP-5100\n[자산 탭] 전체\n[조회조건] 매매일=2026-11-20"
    with as_("nobody"), pytest.raises(Exception, match="권한"):          # 계좌 권한은 질문과 같아요
        quick_ai.ask(conn, "예수금은?", DAY, account_id="A0001")
    for j in (heavy, short):                                              # 앞의 둘은 거둬요
        with as_("lee"):
            ai_ops.cancel(conn, j.job.job_date, j.job.job_no, DAY)

    def script(system, messages, tools):
        names = {t["name"] for t in tools}
        assert "open_screen" in names and "attach_table" not in names and "submit_order_plan" not in names
        assert "간편 AI" in system and messages[0]["content"].startswith("[간편 질문]")
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:   # 없는 화면, 없는 조건, 없는 자산 탭은 오류로 돌아와요
            return {"content": [tool("order_blotter", {}), tool("open_screen", {"screen": "STP-0000", "label": "x"}, 2),
                                tool("open_screen", {"screen": "STP-5100", "label": "결재", "params": {"nope": "1"}}, 3),
                                tool("open_screen", {"screen": "STP-5100", "label": "결재", "params": {"asset": "7"}}, 4)]}
        errors = [b for b in messages[-1]["content"] if b.get("is_error")]
        if n == 1:
            assert len(errors) == 3 and "없는 화면" in str(errors[0]) and "없는 조회조건" in str(errors[1])
            return {"content": [tool("open_screen", {"screen": "stp-5100", "label": "결재 대기 보기",
                                                     "params": {"asset": "1"}}, 5),
                                tool("open_screen", {"screen": "STP-5100", "label": "또", "params": {"asset": "1"}}, 6)]}
        assert len(errors) == 1 and "이미 붙였어요" in str(errors[0])
        return {"content": [text("결재를 기다리는 주식 주문은 STP-5100에서 바로 볼 수 있어요.")], "stop_reason": "end_turn"}

    done = _run(conn, ai_worker.ReplayProvider(script))
    assert done.kind == "QUICK" and done.status == "DONE", done.message
    assert done.result["links"] == [{"screen": "STP-5100", "title": "주문 결재", "label": "결재 대기 보기",
                                     "params": {"asset": "1"}}]
    assert done.result["text"].startswith("결재를 기다리는")
    assert ai_ops.calls(conn)[0][7] == "quick_v1"
