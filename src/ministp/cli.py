"""Helpers for scripts run on the owner's PC."""
import datetime as dt
import getpass

from .calendar import BusinessCalendar

PROMPTS = [
    ("APP_KEY", "모의투자 앱키"),
    ("APP_SECRET", "모의투자 앱시크릿"),
    ("ACCOUNT", "모의투자 계좌번호 (예: 12345678-01)"),
]


def ask_missing(environ, prefix: str = "MINISTP_KIS", who: str = "") -> dict:
    """Ask for anything not set in the environment. Input is hidden and not saved.

    `prefix` picks one account's variables (`MINISTP_KIS_2_APP_KEY` ...); `who` names
    that account in the prompt so a key is not typed in for the wrong one."""
    env = dict(environ)
    for name, label in PROMPTS:
        key = f"{prefix}_{name}"
        if not env.get(key):
            env[key] = getpass.getpass(f"{who}{label} (입력 내용은 화면에 표시되지 않아요): ").strip()
    return env


# KRX holidays needed for T+2 around the paper-trading period. Extend yearly
# (spec R-10: dates in an unloaded year raise instead of guessing).
# 2027: 한국거래소 정보데이터시스템 '증시일정 > 휴장일'(open.krx.co.kr, 2027년 조회, 2026-12-21 확인)의
# 16일 그대로. 새해 첫 거래일 2027-01-04는 10시 개장(관례, R-157)이고 휴장은 아니에요.
KRX_HOLIDAYS = {
    dt.date(2026, 12, 25), dt.date(2026, 12, 31),
    dt.date(2027, 1, 1),                          # 신정
    dt.date(2027, 2, 8), dt.date(2027, 2, 9),     # 설날, 설날(대체휴일)
    dt.date(2027, 3, 1),                          # 삼일절
    dt.date(2027, 5, 3),                          # 노동절(대체휴일)
    dt.date(2027, 5, 5),                          # 어린이날
    dt.date(2027, 5, 13),                         # 석가탄신일
    dt.date(2027, 7, 19),                         # 제헌절(대체휴일)
    dt.date(2027, 8, 16),                         # 광복절(대체휴일)
    dt.date(2027, 9, 14), dt.date(2027, 9, 15), dt.date(2027, 9, 16),   # 추석
    dt.date(2027, 10, 4),                         # 개천절(대체휴일)
    dt.date(2027, 10, 11),                        # 한글날(대체휴일)
    dt.date(2027, 12, 27),                        # 성탄절(대체휴일)
    dt.date(2027, 12, 31),                        # 연말휴장일
}
# 2027 is fully registered. 2028 is not loaded, so trades whose settlement falls in
# 2028 (from 2027-12-29 under T+2) raise until the 2028 holidays are added (R-10).
KRX_VERIFIED_UNTIL = dt.date(2027, 12, 31)


def krx_calendar() -> BusinessCalendar:
    return BusinessCalendar({2026, 2027}, KRX_HOLIDAYS, verified_until=KRX_VERIFIED_UNTIL)
