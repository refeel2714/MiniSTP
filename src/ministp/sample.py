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
from . import adjustments, audit, cash
from .calendar import BusinessCalendar
from .fees import FeeSchedule
from .instruments import AssetType, Instrument, Market
from .ledger import Side
from .accounts import add_account, add_company, set_status
from .ops import (Books, add_instrument, clean_streak, close_books, daily_close, load_books, open_books, place_order,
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

    rng = random.Random(seed)
    instruments = {i.symbol: i for i, _ in SAMPLE_INSTRUMENTS}
    broker = SimBroker(calendar, fees, instruments, OPENING_CASH,
                       {i.symbol: p for i, p in SAMPLE_INSTRUMENTS}, day)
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
    summary.streak = clean_streak(conn, calendar, summary.last_day)
    for x in others:
        x.summary.streak = clean_streak(conn, calendar, summary.last_day, x.spec.account_id)
    return summary


# 주문 결재 (ERD v2.8, R-99~101): made-up users with their rights, and a few requests of the last day on the default
# account so STP-1210, 5100 and 5200 have something to show. The person who builds the sample (the PC login) gets every
# right with self-approval, so the screens can be tried on it. The requests are never sent: the sample has no `run`.
SAMPLE_USERS = [  # (id, name, rights: (right, 1건 한도, 셀프 승인))
    ("choi.cfo", "최재무", (("RIGHTS_ADMIN", None, False), ("ORDER_APPROVE", 10_000_000, False))),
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
    _sample_limits(conn, calendar, fees, day)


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

    from . import group_orders
    from .basket import PriceBasis, Target
    if not conn.execute("select 1 from trading_accounts where account_id = 'A0002'").fetchone():
        return
    base = {i.symbol: p for i, p in SAMPLE_INSTRUMENTS}     # 짧은 샘플에서 현재가·종가가 없을 때 쓸 가격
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
