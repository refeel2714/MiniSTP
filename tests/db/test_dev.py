"""개발 요청 (R-154, ERD v2.47): 현업 요청 → IT 확인 → AI 해석 → 설계·개발 → 테스트 → 운영 배포, 증적과 업무 분리."""
import datetime as dt

import pytest

from db.test_ops import URL, conn  # noqa: F401
from ministp import ai_ops, ai_worker, approval, audit, dev
from ministp.dev import DevError
from ministp.dev_tools import SourceTools, allowed

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

DAY = dt.date(2026, 12, 12)
BODY = ("법인세법 제18조의2에 따라 지분율 구간별로 배당금의 30%·80%·100%를 익금에 넣지 않아요. 지금은 4030 한 계정이라 "
        "연말에 엑셀로 나눠요. 배당 인식 때 지분율 구간에 맞는 세목(4031~4033)으로 분개되게 해 주세요.")


def as_(user):
    return audit.acting_as("CLI", user)


@pytest.fixture
def team(conn):  # noqa: F811
    """kim 권한 관리, lee 현업(개발 요청), it1·it2 IT(개발 담당), boss 배포 승인."""
    with as_("kim"):
        approval.add_user(conn, "kim", "김", DAY)
        approval.grant(conn, "kim", "RIGHTS_ADMIN", DAY)
        for u, n, rights in (("lee", "이", ["DEV_REQUEST"]), ("it1", "아이티1", ["DEV_IT"]),
                             ("it2", "아이티2", ["DEV_IT"]), ("boss", "보스", ["DEV_RELEASE"])):
            approval.add_user(conn, u, n, DAY)
            for r in rights:
                approval.grant(conn, u, r, DAY)
        with pytest.raises(approval.ApprovalError, match="계좌 없이"):
            approval.grant(conn, "lee", "DEV_IT", DAY, account_id="A0001")
    return conn


def tool(name, args, i=1):
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": args}


DRAFT = {"status": "draft", "summary": "배당 인식 분개를 지분율 구간별 세목으로 나눠 달라는 요청이에요.",
         "facts": [{"text": "사용자 모형 조건은 자산 유형·시장뿐이에요", "ref": "src/ministp/journal_master.py:89-90"},
                   {"text": "세목 계정은 출력에만 쓰여요", "ref": "R-153"},
                   {"text": "분개 모형 화면", "ref": "STP-4500"}],
         "options": [{"title": "출력층 확장", "approach": "모형 조건에 지분율 구간을 더해요", "ledger_change": False,
                      "schema_change": True, "size": "M", "recommended": True},
                     {"title": "원장이 세목으로 분개", "approach": "엔진이 DB 모형을 읽어요", "ledger_change": True,
                      "schema_change": True, "size": "L", "risks": "verify·시산표 영향", "recommended": False}],
         "impact": {"tables": ["journal_template_versions"], "screens": ["STP-4500"], "rules": ["R-153"]},
         "questions": ["지분율은 법인 자기 보유 기준인가요?"]}


def _work(conn, provider, worker="w1"):
    job = ai_ops.claim(conn, worker)
    assert job is not None and job.kind == "DEV"
    return ai_worker.run_job(conn, job, provider, worker_id=worker, today=DAY, environ={},
                             source_tools=SourceTools.open(conn, {}))


def _accepted(conn, category="LEDGER"):
    with as_("lee"):
        r = dev.add(conn, "수입배당금 익금불산입 구분", category, BODY, DAY, related="4030 4031 JT-6101 STP-4500",
                    due_date=dt.date(2027, 1, 1))
    with as_("it1"):
        dev.accept(conn, r.label, DAY, message="우선순위 보통")
    return dev.get(conn, r.no)


def test_the_six_steps_from_a_request_to_production(team):
    conn = team
    r = _accepted(conn)
    assert (r.label, r.status, r.stage, r.assignee, r.related) == ("DR-0001", "ACCEPTED", 2, "it1",
                                                                    ["4030", "4031", "JT-6101", "STP-4500"])
    with as_("it1"):
        r = dev.request_ai(conn, "DR-0001", DAY, note="원장 영향 위주로 봐 주세요")
    assert (r.status, r.job_no) == ("AI_REQUESTED", 1)
    job = ai_ops.get_job(conn, r.job_date, r.job_no)
    assert (job.kind, job.account_id, job.screen_id, job.requested_by) == ("DEV", None, "STP-9510", "it1")

    def script(system, messages, tools):
        names = {t["name"] for t in tools}
        assert {"source_search", "source_read", "spec_rule", "submit_interpretation"} <= names
        assert "holdings" not in names                              # 거래 원장은 읽지 않아요
        first = messages[0]["content"]
        assert "[개발 요청 DR-0001 · 요청서 1판]" in first and "원장 영향 위주로" in first and "코드를 고치지 않고" in system
        step = sum(1 for m in messages if m["role"] == "assistant")
        if step == 0:
            return {"content": [tool("source_search", {"pattern": "def matches", "path": "src/ministp/journal_master.py"})]}
        if step == 1:
            return {"content": [tool("source_read", {"file": "src/ministp/journal_master.py", "start": 85, "lines": 10})]}
        if step == 2:   # 없는 줄을 근거로 대면 고치라고 돌려받아요
            bad = dict(DRAFT, facts=[{"text": "x", "ref": "src/ministp/journal_master.py:99999"}])
            return {"content": [tool("submit_interpretation", bad)]}
        assert "근거를 확인해 주세요" in str(messages[-1]["content"])
        return {"content": [tool("submit_interpretation", DRAFT)]}

    done = _work(conn, ai_worker.ReplayProvider(script))
    assert done.status == "DONE" and "추천 '출력층 확장'" in done.message
    r = dev.get(conn, 1)
    assert (r.status, r.interpretations) == ("AI_DONE", 1)
    [it] = dev.interpretations(conn, 1)
    assert (it.version, it.text_version, it.status, it.job_no) == (1, 1, "DRAFT", 1)
    assert "## 2. 지금 시스템이 하는 것 (근거)" in it.body and "`src/ministp/journal_master.py:89-90`" in it.body
    assert "### 대안 1. 출력층 확장" in it.body and "추천 · 원장 로직 변경 없음 · 스키마 변경" in it.body
    assert it.result["options"][0]["recommended"] and it.source_commit is not None and it.erd_version

    # ④ 설계: 원장·회계 로직 요청은 회의록이 먼저 (DB도 막아요)
    with as_("it1"):
        with pytest.raises(DevError, match="회의록 증적이 먼저"):
            dev.design(conn, 1, "A안 채택", DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="meeting minutes"):
        conn.execute("insert into dev_request_events (request_no, status, acted_by) values (1, 'DESIGNED', 'it1')")
    with as_("it1"):
        dev.add_evidence(conn, 1, "MEETING", DAY, title="12/9 재무·세무·IT", body="자기 보유 기준, A안 채택")
        r = dev.design(conn, 1, "해석서 1판 A안, 명세 화면 번호 3410", DAY)
        assert r.status == "DESIGNED"
        [design] = [x for x in dev.records(conn, 1) if x[1] == "DESIGN"]
        assert (design[2], design[3]) == (1, 1)                          # 해석서 1판 추천 대안
        r = dev.develop(conn, 1, DAY, pr_no=205, branch="claude/dividend-bands")
        dev.add_pr(conn, 1, DAY, pr_no=205, commit="a41c0e2")
        r = dev.request_test(conn, 1, DAY, message="시나리오 4개")
    assert (r.status, r.tester, r.developer) == ("TEST_REQUESTED", "lee", "it1")
    # ⑤ 테스트: 검수자만 (DB도)
    with as_("it1"), pytest.raises(DevError, match="검수자 lee만"):
        dev.test_result(conn, 1, True, "", DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="only the tester"):
        conn.execute("insert into dev_request_events (request_no, status, acted_by) values (1, 'TESTED', 'it1')")
    with as_("lee"):
        assert dev.test_result(conn, 1, True, "4/4 통과", DAY).status == "TESTED"
    # ⑥ 배포 승인: 배포 승인권자만, 개발한 사람은 안 돼요
    with as_("it1"), pytest.raises(DevError, match="배포 승인 권한이 없어요"):
        dev.approve_release(conn, 1, DAY)
    with as_("boss"):
        r = dev.approve_release(conn, 1, DAY, message="12/19 운영 적용")
        assert r.status == "RELEASE_APPROVED"
        with pytest.raises(DevError, match="verify 문제 2건"):
            dev.deploy(conn, 1, DAY, commit="a41c0e2", migrations=["0047"], verify={"ok": False, "bad": 2})
        r = dev.deploy(conn, 1, DAY, commit="a41c0e2", migrations=["0047_dev_requests"], spec_version="1.112",
                       erd_version="2.47", verify={"ok": True, "checks": 18})
    assert r.status == "DEPLOYED"
    with as_("lee"):
        r = dev.close(conn, 1, DAY, message="운영에서 확인")
    assert (r.status, r.ended, r.stage) == ("CLOSED", True, 6)
    assert [e[1] for e in dev.events(conn, 1)] == [
        "SUBMITTED", "ACCEPTED", "AI_REQUESTED", "AI_DONE", "DESIGNED", "DEVELOPING", "TEST_REQUESTED", "TESTED",
        "RELEASE_APPROVED", "DEPLOYED", "CLOSED"]
    assert [x[1] for x in dev.records(conn, 1)] == ["DESIGN", "PR", "PR", "TEST", "DEPLOY"]
    deployed = dev.records(conn, 1)[-1]
    assert (deployed[7], deployed[8], deployed[11]) == ("a41c0e2", ["0047_dev_requests"], {"ok": True, "checks": 18})
    actions = [a for (a,) in conn.execute("select action from audit_log where target = 'DR-0001' order by id")]
    assert actions[0] == "DEV_REQUEST" and "DEV_DEPLOY" in actions and actions.count("DEV_EVIDENCE") == 3
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute("update dev_request_events set status = 'SUBMITTED'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute("delete from dev_evidence")


def test_the_request_is_locked_once_it_accepts_and_a_return_brings_it_back(team):
    conn = team
    with as_("lee"):
        r = dev.add(conn, "ERP 전표 부서코드 열", "INTERFACE", "ERP 전표에 부서코드 열을 넣어 주세요", DAY)
        r = dev.edit(conn, r.no, "ERP 전표 부서코드 열", "INTERFACE", "ERP 전표 CSV에 부서코드 열을 넣어 주세요", DAY)
        assert (r.version, r.status) == (2, "SUBMITTED")
        with pytest.raises(DevError, match="바뀐 것이 없어요"):
            dev.edit(conn, r.no, r.title, r.category, r.body, DAY)
    with as_("it1"):
        with pytest.raises(DevError, match="쓴 사람"):
            dev.edit(conn, r.no, "다른 제목", "INTERFACE", "x", DAY)
        with pytest.raises(DevError, match="사유를 넣어"):
            dev.ret(conn, r.no, " ", DAY)
        dev.ret(conn, r.no, "회사 부서코드 표를 붙여 주세요", DAY)
    with as_("lee"):
        r = dev.edit(conn, "DR-0001", "ERP 전표 부서코드 열", "INTERFACE", "부서코드 표 첨부. 열 이름은 DEPT", DAY)
    assert (r.version, r.status) == (3, "SUBMITTED")             # 보완 요청에 고치면 다시 요청
    with as_("it2"):
        dev.accept(conn, r.no, DAY)
    with as_("lee"):
        with pytest.raises(DevError, match="요청서는 잠겨요"):
            dev.edit(conn, r.no, "x", "INTERFACE", "y", DAY)
        with pytest.raises(DevError, match="개발 담당 권한이 없어요"):    # 접수 뒤엔 요청자가 혼자 거두지 않아요
            dev.cancel(conn, r.no, "필요 없어짐", DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="locked"):
        conn.execute("insert into dev_request_texts (request_no, version, title, category, body, written_by)"
                     " values (1, 4, 't', 'OTHER', 'b', 'lee')")
    with pytest.raises(psycopg.errors.CheckViolation, match="cannot go from ACCEPTED to TESTED"):
        conn.execute("insert into dev_request_events (request_no, status, acted_by) values (1, 'TESTED', 'lee')")
    with as_("it2"):
        r = dev.skip_ai(conn, r.no, "단순 열 추가라 해석 없이", DAY)
        assert r.status == "AI_SKIPPED"
        r = dev.design(conn, r.no, "erp.py 열 추가, 매핑 YAML에 dept", DAY)       # 외부 연동은 회의록 없이도
    [d] = [x for x in dev.records(conn, 1) if x[1] == "DESIGN"]
    assert (r.status, d[2], d[3]) == ("DESIGNED", None, None)
    with as_("lee"), pytest.raises(DevError, match="개발 요청 권한이 없어요|개발 담당 권한"):
        dev.request_test(conn, r.no, DAY)


def test_only_the_requester_submits_and_rights_come_from_the_rights_screen(team):
    conn = team
    with as_("it1"), pytest.raises(DevError, match="개발 요청 권한이 없어요"):
        dev.add(conn, "x", "OTHER", "y", DAY)
    with as_("lee"):
        with pytest.raises(DevError, match="구분은"):
            dev.add(conn, "x", "NOPE", "y", DAY)
        with pytest.raises(DevError, match="요청 내용"):
            dev.add(conn, "x", "OTHER", " ", DAY)
        r = dev.add(conn, "x", "OTHER", "y", DAY)
        with pytest.raises(DevError, match="개발 담당 권한이 없어요"):
            dev.accept(conn, r.no, DAY)
    with as_("it1"), pytest.raises(DevError, match="담당 lee에게 개발 담당 권한이 없어요"):
        dev.accept(conn, r.no, DAY, assignee="lee")
    with pytest.raises(psycopg.errors.CheckViolation, match="only the requester"):
        conn.execute("insert into dev_request_events (request_no, status, message, acted_by) values"
                     " (1, 'RETURNED', '보완', 'it1'), (1, 'SUBMITTED', '', 'it1')")
    with as_("kim"):     # 권한 관리자는 셋 다
        assert dev.rights(conn, "kim", DAY) == set(dev.RIGHTS)
        assert dev.accept(conn, r.no, DAY).assignee == "kim"
    with as_("lee"):
        r = dev.add(conn, "z", "OTHER", "w", DAY)
        assert dev.cancel(conn, r.no, "중복", DAY).status == "CANCELED"        # 접수 전엔 요청자가 거둬요
        with pytest.raises(DevError, match="취소된 요청"):
            dev.cancel(conn, r.no, "또", DAY)
    assert [x.label for x in dev.requests(conn, day_from=DAY, day_to=DAY)] == ["DR-0002", "DR-0001"]
    assert [x.label for x in dev.requests(conn, day_from=DAY + dt.timedelta(days=1), day_to=DAY + dt.timedelta(days=1),
                                          with_open=True)] == ["DR-0001"]
    assert [x.label for x in dev.requests(conn, stage=2)] == ["DR-0001"]


def test_without_users_anyone_may_act_but_the_developer_approval_is_marked(conn):  # noqa: F811
    with as_("me"):
        r = dev.add(conn, "화면 개선", "SCREEN", "칸 너비", DAY)
        dev.accept(conn, r.no, DAY)
        dev.skip_ai(conn, r.no, "작은 일", DAY)
        dev.design(conn, r.no, "열 너비", DAY)
        dev.develop(conn, r.no, DAY, branch="x")
        dev.request_test(conn, r.no, DAY)
        dev.test_result(conn, r.no, False, "아직 잘려요", DAY)
        dev.develop(conn, r.no, DAY)
        dev.request_test(conn, r.no, DAY)
        dev.test_result(conn, r.no, True, "", DAY)
        r = dev.approve_release(conn, r.no, DAY)
    last = dev.events(conn, r.no)[-1]
    assert (last[1], last[8], "개발자가 승인" in last[2]) == ("RELEASE_APPROVED", True, True)


def test_the_developer_cannot_approve_while_someone_else_can(team):
    conn = team
    r = _accepted(conn, "SCREEN")
    with as_("kim"):
        approval.grant(conn, "it1", "DEV_RELEASE", DAY)
    with as_("it1"):
        dev.skip_ai(conn, r.no, "작은 일", DAY)
        dev.design(conn, r.no, "설계", DAY)
        dev.develop(conn, r.no, DAY)
        dev.request_test(conn, r.no, DAY, tester="it2")
    with as_("it2"):
        dev.test_result(conn, r.no, True, "", DAY)
    with as_("it1"), pytest.raises(DevError, match=r"다른 배포 승인권자\(boss, kim\)"):
        dev.approve_release(conn, r.no, DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="developer it1 cannot approve"):
        conn.execute("insert into dev_request_events (request_no, status, acted_by) values (1, 'RELEASE_APPROVED', 'it1')")


def test_ai_interpretation_controls_questions_and_cancel(team):
    conn = team
    r = _accepted(conn, "POLICY")
    with as_("it1"):
        with pytest.raises(ai_ops.AiError, match="STP-9510"):
            ai_ops.submit(conn, "DEV", "아무거나", DAY)
        dev.request_ai(conn, r.no, DAY)
        with pytest.raises(DevError, match="AI 해석 중이라 AI 해석을 맡기지 않아요"):
            dev.request_ai(conn, r.no, DAY)
        job = dev.get(conn, r.no)
        ai_ops.cancel(conn, job.job_date, job.job_no, DAY)              # 대기 중에 거두면 해석 실패로
    r = dev.get(conn, r.no)
    assert (r.status, dev.events(conn, r.no)[-1][2]) == ("AI_FAILED", "AI 작업을 거둠 (맡긴 사람이 거둠)")

    # 소스 반출이 꺼져 있으면 외부 LLM으로 보내지 않아요
    class External(ai_worker.ReplayProvider):
        external = True
    with as_("it1"):
        dev.request_ai(conn, r.no, DAY)
    blocked = _work(conn, External([]))
    assert blocked.status == "FAILED" and "소스 반출" in blocked.message and dev.get(conn, r.no).status == "AI_FAILED"
    with as_("it1"), pytest.raises(Exception, match="권한 관리 권한이 없어요"):
        ai_ops.set_source_export(conn, True, "시범", DAY)
    with as_("kim"):
        assert ai_ops.set_source_export(conn, True, "개발 해석 시범", DAY).allowed

    # 질문만 낸 해석서 → AI 질문, IT가 답을 넣어 다시 맡기면 앞 질문을 이어 읽어요
    with as_("it1"):
        dev.request_ai(conn, r.no, DAY)
    asked = _work(conn, External([{"content": [tool("submit_interpretation", {
        "status": "questions", "summary": "세목별 분개 요청", "questions": ["지분율 기준은 무엇인가요?"]})]}]))
    assert asked.status == "QUESTION" and dev.get(conn, r.no).status == "AI_QUESTION"
    with as_("it1"), pytest.raises(ai_ops.AiError, match="STP-9510"):
        ai_ops.answer(conn, asked.job_date, asked.job_no, "자기 보유", DAY)
    with as_("it1"):
        dev.add_evidence(conn, r.no, "MEETING", DAY, body="세무팀: 법인 자기 보유 기준")
        dev.request_ai(conn, r.no, DAY, note="질문 ① 답: 자기 보유 기준")

    def again(system, messages, tools):
        first = messages[0]["content"]
        assert "[앞 해석서 1판 요약] 세목별 분개 요청" in first and "확인 질문: 지분율 기준" in first
        assert "[증적 · 회의록 · it1" in first and "[IT 요청] 질문 ① 답: 자기 보유 기준" in first
        return {"content": [tool("submit_interpretation", DRAFT)]}
    done = _work(conn, External(again))
    assert done.status == "DONE"
    assert [(i.version, i.status) for i in dev.interpretations(conn, r.no)] == [(1, "QUESTIONS"), (2, "DRAFT")]
    assert conn.execute("select prompt_name, outcome from ai_calls where job_date = %s and job_no = %s",
                        (done.job_date, done.job_no)).fetchall() == [("dev_v1", "OK")]
    with as_("it1"):
        r = dev.design(conn, r.no, "2판 A안", DAY)                   # 제도 도입: 회의록이 있어 확정
    [d] = [x for x in dev.records(conn, r.no) if x[1] == "DESIGN"]
    assert (d[2], d[3]) == (2, 1)


def test_evidence_keeps_files_with_their_hash(team):
    conn = team
    r = _accepted(conn, "SCREEN")
    data = b"\xd0\xcf\x11\xe0 excel bytes"
    with as_("lee"):
        eid = dev.add_evidence(conn, r.no, "FILE", DAY, title="세무조정", file_name="세무조정_2025.xlsx", data=data)
        with pytest.raises(DevError, match="http"):
            dev.add_evidence(conn, r.no, "LINK", DAY, url="slack://x")
        with pytest.raises(DevError, match="파일은 첨부 파일"):
            dev.add_evidence(conn, r.no, "COMMENT", DAY, body="x", data=b"1")
        dev.add_evidence(conn, r.no, "LINK", DAY, title="협업툴 글", url="https://example.com/t/1")
    with as_("park"), pytest.raises(DevError, match="개발 요청 업무 권한이 없어요"):
        dev.add_evidence(conn, r.no, "COMMENT", DAY, body="x")
    row = [e for e in dev.evidence(conn, r.no) if e[0] == eid][0]
    import hashlib
    assert (row[5], row[6], row[7]) == ("세무조정_2025.xlsx", len(data), hashlib.sha256(data).hexdigest())
    assert dev.evidence_file(conn, eid) == ("세무조정_2025.xlsx", data)


def test_source_tools_read_only_tracked_text_and_check_refs(conn):  # noqa: F811
    t = SourceTools.open(conn, {})
    assert not allowed(".env") and not allowed("src/.env.local") and not allowed("../etc/passwd")
    assert not allowed("src/ministp/server.key") and allowed("src/ministp/dev.py") and not allowed("uv.lock")
    assert "src/ministp/ledger.py" in t.files and not any(f.endswith(".env") for f in t.files)
    hits = t.source_search("def matches", path="src/ministp/journal_master.py")["hits"]
    assert hits and hits[0]["ref"].startswith("src/ministp/journal_master.py:")
    read = t.source_read("src/ministp/journal_master.py", 1, 5)
    assert read["end"] == 5 and "    1| " in read["text"] and t.versions()["files"] == 1
    assert "R-153" in t.spec_rule("R-153")["text"] and t.screen_def("STP-4500")["ref"].endswith("STP-4500.yaml")
    assert t.check_ref("R-153") is None and t.check_ref("STP-4500") is None
    assert t.check_ref("src/ministp/ledger.py:1-3") is None
    assert "줄이에요" in t.check_ref("src/ministp/ledger.py:999999") and "없는 규칙" in t.check_ref("R-999")
    from ministp.agent_tools import ToolFailure
    with pytest.raises(ToolFailure, match="읽을 수 없는 파일"):
        t.source_read(".env")
    assert any(r["code"] == "4030" for r in t.chart_accounts("40")["rows"])
    assert t.journal_templates("JT-6101")["code"] == "JT-6101" and t.journal_templates()["rows"]


def test_the_dev_command_walks_a_request_and_records_the_deploy(team, capsys, tmp_path):
    """`dev` 명령: 화면과 같은 함수. `dev deploy`는 이 폴더의 커밋·이 DB의 마이그레이션·verify를 모아 남겨요."""
    import getpass

    from ministp import __main__ as cli
    conn = team
    me = getpass.getuser()
    with as_("kim"):
        approval.add_user(conn, me, "운영자", DAY)
        approval.grant(conn, me, "DEV_IT", DAY)
    kw = dict(environ={"MINISTP_DATABASE_URL": URL}, now=lambda: dt.datetime(2026, 12, 12, 16))
    with as_("lee"):
        dev.add(conn, "시산표 엑셀", "SCREEN", "월말 시산표를 엑셀로 받고 싶어요.", DAY)
    assert cli.run(["dev", "list"], **kw) == 0
    assert "DR-0001 요청" in capsys.readouterr().out
    body = tmp_path / "design.md"
    body.write_text("STP-3300에 엑셀 내보내기.\n스키마 변경 없음.", encoding="utf-8")
    for argv in (["accept", "DR-0001"], ["skip", "1", "화면 하나"], ["design", "dr1", f"@{body}"],
                 ["develop", "DR-0001", "--pr", "12", "--branch", "feat/tb-excel"], ["test-request", "DR-0001"]):
        assert cli.run(["dev", *argv], **kw) == 0, argv
    out = capsys.readouterr().out
    assert f"담당 {me}" in out and "lee에게 요청" in out
    assert cli.run(["dev", "pass", "DR-0001"], **kw) == 1                       # 검수자는 lee
    assert conn.execute("select action, target, outcome from audit_log order by id desc limit 1").fetchone() == (
        "DEV_STEP", "DR-0001", "REFUSED")
    with as_("lee"):
        dev.test_result(conn, 1, True, "", DAY)
    with as_("boss"):
        dev.approve_release(conn, 1, DAY)
    assert cli.run(["dev", "deploy", "DR-0001", "--commit", "zz"], **kw) == 1   # 커밋 모양이 아니에요
    assert cli.run(["dev", "deploy", "DR-0001", "--commit", "abcdef1", "--note", "장 마감 뒤"], **kw) == 0
    out = capsys.readouterr().out
    assert "운영 배포를 남겼어요 (커밋 abcdef1" in out
    deploy = dev.records(conn, 1)[-1]
    assert deploy[1] == "DEPLOY" and deploy[7] == "abcdef1" and deploy[8][-1].startswith("0047_")
    assert deploy[11]["ok"] is True and deploy[11]["checks"] > 0 and deploy[9] and deploy[10] == "2.47"
    attach = tmp_path / "회의록.txt"
    attach.write_bytes("배포 확인".encode())
    assert cli.run(["dev", "evidence", "DR-0001", "FILE", "--file", str(attach), "--title", "확인서"], **kw) == 0
    eid = conn.execute("select max(id) from dev_evidence").fetchone()[0]
    assert cli.run(["dev", "show", "DR-0001"], **kw) == 0
    out = capsys.readouterr().out
    assert "배포 완료" in out and "운영 배포 · abcdef1" in out and "회의록.txt" in out
    saved = tmp_path / "out.txt"
    assert cli.run(["dev", "show", "DR-0001", "--save", str(saved), "--evidence", str(eid)], **kw) == 0
    assert saved.read_bytes() == "배포 확인".encode()
    assert cli.run(["ai", "source", "on", "--reason", "시범"], **kw) == 1       # 권한 관리가 아니에요
    assert conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone() == (
        "AI_SOURCE", "REFUSED")
    assert cli.run(["ai", "status"], **kw) == 0
    assert "소스 반출 (개발 해석): 차단" in capsys.readouterr().out
