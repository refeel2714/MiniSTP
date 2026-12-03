"""화면 번호 규칙: 날짜는 따로, 업무 글자 + 그날 순번 4자리 + 하이픈 뒤 2자리 (12/1 사용자)."""
import datetime as dt

from ministp.numbering import exec_numbers, order_number, order_seq, request_line_label, request_number

D1, D2 = dt.date(2026, 11, 20), dt.date(2026, 11, 23)


def test_execution_numbers_follow_the_order_number_and_other_fills_count_apart():
    """체결번호는 체결이 나온 주문의 순번을 따라가요(12/2 채번 규칙): S0003의 두 번째 체결 = E0003-02."""
    fills = [(D1, "20261120-0000000007-1"), (D1, "20261120-0000000007-1"),   # 장부 몫 두 줄도 한 체결
             (D1, "20261120-0000000003-1"), (D1, "20261120-0000000007-2"), (D1, "20261120-0000000003-2"),
             (D2, "20261123-0000000007-1"), (D2, "odd-id"), (D2, "20261123-0000000009-1")]
    seqs = {(D1, "0000000007"): 3, (D1, "0000000003"): 1, (D2, "0000000007"): 2}
    assert exec_numbers(fills, seqs) == {
        "20261120-0000000007-1": "E0003-01", "20261120-0000000003-1": "E0001-01",
        "20261120-0000000007-2": "E0003-02", "20261120-0000000003-2": "E0001-02",
        "20261123-0000000007-1": "E0002-01",                                # 날마다 주문 순번을 따라
        "odd-id": "X0001-01", "20261123-0000000009-1": "X0002-01"}          # 이 시스템 주문이 아닌 체결은 X로 따로


def test_order_numbers():
    assert order_number("S20261120-0003") == "S0003" and order_seq("S20261120-0003") == 3
    assert order_number("A0002-S20261120-0001") == "S0001"                 # 예전 다른 계좌 키도
    assert order_number("odd") == "odd" and order_seq(None) is None


def test_request_numbers():
    assert request_number(1) == "R0001" and request_number(12, 3) == "R0012-03" and request_number(None) is None
    assert request_line_label("20261120-1:2") == (D1, "R0001-02")
    assert request_line_label(None) == (None, None)
