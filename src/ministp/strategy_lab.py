"""전략 실험실 (R-131, D11 S3): 전략 버전의 명세를 원장에 남은 종가로 돌려 봐요.

매일 쓰는 계산(`strategy_ops.compute`)을 그대로 써서, 실험과 운용의 규칙이 갈라지지 않아요. 가격은 원장 평가
이벤트의 종가뿐이라(시가 이력 없음) 신호 다음 영업일 종가에 체결된 것으로 셈하고, 거래 비용은 입력한 bp를
매매 금액에 매겨요. 결과는 실험 기록으로만 남고 주문·원장과는 상관없어요.
"""
import datetime as dt
import json
from decimal import ROUND_HALF_UP, Decimal

from . import approval, audit, terms
from . import strategy_ops as so
from .basket import Portfolio
from .limits import guide_on
from .ops import OpsError

MAX_DAYS = 3660
MAX_CAPITAL = 10 ** 13


class LabError(OpsError):
    pass


def closes(conn, symbols, date_from: dt.date, date_to: dt.date) -> dict[dt.date, dict[str, int]]:
    """날짜별 종가 (모든 계좌의 평가·순자산 이벤트, 그날 마지막 값). 시장 가격이라 계좌와 상관없어요."""
    want = set(symbols)
    out: dict[dt.date, dict[str, int]] = {}
    for payload, in conn.execute(
            "select payload from ledger_events where event_type in ('RevaluationEvent', 'NavEvent')"
            " and (payload ->> 'date')::date between %s and %s order by seq", (date_from, date_to)):
        day = dt.date.fromisoformat(payload["date"])
        for sym, price in payload.get("closes") or []:
            if sym in want and price:
                out.setdefault(day, {})[sym] = int(price)
    return dict(sorted(out.items()))


def _pct(v: Decimal) -> str:
    return str((v * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def simulate(spec: dict, prices: dict[dt.date, dict[str, int]], capital: int, guide, cost_bps: Decimal) -> dict:
    """현금 `capital`로 시작해 날마다 종가로 신호를 계산하고, 다음 날 종가로 체결한 결과."""
    symbols = so.symbols(spec)
    cash, held = Decimal(capital), {s: 0 for s in symbols}
    pending: list[tuple[str, str, int]] = []
    seen: dict[dt.date, dict[str, int]] = {}      # 그날까지의 종가 (페어 전환의 평균 기간, 미래 종가는 보지 않아요)
    navs, trades, skipped = [], [], []
    peak, mdd = None, Decimal(0)
    cost_rate = Decimal(cost_bps) / Decimal(10_000)
    fees = Decimal(0)
    for day, px in prices.items():
        for sym, side, qty in pending:      # 어제 신호 → 오늘 종가 체결
            price = px.get(sym)
            if not price:
                skipped.append({"date": str(day), "symbol": sym, "why": "가격 없음"})
                continue
            if side == "SELL":
                qty = min(qty, held[sym])
            amount = Decimal(qty * price)
            fee = (amount * cost_rate).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            if side == "BUY":
                if amount + fee > cash:
                    qty = int((cash / (price * (1 + cost_rate))).to_integral_value(rounding="ROUND_DOWN"))
                    amount = Decimal(qty * price)
                    fee = (amount * cost_rate).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                cash -= amount + fee
                held[sym] += qty
            else:
                cash += amount - fee
                held[sym] -= qty
            if qty:
                fees += fee
                trades.append({"date": str(day), "symbol": sym, "side": side, "qty": qty, "price": price,
                               "fee": int(fee)})
        pending = []
        seen[day] = px
        last = {s: p for s, p in px.items()}
        value = sum(held[s] * last.get(s, 0) for s in symbols)
        nav = cash + value
        navs.append({"date": str(day), "nav": int(nav), "cash": int(cash)})
        peak = nav if peak is None else max(peak, nav)
        mdd = min(mdd, nav / peak - 1) if peak else mdd
        if any(s not in px for s in symbols):
            continue
        pf = Portfolio(instruments={}, prices=dict(px), held_qty=dict(held), sellable_qty=dict(held),
                       available_cash=int(cash), projected_cash=int(cash), price_basis=f"{day} 종가", guide=guide)
        lines, _, problem = so.compute(spec, pf, history=seen)
        if problem:
            skipped.append({"date": str(day), "why": problem})
            continue
        pending = [(ln.symbol, ln.side, ln.qty) for ln in lines if ln.side and ln.qty]
    end = Decimal(navs[-1]["nav"]) if navs else Decimal(capital)
    return {"days": len(navs), "start": capital, "end": int(end), "return_pct": _pct(end / capital - 1),
            "max_drawdown_pct": _pct(mdd), "trades": len(trades), "fees": int(fees), "cost_bps": str(cost_bps),
            "fill": "신호 다음 영업일 종가 (시가 이력 없음)", "navs": navs, "fills": trades, "skipped": skipped[:50]}


def run(conn, strategy_id: str, today: dt.date, *, date_from: dt.date, date_to: dt.date, capital: int,
        version: int | None = None, cost_bps: Decimal = Decimal(10)) -> str:
    """전략 버전(안 주면 가장 새 버전)을 기간 종가로 돌려 보고 실험 ID(L + 순번)를 돌려줘요."""
    if date_to < date_from:
        raise LabError("끝일이 시작일보다 앞이에요")
    if (date_to - date_from).days > MAX_DAYS:
        raise LabError("실험 기간은 10년까지예요")
    if not 0 < int(capital) <= MAX_CAPITAL:
        raise LabError("시작 금액은 1원 이상이에요")
    if not Decimal(0) <= Decimal(cost_bps) <= Decimal(500):
        raise LabError("거래 비용은 0~500bp예요")
    user = approval.actor()
    s = so.get(conn, strategy_id)
    rights = approval.rights_of(conn, user, s.account_id, today)
    if not ({"ORDER_WRITE", "ORDER_APPROVE"} & set(rights)):
        raise LabError(f"{user}에게 계좌 {s.account_id}의 주문 작성·주문 승인 권한이 없어요")
    if not s.versions:
        raise LabError(f"{s.strategy_id}에 버전이 없어요")
    v = s.version(version)
    if so.spec_hash(v.spec) != v.spec_hash:
        raise LabError(f"v{v.version}의 명세 해시가 맞지 않아 돌리지 않아요")
    symbols = so.symbols(v.spec)
    prices = closes(conn, symbols, date_from, date_to)
    if not prices:
        raise LabError(f"{date_from}~{date_to}에 {', '.join(symbols)} 종가가 원장에 없어요")
    result = simulate(v.spec, prices, int(capital), guide_on(conn, s.account_id, date_to), Decimal(cost_bps))
    with conn.transaction():
        rid = terms.next_id(conn, "backtest")
        conn.execute("insert into strategy_backtests (run_id, strategy_id, version, spec_hash, date_from, date_to,"
                     " capital, result, run_by) values (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)",
                     (rid, s.strategy_id, v.version, v.spec_hash, date_from, date_to, int(capital),
                      json.dumps(result, ensure_ascii=False), user))
        audit.record(conn, "STRATEGY_BACKTEST", account_id=s.account_id, target=rid,
                     detail={"strategy": f"{s.strategy_id}@v{v.version}", "from": date_from, "to": date_to,
                             "return_pct": result["return_pct"]})
    return rid


def runs(conn, *, strategy_id: str | None = None, account_id: str | None = None) -> list[tuple]:
    """실험: (실험 ID, 전략 ID, 전략명, 버전, 시작일, 끝일, 시작 금액, 결과, 해시, 돌린 사람, 돌린 시각), 새 것부터."""
    where, args = [], []
    for cond, v in (("b.strategy_id = %s", strategy_id), ("s.account_id = %s", account_id)):
        if v:
            where.append(cond)
            args.append(v)
    return conn.execute(
        "select b.run_id, b.strategy_id, s.name, b.version, b.date_from, b.date_to, b.capital, b.result, b.spec_hash,"
        " b.run_by, b.run_at from strategy_backtests b join strategies s using (strategy_id)"
        + (" where " + " and ".join(where) if where else "") + " order by b.run_id desc", args).fetchall()


def get(conn, run_id: str) -> tuple:
    found = [r for r in runs(conn) if r[0] == (run_id or "").strip().upper()]
    if not found:
        raise LabError(f"없는 실험이에요: {run_id}")
    return found[0]
