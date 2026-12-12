"""대량 샘플 DB 만들기 (성능 측정용, 수동 실행). CI에서는 돌지 않아요.

상장 종목 전체를 들고 1년을 운용한 법인을 흉내 내요. 종목명·코드·가격은 모두 지어낸 값이고, 모든 기록은 실제 운영과
같은 코드(open_books, place_order, 결재 요청·승인·전송, daily_close, close_books)를 지나가요. 원장을 날마다 다시
읽지 않고(운영은 명령마다 다시 읽어요) 계좌마다 하나를 계속 쓰는 것만 달라서, 1년 치도 한 번에 만들 수 있어요.
끝나면 계좌마다 원장을 처음부터 다시 읽어 저장된 행과 견줘요(load_books).

    python scripts/perf/build_bulk.py --db ministp_sample_bulk --symbols 2500 --days 245 --trades 40

계좌 셋:
  A0001 기본 계좌     종목 전체 보유로 시작, 하루 --trades 건 (결재 없이 시스템 주문)
  A0002 장부 배분 계좌  종목 1/5 보유, 장부 셋(기본·단기 운용 FVPL·전략 투자 FVOCI), 기본 비율표 6:4,
                     하루 --trades/4 건을 결재 요청 → 셀프 승인 → 전송 → 체결 → 장부 배분으로
  A0003 다른 법인 계좌  종목 1/10 보유, 하루 --trades/4 건

DB 이름에는 'sample'이 들어가야 해요(운영 DB 보호, sample.guard_sample_db).
"""
import argparse
import datetime as dt
import os
import random
import sys
import time
from decimal import Decimal

import psycopg

from ministp import allocation, approval, audit, sample
from ministp.accounts import add_account, add_company
from ministp.broker.sim import SimBroker
from ministp.cli import krx_calendar
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import SELL_COST_V2_FROM, Side
from ministp.ops import add_instrument, close_books, daily_close, load_books, open_books, session_for
from ministp.recon import Status
from ministp.store import PostgresLedgerStore
from ministp.ticks import round_to_tick, tick_size

TRADER = "bulk.trader"   # 주문 작성 + 셀프 승인 권한을 가진 지어낸 사용자


def make_instruments(n: int, rng: random.Random) -> list[tuple[Instrument, int]]:
    """지어낸 종목 n개(다섯에 하나는 ETF)와 시작 가격. 코드는 9로 시작해 실제 종목과 겹치지 않아요."""
    out = []
    for i in range(n):
        etf = i % 5 == 4
        kind = AssetType.ETF if etf else AssetType.STOCK
        market = Market.KOSPI if etf or rng.random() < 0.4 else Market.KOSDAQ
        price = max(1_000, min(int(rng.lognormvariate(9.8, 1.0)), 800_000))
        name = f"{'가상ETF' if etf else '가상종목'} {i + 1:04d}"
        out.append((Instrument(f"9{i:05d}", name, market, kind), round_to_tick(price, kind, up=False)))
    return out


class Account:
    """계좌 하나: 가상 증권사, 계속 쓰는 원장, 자기 난수열."""

    def __init__(self, conn, calendar, fees, account_id, instruments, prices, cash, held, day, rng, trades, via_approval):
        self.conn, self.calendar, self.fees, self.id = conn, calendar, fees, account_id
        self.rng, self.trades, self.via_approval = rng, trades, via_approval
        self.broker = SimBroker(calendar, fees, instruments, cash, prices, day)
        for sym in held:
            p = prices[sym]
            qty = max(1, int(rng.lognormvariate(15.5, 0.8) // p))
            self.broker.positions[sym] = [qty, int(qty * p * (1 + rng.gauss(0, 0.1)))]
        self.books = load_books(conn, calendar, fees, account_id)
        open_books(self.books, self.broker, day)
        self.orders = self.fills = self.refused = 0

    def _pick(self):
        led, broker, rng = self.books.ledger, self.broker, self.rng
        held = {s: p.qty for s, p in led.positions().items() if p.qty}
        sell = bool(held) and rng.random() < 0.45
        sym = rng.choice(sorted(held)) if sell else rng.choice(sorted(broker.prices))
        price = broker.prices[sym]
        qty = max(1, held[sym] // rng.choice((2, 3, 4))) if sell else max(1, int(rng.uniform(1e6, 4e6) // price))
        return sym, (Side.SELL if sell else Side.BUY), qty, price

    def trade(self, day: dt.date, now: dt.datetime) -> None:
        sym, side, qty, price = self._pick()
        broker, books = self.broker, self.books
        if not self.via_approval:
            calls = iter((True, False))

            def wait() -> bool:
                no = f"{len(broker.orders.get(day, {})):010d}"
                if broker.orders[day][no].filled_qty == 0:
                    broker.fill(no, qty, price)
                return next(calls)

            from ministp.ops import place_order
            _, cid = place_order(books, broker, day, sym, side, qty, None, wait=wait)
            if cid is None:
                self.refused += 1
                return
        else:
            tick = tick_size(price, books.instruments[sym].asset_type)
            line = approval.Line(sym, side, qty, price // tick * tick)
            try:
                with audit.acting_as("SYSTEM", TRADER):
                    approval.submit(books, day, day, [line], self_approve=True, now=now)
                    session = session_for(books, broker, day)
                    sent = approval.send_approved(books, session, day, now=now)
            except (approval.ApprovalError, allocation.AllocationError):
                self.refused += 1
                return
            if not sent or sent[0].client_id is None:
                self.refused += 1
                return
            no = f"{len(broker.orders[day]):010d}"
            broker.fill(no, qty, price)
            session.sync(day)
        self.orders += 1
        self.fills += 1

    def cost_fix(self, day: dt.date) -> int:
        """R-32 v2 시행일의 원가 정정(운영의 `cost-fix`): 옛 규칙으로 판 종목의 원 단위 차이를 한 번 정정하고,
        가상 증권사의 매입금액도 실제 증권사처럼 새 규칙 값으로 맞춰요. 그래야 verify의 매도원가 점검이 깨끗해요."""
        led = self.books.ledger
        gaps = led.correct_costs(day, "대량 샘플: R-32 v2 원가 정정")
        for sym in gaps:
            pos = led.position(sym)
            self.broker.positions[sym] = [pos.qty, led.broker_book_cost(sym)]
            self.broker._exact[sym] = pos.exact_cost
        return len(gaps)

    def close(self, day: dt.date) -> None:
        report = daily_close(self.books, self.broker, day)
        for r in report.results:
            if r.status is Status.BREAK:
                raise SystemExit(f"{self.id} {day} 대사 불일치: {r}")
        if not report.closed:
            close_books(self.books, day)


def build(args) -> None:
    calendar, fees = krx_calendar(), FeeSchedule.kis_paper()
    rng = random.Random(args.seed)
    admin = psycopg.conninfo.conninfo_to_dict(args.admin_url)
    with psycopg.connect(args.admin_url, autocommit=True) as a:
        a.execute(f'drop database if exists "{args.db}"')
        a.execute(f'create database "{args.db}"')
    url = psycopg.conninfo.make_conninfo(**(admin | {"dbname": args.db}))
    started = time.perf_counter()
    with psycopg.connect(url, autocommit=True) as conn, audit.acting_as("SYSTEM", "bulk"):
        sample.guard_sample_db(conn)
        day = dt.date.fromisoformat(args.start)
        while not calendar.is_business_day(day):
            day += dt.timedelta(days=1)
        PostgresLedgerStore(conn).init_schema(opened_on=day)
        listed = make_instruments(args.symbols, rng)
        for inst, _ in listed:
            add_instrument(conn, inst)
        instruments = {i.symbol: i for i, _ in listed}
        prices = {i.symbol: p for i, p in listed}
        symbols = sorted(prices)

        with audit.acting_as("SYSTEM", TRADER):   # 첫 사용자가 자기를 등록하고 권한을 정해요
            approval.add_user(conn, TRADER, "대량 샘플 운용역", day)
            for right, self_ok in (("RIGHTS_ADMIN", False), ("ORDER_WRITE", False), ("ORDER_APPROVE", True)):
                approval.grant(conn, TRADER, right, day, self_approve=self_ok, reason="대량 샘플")
        add_company(conn, "C0002", "계열사 B", erp_code="2000", effective_from=day)
        add_account(conn, "A0002", "C0001", "장부 배분 계좌", credential_ref="KIS_2", opened_on=day)
        add_account(conn, "A0003", "C0002", "계열사 계좌", credential_ref="KIS_3", opened_on=day)
        with audit.acting_as("SYSTEM", TRADER):
            allocation.set_uses_books(conn, "A0002", True, "대량 샘플: 보유 목적별 장부 운용")
            default = allocation.default_book(conn, "A0002")
            short = allocation.add_book(conn, "A0002", "FVPL", "단기 운용", opened_on=day)
            allocation.add_book(conn, "A0002", "FVOCI", "전략 투자", opened_on=day)
            allocation.add_ratio(conn, "A0002", "기본 6:4", {default.book_id: Decimal(60), short.book_id: Decimal(40)},
                                 make_default=True)

        def account(aid, share, cash, trades, via_approval=False):
            held = symbols if share == 1 else rng.sample(symbols, max(1, len(symbols) // share))
            return Account(conn, calendar, fees, aid, instruments, prices, cash, held, day,
                           random.Random(f"{args.seed}-{aid}"), trades, via_approval)

        accounts = [account("A0001", 1, 5_000_000_000, args.trades),
                    account("A0002", 5, 1_000_000_000, max(1, args.trades // 4), via_approval=True),
                    account("A0003", 10, 500_000_000, max(1, args.trades // 4))]
        print(f"시작 {day}: 종목 {len(symbols)}개, 계좌 {len(accounts)}개 ({time.perf_counter() - started:.0f}초)", flush=True)

        fixed = day >= SELL_COST_V2_FROM      # 시행일 뒤에 시작한 장부는 정정할 것이 없어요
        for n in range(args.days):
            t0 = time.perf_counter()
            if n:
                day = calendar.add_business_days(day, 1)
                for sym in symbols:
                    kind = instruments[sym].asset_type
                    prices[sym] = max(round_to_tick(int(prices[sym] * (1 + rng.gauss(0, 0.012))), kind, up=False),
                                      tick_size(1, kind))
            now = dt.datetime.combine(day, dt.time(10, 0))
            for acct in accounts:
                if n:
                    acct.broker.set_day(day)
                acct.broker.prices = dict(prices)
                if not fixed and day >= SELL_COST_V2_FROM:
                    print(f"  {day} {acct.id}: 원가 정정 {acct.cost_fix(day)}종목", flush=True)
                for _ in range(acct.trades):
                    acct.trade(day, now)
                acct.close(day)
            fixed = fixed or day >= SELL_COST_V2_FROM
            if n % 10 == 0 or n == args.days - 1:
                print(f"  {n + 1:>3}일째 {day}: 하루 {time.perf_counter() - t0:.1f}초, 누적 {time.perf_counter() - started:.0f}초",
                      flush=True)

        print("원장을 처음부터 다시 읽어 저장된 행과 견줘요 ...", flush=True)
        for acct in accounts:
            t0 = time.perf_counter()
            books = load_books(conn, calendar, fees, acct.id)
            print(f"  {acct.id}: 이벤트 {len(books.ledger.events):,}개, 전표 {len(books.ledger.journal):,}개, "
                  f"보유 {sum(1 for p in books.ledger.positions().values() if p.qty):,}종목, 주문 {acct.orders:,}건 "
                  f"(거부 {acct.refused:,}), 다시 읽기 {time.perf_counter() - t0:.1f}초", flush=True)
        conn.execute("analyze")
    print(f"끝: {args.db}, 마지막 영업일 {day}, {time.perf_counter() - started:.0f}초")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="ministp_sample_bulk")
    p.add_argument("--admin-url", default=os.environ.get("MINISTP_ADMIN_URL", "postgresql://postgres:postgres@localhost:5432/postgres"))
    p.add_argument("--symbols", type=int, default=2500, help="종목 수 (기본 2500: 상장 종목 전체 규모)")
    p.add_argument("--days", type=int, default=245, help="영업일 수 (기본 245: 1년)")
    p.add_argument("--trades", type=int, default=40, help="기본 계좌의 하루 체결 수")
    p.add_argument("--start", default="2026-01-02")
    p.add_argument("--seed", type=int, default=7)
    args = p.parse_args()
    if "sample" not in args.db:
        sys.exit("DB 이름에는 'sample'이 들어가야 해요.")
    build(args)


if __name__ == "__main__":
    main()
