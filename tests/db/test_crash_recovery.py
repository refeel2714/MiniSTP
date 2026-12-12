"""장애 복구: 어느 자리에서 프로세스가 죽어도, 같은 명령을 다시 실행하면 끊기지 않은 날과 같은 장부가 돼요.

open → 매수 주문 → 체결 → daily → 매도 주문 → 체결 → daily → 결제일 daily 둘, 나흘의 운영을 한 번은 끊김 없이 돌리고(기준),
그 뒤 죽을 수 있는 자리마다(커밋 하나하나, 주문을 보내기 직전·직후) 한 번씩 죽여 본 다음 그 단계를 새 프로세스로 다시 실행해요.
끝난 뒤의 장부(예수금, 보유, 계정 잔액, 마감한 날의 순자산, 체결·결제 건수, 대사 결과, 무결성 점검)와 증권사 쪽 주문이
기준과 같아야 해요: 중복 주문, 중복 체결·결제, 반쪽 기록이 없다는 뜻이에요.
"""
import pytest

from db import faults

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not faults.URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def reference():
    state, ticker = faults.play()
    return state, ticker


def test_the_uninterrupted_run_is_clean(reference):
    state, ticker = reference
    assert state["integrity"] == []
    assert state["streak"] == 4 and all(v == (0, 0) for v in state["recon"].values())
    assert state["positions"] == {"069500": (2, state["positions"]["069500"][1])}
    assert state["settlements"] == 2 and len(state["executions"]) == 2 and state["unanswered"] == 0
    assert len(state["closed"]) == 4
    assert ticker.n >= 30         # the scenario really goes through the write paths


def test_dying_at_any_point_and_running_the_step_again_ends_in_the_same_books(reference):
    want, ticker = reference
    failures = []
    for at in range(1, ticker.n + 1):
        try:
            got, t = faults.play(at)
        except Exception as e:      # the step could not be run again
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 다시 실행 실패: {type(e).__name__}: {e}")
            continue
        assert t.fired, at
        diff = {k: (want[k], got[k]) for k in want if want[k] != got[k]}
        if diff:
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 기준과 다름: {diff}")
    assert not failures, "\n".join(failures)


def test_losing_the_database_connection_at_any_point_and_running_again_ends_in_the_same_books(reference):
    """PostgreSQL 재시작·연결 끊김: 프로세스는 살아서 오류를 만나요. 오류를 삼키고 계속 가는 자리가 있으면 여기서 드러나요."""
    want, ticker = reference
    failures = []
    for at in range(1, ticker.n + 1):
        try:
            got, t = faults.play(at, mode="dbdown")
        except Exception as e:
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 다시 실행 실패: {type(e).__name__}: {e}")
            continue
        diff = {k: (want[k], got[k]) for k in want if want[k] != got[k]}
        if diff:
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 기준과 다름: {diff}")
    assert not failures, "\n".join(failures)


def test_a_broker_query_failing_at_any_point_and_running_again_ends_in_the_same_books(reference):
    """증권사 조회(잔고·현재가·주문체결)가 한 번 실패해요. 명령은 오류로 끝나고, 다시 실행하면 기준과 같은 장부예요."""
    want, _ = reference
    _, reads = faults.play(mode="brokererr")
    assert reads.n >= 20
    failures = []
    for at in range(1, reads.n + 1):
        try:
            got, t = faults.play(at, mode="brokererr")
        except Exception as e:
            failures.append(f"#{at} [{reads.labels[at - 1]}] 다시 실행 실패: {type(e).__name__}: {e}")
            continue
        diff = {k: (want[k], got[k]) for k in want if want[k] != got[k]}
        if diff:
            failures.append(f"#{at} [{reads.labels[at - 1]}] 기준과 다름: {diff}")
    assert not failures, "\n".join(failures)


def test_dying_at_any_point_with_books_partial_fills_a_cancel_a_deposit_and_a_dividend():
    """장부 셋에 나눈 매수(부분체결 둘, 잔량 취소), 입금, FVPL 두 장부 매도, 배당 인식·입금까지. 장부별 보유·잔액,
    체결 배분 행 수, 확정 저장한 장부 전표까지 기준과 같아야 해요."""
    want, ticker = faults.play_rich()
    assert want["integrity"] == [] and want["streak"] == 4 and want["rows"]["unallocated_executions"] == 0
    assert want["dividends"] and all(d[0] == "PAID" for d in want["dividends"].values())
    assert sum(q for held in want["books"].values() for q, _ in held.values()) == \
        sum(q for q, _ in want["positions"].values())
    failures = []
    for at in range(1, ticker.n + 1):
        try:
            got, _ = faults.play_rich(at)
        except Exception as e:
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 다시 실행 실패: {type(e).__name__}: {e}")
            continue
        diff = {k: (want[k], got[k]) for k in want if want[k] != got[k]}
        if diff:
            failures.append(f"#{at} [{ticker.labels[at - 1]}] 기준과 다름: {diff}")
    assert not failures, "\n".join(failures)
