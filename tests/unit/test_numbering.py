"""화면 번호 규칙: 날짜는 따로, 업무 글자 + 그날 순번 4자리 + 하이픈 뒤 2자리 (12/1 사용자)."""
import datetime as dt

from ministp.numbering import exec_numbers, request_line_label, request_number

D1, D2 = dt.date(2026, 11, 20), dt.date(2026, 11, 23)


def test_execution_numbers_count_orders_per_day_in_the_order_they_first_filled():
    fills = [(D1, "20261120-0000000007-1"), (D1, "20261120-0000000007-1"),   # 장부 몫 두 줄도 한 체결
             (D1, "20261120-0000000003-1"), (D1, "20261120-0000000007-2"), (D1, "20261120-0000000003-2"),
             (D2, "20261123-0000000007-1"), (D2, "odd-id")]
    assert exec_numbers(fills) == {
        "20261120-0000000007-1": "E0001-01", "20261120-0000000003-1": "E0002-01",
        "20261120-0000000007-2": "E0001-02", "20261120-0000000003-2": "E0002-02",
        "20261123-0000000007-1": "E0001-01",                                # 날마다 다시 1부터
        "odd-id": "E0002-01"}


def test_request_numbers():
    assert request_number(1) == "R0001" and request_number(12, 3) == "R0012-03" and request_number(None) is None
    assert request_line_label("20261120-1:2") == (D1, "R0001-02")
    assert request_line_label(None) == (None, None)
