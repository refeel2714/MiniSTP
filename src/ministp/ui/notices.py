"""알림: what just finished, said once in the corner of every screen.

A notice is not stored anywhere. It is read back from records the system keeps
anyway (the ledger, the broker's order answers, the reconciliation results), so
the same notice comes out of the stream and out of the history list, it cannot
be lost, and the gate period's no-schema-change rule holds. What a viewer has
read is kept in that viewer's browser only.

Kinds: 체결 (a fill), 결제 (settlements of one day), 마감 (the day's NAV, the last
step of `daily`), 입출금 (a deposit; withdrawals come with #46), 주문 (an order the broker accepted or refused) and
대사 (a reconciliation run) and 시세 (a price that moved past a new step from the previous close, R-121:
`run` writes it as a PRICE_MOVE broker record). 장부 마감 (R-77, a DayClosedEvent) is a 마감 notice too, and a fill
learned after its day closed (R-78) a 체결 notice that says so. 결재 (R-99~102) is every step of an
order request (요청, 승인, 반려, 취소, 만료) and a line the sender could not send. 공시 (R-113) is a disclosure
event `daily` found (the corporation's ownership crossed a disclosure line): warn, so it stays until closed. An order sent with no usable
answer (R-103) has no ack row on purpose; its audit row (ORDER FAILED, unknown) is the 주문 notice that says so.

A notice is a dict: id (stable, so a browser can remember it read), kind, level
(info | ok | warn: warn stays on screen until closed), at, title, detail,
screen + params (where a click goes; `row` picks the row there), group (fills
of one order shown as one card when they come close together) and account (the
trading account the record belongs to: every ledger event, order and
reconciliation run is one account's, ERD v2.0).
"""
from __future__ import annotations

import datetime as dt

SIDES = {"BUY": "매수", "SELL": "매도"}
# A change worth a card. Intraday reconciliation runs all day: only a change of state is news.
RECON_KINDS = ("DAILY_RECON", "INTRADAY_RECON")
MOVE_KIND = "PRICE_MOVE"
LEDGER_KINDS = ("ExecutionEvent", "LateExecutionEvent", "SettlementEvent", "NavEvent", "DayClosedEvent", "DepositEvent")


def won(v) -> str:
    return f"{int(v):,}원"


def _iso(v) -> str:
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else str(v)


def head_cursor(conn) -> dict:
    """Where the stream starts: now. A page that opens is not told about the past (the history list is)."""
    seq, ack, recon, appr, send, move = conn.execute(
        "select (select coalesce(max(seq), 0) from ledger_events),"
        "       (select max(created_at) from oms_order_acks),"
        "       (select coalesce(max(run_id), 0) from recon_results),"
        "       (select coalesce(max(id), 0) from order_approvals),"
        "       (select coalesce(max(id), 0) from order_sends),"
        "       (select coalesce(max(snapshot_id), 0) from broker_snapshots where kind = %s)", (MOVE_KIND,)).fetchone()
    return {"seq": seq, "ack": ack, "recon": recon, "appr": appr, "send": send, "move": move,
            "audit": conn.execute("select coalesce(max(id), 0) from audit_log").fetchone()[0],
            "disc": conn.execute("select coalesce(max(event_id), 0) from disclosure_events").fetchone()[0]}


def since(conn, cursor: dict) -> tuple[list[dict], dict]:
    """Notices recorded after `cursor`, oldest first, and the cursor after them."""
    events = conn.execute(
        "select seq, event_type, payload, recorded_at, account_id from ledger_events"
        " where seq > %s and event_type = any(%s) order by seq", (cursor["seq"], list(LEDGER_KINDS))).fetchall()
    acks = conn.execute(
        "select a.client_id, a.outcome, a.detail, a.created_at, o.trade_date, o.symbol, o.side, o.qty, o.limit_price,"
        " o.account_id"
        " from oms_order_acks a join oms_orders o using (client_id)"
        " where %s::timestamptz is null or a.created_at > %s order by a.created_at, a.client_id",
        (cursor["ack"], cursor["ack"])).fetchall()
    runs = _runs(conn, "run_id > %s", (cursor["recon"],))
    moves = _moves(conn, "snapshot_id > %s order by snapshot_id", (cursor.get("move", 0),))
    steps = _approvals(conn, "o.id > %s order by o.id", (cursor.get("appr", 0),))
    fails = _failed_sends(conn, "x.id > %s order by x.id", (cursor.get("send", 0),))
    unknown = _unknowns(conn, "l.id > %s order by l.id", (cursor.get("audit", 0),))
    disc = _disclosures(conn, "e.event_id > %s order by e.event_id", (cursor.get("disc", 0),))
    out = (_from_events(conn, events) + [_from_ack(conn, a) for a in acks] + _from_runs(conn, runs)
           + [_from_step(s) for s in steps] + [_from_fail(conn, f) for f in fails]
           + [_from_unknown(conn, u) for u in unknown] + [_from_disclosure(conn, d) for d in disc]
           + [_from_move(conn, m) for m in moves])
    out.sort(key=lambda n: n["at"])
    nxt = dict(cursor)
    if events:
        nxt["seq"] = events[-1][0]
    nxt["seq"] = max(nxt["seq"], conn.execute("select coalesce(max(seq), 0) from ledger_events").fetchone()[0])
    if acks:
        nxt["ack"] = acks[-1][3]
    if runs:
        nxt["recon"] = max(r[0] for r in runs)
    if steps:
        nxt["appr"] = steps[-1][0]
    if fails:
        nxt["send"] = fails[-1][0]
    nxt["audit"] = conn.execute("select coalesce(max(id), 0) from audit_log").fetchone()[0]
    nxt["disc"] = conn.execute("select coalesce(max(event_id), 0) from disclosure_events").fetchone()[0]
    if moves:
        nxt["move"] = moves[-1][0]
    return out, nxt


def recent(conn, limit: int = 60) -> list[dict]:
    """The history list: the latest `limit` notices, newest first, built the same way as the stream."""
    events = conn.execute(
        "select seq, event_type, payload, recorded_at, account_id from ledger_events"
        " where event_type = any(%s) order by seq desc limit %s", (list(LEDGER_KINDS), limit * 4)).fetchall()
    events.reverse()
    # 결제 of a day is one notice: take the whole day even where the limit cut it
    cut = next((p["date"] for s, t, p, _, _ in events if t == "SettlementEvent"), None)
    if cut is not None:
        first = events[0][0]
        events = conn.execute(
            "select seq, event_type, payload, recorded_at, account_id from ledger_events where event_type = 'SettlementEvent'"
            " and payload->>'date' = %s and seq < %s order by seq", (cut, first)).fetchall() + events
    acks = conn.execute(
        "select a.client_id, a.outcome, a.detail, a.created_at, o.trade_date, o.symbol, o.side, o.qty, o.limit_price,"
        " o.account_id"
        " from oms_order_acks a join oms_orders o using (client_id) order by a.created_at desc, a.client_id desc"
        " limit %s", (limit,)).fetchall()
    runs = _runs(conn, "run_id in (select run_id from recon_results group by run_id order by run_id desc limit %s)",
                 (limit,))
    moves = _moves(conn, "true order by snapshot_id desc limit %s", (limit,))
    steps = _approvals(conn, "o.id in (select id from order_approvals order by id desc limit %s) order by o.id", (limit,))
    fails = _failed_sends(conn, "x.id in (select id from order_sends where outcome = 'FAILED' order by id desc limit %s)"
                                " order by x.id", (limit,))
    unknown = _unknowns(conn, "l.id in (select id from audit_log where action = 'ORDER' and detail->>'unknown' = 'true'"
                              " order by id desc limit %s) order by l.id", (limit,))
    disc = _disclosures(conn, "e.event_id in (select event_id from disclosure_events order by event_id desc limit %s)"
                              " order by e.event_id", (limit,))
    out = (_from_events(conn, events) + [_from_ack(conn, a) for a in acks] + _from_runs(conn, runs)
           + [_from_step(s) for s in steps] + [_from_fail(conn, f) for f in fails]
           + [_from_unknown(conn, u) for u in unknown] + [_from_disclosure(conn, d) for d in disc]
           + [_from_move(conn, m) for m in moves])
    out.sort(key=lambda n: n["at"], reverse=True)
    return out[:limit]


# ---------- 원장 ----------

def _names(conn, symbols) -> dict:
    if not symbols:
        return {}
    return dict(conn.execute("select symbol, name from instruments where symbol = any(%s)", (list(symbols),)).fetchall())


def _order_of(conn, account_id: str, trade_date: str, order_no: str):
    """The order a fill belongs to (broker numbers restart daily and each account has its own, so the account and
    the day are part of the key)."""
    return conn.execute(
        "select o.client_id, o.qty from oms_order_acks a join oms_orders o using (client_id)"
        " where o.account_id = %s and a.order_no = %s and o.trade_date = %s",
        (account_id, order_no, trade_date)).fetchone()


def _filled_until(conn, account_id: str, exec_prefix: str, seq: int) -> int:
    return conn.execute(
        "select coalesce(sum((payload->>'qty')::bigint), 0) from ledger_events"
        " where account_id = %s and event_type in ('ExecutionEvent', 'LateExecutionEvent')"
        " and payload->>'exec_id' like %s and seq <= %s",
        (account_id, exec_prefix + "%", seq)).fetchone()[0]


def _from_events(conn, events) -> list[dict]:
    names = _names(conn, {p["symbol"] for _, t, p, _, _ in events if t in ("ExecutionEvent", "LateExecutionEvent")})
    out, settled = [], {}
    for seq, etype, p, at, acct in events:
        if etype == "ExecutionEvent":
            out.append(_fill(conn, seq, p, at, names, acct))
        elif etype == "LateExecutionEvent":           # R-78: booked on the first open day, traded on its own
            n = _fill(conn, seq, p, at, names, acct)
            n.update(level="warn", title=n["title"] + " (마감 후 정정)",
                     detail=n["detail"] + f" · {p.get('booked_on', '')} 장부에 기록")
            out.append(n)
        elif etype == "DayClosedEvent":
            out.append({"id": f"d{seq}", "kind": "마감", "level": "ok", "at": _iso(at), "account": acct,
                        "title": f"{p['date']} 장부 마감",
                        "detail": "이 날짜까지가 확정 장부예요. 이 날짜로는 더 기록되지 않아요",
                        "screen": "STP-2400", "params": {"date_from": p["date"], "date_to": p["date"], "row": p["date"]}})
        elif etype == "SettlementEvent":
            settled.setdefault((acct, p["date"]), []).append((seq, p, at))
        elif etype == "NavEvent":
            out.append({"id": f"n{seq}", "kind": "마감", "level": "ok", "at": _iso(at),
                        "title": f"{p['date']} 기준가 산출 완료",
                        "detail": f"종가 {len(p.get('closes', []))}종목으로 평가 전표와 순자산을 기록했어요",
                        "screen": "STP-2400", "params": {"date_from": p["date"], "date_to": p["date"], "row": p["date"]},
                        "account": acct})
        elif etype == "DepositEvent":
            out.append({"id": f"c{seq}", "kind": "입출금", "level": "info", "at": _iso(at),
                        "title": f"입금 {won(p['amount'])}", "detail": f"{p['date']} 원장 기록",
                        "screen": "STP-3400", "params": {}, "account": acct})
    for (acct, day), rows in settled.items():
        last_seq, _, at = rows[-1]
        trade_days = sorted({p["exec_id"][:8] for _, p, _ in rows})
        out.append({"id": f"s{acct}-{day}", "kind": "결제", "account": acct, "level": "info", "at": _iso(at),
                    "title": f"{day} 결제 완료 {len(rows)}건",
                    "detail": "체결일 " + ", ".join(f"{d[4:6]}-{d[6:]}" for d in trade_days),
                    "screen": "STP-3400", "params": {}})
    return out


def _fill(conn, seq, p, at, names, acct) -> dict:
    side = SIDES.get(p["side"], p["side"])
    name = names.get(p["symbol"], p["symbol"])
    day, order_no = p["exec_id"].split("-")[:2]
    order = _order_of(conn, acct, p.get("trade_date", ""), order_no)
    params = {"day": p.get("trade_date", "")}
    group = f"x{acct}-{p['exec_id'].rsplit('-', 1)[0]}"
    title = f"{name} {side} {p['qty']:,}주 체결"
    if order:            # where the whole order stands: a later fill of it says the same line with a bigger number
        client_id, qty = order
        title = f"{name} {side} 체결 {_filled_until(conn, acct, f'{day}-{order_no}-', seq):,}/{qty:,}주"
        params["row"] = client_id
        group = client_id
    return {"id": f"x{seq}", "kind": "체결", "level": "info", "at": _iso(at), "side": p["side"], "group": group,
            "account": acct,
            "title": title,
            "detail": f"이번 {p['qty']:,}주 · {won(p['price'])} · 체결금액 {won(p['qty'] * p['price'])}",
            "screen": "STP-1200", "params": params}


# ---------- 주문 응답 ----------

def _from_ack(conn, a) -> dict:
    client_id, outcome, detail, at, trade_date, symbol, side, qty, limit_price, acct = a
    name = _names(conn, [symbol]).get(symbol, symbol)
    what = f"{name} {SIDES.get(side, side)} {qty:,}주"
    price = won(limit_price) if limit_price else "시장가"
    params = {"day": _iso(trade_date), "row": client_id}
    if outcome == "REJECTED":
        return {"id": f"a{client_id}", "kind": "주문", "level": "warn", "at": _iso(at), "title": f"{what} 접수 거부",
                "detail": f"증권사 사유: {detail or '없음'}", "screen": "STP-1200", "params": params,
                "account": acct}
    return {"id": f"a{client_id}", "kind": "주문", "level": "info", "at": _iso(at), "title": f"{what} 접수",
            "detail": f"{client_id} · {price}", "screen": "STP-1200", "params": params, "account": acct}


# ---------- 대사 ----------

def _runs(conn, where: str, args) -> list:
    """(run_id, kind, date, at, items, breaks, account) per run. A later judgement (RESOLVED) is not a new run."""
    return conn.execute(
        "select r.run_id, s.kind, min(r.date), max(r.created_at), count(*),"
        "       count(*) filter (where r.status = 'BREAK'), s.account_id"
        " from recon_results r join broker_snapshots s on s.snapshot_id = r.run_id"
        f" where r.supersedes_id is null and s.kind = any(%s) and {where}"
        " group by r.run_id, s.kind, s.account_id order by r.run_id", (list(RECON_KINDS), *args)).fetchall()


def _breaks_before(conn, account_id: str, kind: str, run_id: int) -> int | None:
    """The breaks of the same account's run of the same kind before `run_id` (each account is reconciled apart)."""
    row = conn.execute(
        "select count(*) filter (where r.status = 'BREAK') from recon_results r"
        " where r.supersedes_id is null and r.run_id = (select max(s.snapshot_id) from broker_snapshots s"
        "   join recon_results x on x.run_id = s.snapshot_id"
        "  where s.account_id = %s and s.kind = %s and s.snapshot_id < %s)",
        (account_id, kind, run_id)).fetchone()
    return row[0] if row else None


def _from_runs(conn, runs) -> list[dict]:
    out = []
    for run_id, kind, day, at, items, breaks, acct in runs:
        daily = kind == "DAILY_RECON"
        if not daily:                       # 장중 대사: only when it turns to a break, or back
            before = _breaks_before(conn, acct, kind, run_id)
            if bool(breaks) == bool(before):
                continue
        what = "일일 대사" if daily else "장중 대사"
        day_s = _iso(day)
        params = {"date_from": day_s, "date_to": day_s, "kind": kind, "row": day_s}
        if breaks:
            note = {"title": f"{what} 불일치 {breaks}건", "level": "warn",
                    "detail": f"{day_s} · {items}개 항목 중 {breaks}개가 증권사 값과 달라요"}
        else:
            note = {"title": f"{what} {'일치' if daily else '다시 일치'}", "level": "ok",
                    "detail": f"{day_s} · {items}개 항목 모두 증권사 값과 같아요"}
        out.append({"id": f"r{run_id}", "kind": "대사", "at": _iso(at), "screen": "STP-2100", "params": params,
                    "account": acct, **note})
    return out


# ---------- 결재 (R-99~102) ----------

STEP_NAMES = {"REQUEST": "결재 요청", "APPROVE": "승인", "REJECT": "반려", "CANCEL": "요청 취소", "EXPIRE": "만료"}
STEP_STATUS = {"REQUEST": "PENDING", "APPROVE": "APPROVED", "REJECT": "REJECTED", "CANCEL": "CANCELED",
               "EXPIRE": "EXPIRED"}


def _approvals(conn, where: str, args) -> list:
    """(id, trade_date, request_no, action, actor, self_approved, reason, at, account, type, lines, amount, created_by)."""
    return conn.execute(
        "select o.id, o.trade_date, o.request_no, o.action, o.actor, o.self_approved, o.reason, o.at,"
        "       q.account_id, q.order_type, n.lines, n.amount, q.created_by"
        "  from order_approvals o join order_requests q using (trade_date, request_no)"
        "  join lateral (select count(*) as lines, sum(qty * limit_price) as amount from order_request_lines r"
        "                 where r.trade_date = o.trade_date and r.request_no = o.request_no) n on true"
        f" where {where}", args).fetchall()


def _failed_sends(conn, where: str, args) -> list:
    """(id, trade_date, request_no, line_no, reason, at, account, symbol, side, qty)."""
    return conn.execute(
        "select x.id, x.trade_date, x.request_no, x.line_no, x.reason, x.at, q.account_id, r.symbol, r.side, r.qty"
        "  from order_sends x join order_requests q using (trade_date, request_no)"
        "  join order_request_lines r using (trade_date, request_no, line_no)"
        f" where x.outcome = 'FAILED' and {where}", args).fetchall()


def _key(trade_date, request_no) -> str:
    return f"{trade_date:%Y%m%d}-{request_no}"


def _from_step(row) -> dict:
    sid, day, no, action, actor, self_ok, reason, at, acct, otype, lines, amount, created_by = row
    key = _key(day, no)
    what = f"{key} · {'바스켓 ' if otype == 'BASKET' else ''}{lines}줄"
    detail = {"REQUEST": f"{created_by} 작성 · 주문금액 {won(amount or 0)}",
              "APPROVE": f"{actor} 승인{' (셀프 승인)' if self_ok else ''} · 장중 run이 다시 검증한 뒤 보내요",
              "REJECT": f"{actor} 반려 · 사유: {reason or '없음'}",
              "CANCEL": f"{actor} 취소" + (f" · {reason}" if reason else ""),
              "EXPIRE": "장 마감까지 보내지 못해 끝났어요"}[action]
    level = {"APPROVE": "ok", "REJECT": "warn"}.get(action, "info")
    return {"id": f"p{sid}", "kind": "결재", "level": level, "at": _iso(at), "account": acct, "group": f"p{key}",
            "title": f"{STEP_NAMES[action]} {what}", "detail": detail, "screen": "STP-5100",
            "params": {"status": STEP_STATUS[action], "trade_date": _iso(day), "row": key}}


def _from_fail(conn, row) -> dict:
    fid, day, no, line_no, reason, at, acct, symbol, side, qty = row
    key = _key(day, no)
    name = _names(conn, [symbol]).get(symbol, symbol)
    return {"id": f"f{fid}", "kind": "결재", "level": "warn", "at": _iso(at), "account": acct,
            "title": f"전송 실패 요청 {key} {line_no}줄 · {name} {SIDES.get(side, side)} {qty:,}주",
            "detail": f"보내지 않았어요: {reason}", "screen": "STP-5100",
            "params": {"status": "SEND_FAILED", "trade_date": _iso(day), "row": key}}


# ---------- 주문 결과 미확인 (R-103) ----------

def _unknowns(conn, where: str, args) -> list:
    """(id, at, account, client_id, message, trade_date, symbol, side, qty) of orders sent with no usable answer."""
    return conn.execute(
        "select l.id, l.at, l.account_id, l.target, l.message, o.trade_date, o.symbol, o.side, o.qty"
        "  from audit_log l join oms_orders o on o.client_id = l.target"
        " where l.action = 'ORDER' and l.outcome = 'FAILED' and l.detail->>'unknown' = 'true' and " + where,
        args).fetchall()


def _from_unknown(conn, row) -> dict:
    aid, at, acct, client_id, message, day, symbol, side, qty = row
    name = _names(conn, [symbol]).get(symbol, symbol)
    return {"id": f"u{aid}", "kind": "주문", "level": "warn", "at": _iso(at), "account": acct,
            "title": f"{name} {SIDES.get(side, side)} {qty:,}주 접수 결과 미확인",
            "detail": "증권사 답이 없어요. 확인될 때까지 이 계좌는 다른 주문을 보내지 않아요 (주문내역 조회 또는 confirm)"
                      + (f" · {message}" if message else ""),
            "screen": "STP-1200", "params": {"day": _iso(day), "row": client_id}}


# ---------- 시세 (R-121) ----------

def _moves(conn, where: str, args) -> list:
    return conn.execute(f"select snapshot_id, payload from broker_snapshots where kind = %s and {where}",
                        (MOVE_KIND, *args)).fetchall()


def _from_move(conn, m) -> dict:
    snap, p = m
    sym, pct = p["symbol"], float(p["change_pct"])
    name = _names(conn, [sym]).get(sym, sym)
    up = pct > 0
    return {"id": f"m{snap}", "kind": "시세", "level": "info" if up else "warn", "at": p["at"],
            "title": f"{name} {'급등' if up else '급락'} {pct:+.2f}%",
            "detail": f"현재가 {won(p['price'])} · {p['ref_source']} {won(p['ref'])} 대비 "
                      f"(기준선 {float(p['threshold']):g}%마다 알림)",
            "screen": "STP-1100", "params": {"row": sym}}


# ---------- 공시 (R-113) ----------

def _disclosures(conn, where: str, args) -> list:
    """(event_id, detected_at, company, symbol, rule name, threshold, kind, before %, after %, due date) of disclosure
    events with a reason to report (a re-scan that found none is not news)."""
    return conn.execute(
        "select e.event_id, e.detected_at, e.company_id, e.symbol, v.name, v.threshold_pct, e.kind, e.before_pct,"
        " e.after_pct, e.due_date from disclosure_events e join disclosure_rule_versions v on v.id = e.version_id"
        " where e.kind <> 'NONE' and " + where, args).fetchall()


def _from_disclosure(conn, row) -> dict:
    from ..disclosures import KIND_TEXT, event_no, fmt_pct
    eid, at, company, symbol, rule, threshold, kind, before, after, due = row
    name = _names(conn, [symbol]).get(symbol, symbol)
    return {"id": f"d{eid}", "kind": "공시", "level": "warn", "at": _iso(at), "account": None,
            "title": f"{name} {rule.split()[0]} {fmt_pct(threshold)}% {KIND_TEXT.get(kind, kind)}",
            "detail": f"{company} 지분율 {fmt_pct(before)}% → {fmt_pct(after)}%, 보고 기한 {_iso(due)} ({event_no(eid)})",
            "screen": "STP-5400", "params": {"row": event_no(eid)}}
