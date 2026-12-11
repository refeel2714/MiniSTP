"""대량 샘플 DB에서 조회·daily·마감·verify·원장 재생 시간 재기 (수동 실행). CI에서는 돌지 않아요.

    python scripts/perf/measure.py --db ministp_sample_bulk --out before.json     # 재기
    python scripts/perf/measure.py --compare before.json after.json               # 전후 표 (마크다운)

재는 것:
  replay   계좌 이벤트를 읽어 원장을 다시 계산 (Ledger.replay)
  load     load_books: replay + 저장된 행과 견주기. 모든 명령과 원장을 읽는 화면이 먼저 하는 일
  daily    다음 영업일 daily_close(결제·평가·기준가·대사·마감). 체결 --fills 건을 먼저 넣어요
  close    불일치를 판단한 날의 수동 마감 close_books (daily가 마감하지 않게 한 뒤)
  verify   무결성 점검 전체 (integrity_report)
  화면     STP-UI 트랜잭션 전부를 조회조건 기본값(오늘)과 1년 기간으로. 화면이 하는 것처럼 호출마다 새 접속·새 원장

DB에는 아무것도 남기지 않아요: 쓰는 측정(daily, close)은 한 트랜잭션 안에서 하고 되돌려요.
"""
import argparse
import datetime as dt
import json
import os
import statistics
import sys
import time

import psycopg

from ministp import audit
from ministp.broker.sim import SimBroker
from ministp.cli import krx_calendar
from ministp.fees import FeeSchedule
from ministp.ledger import Ledger, NavEvent, Side
from ministp.ops import close_books, daily_close, load_books, load_instruments, place_order
from ministp.store import PostgresLedgerStore

READ_ONLY = "-c default_transaction_read_only=on"


def timed(fn, repeat: int = 1):
    """(가장 빠른 시간 초, 마지막 결과). 한 번만 재는 것은 그 값이에요."""
    best, out = None, None
    for _ in range(repeat):
        t0 = time.perf_counter()
        out = fn()
        took = time.perf_counter() - t0
        best = took if best is None else min(best, took)
    return best, out


def broker_for(books, calendar, fees, day: dt.date) -> SimBroker:
    """원장과 꼭 맞는 가상 증권사: 예수금, 보유(증권사 매입금액), 미결제, 마지막 기준가의 종가."""
    led = books.ledger
    closes = {}
    for ev in reversed(led.events):
        if isinstance(ev, NavEvent):
            closes = dict(ev.closes)
            break
    prices = {s: closes.get(s, 10_000) for s in books.instruments}
    broker = SimBroker(calendar, fees, books.instruments, led.cash_balance(), prices, day)
    for sym, p in led.positions().items():
        if p.qty:
            broker.positions[sym] = [p.qty, led.broker_book_cost(sym)]
    broker.pending = [(s.settle_date, s.signed) for s in led.pending_settlements()]
    broker.set_day(day)
    return broker


def measure_writes(url: str, calendar, fees, account: str, fills: int) -> dict:
    """다음 영업일 하루: 체결 fills건 → daily. 그다음 날: daily(불일치로 마감 안 됨) → 판단 → close. 모두 되돌려요."""
    out = {}
    with psycopg.connect(url) as conn, audit.acting_as("SYSTEM", "perf"):   # autocommit 꺼짐: 끝에서 rollback
        try:
            load_s, books = timed(lambda: load_books(conn, calendar, fees, account))
            last = books.ledger.last_entry_date()
            day = calendar.add_business_days(last, 1)
            broker = broker_for(books, calendar, fees, day)
            held = sorted(s for s, p in books.ledger.positions().items() if p.qty)
            uses_books = conn.execute("select uses_books from account_allocation_v where account_id = %s",
                                      (account,)).fetchone()[0]

            def one_fill(i: int):
                sym = held[(i * 37) % len(held)]
                price = broker.prices[sym]
                done = iter((True, False))

                def wait() -> bool:
                    no = f"{len(broker.orders.get(day, {})):010d}"
                    if broker.orders[day][no].filled_qty == 0:
                        broker.fill(no, 1, price)
                    return next(done)
                place_order(books, broker, day, sym, Side.BUY, 1, None, wait=wait)

            if fills and not uses_books:     # 배분 계좌는 결재를 거쳐야 해서 체결 없이 daily만 재요
                took, _ = timed(lambda: [one_fill(i) for i in range(fills)])
                out[f"order x{fills} (체결 반영 포함)"] = took
            took, report = timed(lambda: daily_close(books, broker, day))
            if not report.closed:
                raise SystemExit(f"{account} {day} daily가 마감하지 못했어요: {report.notes}")
            out["daily (결제·평가·기준가·대사·마감)"] = took

            day2 = calendar.add_business_days(day, 1)
            broker.set_day(day2)
            broker.cash_skew = -5                      # 증권사 예수금이 5원 달라요: 불일치, 마감 안 됨
            took, report = timed(lambda: daily_close(books, broker, day2))
            out["daily (불일치, 마감 없음)"] = took
            from ministp.ops import resolve_break
            from ministp.recon import Cause, Status
            for rid, in conn.execute("select id from recon_results where account_id = %s and date = %s and status = 'BREAK'",
                                     (account, day2)).fetchall():
                resolve_break(conn, rid, Cause.FEE_DIFF, "측정: 판단")
            took, _ = timed(lambda: close_books(books, day2))
            out["close (수동 마감)"] = took
            out["_load_in_tx"] = load_s
        finally:
            conn.rollback()
    return out


def measure_screens(url: str, calendar, fees, today: dt.date, first: dt.date, accounts: list[str]) -> dict:
    """화면 서버(create_app)에 브라우저처럼 POST /api/tx/{tx}. 조회조건이 모자라 400을 받은 것은 건너뛴 것으로 남겨요."""
    from fastapi.testclient import TestClient

    from ministp.ui import app as ui_app
    from ministp.ui.transactions import TRANSACTIONS
    client = TestClient(ui_app.create_app(url, calendar=calendar, fees=fees, today=today, allowed_hosts=["testserver"],
                                          env="sample"), raise_server_exceptions=False)
    out = {}
    for account in accounts:
        for tx_id, tx in TRANSACTIONS.items():
            dated = [k for k, kind in tx.params.items() if kind == "date"]
            cases = [("오늘", {k: today.isoformat() for k in dated})]
            if "date_from" in tx.params:
                cases.append(("1년", {k: (first if k.endswith("from") else today).isoformat() for k in dated}))
            for label, params in cases:
                t0 = time.perf_counter()
                r = client.post(f"/api/tx/{tx_id}", json={"params": params, "account": account})
                took = time.perf_counter() - t0
                key = f"{tx_id} {account} {label}"
                if r.status_code == 400:
                    out[key] = {"skipped": r.json().get("error", "")[:80]}
                elif r.status_code != 200:
                    out[key] = {"error": f"HTTP {r.status_code}: {r.text[:120]}"}
                else:
                    rows = sum(len(ds["rows"]) for ds in r.json()["datasets"].values())
                    out[key] = {"s": took, "rows": rows, "title": tx.title}
    return out


def measure(args) -> dict:
    calendar, fees = krx_calendar(), FeeSchedule.kis_paper()
    url = psycopg.conninfo.make_conninfo(args.admin_url, dbname=args.db)
    result = {"db": args.db, "at": dt.datetime.now().isoformat(timespec="seconds"), "core": {}, "screens": {}}
    with psycopg.connect(url, autocommit=True) as conn:
        accounts = [a for a, in conn.execute("select account_id from trading_accounts order by 1")]
        result["size"] = {t: conn.execute(f"select count(*) from {t}").fetchone()[0] for t in (
            "instruments", "ledger_events", "journal_entries", "journal_lines", "position_ledger", "cash_ledger",
            "oms_orders", "execution_allocations", "book_journal_entries", "recon_results", "day_closes", "audit_log")}
        first, today = conn.execute("select min(date), max(date) from day_closes").fetchone()
        instruments = load_instruments(conn)
        for a in accounts:
            store = PostgresLedgerStore(conn, a)
            took, events = timed(store.load_events)
            result["core"][f"{a} 이벤트 읽기"] = took
            took, _ = timed(lambda: Ledger.replay(events, calendar, fees, instruments))
            result["core"][f"{a} replay (원장 재생)"] = took
            took, _ = timed(lambda: load_books(conn, calendar, fees, a), repeat=2)
            result["core"][f"{a} load_books (재생 + 견주기)"] = took
            print(f"{a}: 이벤트 {len(events):,}개, load_books {took:.2f}초", flush=True)
        from ministp.store.integrity import integrity_report
        took, checks = timed(lambda: integrity_report(conn, calendar, fees, instruments))
        bad = sorted({c.title for c in checks if not c.ok})
        if bad:   # 시간은 그대로 재고, 무엇이 걸렸는지 결과에 남겨요
            print("verify가 찾은 것: " + "; ".join(bad), flush=True)
            result["verify_findings"] = bad
        result["core"]["verify (무결성 점검 전체)"] = took
        print(f"verify {took:.2f}초", flush=True)
    for a in accounts:
        for k, v in measure_writes(url, calendar, fees, a, args.fills).items():
            if not k.startswith("_"):
                result["core"][f"{a} {k}"] = v
                print(f"{a} {k}: {v:.2f}초", flush=True)
    if not args.no_screens:
        result["screens"] = measure_screens(url, calendar, fees, today, first, accounts[:2])
        done = [v["s"] for v in result["screens"].values() if "s" in v]
        print(f"화면 트랜잭션 {len(done)}회: 합계 {sum(done):.1f}초, 중앙값 {statistics.median(done):.2f}초, "
              f"가장 느린 것 {max(done):.2f}초", flush=True)
    return result


def compare(before_path: str, after_path: str, top: int) -> None:
    b, a = json.load(open(before_path)), json.load(open(after_path))
    print("| 항목 | 전(초) | 후(초) | 배 |\n|---|---:|---:|---:|")
    for k, v in b["core"].items():
        w = a["core"].get(k)
        print(f"| {k} | {v:.2f} | {w:.2f} | {v / w:.1f}배 |" if w else f"| {k} | {v:.2f} | | |")
    bs = {k: v for k, v in b["screens"].items() if "s" in v}
    as_ = {k: v for k, v in a["screens"].items() if "s" in v}
    both = [k for k in bs if k in as_]
    if both:
        tb, ta = sum(bs[k]["s"] for k in both), sum(as_[k]["s"] for k in both)
        print(f"| 화면 트랜잭션 {len(both)}회 합계 | {tb:.1f} | {ta:.1f} | {tb / ta:.1f}배 |")
        print(f"\n가장 느렸던 화면 트랜잭션 {top}개\n\n| 트랜잭션 | 이름 | 행 | 전(초) | 후(초) |\n|---|---|---:|---:|---:|")
        for k in sorted(both, key=lambda k: -bs[k]["s"])[:top]:
            print(f"| {k} | {bs[k]['title']} | {bs[k]['rows']:,} | {bs[k]['s']:.2f} | {as_[k]['s']:.2f} |")
    for name, runs in (("전", b), ("후", a)):
        bad = {k: v for k, v in runs["screens"].items() if "error" in v}
        if bad:
            print(f"\n{name}: 오류로 재지 못한 트랜잭션 {len(bad)}개")
            for k, v in bad.items():
                print(f"- {k}: {v['error']}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="ministp_sample_bulk")
    p.add_argument("--admin-url", default=os.environ.get("MINISTP_ADMIN_URL", "postgresql://postgres:postgres@localhost:5432/postgres"))
    p.add_argument("--fills", type=int, default=10, help="daily 전에 넣을 체결 수")
    p.add_argument("--no-screens", action="store_true")
    p.add_argument("--out", help="결과를 남길 JSON 파일")
    p.add_argument("--compare", nargs=2, metavar=("전.json", "후.json"))
    p.add_argument("--top", type=int, default=25)
    args = p.parse_args()
    if args.compare:
        return compare(*args.compare, args.top)
    if "sample" not in args.db:
        sys.exit("DB 이름에는 'sample'이 들어가야 해요.")
    result = measure(args)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
