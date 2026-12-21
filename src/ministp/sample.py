"""Sample database: simulated trading days for demos and screen development.

Every record goes through the same code as real operation (open_books,
place_order, daily_close, resolve_break) against a simulated paper account, so
the sample is shaped exactly like the owner's real database without containing
any of it. The run is deterministic for a given seed.

`accounts=3` adds a second account of the default company and one account of a
second company (다계좌, 스펙 D7; 법인은 v2.14). They trade the same market on the same days, each
against its own simulated brokerage account; the default account's own history is
the same with or without them.
"""
import datetime as dt
import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import psycopg

from .broker.sim import SimBroker
from . import adjustments, audit, bond_issues, bond_orders, cash
from .calendar import BusinessCalendar
from .fees import FeeSchedule
from .instruments import AssetType, Instrument, Market
from .ledger import Side
from .accounts import add_account, add_company, set_status
from .ops import (Books, add_instrument, clean_streak, close_books, daily_close, load_books, load_instruments, open_books, place_order,
                  resolve_break)
from .recon import Cause, Status
from .store import DEFAULT_ACCOUNT, PostgresLedgerStore
from .ticks import round_to_tick

if TYPE_CHECKING:
    from .master import MasterRow

SAMPLE_INSTRUMENTS = [
    (Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF), 80_000),
    (Instrument("360750", "TIGER 미국S&P500", Market.KOSPI, AssetType.ETF), 21_000),
    (Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK), 60_000),
]
OPENING_CASH = 100_000_000
LATER_DEPOSIT, LATER_WITHDRAWAL = 10_000_000, 3_000_000   # the default account: money in at 2/5 of the run, out at 4/5
INTEREST, INTEREST_TAX = 12_340, 1_890                    # and 예탁금 이용료 from the broker at 3/5 (R-66)


@dataclass(frozen=True)
class SampleAccount:
    """An extra account of the sample. Day numbers are fractions of the run, so short runs have them too."""
    account_id: str
    company_id: str
    alias: str
    credential_ref: str                 # a name only; the sample has no keys and calls no broker
    cash: int
    opens_at: float = 0.0               # registered and opened this far into the run
    holdings: tuple[tuple[str, int], ...] = ()   # shares already held at the broker when the books open
    order_size: tuple[int, int] = (500_000, 2_000_000)
    skew_at: float | None = None        # a day the broker's cash differs by a few won (a break, then judged)
    suspend_at: float | None = None     # suspended for two business days from here (R-39)


SAMPLE_COMPANIES = {"C0002": ("계열사 B", "2000")}     # alias, ERP company code (made up)
SAMPLE_ACCOUNTS = [
    SampleAccount("A0002", "C0001", "두 번째 계좌", "KIS_2", 30_000_000, opens_at=0.25, skew_at=0.6),
    SampleAccount("A0003", "C0002", "연습 계좌", "KIS_3", 50_000_000, holdings=(("005930", 100),),
                  order_size=(1_000_000, 3_000_000), suspend_at=0.5),
]
SUSPENDED_DAYS = 2


class SampleError(RuntimeError):
    pass


@dataclass
class AccountSummary:
    """What one extra account did in the sample."""
    account_id: str
    alias: str
    opened_on: dt.date | None = None
    orders: int = 0
    fills: int = 0
    refused: int = 0
    breaks_resolved: int = 0
    streak: int = 0
    status: str = "OPEN"
    notes: list[str] = field(default_factory=list)


@dataclass
class SampleSummary:
    """Totals of the default account (as before 다계좌), and one line per extra account."""
    first_day: dt.date
    last_day: dt.date
    days: int = 0
    orders: int = 0
    fills: int = 0
    canceled: int = 0
    breaks_resolved: int = 0
    streak: int = 0
    notes: list[str] = field(default_factory=list)
    others: list[AccountSummary] = field(default_factory=list)


def guard_sample_db(conn: psycopg.Connection) -> str:
    """Refuse anything but a database whose name says it is a sample or a test."""
    name = conn.info.dbname
    if "sample" not in name and "test" not in name:
        raise SampleError(f"샘플 DB 이름에는 'sample'이 들어가야 해요 (지금: {name}). 운영 DB는 건드리지 않아요.")
    return name


def build_sample(conn: psycopg.Connection, calendar: BusinessCalendar, fees: FeeSchedule,
                 start: dt.date = dt.date(2026, 9, 1), days: int = 40, seed: int = 7,
                 accounts: int = 1, market: "Mapping[str, MasterRow] | None" = None) -> SampleSummary:
    """Wipe the sample database and fill it with `days` business days of trading.

    `accounts` is 1 (the default account only) up to 1 + len(SAMPLE_ACCOUNTS).
    `market`: a real KIS master already fetched on this PC (12/4 사용자: 샘플에서도 상장 종목 전체). Its rows join
    the made-up ones in the sample's market master, so the 종목 찾기 and 7100 list every listed symbol.
    The audit rows it leaves say who made them: the generator, not a person at the console."""
    with audit.acting_as("SYSTEM", "sample"):
        return _build_sample(conn, calendar, fees, start, days, seed, accounts, market)


def _build_sample(conn, calendar, fees, start, days, seed, accounts, market=None) -> SampleSummary:
    guard_sample_db(conn)
    if not 1 <= accounts <= 1 + len(SAMPLE_ACCOUNTS):
        raise SampleError(f"샘플 계좌 수는 1~{1 + len(SAMPLE_ACCOUNTS)}개예요.")
    day = start if calendar.is_business_day(start) else calendar.add_business_days(start, 1)
    conn.execute("drop schema if exists public cascade; create schema public")
    PostgresLedgerStore(conn).init_schema(opened_on=day)
    for inst, _ in SAMPLE_INSTRUMENTS:
        add_instrument(conn, inst)

    _sample_bonds(conn)

    rng = random.Random(seed)
    instruments = {i.symbol: i for i, _ in SAMPLE_INSTRUMENTS}
    broker = SimBroker(calendar, fees, load_instruments(conn), OPENING_CASH,
                       {i.symbol: p for i, p in SAMPLE_INSTRUMENTS}, day)
    broker.bonds = bond_issues.load_all(conn)       # 모의 증권사가 채권 주문과 이표를 받게 (R-140)
    open_books(_books(conn, calendar, fees), broker, day)
    summary = SampleSummary(day, day)
    skew_day, cancel_day, partial_day = days // 3, days // 2, (2 * days) // 3
    others = [_Extra(spec, days, seed) for spec in SAMPLE_ACCOUNTS[:accounts - 1]]
    summary.others = [x.summary for x in others]

    for n in range(days):
        if n:
            day = calendar.add_business_days(day, 1)
            broker.set_day(day)
            _move_prices(broker, rng)
        books = _books(conn, calendar, fees)
        if n and n == (2 * days) // 5:        # the owner pays in at the broker and records it (R-56)
            broker.move_cash(LATER_DEPOSIT)
            cash.deposit(books, day, LATER_DEPOSIT, "샘플: 추가 입금", today=day)
        elif n and n == (4 * days) // 5 and books.ledger.withdrawable() >= LATER_WITHDRAWAL:
            broker.move_cash(-LATER_WITHDRAWAL)
            cash.withdraw(books, day, LATER_WITHDRAWAL, "샘플: 일부 출금", today=day)
        if n and n == (3 * days) // 5:        # the broker pays interest on the cash; no event of the ledger knows it
            broker.move_cash(INTEREST - INTEREST_TAX)
            adjustments.add(books, day, "INTEREST", INTEREST, INTEREST_TAX, "샘플: 예탁금 이용료", today=day)
        for _ in range(rng.choice((0, 1, 1, 2))):
            _random_trade(books, broker, day, rng, summary, partial=(n == partial_day))
        _bond_prices(broker, day)
        if n == 1:                             # 둘째 날 국고채 두 종목을 사요 (당일 결제). 하나는 며칠 뒤 이표가 들어와요
            for (isin, *_), face in zip(SAMPLE_BONDS, SAMPLE_BOND_BUYS):
                _bond_trade(books, broker, day, isin, Side.BUY, face)
        elif n == days - 1 and n > 1:          # 마지막 날 한 종목을 일부 팔아요 (처분손익과 보유기간 이자의 원천징수)
            _bond_trade(books, broker, day, SAMPLE_BONDS[0][0], Side.SELL, SAMPLE_BOND_BUYS[0] // 2)
        if n == cancel_day:
            _unfilled_then_canceled(books, broker, day, summary)
        broker.cash_skew = -5 if n == skew_day else 0  # one day the broker shows 5 won less
        report = daily_close(_books(conn, calendar, fees), broker, day)
        for r in report.results:
            if r.status is Status.BREAK:
                _judge(conn, day, r.item, DEFAULT_ACCOUNT)
                summary.breaks_resolved += 1
        if not report.closed:   # the day with a break: judged above, then closed by hand (R-77)
            close_books(_books(conn, calendar, fees), day)
        for x in others:   # after the default account, so its history does not depend on them
            x.run_day(conn, calendar, fees, instruments, broker.prices, n, day)
        summary.days += 1
        summary.last_day = day
    _sample_master(conn, summary.first_day, calendar.add_business_days(summary.first_day, days // 2),
                   summary.last_day, market)
    _sample_approvals(conn, calendar, fees, summary.last_day)
    _sample_allocation(conn, calendar, fees, summary.last_day)
    _sample_group(conn, calendar, fees, summary.last_day)
    _sample_institutions(conn, summary.first_day, summary.last_day)
    _sample_disclosures(conn, calendar, summary.first_day, summary.last_day)
    _sample_strategies(conn, summary.last_day)
    _sample_ai(conn, calendar, fees, summary.first_day, summary.last_day)
    _sample_etf_pdf(conn, summary.last_day)
    _sample_announcements(conn, summary.last_day)
    summary.streak = clean_streak(conn, calendar, summary.last_day)
    for x in others:
        x.summary.streak = clean_streak(conn, calendar, summary.last_day, x.spec.account_id)
    return summary


# 주문 결재 (ERD v2.8, R-99~101): made-up users with their rights, and a few requests of the last day on the default
# account so STP-1210, 5100 and 5200 have something to show. The person who builds the sample (the PC login) gets every
# right with self-approval, so the screens can be tried on it. The requests are never sent: the sample has no `run`.
SAMPLE_USERS = [  # (id, name, rights: (right, 1건 한도, 셀프 승인))
    ("choi.cfo", "최재무", (("RIGHTS_ADMIN", None, False), ("SYS_ADMIN", None, False), ("ORDER_APPROVE", 10_000_000, False))),
    ("kim.trader", "김운용", (("ORDER_WRITE", None, False),)),
    ("lee.fin", "이자금", (("ORDER_WRITE", None, False), ("ORDER_APPROVE", 5_000_000, True))),
]


def _sample_approvals(conn, calendar, fees, day: dt.date) -> None:
    from . import approval
    from .ticks import tick_size
    me = audit.os_user()
    with audit.acting_as("SYSTEM", SAMPLE_USERS[0][0]):   # the first user registers themself and gives out the rights
        for uid, name, rights in SAMPLE_USERS + ([(me, "이 PC 사용자", (("RIGHTS_ADMIN", None, False),
                                                  ("ORDER_WRITE", None, False), ("ORDER_APPROVE", None, True)))]
                                                if me not in {u[0] for u in SAMPLE_USERS} else []):
            approval.add_user(conn, uid, name, day)
            for right, limit, self_ok in rights:
                approval.grant(conn, uid, right, day, max_order_value=limit, self_approve=self_ok, reason="샘플")
    books = _books(conn, calendar, fees)
    prices = {i.symbol: p for i, p in SAMPLE_INSTRUMENTS} | approval.account_state(books, day).prices

    def line(symbol, side, qty):
        inst = books.instruments[symbol]
        tick = tick_size(prices[symbol], inst.asset_type)
        return approval.Line(symbol, side, qty, prices[symbol] // tick * tick)

    syms = [i.symbol for i, _ in SAMPLE_INSTRUMENTS]
    with audit.acting_as("SYSTEM", "kim.trader"):
        approved, _ = approval.submit(books, day, day, [line(syms[0], Side.BUY, 2)])
        rejected, _ = approval.submit(books, day, day, [line(syms[1], Side.BUY, 3)])
        approval.submit(books, day, day, [line(syms[2], Side.BUY, 1)])
        approval.submit(books, day, day, [line(syms[0], Side.BUY, 1), line(syms[1], Side.BUY, 1)], basket=True)
    with audit.acting_as("SYSTEM", "lee.fin"):
        approval.approve(books, day, approved)
    with audit.acting_as("SYSTEM", "choi.cfo"):
        approval.reject(conn, DEFAULT_ACCOUNT, day, rejected, "샘플: 한 번에 사지 말고 나눠서")
    _sample_screen_rights(conn, day)
    _sample_limits(conn, calendar, fees, day)


# 사용자·화면 권한 (R-155): 부서와 권한 그룹 넷. 관리자(전부 처리)·운용역(주문·전략 처리)·재무·회계(대사·원장·기준정보·결재
# 처리)·조회 전용(관리 화면 빼고 조회). 화면 안내(STP-0100)는 모두 조회. 개발 요청(STP-9500)은 현업인 운용역·재무·회계도 처리,
# 개발 관리(STP-9510)는 IT인 관리자만(R-158). 샘플을 만든 PC 사용자는 관리자라 모든 화면을 쓰고,
# 로그인 화면에서 다른 사용자로 들어가 권한별 화면을 시험해 봐요(R-156). 조회 전용 사용자 박감사는 결재 권한이 없어요.
SAMPLE_PASSWORD = "sample1234"   # 샘플 DB 사용자의 로그인 비밀번호 (R-156, 샘플에서만 화면에 보여요)
SAMPLE_DEPTS = {"choi.cfo": "재무팀", "kim.trader": "자금운용팀", "lee.fin": "재무팀"}
SAMPLE_ROLES = [   # (이름, 설명, 대분류 -> 권한, 화면 -> 권한(대분류보다 앞섬), 사용자)
    ("관리자", "모든 화면을 조회·처리 (사용자·권한 관리 포함)", {a: "WRITE" for a in "0123456789"}, {}, ["choi.cfo"]),
    ("운용역", "주문·전략·AI 작업은 처리, 대사·원장·기준정보는 조회", {"0": "READ", "1": "WRITE", "8": "WRITE", "2": "READ", "3": "READ",
     "4": "READ", "5": "READ", "6": "READ", "7": "READ", "9": "READ"}, {"STP-9100": "WRITE", "STP-5200": "NONE",
     "STP-9300": "NONE", "STP-9400": "NONE", "STP-9500": "WRITE", "STP-9510": "NONE"}, ["kim.trader"]),
    ("재무·회계", "대사·원장·기준정보·결재는 처리, 주문은 조회", {"0": "READ", "1": "READ", "2": "WRITE", "3": "WRITE", "4": "WRITE",
     "5": "WRITE", "6": "READ", "7": "READ", "8": "READ"}, {"STP-5200": "NONE", "STP-9500": "WRITE"}, ["lee.fin"]),
    ("조회 전용", "감사·내부통제용. 관리 화면 빼고 모두 조회", {a: "READ" for a in "0123456789"},
     {"STP-5200": "NONE", "STP-9300": "NONE", "STP-9400": "NONE"}, ["park.audit"]),
]


def _sample_screen_rights(conn, day: dt.date) -> None:
    from . import login
    from . import screen_rights as sr
    from .ui.definitions import load_menu, load_screens, representative_screens
    screens = [s["id"] for s in representative_screens(load_menu(), load_screens()) if s["id"] not in sr.ADMIN_ONLY]
    me = audit.os_user()
    with audit.acting_as("SYSTEM", SAMPLE_USERS[0][0]):
        sr.add_user(conn, "park.audit", "박감사", day, dept="감사팀")
        for uid, dept in SAMPLE_DEPTS.items():
            sr.set_profile(conn, uid, day, dept=dept, reason="샘플")
        for name, desc, areas, exact, people in SAMPLE_ROLES:
            r = sr.add_role(conn, name, day, description=desc)
            by: dict[str, list[str]] = {}
            for sid in screens:
                access = exact.get(sid) or areas.get(sid[4], "NONE")
                by.setdefault(access, []).append(sid)
            for access, ids in by.items():
                if access != "NONE":
                    sr.set_screens(conn, r.role_id, ids, access, day, reason="샘플")
            sr.assign(conn, r.role_id, people + ([me] if r.role_id == "P01" and me not in people else []), day,
                      reason="샘플")
        # 로그인 (R-156): 샘플 사용자는 모두 같은 비밀번호라 로그인 화면에서 바로 골라 들어가요. 첫 비밀번호는 본인 것부터.
        login.set_password(conn, SAMPLE_USERS[0][0], SAMPLE_PASSWORD, day, reason="샘플", must_change=False)
        for uid in [u[0] for u in SAMPLE_USERS[1:]] + ["park.audit", me]:
            try:
                login.set_password(conn, uid, SAMPLE_PASSWORD, day, reason="샘플", must_change=False)
            except login.LoginError:
                pass                    # 아이디가 샘플 비밀번호에 들어가는 PC 사용자: 최재무(관리자)로 들어가요


def _sample_strategies(conn, day: dt.date) -> None:
    """전략 운용 (R-128): 기본 계좌에 김운용이 쓴 전략 둘. T001은 최재무가 승인해 운용 중(오늘의 신호 STP-8300에 나옴),
    T002는 승인 요청 상태라 샘플을 만든 PC 사용자가 STP-8100에서 승인·반려를 눌러 볼 수 있어요. 결재 요청은 하지
    않아요(장 마감 뒤 STP-8300에서)."""
    from . import strategy_ops as so
    with audit.acting_as("SYSTEM", "kim.trader"):
        t1 = so.add(conn, DEFAULT_ACCOUNT, "KODEX 200 최대 편입", day)
        so.save_version(conn, t1, "투자 지침 종목 한도 안에서 KODEX 200 편입비를 25%까지 채우고, 종가로 25%를 넘으면 "
                        "다음 날 시가에 넘은 만큼 판다.", {"kind": "MAX_WEIGHT", "symbol": "069500", "cap": "25"},
                        day, "샘플")
        so.request(conn, t1, day)
        t2 = so.add(conn, DEFAULT_ACCOUNT, "삼성전자·S&P500 목표 비중", day)
        so.save_version(conn, t2, "삼성전자 10%, TIGER 미국S&P500 10%를 유지하고 1%p 넘게 벗어나면 맞춘다.",
                        {"kind": "TARGET_WEIGHTS", "weights": {"005930": "10", "360750": "10"}, "band_pp": "1"},
                        day, "샘플")
        so.request(conn, t2, day)
    with audit.acting_as("SYSTEM", "choi.cfo"):
        so.approve(conn, t1, day, reason="샘플")


# AI 지원 (R-129~R-132): 녹화 답(ReplayProvider)으로 AI 작업자를 한 번 돌려 둬요. 밖으로 나간 것은 없어요.
# 법인 C0001은 AI·외부 반출·위임을 켜고, 김운용이 맡긴 번역(초안 T003 v1)·블록이 없어 멈춘 번역(T004 PER·PBR → 블록 요청
# K001~K003, 블록 대기)·질문에 답해 이어진 페어 번역(T005: 기간·몫을 묻고 답을 받아 페어 전환 초안 v1, R-166)·
# 의견을 묻는 질문 둘(하나는 최재무가 보류), 이 PC 사용자가 맡긴 사실 질문 하나(답함)와 모호한 번역 하나(질문 있음, STP-9100에서 답해 볼 수
# 있음)·회귀 시험 하나가 있어요. T001에는 최재무가 승인한 자동 실행 위임 M001과 실험 L0001이 있어요.
AI_TRANSLATE_T003 = "투자 지침 종목 한도 안에서 삼성전자 편입비를 최대로 채우고, 종가로 한도를 넘으면 다음 날 시가에 넘은 만큼 판다."
AI_TRANSLATE_PAIR = "삼성전자와 KODEX 200의 가격 괴리가 평소보다 1% 넘게 벌어지면 비싼 쪽을 팔고 싼 쪽을 산다."
AI_PAIR_ANSWER = "평소는 최근 20영업일 평균으로 봐 줘. 페어에는 총자산의 20%를 두고, 비싼 쪽은 가진 만큼만 팔면 돼."
AI_TRANSLATE_VALUE = "보유 종목과 관심 종목 가운데 PER과 PBR이 업종 평균보다 10% 이상 낮은 종목을 매수 추천해 줘."
AI_TRANSLATE_VAGUE = "삼성전자 비중이 너무 커지면 적당히 줄인다."
AI_OPINION_1 = "기본 법인 보유 종목 가운데 투자 지침 한도에 가까운 것을 점검해 줘."   # 법인 이름은 C0001로 가려서 나가요
AI_OPINION_2 = "KODEX 200 최대 편입 전략(T001)을 지금 한도로 계속 운용해도 될지 의견을 줘."
AI_ASK = "기본 계좌 오늘 순자산이 어제보다 왜 바뀌었어?"   # 계좌 별칭은 A0001로
AI_ACTION = ("삼성전자는 총자산의 10%까지 늘리고, TIGER 미국S&P500은 5%로 줄여 줘.\n"
             "다른 종목은 그대로 두고, 지침 한도는 넘지 않게.")
AI_EXCEL = ("보유 종목별로 수량, 장부금액, 현재가, 평가금액, 평가손익, 비중을 엑셀로 뽑아 줘.\n"
            "투자 지침 한도도 다른 시트로 같이 붙여 주고, 월말 보고에 붙일 거라 기준일도 적어 줘.")   # 12/10 사용자: 엑셀 자료 뽑기 샘플


def _tool(name, args, i=1):
    return {"type": "tool_use", "id": f"s{i}", "name": name, "input": args}


def _text(t):
    return {"type": "text", "text": t}


AI_SCRIPT = (   # (첫 메시지에 든 말, 차례로 줄 답)
    ("삼성전자 편입비를 최대로", [
        {"content": [_tool("find_instrument", {"query": "삼성전자"})]},
        {"content": [_text("문장을 네 조각으로 나눠 명세로 옮겼어요.\n\n"
                           "- **삼성전자** → 종목 `005930`\n"
                           "- **투자 지침 종목 한도** → 한도는 지침의 종목 비중 한도(`cap: GUIDE`)\n"
                           "- **편입비를 최대로 채우고** → 최대 편입(`MAX_WEIGHT`), 한도에서 여유 0.5%p 아래까지 매수\n"
                           "- **종가로 넘으면 다음 날 시가에 판다** → 종가 기준, 다음 영업일 시가 시장가 매도\n\n"
                           "여유 0.5%p는 문장에 없어 기본값으로 뒀어요. 다르면 알려 주세요. 초안은 STP-8100에서 승인 요청해요."),
                     _tool("submit_translation", {
            "status": "draft", "spec": {"kind": "MAX_WEIGHT", "symbol": "005930", "cap": "GUIDE"},
            "mapping": [{"quote": "투자 지침 종목 한도", "field": "cap", "value": "GUIDE"},
                        {"quote": "삼성전자", "field": "symbol", "value": "005930"},
                        {"quote": "편입비를 최대로 채우고", "field": "kind", "value": "MAX_WEIGHT"},
                        {"quote": "종가로 한도를 넘으면 다음 날 시가에 넘은 만큼 판다", "field": "execute",
                         "value": "NEXT_OPEN"}],
            "note": "여유는 기본 0.5%p로 뒀어요. 다르면 알려 주세요."}, 2)], "output_tokens": 640}]),
    ("PER과 PBR", [
        {"content": [_text("이 문장은 지금 블록으로 옮길 수 없어요. PER·PBR(재무 EPS·BPS), 업종 분류와 업종 평균, 주문 없이 추천만 "
                           "내는 동작이 카탈로그에 없어요.\n\n지어내지 않고 블록 요청서에 모았어요. 블록이 생기면 같은 문장으로 다시 번역해요."),
                     _tool("submit_translation", {
            "status": "blocked", "missing_blocks": [
                {"block_code": "per_pbr", "block_kind": "METRIC", "summary": "종목 PER·PBR (종가 ÷ EPS·BPS, 재무 데이터 필요)",
                 "quote": "PER과 PBR이"},
                {"block_code": "sector_average", "block_kind": "SOURCE", "summary": "업종 분류와 업종 평균 PER·PBR",
                 "quote": "업종 평균보다 10% 이상 낮은"},
                {"block_code": "recommend_only", "block_kind": "ACTION", "summary": "주문 없이 매수 추천 의견만 내기",
                 "quote": "매수 추천해 줘"}]})], "output_tokens": 420}]),
    ("너무 커지면", [
        {"content": [_text("기준이 정해지지 않은 말이 두 곳 있어 추측하지 않고 여쭤볼게요."), _tool("submit_translation", {
            "status": "questions", "questions": ["'너무 커지면'은 총자산 대비 몇 %를 넘을 때인가요?",
                                                 "'적당히 줄인다'는 몇 %까지 줄이나요?"]})], "output_tokens": 210}]),
    ("투자 지침 한도에 가까운", [
        {"content": [_tool("guide_limits", {}), _tool("holdings", {}, 2)]},
        {"content": [_text("### 결론\n지침 종목 비중 한도에 가까운 종목은 **없어요**. 가장 비중이 큰 종목도 한도의 절반 아래예요.\n\n"
                           "### 살펴볼 점\n"
                           "1. 현금 비중이 높아 T001(KODEX 200 25%)이 계속 **매수 신호**를 낼 수 있어요.\n"
                           "2. 신호가 나오면 주문가능금액과 함께 오늘의 신호(STP-8300)에서 확인해 주세요.\n\n"
                           "| 의견 | 확신 | 사람이 할 일 |\n|---|---|---|\n"
                           "| 지금 한도 안에서 운용 | 높음 | 없음 |\n"
                           "| T001 매수 신호 점검 | 보통 | STP-8300에서 신호·묶음 검증 확인 |\n\n"
                           "근거: 투자 지침(STP-5300), 보유(STP-1100).")], "output_tokens": 380}]),
    ("계속 운용해도 될지", [
        {"content": [_tool("strategies", {}), _tool("price_alerts", {}, 2)]},
        {"content": [_text("T001은 승인된 v1로 운용 중이고 시세 점검에 걸린 것은 없어요. 지금 한도(25%)로 **계속 운용해도 무리는 "
                           "없어 보여요**.\n\n다만 지수 변동이 커지는 날에는 한도를 잠깐 넘었다 돌아오는 매도·매수가 잦을 수 있어요. "
                           "여유를 1%p로 넓히는 새 버전을 STP-8200 실험실에서 먼저 돌려 보는 것을 권해요.\n\n"
                           "- 확신: 보통\n- 사람이 할 일: 실험실에서 여유 1%p 버전 비교\n\n"
                           "근거: 전략(STP-8100), 시세 점검(STP-2300).")], "output_tokens": 300}]),
    ("순자산이 어제보다", [
        {"content": [_tool("nav_change", {})]},
        {"content": [_text("순자산 변동은 대부분 **보유 종목 평가손익**이에요. 입출금은 수익률에 섞이지 않아요.\n\n"
                           "- 평가손익: 보유 종목의 종가가 바뀐 몫\n- 실현손익·배당: 오늘은 없어요\n- 입출금: 순자산은 바뀌어도 수익률에는 빠져요\n\n"
                           "종목별 몫은 순자산 변동(STP-2210)에서 볼 수 있어요.")], "output_tokens": 160}]),
    ("총자산의 10%", [
        {"content": [_tool("holdings", {}), _tool("guide_limits", {}, 2)]},
        {"content": [_text("주문안을 남겨요. 주문안 표에서 수량과 묶음 검증을 보고 STP-1210으로 넘겨 결재 요청해 주세요."),
                     _tool("submit_order_plan", {
            "status": "plan", "spec": {"kind": "TARGET_WEIGHTS", "weights": {"005930": "10", "360750": "5"}},
            "summary": "삼성전자 10%로 매수, TIGER 미국S&P500 5%로 매도",
            "note": "허용 폭은 말이 없어 0으로 뒀어요. KODEX 200은 말이 없어 넣지 않았어요. 두 목표 모두 지침 종목 한도 안이에요."}, 3)], "output_tokens": 420}]),
    ("엑셀로 뽑아", [     # 숫자는 모델이 옮겨 적지 않고 attach_table로 도구 결과 행을 그대로 붙여요
        {"content": [_tool("holdings", {"limit": 500}), _tool("guide_limits", {}, 2)]},
        {"content": [_tool("attach_table", {
            "title": "보유 종목", "tool": "holdings", "note": "종가 평가, 비중은 보유 평가금액 합계 대비",
            "columns": [{"key": "symbol", "label": "종목코드"}, {"key": "instrument_name", "label": "종목명"},
                        {"key": "qty", "label": "수량"}, {"key": "book_cost", "label": "장부금액"},
                        {"key": "price", "label": "현재가"}, {"key": "market_value", "label": "평가금액"},
                        {"key": "unrealized_pnl", "label": "평가손익"},
                        {"key": "weight", "label": "비중", "as": "percent"}]}, 3),
                     _tool("attach_table", {
            "title": "지침 한도", "tool": "guide_limits", "note": "계좌에 매핑된 투자 지침 (STP-5300)",
            "columns": [{"key": "guide_name", "label": "지침"}, {"key": "kind_name", "label": "한도 종류"},
                        {"key": "value", "label": "한도 (비중 %, 금액 원)"},
                        {"key": "effective_from", "label": "적용 시작일"}]}, 4)]},
        {"content": [_text("엑셀로 받을 표 두 개를 붙였어요. 결과 머리의 **내보내기 → 엑셀 (.xlsx)** 로 받으세요.\n\n"
                           "- **보유 종목**: 종목별 수량·장부금액·현재가·평가금액·평가손익·비중 (보유 현황 STP-1100과 같은 숫자)\n"
                           "- **지침 한도**: 계좌에 매핑된 투자 지침의 한도 (투자 지침 STP-5300)\n\n"
                           "기준일은 표마다 적혀 있고(원장 기준일), 평가는 기준일 종가예요. 비중은 보유 평가금액 합계 대비예요. "
                           "숫자는 제가 옮겨 적지 않았고 원장 조회 결과를 그대로 붙였어요. 맨 앞 '요청·답' 시트에 이 요청과 "
                           "출처가 함께 들어가요.")], "output_tokens": 520}]),
    ("KODEX 200 편입비를 25%", [
        {"content": [_tool("submit_translation", {
            "status": "draft", "spec": {"kind": "MAX_WEIGHT", "symbol": "069500", "cap": "25"}}, 3)]},
        {"content": [_text("번역했어요.")], "output_tokens": 10}]),
)


PAIR_SCENES = (   # 페어 번역 (R-166): 처음엔 기간·몫을 묻고, 운용역 답 뒤에 페어 전환 초안
    {"match": "가격 괴리가", "steps": [
        {"content": [_text("페어 전환(`PAIR_SWITCH`)으로 옮길 수 있는데, 문장에 정해지지 않은 것이 있어 여쭤볼게요. 공매도는 할 수 "
                           "없어서 '비싼 쪽을 판다'는 가진 만큼만 팔 수 있어요."),
                     _tool("submit_translation", {"status": "questions", "questions": [
                         "'평소'는 최근 며칠(영업일) 평균으로 볼까요? 예: 20영업일",
                         "페어에 총자산의 몇 %를 둘까요? 싼 쪽을 그만큼까지 사요",
                         "비싼 쪽은 가진 수량까지만 팔아요(공매도 없음). 이대로 괜찮나요?"]})], "output_tokens": 300}]},
    {"match": "가격 괴리가", "answered": True, "steps": [
        {"content": [_text("답대로 옮겼어요. 신호는 두 종목 종가가 원장에 20일 이상 쌓여야 계산돼요."),
                     _tool("submit_translation", {
            "status": "draft", "spec": {"kind": "PAIR_SWITCH", "symbol_a": "005930", "symbol_b": "069500",
                                        "lookback_days": 20, "threshold_pct": "1", "weight_pct": "20"},
            "mapping": [{"quote": "삼성전자와 KODEX 200", "field": "symbol_a / symbol_b", "value": "005930 / 069500"},
                        {"quote": "평소보다", "field": "lookback_days", "value": "20"},
                        {"quote": "1% 넘게 벌어지면", "field": "threshold_pct", "value": "1"},
                        {"quote": "비싼 쪽을 팔고 싼 쪽을 산다", "field": "kind", "value": "PAIR_SWITCH"},
                        {"quote": "(답) 총자산의 20%", "field": "weight_pct", "value": "20"}],
            "note": "'숏'은 보유분 매도로만 옮겼어요(공매도 없음). 허용 폭 0.5%p는 기본값이에요."}, 2)],
         "output_tokens": 520}]},
)


def _sample_reply(system, messages, tools):
    from .ai_worker import scenes
    first = messages[0]["content"]
    if "가격 괴리가" in first:
        return scenes(list(PAIR_SCENES))(system, messages, tools)
    rounds = sum(1 for m in messages if m["role"] == "assistant")
    if "익금불산입" in first:
        return _dev_reply(messages, rounds)
    for key, steps in AI_SCRIPT:
        if key in first:
            return steps[min(rounds, len(steps) - 1)]
    return {"content": [_text("샘플에 녹화한 답이 없어요.")]}


# 개발 요청 (R-158): 현업 둘(이자금·김운용)이 요청하고, 이 PC 사용자가 IT(개발 담당), 최재무가 배포 승인권자예요.
# DR-0001 끝까지(종료) · DR-0002 보완 요청 · DR-0003 테스트 요청(검수자 김운용) · DR-0004 제도 도입(AI 해석서를 녹화 답으로 받고
# 회의록까지, 설계 확정을 눌러 볼 수 있음) · DR-0005 접수 대기. 개발은 시스템 밖이라 PR 번호·커밋은 꾸민 값이에요.
DEV_TRIAL = ("시산표(STP-3300)를 월말마다 엑셀로 받아 결산 파일에 붙여요. 지금은 화면을 복사해 붙이고 숫자 서식을 손으로 고쳐요.\n"
             "월말 기준일 시산표를 엑셀로 내보내기 해 주세요. 분류 합계 줄도 같이요.")
DEV_ERP = ("ERP 전표 내보내기에 부서코드 열을 더해 주세요. 사업부마다 회계 시스템의 부서코드가 달라서 지금은 내려받은 뒤 "
           "엑셀에서 손으로 채워요. 장부의 사업부로 부서코드가 정해지면 돼요.")
DEV_WHT = "배당 입금 화면에서 원천징수세를 직접 고칠 수 있게 해 주세요."
DEV_DIVIDEND = (
    "법인세법 제18조의2(내국법인 수입배당금 익금불산입)에 따라 피투자회사 지분율 구간별로 배당금의 30%·80%·100%를 익금에 "
    "넣지 않아요. 지금은 배당금수익(4030) 한 계정에 모두 잡혀서 연말 세무조정 때 재무팀이 엑셀로 종목마다 지분율을 다시 찾아 "
    "나눠요.\n\n"
    "1) 계정과목 4030 아래 세목 4031(익금불산입 30%), 4032(80%), 4033(100%)은 STP-4500에서 이미 만들었어요.\n"
    "2) 배당 인식 때 종목의 배당기준일 지분율 구간에 맞는 세목으로 분개되게 해 주세요(사용자 모형 조건에 지분율이 없어요).\n"
    "3) 3개월 이상 계속 보유 요건을 못 채운 배당은 익금불산입 대상에서 빼야 해요.\n"
    "4) 연말에 종목별 익금불산입 금액 명세를 화면·엑셀로 보고 싶어요.\n\n"
    "바라는 결과: 세무조정 명세 엑셀을 손으로 만들지 않기, ERP 전표에 세목 계정.")
DEV_TRANSFER = ("장부 간 자금 대체를 지금은 한 사람이 바로 처리해요. 주문처럼 결재 요청과 다른 사람의 승인을 거치게 해 주세요. "
                "1회 한도는 법인이 정하고 넘으면 승인권자 둘이 필요했으면 해요.")
DEV_MEETING = ("12/12 재무·IT 회의 (이자금, 최재무, IT)\n"
               "- 대안 1(지분율 구간 기준정보 + 사용자 모형 조건)로 가요. 원장 계산은 4030 그대로, 출력만 세목.\n"
               "- 지분율은 법인 전체(모든 계좌 합) 기준, 배당기준일 현재. 재무팀이 분기마다 넣어요.\n"
               "- 3개월 보유 요건은 원장 매수일(이동평균이라 가장 늦은 매수일)로 보수적으로 판단해요.\n"
               "- 지급이자 차감(제18조의2 ②)은 이번 범위에서 빼요.")


def _dev_reply(messages, rounds):
    """개발 해석의 녹화 답: 처음엔 소스·스펙을 찾고, 찾은 결과(파일:줄)로 해석서를 내요. 줄 번호는 그때 소스에서 찾은 그대로라
    소스가 바뀌어도 맞아요."""
    import json
    if rounds == 0:
        return {"content": [_text("요청서의 배당 인식 분개와 사용자 모형 조건이 지금 어떻게 돼 있는지부터 찾아볼게요."),
                            _tool("source_search", {"pattern": "JT-6001", "path": "src/ministp/journal_templates.py"}),
                            _tool("source_search", {"pattern": "DIVIDEND_INCOME =", "path": "src/ministp/accounting.py"}, 2),
                            _tool("spec_rule", {"rule": "R-153"}, 3)]}
    if rounds > 2:      # 해석서가 두 번 거절되면 멈춰요 (샘플이 끝없이 돌지 않게)
        return {"content": [_text("근거를 확인하지 못해 해석서를 내지 못했어요.")]}
    found = {}
    for m in messages:
        if m["role"] != "user" or isinstance(m["content"], str):
            continue
        for part in m["content"]:
            try:
                out = json.loads(part.get("content") or "{}")
            except (TypeError, ValueError):
                continue
            if out.get("hits"):
                found[out["pattern"]] = out["hits"][0]["ref"]
            elif out.get("rule"):
                found["rule"] = out["rule"]
    jt = found.get("JT-6001", "STP-4500")
    acct = found.get("DIVIDEND_INCOME =", "STP-4500")
    it = {
        "status": "draft",
        "summary": "수입배당금 익금불산입(법인세법 제18조의2): 배당 인식 때 피투자회사 지분율 구간(30%·80%·100%)에 맞는 세목 "
                   "4031~4033으로 나눠 분개하고, 3개월 보유 요건을 못 채운 배당은 빼고, 연말에 종목별 명세를 보고 싶어요.",
        "facts": [
            {"text": "배당 인식 분개 모형 JT-6001은 미수배당금 / 배당금수익 한 줄로 잡아요. 종목·지분율에 따라 줄이 갈리지 않아요.",
             "ref": jt},
            {"text": "배당금수익은 기본 계정 4030 하나예요. 원장·시산표·verify는 기본 계정으로만 계산해요.", "ref": acct},
            {"text": "세목 계정·사용자 모형은 분개 조회·ERP 전표에만 나가고 원장 계산은 기본 계정이에요(12/12 결정). 사용자 모형 "
                     "조건은 자산 유형·시장뿐이라 지분율로 모형을 고를 수 없어요.", "ref": found.get("rule", "R-153")},
            {"text": "세목 4031~4033은 분개 모형·계정과목 화면에서 만들 수 있어요.", "ref": "STP-4500"},
        ],
        "options": [
            {"title": "지분율 구간 기준정보 + 사용자 모형 조건", "approach":
                "피투자회사(종목)마다 지분율을 적용 시작일과 함께 쌓는 기준정보를 두고, 사용자 모형 조건에 '익금불산입 구간'을 더해 "
                "배당 인식(JT-6001)·입금(JT-6002) 때 세목 4031~4033 모형이 골라지게 해요. 원장 계산은 4030 그대로이고 분개 조회·"
                "ERP 전표만 세목이에요. 연말 명세는 배당 이벤트 × 그날 구간으로 계산하는 조회 화면 하나.",
             "ledger_change": False, "schema_change": True, "size": "M",
             "risks": "지분율을 사람이 넣어야 해요(공시 연동은 다음). 3개월 보유 판단의 기준(매수일)을 정해야 해요.",
             "recommended": True},
            {"title": "원장 계정을 세목으로 분리", "approach":
                "원장 엔진이 배당수익을 4031~4033으로 직접 나눠 분개해요. 시산표·순자산도 세목으로.",
             "ledger_change": True, "schema_change": True, "size": "L",
             "risks": "원장 계정 체계가 바뀌어 대사·시산표·속성 시험·운영 DB 이행을 모두 다시 봐야 해요. R-153 결정과 어긋나요.",
             "recommended": False},
            {"title": "연말 명세 보고서만", "approach": "분개는 그대로 두고 연말에 배당 이력과 지분율로 명세 엑셀만 만들어요.",
             "ledger_change": False, "schema_change": False, "size": "S",
             "risks": "ERP 전표에는 세목이 안 나가 회계 시스템에서 손으로 나눠야 해요.", "recommended": False},
        ],
        "impact": {"tables": ["피투자회사 지분율 이력 표(새로, append-only)", "journal_template_versions 조건 열"],
                   "logic": ["journal_master.Book.pick: 구간 조건", "배당 인식 때 3개월 보유 판단"],
                   "screens": ["STP-4500 사용자 모형 조건", "지분율 입력 화면(기준정보)", "연말 익금불산입 명세 조회"],
                   "rules": ["R-153 (4) 고르기에 구간 조건 추가", "새 규칙: 지분율 이력·3개월 보유"],
                   "tests": ["구간별 세목 분개", "3개월 미달 배당 제외", "원장 합계는 4030 그대로"]},
        "questions": ["지분율은 법인 전체(모든 계좌 합) 기준인가요, 계좌별인가요?",
                      "3개월 계속 보유 요건은 원장 매수일로 판단해도 되나요? 이동평균이라 일부 매도 뒤 다시 산 경우가 애매해요.",
                      "지급이자 차감(제18조의2 ②)도 이번 범위에 넣을까요?"],
    }
    return {"content": [_text("해석서를 냈어요. 대안 1을 추천하고, 정할 것 세 가지를 확인 질문으로 남겼어요."),
                        _tool("submit_interpretation", it, 9)], "output_tokens": 900}


def _sample_dev(conn, day: dt.date) -> int:
    """개발 요청 샘플 다섯 건. DR-0004는 AI 해석을 맡겨 둬서(대기) 뒤의 작업자가 해석서를 써요. 그 요청번호를 돌려줘요."""
    from . import approval, dev
    me = audit.os_user()
    with audit.acting_as("SYSTEM", "choi.cfo"):
        for uid, right in (("lee.fin", "DEV_REQUEST"), ("kim.trader", "DEV_REQUEST"), (me, "DEV_IT"),
                           ("choi.cfo", "DEV_RELEASE")):
            approval.grant(conn, uid, right, day, reason="샘플: 개발 요청 흐름 (R-158)")
    with audit.acting_as("SYSTEM", "lee.fin"):
        r1 = dev.add(conn, "시산표 월말 잔액 엑셀", "SCREEN", DEV_TRIAL, day, related="STP-3300")
    with audit.acting_as("SYSTEM", me):
        dev.accept(conn, r1.no, day)
        dev.skip_ai(conn, r1.no, "샘플: 화면에 내보내기 하나를 붙이는 일이라 해석 없이 진행", day)
        dev.design(conn, r1.no, "STP-3300 그리드 머리에 엑셀 내보내기를 붙여요. 분류 합계 줄 포함, 스키마 변경 없음.", day)
        dev.develop(conn, r1.no, day, pr_no=150, branch="claude/trial-balance-excel")
        dev.request_test(conn, r1.no, day, message="11월 말 기준일로 받아서 합계를 맞춰 봐 주세요")
    with audit.acting_as("SYSTEM", "lee.fin"):
        dev.test_result(conn, r1.no, True, "샘플: 11월 말 시산표와 합계가 같아요", day)
    with audit.acting_as("SYSTEM", "choi.cfo"):
        dev.approve_release(conn, r1.no, day, message="샘플: 화면만 바뀌어 바로 배포")
    with audit.acting_as("SYSTEM", me):
        dev.deploy(conn, r1.no, day, commit="3e0865e1", migrations=["0001_initial"], spec_version="1.22",
                   erd_version="2.26", verify={"ok": True, "checks": 18, "bad": 0}, note="샘플: 장 마감 뒤 배포")
    with audit.acting_as("SYSTEM", "lee.fin"):
        dev.close(conn, r1.no, day, message="샘플: 운영에서 받아 봤어요")
        r2 = dev.add(conn, "배당 입금 원천징수 직접 수정", "SCREEN", DEV_WHT, day, related="R-57")
    with audit.acting_as("SYSTEM", "kim.trader"):
        r3 = dev.add(conn, "ERP 전표에 부서코드 열", "INTERFACE", DEV_ERP, day, related="R-109 STP-4420")
    with audit.acting_as("SYSTEM", me):
        dev.accept(conn, r3.no, day)
        dev.skip_ai(conn, r3.no, "샘플: 법인 매핑(R-109)에 열 하나를 더하는 일", day)
        dev.design(conn, r3.no, "사업부 공통코드에 ERP 부서코드를 붙이고 erp export에 열을 더해요.", day)
        dev.develop(conn, r3.no, day, pr_no=151, branch="claude/erp-dept-code")
        dev.request_test(conn, r3.no, day, message="이번 달 전표를 내려받아 부서코드가 맞는지 봐 주세요")
        dev.ret(conn, r2.no, "샘플: 어떤 경우에 고치는지(증권사 오류, 세율 변경)와 누가 확인하는지 적어 주세요", day)
    with audit.acting_as("SYSTEM", "lee.fin"):
        r4 = dev.add(conn, "수입배당금 익금불산입 구분", "POLICY", DEV_DIVIDEND, day,
                     related="4030 4031 4032 4033 JT-6001 STP-4500 R-153", due_date=dt.date(day.year + 1, 1, 1))
        dev.add_evidence(conn, r4.no, "COMMENT", day, title="참고 조문",
                         body="법인세법 제18조의2 ① 지분율 50% 이상 100%, 20% 이상 50% 미만 80%, 20% 미만 30%")
    with audit.acting_as("SYSTEM", me):
        dev.accept(conn, r4.no, day, message="샘플: 세무조정과 원장이 걸려 AI 해석부터 받아요")
        dev.request_ai(conn, r4.no, day, note="원장 계산을 바꾸지 않는 대안이 있는지 먼저 봐 주세요")
    with audit.acting_as("SYSTEM", "kim.trader"):
        dev.add(conn, "장부 간 자금 대체 결재 추가", "CONTROL", DEV_TRANSFER, day)
    return r4.no


def _sample_ai(conn, calendar, fees, first: dt.date, day: dt.date) -> None:
    from psycopg.conninfo import make_conninfo

    from . import ai_ops, ai_worker, approval, blocks, mandates, strategy_lab
    from . import strategy_ops as so
    from .agent_tools import ReadTools
    me = audit.os_user()
    with audit.acting_as("SYSTEM", "choi.cfo"):     # 업무 통제는 권한 관리 (R-130)
        approval.grant(conn, me, "AI_ADMIN", day, reason="샘플: 이 PC 사용자가 AI 운영 화면(STP-9400)을 써 볼 수 있게")
        approval.grant(conn, me, "SYS_ADMIN", day, reason="샘플: 이 PC 사용자가 시스템 상태 화면(STP-0700)을 볼 수 있게")
        ai_ops.set_company(conn, "C0001", day, reason="샘플: 시범 운영", ai_enabled=True, external_llm=True,
                           mandates_allowed=True)
    with audit.acting_as("SYSTEM", me):             # 운영은 AI 운영 권한
        ai_ops.set_limit(conn, "ALL", "", 200, 50_000, "샘플: 하루 상한", day)
        ai_ops.set_model(conn, "ASK", "claude-sonnet-5-5", "medium", 8000, "샘플: 질문은 단가 낮은 모델로", day)
    with audit.acting_as("SYSTEM", "kim.trader"):
        t3 = so.add(conn, DEFAULT_ACCOUNT, "삼성전자 최대 편입 (AI 번역)", day)
        t4 = so.add(conn, DEFAULT_ACCOUNT, "PER·PBR 저평가 추천", day)
        ai_ops.submit(conn, "TRANSLATE", AI_TRANSLATE_T003, day, strategy_id=t3, screen_id="STP-8100")
        ai_ops.submit(conn, "TRANSLATE", AI_TRANSLATE_VALUE, day, strategy_id=t4, screen_id="STP-8100")
        ai_ops.submit(conn, "ASK", AI_OPINION_1, day, account_id=DEFAULT_ACCOUNT, screen_id="STP-9100")
        o2 = ai_ops.submit(conn, "ASK", AI_OPINION_2, day, account_id=DEFAULT_ACCOUNT, strategy_id="T001",
                           screen_id="STP-9100")
    with audit.acting_as("SYSTEM", me):
        ai_ops.submit(conn, "ASK", AI_ASK, day, account_id=DEFAULT_ACCOUNT, screen_id="STP-9100")
        ai_ops.submit(conn, "TRANSLATE", AI_TRANSLATE_VAGUE, day, strategy_id=t3, screen_id="STP-9100")
        ai_ops.submit(conn, "CHECK", "claude-sonnet-5-5", day, screen_id="STP-9400")
        ai_ops.submit(conn, "ACTION", AI_ACTION, day, account_id=DEFAULT_ACCOUNT, screen_id="STP-9100")
        ai_ops.submit(conn, "ASK", AI_EXCEL, day, account_id=DEFAULT_ACCOUNT, screen_id="STP-9100")
    dev_no = _sample_dev(conn, day)
    tools = ReadTools(make_conninfo(conn.info.dsn, password=conn.info.password or None), calendar, fees,
                      today=lambda: day)
    ai_worker.serve(conn, ai_worker.ReplayProvider(_sample_reply), read_tools=tools, once=True, wid="sample-worker",
                    today=lambda: day, log=lambda *_: None)
    with audit.acting_as("SYSTEM", "kim.trader"):     # 페어: 기간·몫을 물어 오면 답을 달아 이어서 (R-166)
        t5 = so.add(conn, DEFAULT_ACCOUNT, "삼성전자·KODEX 200 페어", day)
        pair = ai_ops.submit(conn, "TRANSLATE", AI_TRANSLATE_PAIR, day, strategy_id=t5, screen_id="STP-8100")
    ai_worker.serve(conn, ai_worker.ReplayProvider(_sample_reply), read_tools=tools, once=True, wid="sample-worker",
                    today=lambda: day, log=lambda *_: None)
    with audit.acting_as("SYSTEM", "kim.trader"):
        ai_ops.answer(conn, pair.job_date, pair.job_no, AI_PAIR_ANSWER, day)
    ai_worker.serve(conn, ai_worker.ReplayProvider(_sample_reply), read_tools=tools, once=True, wid="sample-worker",
                    today=lambda: day, log=lambda *_: None)
    with audit.acting_as("SYSTEM", me):     # 해석서의 확인 질문을 회의로 정하고 회의록을 남겨요 (설계 확정은 화면에서 눌러 봐요)
        from . import dev
        dev.add_evidence(conn, dev_no, "MEETING", day, title="익금불산입 구분 방향 회의", body=DEV_MEETING)
    with audit.acting_as("SYSTEM", "choi.cfo"):
        ai_ops.review(conn, o2.job_date, o2.job_no, "HOLD", "샘플: 다음 주 변동성 보고 다시 봐요", day)
    with audit.acting_as("SYSTEM", me):
        blocks.set_status(conn, "K001", "NEED_DATA", "샘플: 재무 EPS·BPS 출처(DART 재무 또는 유료 데이터)부터 정해야 해요", day)
    with audit.acting_as("SYSTEM", "kim.trader"):
        m = mandates.request(conn, "T001", day, daily_value=5_000_000, daily_orders=2, valid_from=day,
                             valid_to=day + dt.timedelta(days=90), note="샘플: 석 달 시범 위임")
        try:    # 원장에 그 종목 종가(평가)가 없는 짧은 샘플이면 실험은 건너뛰어요
            strategy_lab.run(conn, "T001", day, date_from=first, date_to=day, capital=100_000_000)
        except strategy_lab.LabError:
            pass
    with audit.acting_as("SYSTEM", "choi.cfo"):
        mandates.approve(conn, m.mandate_id, day, "샘플: 하루 500만 원, 두 건까지")
    _sample_mcp(conn, tools, day)


def _sample_mcp(conn, tools, day: dt.date) -> None:
    """MCP 호출 기록 (R-116·R-130): 운용역이 Claude 데스크톱에서 `ministp mcp`의 도구를 부른 하루. 계좌 권한이 없는 사람의
    호출은 막음으로 남아요. 호출 시각은 그날 오후예요."""
    from . import mcp_guard
    from .agent_tools import ToolFailure
    seoul = dt.timezone(dt.timedelta(hours=9))
    at = iter(dt.datetime.combine(day, dt.time(16, 40 + i), seoul) for i in range(10))
    trader = mcp_guard.McpGuard(tools, user="kim.trader", session_id="mcp-sample-kim", client="claude-ai",
                                clock=lambda: next(at))
    trader.accounts()
    trader.run("holdings", {}, DEFAULT_ACCOUNT)
    trader.run("trial_balance", {}, DEFAULT_ACCOUNT)
    trader.run("guide_limits", {}, DEFAULT_ACCOUNT)
    trader.run("pair_spread", {"symbol_a": "005930", "symbol_b": "069500", "days": 30}, DEFAULT_ACCOUNT)
    viewer = mcp_guard.McpGuard(tools, user="lee.viewer", session_id="mcp-sample-lee", client="claude-code",
                                clock=lambda: next(at))
    try:
        viewer.run("holdings", {}, DEFAULT_ACCOUNT)
    except ToolFailure:
        pass


def _sample_announcements(conn, day: dt.date) -> None:
    """공지 캘린더(R-153): 특정일 공통 공지(수능일 개장 지연 같은 일)와 조건 공지 하나씩."""
    from . import announcements as an
    base = dict(body="", account_id=None, on_date=None, until_date=None, repeat="NONE", source=None, filters={},
                shift_days=0)
    an.add(conn, "sample", **{**base, "title": "수능일 개장 1시간 지연", "scope": "COMMON", "method": "DATE",
                              "on_date": day + dt.timedelta(days=7), "level": "IMPORTANT",
                              "body": "대학수학능력시험일이라 정규장이 10:00~16:30이에요."})
    an.add(conn, "sample", **{**base, "title": "분기 동시만기 2영업일 전", "scope": "COMMON", "method": "RULE",
                              "source": "DERIV_EXPIRY", "filters": {"quarter": "Y"}, "shift_days": -2,
                              "level": "WARN"})


def _sample_allocation(conn, calendar, fees, day: dt.date) -> None:
    """장부 배분 (R-120, 12/4 사용자: 샘플에서 장부 배분 메뉴가 열리지 않음): 두 번째 계좌를 배분 Y로 바꾸고 장부 둘
    (단기 운용 FVPL, 전략 투자 FVOCI)과 기본 비율표(기본 장부 60 : 단기 운용 40)를 만들어요. 그날 결재 요청 둘:
    비율표로 나누는 매수 한 줄, 단기 운용 장부에 다 넣는 매수 한 줄(전략 투자 장부는 비어 있어요). 그 전의 체결은 기본 장부 몫 그대로예요."""
    from decimal import Decimal

    from . import allocation, approval
    from .ticks import tick_size
    if not conn.execute("select 1 from trading_accounts where account_id = 'A0002'").fetchone():
        return
    books = _books(conn, calendar, fees, "A0002")
    with audit.acting_as("SYSTEM", "choi.cfo"):
        allocation.set_uses_books(conn, "A0002", True, "샘플: 보유 목적별 장부 운용", ledger=books.ledger)
        default = allocation.default_book(conn, "A0002")
        short = allocation.add_book(conn, "A0002", "FVPL", "단기 운용", opened_on=day)
        allocation.add_book(conn, "A0002", "FVOCI", "전략 투자", opened_on=day)
        allocation.add_ratio(conn, "A0002", "기본 6:4", {default.book_id: Decimal(60), short.book_id: Decimal(40)},
                             make_default=True)
    books = _books(conn, calendar, fees, "A0002")
    prices = {i.symbol: p for i, p in SAMPLE_INSTRUMENTS} | approval.account_state(books, day).prices

    def line(symbol, qty):
        tick = tick_size(prices[symbol], books.instruments[symbol].asset_type)
        return approval.Line(symbol, Side.BUY, qty, prices[symbol] // tick * tick)

    with audit.acting_as("SYSTEM", "kim.trader"):
        approval.submit(books, day, day, [line("069500", 10)])                               # 기본 비율표로 6:4
        approval.submit(books, day, day, [line("360750", 6)], allocations=[{short.book_id: 6}])


def _sample_group(conn, calendar, fees, day: dt.date) -> None:
    """그룹 공동 매수 (R-127): 기본 계좌 200만 원, 두 번째 계좌 100만 원으로 KODEX 200 60 : TIGER 미국S&P500 40
    바스켓을 나눈 그룹 주문 G0001 하나. 두 요청 모두 결재 대기라 그룹은 승인 대기예요. 계좌가 하나면 만들지 않아요."""
    from decimal import Decimal

    from . import approval, group_orders
    from .basket import PriceBasis, Target
    if not conn.execute("select 1 from trading_accounts where account_id = 'A0002'").fetchone():
        return
    # 그날 종가가 있으면 그 값, 짧은 샘플에서 종가가 없을 때만 처음 가격. 처음 가격을 그대로 쓰면 40일 샘플에서
    # 값이 5% 넘게 벌어져 두 번째 계좌의 투자 지침(지정가 괴리 5%)에 걸려 sample-db가 멈췄어요 (12/14).
    base = {i.symbol: p for i, p in SAMPLE_INSTRUMENTS} | approval.account_state(
        _books(conn, calendar, fees, "A0002"), day).prices
    targets = [Target("069500", Decimal(60), base["069500"]), Target("360750", Decimal(40), base["360750"])]
    with audit.acting_as("SYSTEM", "kim.trader"):
        group_orders.submit(conn, calendar, fees, day, day, {DEFAULT_ACCOUNT: 2_000_000, "A0002": 1_000_000}, targets,
                            Side.BUY, PriceBasis.CURRENT, now=dt.datetime.combine(day, dt.time(10, 0)))


def _sample_limits(conn, calendar, fees, day: dt.date) -> None:
    """투자 지침 (R-107): 기본 지침 G01(db-init이 만들고 기본 계좌를 매핑)에 한 달 전부터의 한도를 넣고, 오늘 총
    투자한도를 올려요. 사용자가 만든 한도 종류(주요주주 지분율, 위반 기준 10%)를 하나 더하고, 외부 한도까지 건 G02를
    만들어 두 번째 계좌에 매핑해요. G02는 지분율 종류가 둘이라 더 엄한 쪽이 걸려요. 한 종목만 사는 연습 계좌는 등록
    때의 지침 없음(G00) 그대로 둬요. 샘플 요청은 이미 만들어 둔 뒤라 그대로예요."""
    from . import approval, limits
    state = approval.account_state(_books(conn, calendar, fees), day)
    since = day - dt.timedelta(days=28)
    room = -(-(state.total_assets * 12 // 10) // 10_000_000) * 10_000_000   # 총자산의 120%를 천만 원 단위로 올림
    opened = dict(conn.execute("select account_id, opened_on from trading_accounts"))
    with audit.acting_as("SYSTEM", "choi.cfo"):
        for kind, value, why in (("TOTAL_STOCK", room - 10_000_000, "투자 지침 제정"),
                                 ("DAILY_BUY", 50_000_000, "투자 지침 제정: 하루 매수 5천만 원")):
            limits.set_limit(conn, "G01", kind, value, since, why, day)
        limits.set_limit(conn, "G01", "TOTAL_STOCK", room, day, "샘플: 자금 대체 반영해 한도 상향", day)
        limits.add_kind(conn, "MAJOR_HOLDER", "주요주주 지분율", "OWNERSHIP", day, 10,
                        "10% 이상이면 주요주주: 소유상황 보고, 단기매매차익 반환", "샘플: 사용자가 만든 한도 종류")
        limits.add_guide(conn, "G02", "소형주 주의 지침", day, "샘플: 시장 영향을 함께 보는 지침")
        start = min(since, opened.get("A0002", since))
        for kind, value, why in (("SYMBOL_WEIGHT", 20, "샘플: 종목당 20%"),
                                 ("ORDER_VALUE", 5_000_000, "샘플: 한 줄 5백만 원"),
                                 ("OWNERSHIP", "0.01", "샘플: 상장주식수의 0.01% (실제는 5% 보고선 아래로)"),
                                 ("PRICE_DEVIATION", 5, "샘플: 현재가 ±5%"),
                                 ("MAJOR_HOLDER", 8, "샘플: 주요주주 선 10%에서 2%p 아래"),
                                 ("VOLUME_SHARE", 5, "샘플: 전일 거래량의 5%"),
                                 ("FLAGGED_BUY", "on", "샘플: 관리·경고 종목 매수 금지")):
            limits.set_limit(conn, "G02", kind, value, start, why, day)
        if "A0002" in opened:
            limits.assign(conn, "A0002", "G02", max(start, opened["A0002"]), "샘플: 소형주 편입 계좌", day)


# 채권 (ERD v2.39~v2.41, R-134·R-140~R-142): 국고채 세 종목의 발행 조건과 현금흐름표, 그리고 기본 계좌의 매매예요.
# 잔존만기가 달라 호가단위가 종목마다 다르게 보여요. 둘째 날 두 종목을 사고(둘째 종목은 9/10에 이표가 들어와요)
# 마지막 날 첫 종목의 절반을 팔아요(채권 주문 화면이 그날 주문을 보여 줘요). 종목번호와 종목명, 가격은 지어낸 값이에요.
SAMPLE_BONDS = [  # (종목번호, 종목명, 발행일, 만기일, 표면이율 %, 경과이자를 뺀 가격)
    ("KR103501GE64", "국고03250-2906(26-4)", dt.date(2026, 6, 10), dt.date(2029, 6, 10), "3.25", "9990"),
    ("KR103502GE30", "국고03500-3603(26-2)", dt.date(2026, 3, 10), dt.date(2036, 3, 10), "3.5", "10050"),
    ("KR103501GD99", "국고02875-2712(25-9)", dt.date(2025, 12, 10), dt.date(2027, 12, 10), "2.875", "9960"),
]
SAMPLE_BOND_BUYS = (6_000_000, 10_000_000)   # 앞의 두 종목을 사는 액면


def _sample_bonds(conn) -> None:
    from decimal import Decimal

    from .bonds import BondIssue
    with audit.acting_as("SYSTEM", "sample"):
        for isin, name, issued, maturity, rate, _ in SAMPLE_BONDS:
            bond_issues.register(conn, BondIssue(isin, name, issued, maturity, Decimal(rate)), "샘플", "sample")


def _bond_prices(broker: SimBroker, day: dt.date) -> None:
    """그날의 채권 가격: 지어낸 '경과이자를 뺀 가격'에 그날의 경과이자를 더해 호가단위로 내려요."""
    from decimal import Decimal

    from . import bonds
    for isin, *_, clean in SAMPLE_BONDS:
        issue, flows = broker.bonds[isin]
        tick = bonds.tick_size(issue, day)
        dirty = Decimal(clean) + Decimal(bonds.accrued_interest(flows, 1_000_000, day)) / 100
        broker.bond_prices[isin] = str((dirty // tick) * tick)


def _bond_trade(books: Books, broker: SimBroker, day: dt.date, isin: str, side: Side, face: int) -> None:
    cid = bond_orders.place(books, broker, day, isin, side, face, broker.bond_prices[isin])
    order_no = next(o.order_no for o in bond_orders.orders(books, day) if o.client_id == cid)
    broker.fill_bond(order_no)      # 그날 마감(daily)이 체결을 원장에 반영해요


# ETF 구성종목 (ERD v2.47, R-154): 마지막 날 KIS에서 받은 모양(상위 줄 + 기타)과, 069500은 같은 날 KRX 엑셀(전체)도.
# 비중과 금액은 지어낸 값이에요.
def _sample_etf_pdf(conn, day: dt.date) -> None:
    import hashlib

    from . import etf_pdf
    from .etf_pdf import Item
    tops = {"069500": ([("005930", "삼성전자", 31.45, 1_306_991_700), ("000660", "SK하이닉스", 24.65, 1_044_832_000),
                        ("402340", "SK스퀘어", 2.41, 102_672_000)], 201),
            "360750": ([("US0378331005", "APPLE INC", 7.1, 0), ("US5949181045", "MICROSOFT CORP", 6.5, 0)], 503)}
    with audit.acting_as("SYSTEM", "choi.cfo"):
        for sym, (rows, count) in tops.items():
            items = [Item(c[:6] if len(c) == 6 else None, n, None, v or None, w) for c, n, w, v in rows]
            items.append(Item(None, f"기타 ({count - len(rows)}종목)", None, None,
                              round(100 - sum(w for *_, w, _v in rows), 4), True))
            etf_pdf._insert(conn, sym, day, "KIS", hashlib.sha256(f"sample-kis-{sym}".encode()).hexdigest(), items,
                            reported=count)
        full = [Item("005930", "삼성전자", 18_407, 1_306_897_000, 31.40), Item("000660", "SK하이닉스", 5_804, 1_044_720_000, 24.60),
                Item(None, "원화예금", None, 1_000_000, 0.02)]
        etf_pdf._insert(conn, "069500", day, "KRX", hashlib.sha256(b"sample-krx-069500").hexdigest(), full, reported=3)


# 기관 정보 (ERD v2.23, R-113·109): 증권사·운용사·평가사·신평사를 손으로 등록하고 ETF를 운용사에 연결해요. 첫날
# 받은 DART 파일(삼성전자 한 줄)은 적용해 두고, 마지막 날 받은 금융위 목록은 차이 확인 중으로 남겨 STP-4701에서
# 적용·버리기를 해 볼 수 있게 해요. 번호는 모두 지어낸 값이에요.
def _sample_institutions(conn, first: dt.date, last: dt.date) -> None:
    import io
    import json
    import zipfile

    from . import institutions as inst
    with audit.acting_as("SYSTEM", "choi.cfo"):
        if inst.find_by_id(conn, "BROKER_CODE", "KIS") is None:
            inst.add(conn, "FIN", "FS", "한국투자증권㈜", "BROKER", first, "샘플: 모의 계좌 증권사", ids={"BROKER_CODE": "KIS"})
        for symbol, name in (("069500", "삼성자산운용㈜"), ("360750", "미래에셋자산운용㈜")):
            am = inst.add(conn, "FIN", "FA", name, "ASSET_MANAGER", first, "샘플: ETF 운용사")
            inst.link_issuer(conn, symbol, am, first, "샘플: ETF는 DART에 없어 손으로 연결")
        for name, role, why, listing in (("KIS자산평가㈜", "VALUATION", "샘플: 채권·비상장 평가", None),
                                         ("한국기업평가㈜", "RATING", "샘플: 신용평가", ("KOSDAQ", "034950"))):
            i = inst.add(conn, "BIZ", "BK", name, role, first, why)     # 금융 및 보험업 (KSIC 대분류 K)
            inst.set_industry(conn, i, "66199", "그 외 기타 금융 지원 서비스업", first, "샘플: 하는 일은 업종으로",
                              business_type="서비스")
            if listing:
                inst.set_listing(conn, i, *listing, first, "샘플: 상장은 구분과 따로 이력으로")

        xml = ("<result><list><corp_code>00126380</corp_code><corp_name>삼성전자</corp_name>"
               "<stock_code>005930</stock_code><modify_date>20260101</modify_date></list></result>")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("CORPCODE.xml", xml.encode("utf-8"))
        cos = [("한국투자증권", "1101110000001", "1168100001", "00100001", "243"),
               ("삼성자산운용", "1101110000002", "1168100002", "00100002", None),
               ("미래에셋자산운용", "1101110000003", "1168100003", "00100003", None)]
        page = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"totalCount": len(cos), "items": {
            "item": [{"fncoNm": n, "crno": c, "bzno": b, "fssCorpUnqNo": f, "mntrFcnFncoCd": k}
                     for n, c, b, f, k in cos]}}}}, ensure_ascii=False).encode("utf-8")
        company = json.dumps({"status": "000", "message": "정상", "corp_code": "00126380", "corp_name": "삼성전자(주)",
                              "stock_code": "005930", "corp_cls": "Y", "induty_code": "264"}).encode("utf-8")
        for source, day, parts in (("DART", first, [buf.getvalue(), company]), ("FSC", last, [page])):
            kept = inst.Kept(source, day, dt.datetime.combine(day, dt.time(8, 30)), inst._sha_of(parts), parts)
            load_id, _ = inst.stage(conn, kept, day)
            if source == "DART" and load_id is not None:
                inst.apply(conn, load_id, first)


def _sample_disclosures(conn, calendar, first: dt.date, last: dt.date) -> None:
    """공시 보고 일정 (R-123): 기본 법인의 특별관계자(대표이사)가 삼성전자를 들고 있어 법인 보유와 합쳐 5%를 넘은 날과
    1%p 더 늘어난 날을 찾아요. 첫 사건은 DART 접수번호로 닫고, 둘째는 보고 대기로 둬요. 상장주식수는 샘플 마스터의
    100만 주예요. 실제 보유가 아니에요."""
    from . import disclosures
    company = disclosures.company_of(conn, DEFAULT_ACCOUNT)
    up = calendar.add_business_days(first, 2)
    step = max(up, calendar.add_business_days(last, -2))
    with audit.acting_as("SYSTEM", "choi.cfo"):
        disclosures.set_purpose(conn, company, "GENERAL", last, reason="샘플: 배당 확대 요구 (일반투자)",
                                effective_from=first)
        disclosures.set_related(conn, company, "005930", "대표이사", 52_000, last, reason="샘플: 임원 보유 신고",
                                effective_from=up)
        disclosures.set_related(conn, company, "005930", "대표이사", 63_000, last, reason="샘플: 임원 추가 매수",
                                effective_from=step)
        found = disclosures.scan_range(conn, calendar, first, last, company, by="sample").found
        opened = [e for e in found if e.kind != "NONE" and e.event_date == up]
        if opened:
            disclosures.file(conn, opened[0].event_id, min(calendar.add_business_days(up, 3), last),
                             up.strftime("%Y%m%d") + "000101", last, "샘플: 대량보유 보고 (일반투자)")


# 시장 종목 마스터 (ERD v2.7): the three instruments the books use and a few made-up codes around them,
# loaded on three days so the history screens have something that changed. Not real market data, unless a real
# master fetched on this PC is given: then every listed symbol of it is there too, unchanged on the three days
# (the sample's own rows win where the codes meet, so the books keep their names).
def _master_row(symbol, name, market, group, **kw):
    from .master import MasterRow
    f = dict(isin=("KR7" + symbol + "000")[:12].ljust(12, "0"), base_price=0, lot=1, halted=False,
             liquidation=False, managed=False, warning="00", lock="00", spac=False, preferred="0", margin=40,
             listed_on=dt.date(2010, 1, 4), par_value=100 if group == "ST" else 0, prev_volume=40_000,
             listed_shares=1_000, market_cap=0, details=_sample_details(market, group))
    f.update(kw)
    if "market_cap" not in kw:   # 상장주수(천 주) × 기준가, 억 원
        f["market_cap"] = f["listed_shares"] * 1_000 * f["base_price"] // 100_000_000
    return MasterRow(symbol, f.pop("isin"), name, market, group, **f)


def _sample_details(market, group: str, **kw) -> dict:
    """마스터 파일의 나머지 항목(v2.34). 지어낸 값이에요."""
    from decimal import Decimal

    from .master import DETAILS
    stock = group == "ST"
    d = {col: (False if kind == "flag" else None) for col, _, kind, *_ in DETAILS}
    d.update(cap_size="2" if stock else "0", sector_l="0027" if stock else None, sector_m="0013" if stock else None,
             sector_s="0000" if stock else None, etp="0" if stock else "1", short_overheat="0", odd_lot=1,
             credit_ok=stock, credit_days=90 if stock else 0, collateral_loan=stock, stock_lending=stock,
             par_change="00", capital_change="00", krx=stock, krx300=stock, group_company="000",
             fiscal_month="12" if stock else None, capital=50_000_000_000 if stock else None,
             ipo_price=None, fin_base="202609" if stock else None, sales=12_345 if stock else None,
             op_profit=1_234 if stock else None, ord_profit=1_100 if stock else None,
             net_income=890 if stock else None, roe=Decimal("7.21") if stock else None)
    if market is Market.KOSPI:
        d.update(manufacturing=stock, kospi_member=stock, kospi100=stock, k200_sector="5" if stock else "0")
    else:
        d.update(venture=False, kosdaq150=stock)
    for col, _, _, kospi, kosdaq, _ in DETAILS:   # what the other market does not have stays empty
        if (kospi if market is Market.KOSPI else kosdaq) is None:
            d[col] = None
    d.update(kw)
    return d


def _sample_master(conn, first: dt.date, middle: dt.date, last: dt.date,
                   market: "Mapping[str, MasterRow] | None" = None) -> None:
    import hashlib

    from . import master_db
    from .master import KeptDay
    base = [_master_row(i.symbol, i.name, i.market, "ST" if i.asset_type is AssetType.STOCK else "EF",
                        base_price=int(price))
            for i, price in SAMPLE_INSTRUMENTS]
    base += [_master_row("900010", "샘플바이오", Market.KOSDAQ, "ST", listed_shares=18_000),
             _master_row("900020", "샘플스팩1호", Market.KOSDAQ, "ST", spac=True),
             _master_row("900030", "샘플리츠", Market.KOSPI, "RT"),
             _master_row("900040", "샘플전자", Market.KOSDAQ, "ST"),
             _master_row("900050", "샘플 ETN", Market.KOSPI, "EN")]
    by = {**(market or {}), **{r.symbol: r for r in base}}
    from dataclasses import replace
    days = [(first, by),
            (middle, {**by, "900010": replace(by["900010"], managed=True, listed_shares=19_500, base_price=12_400,
                                              details={**by["900010"].details, "short_overheat": "1"}),
                      "900020": replace(by["900020"], halted=True),
                      "900060": _master_row("900060", "샘플에너지", Market.KOSDAQ, "ST")}),
            (last, {**{k: v for k, v in by.items() if k != "900040"},
                    "900010": replace(by["900010"], managed=True, warning="01", listed_shares=19_500, base_price=13_100,
                                      details={**by["900010"].details, "short_overheat": "2",
                                               "short_sell_overheat": True}),
                    "900020": replace(by["900020"], halted=True),
                    "900030": replace(by["900030"], name="샘플오피스리츠"),
                    "900060": _master_row("900060", "샘플에너지", Market.KOSDAQ, "ST")})]
    done = None
    for day, rows in days:
        if done is not None and day <= done:   # a sample of a day or two: fewer loads
            continue
        done = day
        digest = {m: hashlib.sha256(f"{day}{m.value}{sorted(rows.items())}".encode()).hexdigest() for m in Market}
        master_db.load(conn, KeptDay(day, dt.datetime.combine(day, dt.time(8, 30)), digest), rows)


def _books(conn, calendar, fees, account_id: str = DEFAULT_ACCOUNT) -> Books:
    return load_books(conn, calendar, fees, account_id)


def _judge(conn, day: dt.date, item: str, account_id: str) -> None:
    rid = conn.execute("select id from recon_results where date = %s and item = %s and status = 'BREAK'"
                       " and account_id = %s order by id desc limit 1", (day, item, account_id)).fetchone()[0]
    resolve_break(conn, rid, Cause.FEE_DIFF, "샘플: 증권사 수수료 절사 차이로 판단")


class _Extra:
    """One extra account: its own simulated brokerage account and its own random stream."""

    def __init__(self, spec: SampleAccount, days: int, seed: int):
        self.spec, self.broker = spec, None
        self.rng = random.Random(f"{seed}-{spec.account_id}")
        self.first = min(int(days * spec.opens_at), days - 1)
        self.skew = None if spec.skew_at is None else max(int(days * spec.skew_at), self.first)
        self.suspend = None if spec.suspend_at is None else max(int(days * spec.suspend_at), self.first + 1)
        self.summary = AccountSummary(spec.account_id, spec.alias)

    def run_day(self, conn, calendar, fees, instruments, prices: dict[str, int], n: int, day: dt.date) -> None:
        spec, acct, out = self.spec, self.spec.account_id, self.summary
        if n < self.first:
            return
        if n == self.first:
            if not conn.execute("select 1 from companies where company_id = %s", (spec.company_id,)).fetchone():
                alias, erp_code = SAMPLE_COMPANIES[spec.company_id]
                add_company(conn, spec.company_id, alias, erp_code=erp_code, effective_from=day)
            add_account(conn, acct, spec.company_id, spec.alias, credential_ref=spec.credential_ref, opened_on=day)
            self.broker = SimBroker(calendar, fees, instruments, spec.cash, prices, day)
            for sym, qty in spec.holdings:     # bought before MiniSTP: the books open with them (R-05)
                self.broker.positions[sym] = [qty, qty * prices[sym]]
            open_books(_books(conn, calendar, fees, acct), self.broker, day)
            out.opened_on = day
        else:
            self.broker.set_day(day)
        self.broker.prices = dict(prices)      # one market for every account
        if self.suspend is not None and n == self.suspend:
            out.status = set_status(conn, acct, "SUSPENDED", day, "샘플: 본인 확인 서류 보완 요청").status
        elif self.suspend is not None and n == self.suspend + SUSPENDED_DAYS:
            out.status = set_status(conn, acct, "OPEN", day, "샘플: 서류 확인 완료").status

        books = _books(conn, calendar, fees, acct)
        trades = self.rng.choice((0, 1, 1))
        if books.status != "OPEN" and n == self.suspend:
            trades = 1                           # the desk tries once and is refused (ACCOUNT_NOT_OPEN)
        for _ in range(trades):
            before = len(out.notes)
            _random_trade(books, self.broker, day, self.rng, out, partial=False, size=spec.order_size)
            out.refused += len(out.notes) - before
        self.broker.cash_skew = -3 if n == self.skew else 0
        report = daily_close(_books(conn, calendar, fees, acct), self.broker, day)   # a suspended account still closes
        for r in report.results:
            if r.status is Status.BREAK:
                _judge(conn, day, r.item, acct)
                out.breaks_resolved += 1
        if not report.closed:
            close_books(_books(conn, calendar, fees, acct), day)


def _move_prices(broker: SimBroker, rng: random.Random) -> None:
    for sym, p in broker.prices.items():
        moved = p * (1 + rng.gauss(0, 0.012))
        broker.prices[sym] = round_to_tick(int(moved), broker.instruments[sym].asset_type, up=False)


def _random_trade(books: Books, broker: SimBroker, day: dt.date, rng: random.Random,
                  summary, partial: bool, size: tuple[int, int] = (1_000_000, 4_000_000)) -> None:
    held = {s: p.qty for s, p in books.ledger.positions().items() if p.qty}
    sell = held and rng.random() < 0.35
    sym = rng.choice(sorted(held)) if sell else rng.choice(sorted(broker.prices))
    price = broker.prices[sym]
    if sell:
        qty = max(1, held[sym] // rng.choice((2, 3, 4)))
    else:
        qty = max(1, int(rng.uniform(*size) // price))
    limit = price if rng.random() < 0.3 else None
    fill_now = qty // 2 if partial and qty > 1 else qty

    calls = iter((True, False))

    def wait() -> bool:  # the order command polls: fill (part of) it, poll once more, stop
        no = f"{len(broker.orders.get(day, {})):010d}"
        if broker.orders[day][no].filled_qty == 0:
            broker.fill(no, fill_now, price)
        return next(calls)

    session, cid = place_order(books, broker, day, sym, Side.SELL if sell else Side.BUY, qty, limit, wait=wait)
    if cid is None:
        summary.notes.append(f"{day} 주문 거부: {session.anomalies[-1].detail}")
        return
    summary.orders += 1
    summary.fills += 1
    if fill_now < qty:  # the rest fills later in the day; daily_close books it
        no = f"{len(broker.orders[day]):010d}"
        broker.fill(no, qty - fill_now, price)
        summary.fills += 1


def _unfilled_then_canceled(books: Books, broker: SimBroker, day: dt.date, summary: SampleSummary) -> None:
    sym = "069500"
    low = round_to_tick(int(broker.prices[sym] * 0.97), books.instruments[sym].asset_type, up=False)
    session, cid = place_order(books, broker, day, sym, Side.BUY, 10, low)
    if cid is not None:
        session.cancel(cid)  # nobody sold that low; canceled before the close
        summary.orders += 1
        summary.canceled += 1



def practice_broker(books: Books, fees: FeeSchedule, day: dt.date) -> SimBroker:
    """샘플 화면(ui --sample)의 '일 마감 실행'이 쓰는 연습용 증권사 (v1.110). 진짜 증권사가 아니고 키도 없어요.

    지금 장부를 그대로 비춰요: 예수금·결제 예정·보유 수량과 매입금액은 원장 값, 종가는 마지막 기준가에 쓴 종가, 그날
    주문은 원장에 남은 그날 주문과 그 체결의 합이에요. 그래서 대사는 일치로 나오고 새 체결은 없어요. 샘플 DB의 마지막
    날은 이미 마감돼 있어 그날은 대사만 다시 돌고, 마감하지 않은 날이 있으면 결제·평가·대사·마감이 명령 창과 같은
    함수로 돌아요."""
    from .broker.base import BrokerOrder
    from .ledger import NavEvent
    from .ops import _stored_orders
    from .session import day_executions, exec_prefix
    led = books.ledger
    closes: dict[str, int] = {}
    past: dict[tuple[str, dt.date], int] = {}
    for e in led.events:
        if isinstance(e, NavEvent):
            closes.update(dict(e.closes))
            past.update({(s, e.date): p for s, p in e.closes})
    held = led.positions()
    broker = SimBroker(led.calendar, fees, books.instruments, led.cash_balance(),
                       {s: closes.get(s, 0) for s in held}, day)
    broker.pending = [(st.settle_date, st.signed) for st in led.pending_settlements()]
    broker.set_day(day)        # 그날까지 결제일이 온 것은 증권사 예수금에 들어가 있어요 (원장은 daily가 결제해요)
    broker.positions = {s: [p.qty, p.book_cost] for s, p in held.items() if p.qty}
    broker.closes = past       # 일자별 시세: 기준가에 쓴 그날 종가
    _practice_bonds(books, broker, day)
    fills = day_executions(led, day)
    orders = {}
    for _cid, sym, side, qty, _limit, outcome, order_no, org_no in _stored_orders(books.conn, day, books.account_id):
        if outcome != "ACCEPTED":
            continue
        mine = [e for e in fills if e.exec_id.startswith(exec_prefix(day, order_no))]
        filled = sum(e.qty for e in mine)
        orders[order_no] = BrokerOrder(order_no, sym, side, qty, filled, sum(e.qty * e.price for e in mine),
                                       0, 0, org_no or "")
    broker.orders[day] = orders
    return broker


def _practice_bonds(books: Books, broker: SimBroker, day: dt.date) -> None:
    """연습용 증권사의 채권 (R-151): 원장의 보유 액면을 그대로 비추고, 채권 시세는 평가가격 원장에서 그날(없으면 그 앞
    가장 가까운 날) 채택된 가격이에요. 그래서 채권 대사는 일치로 나오고 일 마감이 채권 가격 때문에 멈추지 않아요."""
    from . import valuation_prices
    for symbol, p in books.ledger.bond_positions().items():
        if not p.face:
            continue
        broker.bonds[symbol] = bond_issues.load(books.conn, symbol)
        broker.bond_book[symbol] = [p.face, p.bought, p.period_end]
        price = (valuation_prices.chosen(books.conn, [symbol], day).get(symbol)
                 or valuation_prices.last_before(books.conn, symbol, day))
        if price is not None:
            broker.bond_prices[symbol] = str(price.price.normalize())
