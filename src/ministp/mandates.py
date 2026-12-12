"""자동 실행 위임 (R-132, D11 S6).

주문마다 체크박스로 승인을 건너뛰면 직무 분리가 깨져요(12/10 사용자 확정). 그래서 위임은 전략 버전 단위예요:
운용 중인 버전 하나에 하루 금액·주문 수 한도와 기간을 붙여 요청하고, 요청자·버전 작성자가 아닌 승인권자가
위임해요. 위임 중에는 그 버전의 신호가 요청자 이름으로 결재 요청되고 위임 승인자 이름으로 승인돼요(승인자의
1건 한도·묶음 검증은 그대로). 다음 영업일에 사람이 사후 확인하고, 확인 안 한 위임 주문이 쌓이면 멈춰요.
버전이 바뀌면 위임은 풀리고, 법인 설정·킬 스위치가 끄면 바로 멈춰요.
"""
import datetime as dt
from dataclasses import dataclass

from . import ai_ops, approval, audit, terms
from . import strategy_ops as so
from .ops import OpsError

EVENTS = {"APPROVE": "승인", "REJECT": "반려", "REVOKE": "해제"}
STATUSES = {"REQUESTED": "승인 대기", "PENDING": "시작 전", "ACTIVE": "위임 중", "SUSPENDED": "정지",
            "RELEASED": "버전 바뀜", "EXPIRED": "만료", "REVOKED": "해제", "REJECTED": "반려"}
UNCONFIRMED_MAX = 3         # 사후 확인 안 한 위임 주문이 이만큼 쌓이면 멈춰요
MAX_DAYS = 366
OPEN = ("REQUESTED", "PENDING", "ACTIVE", "SUSPENDED")


class MandateError(OpsError):
    pass


@dataclass(frozen=True)
class Mandate:
    mandate_id: str
    strategy_id: str
    version: int
    account_id: str
    daily_value: int
    daily_orders: int
    valid_from: dt.date
    valid_to: dt.date
    note: str
    requested_by: str
    requested_at: dt.datetime
    last_action: str | None
    approved_by: str | None
    acted_by: str | None
    acted_at: dt.datetime | None
    reason: str
    orders: int
    unconfirmed: int
    status: str
    why: str            # 정지·풀림 까닭

    @property
    def period(self) -> str:
        return f"{self.valid_from:%Y%m%d}~{self.valid_to:%Y%m%d}"


_SQL = ("select m.mandate_id, m.strategy_id, m.version, m.account_id, m.daily_value, m.daily_orders, m.valid_from,"
        " m.valid_to, m.note, m.requested_by, m.requested_at, e.action,"
        " (select acted_by from strategy_mandate_events a where a.mandate_id = m.mandate_id and a.action = 'APPROVE'),"
        " e.acted_by, e.acted_at, coalesce(e.reason, ''),"
        " (select count(*) from mandate_orders o where o.mandate_id = m.mandate_id),"
        " (select count(*) from mandate_orders o where o.mandate_id = m.mandate_id and o.trade_date < %(today)s"
        "   and not exists (select 1 from mandate_confirmations c where c.trade_date = o.trade_date"
        "                   and c.request_no = o.request_no))"
        " from strategy_mandates m left join lateral (select action, acted_by, acted_at, reason"
        "   from strategy_mandate_events x where x.mandate_id = m.mandate_id order by id desc limit 1) e on true")


def _status(conn, row: tuple, today: dt.date) -> Mandate:
    (mid, sid, ver, acct, value, n, vfrom, vto, note, by, at, action, approver, acted_by, acted_at, reason,
     orders, unconfirmed) = row
    status, why = {None: ("REQUESTED", ""), "REJECT": ("REJECTED", reason), "REVOKE": ("REVOKED", reason)}.get(
        action, ("ACTIVE", ""))
    if status == "ACTIVE":
        active = so.get(conn, sid).active
        setting = ai_ops.company_setting(conn, ai_ops.company_of(conn, acct))
        kill = ai_ops.kill_switch(conn)
        if today > vto:
            status, why = "EXPIRED", f"{vto:%Y%m%d} 끝남"
        elif active is None or active.version != ver:
            status, why = "RELEASED", (f"운용 중인 버전은 v{active.version}" if active else "운용 중인 버전 없음")
        elif today < vfrom:
            status, why = "PENDING", f"{vfrom:%Y%m%d}부터"
        elif kill.active:
            status, why = "SUSPENDED", f"킬 스위치 ({kill.reason})"
        elif not setting.mandates_allowed:
            status, why = "SUSPENDED", f"법인 {setting.company_id}이 위임을 끔"
        elif unconfirmed >= UNCONFIRMED_MAX:
            status, why = "SUSPENDED", f"사후 확인 안 한 위임 주문 {unconfirmed}건"
    return Mandate(mid, sid, ver, acct, value, n, vfrom, vto, note, by, at, action, approver, acted_by, acted_at,
                   reason, orders, unconfirmed, status, why)


def load(conn, today: dt.date, *, account_id: str | None = None, strategy_id: str | None = None,
         mandate_id: str | None = None) -> list[Mandate]:
    where, args = [], {"today": today}
    for cond, key, v in (("m.account_id = %(acct)s", "acct", account_id), ("m.strategy_id = %(sid)s", "sid", strategy_id),
                         ("m.mandate_id = %(mid)s", "mid", (mandate_id or "").strip().upper() or None)):
        if v:
            where.append(cond)
            args[key] = v
    sql = _SQL + (" where " + " and ".join(where) if where else "") + " order by m.mandate_id desc"
    return [_status(conn, r, today) for r in conn.execute(sql, args)]


def get(conn, mandate_id: str, today: dt.date) -> Mandate:
    found = load(conn, today, mandate_id=mandate_id)
    if not found:
        raise MandateError(f"없는 위임이에요: {mandate_id}")
    return found[0]


def history(conn, mandate_id: str) -> list[tuple]:
    return conn.execute("select action, reason, acted_by, acted_at from strategy_mandate_events where mandate_id = %s"
                        " order by id desc", ((mandate_id or "").strip().upper(),)).fetchall()


def _lock(conn, strategy_id: str) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.mandate:' || %s))", (strategy_id,))


def request(conn, strategy_id: str, today: dt.date, *, daily_value: int, daily_orders: int, valid_from: dt.date,
            valid_to: dt.date, note: str = "") -> Mandate:
    """운용 중인 버전에 위임을 요청해요(그 계좌의 주문 작성 권한). 법인이 위임을 허용해야 하고, 한 버전에 열린 위임은 하나예요."""
    if int(daily_value) <= 0:
        raise MandateError("하루 금액 한도는 1원 이상이에요")
    if not 1 <= int(daily_orders) <= 50:
        raise MandateError("하루 주문 수 한도는 1~50건이에요")
    if valid_to < valid_from:
        raise MandateError("끝일이 시작일보다 앞이에요")
    if (valid_to - valid_from).days > MAX_DAYS:
        raise MandateError(f"위임 기간은 {MAX_DAYS}일까지예요 (해마다 다시 위임받아요)")
    if valid_to < today:
        raise MandateError("끝일이 이미 지났어요")
    user = approval.actor()
    s = so.get(conn, strategy_id)
    with conn.transaction():
        _lock(conn, s.strategy_id)
        approval.require(conn, user, "ORDER_WRITE", s.account_id, today)
        v = so.get(conn, s.strategy_id).active
        if v is None:
            raise MandateError(f"{s.strategy_id}에 운용 중인 버전이 없어요 (승인된 버전만 위임해요)")
        setting = ai_ops.company_setting(conn, ai_ops.company_of(conn, s.account_id))
        if not setting.mandates_allowed:
            raise MandateError(f"법인 {setting.company_id}은 자동 실행 위임을 허용하지 않아요 (STP-9300 법인 설정)")
        busy = [m for m in load(conn, today, strategy_id=s.strategy_id) if m.version == v.version and m.status in OPEN]
        if busy:
            raise MandateError(f"v{v.version}에는 이미 {STATUSES[busy[0].status]}인 위임 {busy[0].mandate_id}이 있어요")
        mid = terms.next_id(conn, "mandate")
        conn.execute("insert into strategy_mandates (mandate_id, strategy_id, version, account_id, daily_value,"
                     " daily_orders, valid_from, valid_to, note, requested_by) values (%s, %s, %s, %s, %s, %s, %s, %s,"
                     " %s, %s)", (mid, s.strategy_id, v.version, s.account_id, int(daily_value), int(daily_orders),
                                  valid_from, valid_to, (note or "").strip(), user))
        audit.record(conn, "MANDATE_REQUEST", account_id=s.account_id, target=mid,
                     detail={"strategy": f"{s.strategy_id}@v{v.version}", "daily_value": int(daily_value),
                             "daily_orders": int(daily_orders), "from": valid_from, "to": valid_to})
    return get(conn, mid, today)


def _act(conn, mandate_id: str, action: str, reason: str, today: dt.date) -> Mandate:
    reason = (reason or "").strip()
    if action != "APPROVE" and not reason:
        raise MandateError(f"{EVENTS[action]} 사유를 넣어 주세요")
    user = approval.actor()
    m = get(conn, mandate_id, today)
    with conn.transaction():
        _lock(conn, m.strategy_id)
        m = get(conn, mandate_id, today)
        if action in ("APPROVE", "REJECT"):
            if m.status != "REQUESTED":
                raise MandateError(f"{m.mandate_id}은 {STATUSES[m.status]}이라 {EVENTS[action]}하지 않아요")
            author = so.get(conn, m.strategy_id).version(m.version).written_by
            if user in (m.requested_by, author):
                raise MandateError(f"위임을 요청한 사람이나 v{m.version}을 쓴 사람({user})은 {EVENTS[action]}하지 못해요")
            right = approval.require(conn, user, "ORDER_APPROVE", m.account_id, today)
            if action == "APPROVE":
                if right.max_order_value is not None and m.daily_value > right.max_order_value:
                    raise MandateError(f"하루 금액 한도 {m.daily_value:,}원이 내 1건 승인 한도 {right.max_order_value:,}원을"
                                       " 넘어요")
                if m.status != "REQUESTED" or m.valid_to < today:
                    raise MandateError("기간이 지난 위임이에요")
        else:   # REVOKE
            if m.last_action != "APPROVE":
                raise MandateError(f"{m.mandate_id}은 승인된 위임이 아니라 해제할 것이 없어요")
            rights = approval.rights_of(conn, user, m.account_id, today)
            if not ({"ORDER_APPROVE", "RIGHTS_ADMIN"} & set(rights)) and user != m.requested_by:
                raise MandateError(f"{user}에게 위임을 해제할 권한이 없어요 (요청자, 주문 승인, 권한 관리)")
        conn.execute("insert into strategy_mandate_events (mandate_id, action, reason, acted_by) values (%s, %s, %s, %s)",
                     (m.mandate_id, action, reason, user))
        audit.record(conn, f"MANDATE_{action}", account_id=m.account_id, target=m.mandate_id,
                     detail={"strategy": f"{m.strategy_id}@v{m.version}", "reason": reason or None})
    return get(conn, mandate_id, today)


def approve(conn, mandate_id: str, today: dt.date, reason: str = "") -> Mandate:
    return _act(conn, mandate_id, "APPROVE", reason, today)


def reject(conn, mandate_id: str, reason: str, today: dt.date) -> Mandate:
    return _act(conn, mandate_id, "REJECT", reason, today)


def revoke(conn, mandate_id: str, reason: str, today: dt.date) -> Mandate:
    return _act(conn, mandate_id, "REVOKE", reason, today)


# ---------- 자동 실행 ----------

@dataclass(frozen=True)
class AutoResult:
    mandate_id: str
    strategy_id: str
    outcome: str        # 승인 / 결재 대기 / 건너뜀
    message: str
    keys: tuple = ()


def _today_use(conn, mandate_id: str, signal_day: dt.date) -> tuple[int, int]:
    """그 신호일에 위임으로 승인한 (주문 수, 금액)."""
    row = conn.execute(
        "select count(*), coalesce(sum(o.amount), 0) from mandate_orders o join strategy_orders s"
        " using (trade_date, request_no) where o.mandate_id = %s and s.signal_date = %s",
        (mandate_id, signal_day)).fetchone()
    return int(row[0]), int(row[1])


def run(books, pf, today: dt.date, calendar, now: dt.datetime) -> list[AutoResult]:
    """위임 중인 전략의 오늘 신호를 결재 요청하고, 한도 안이면 위임 승인자 이름으로 승인해요.
    한도를 넘거나 승인 검증에 걸리면 요청은 '결재 대기'로 남아 사람이 승인해요."""
    conn = books.conn
    out = []
    for m in load(conn, today, account_id=books.account_id):
        if m.status != "ACTIVE":
            continue
        try:
            with audit.acting_as("SYSTEM", m.requested_by):
                keys, sig = so.request_signal(books, pf, m.strategy_id, today, calendar, now)
        except so.StrategyError as e:
            out.append(AutoResult(m.mandate_id, m.strategy_id, "건너뜀", str(e)))
            continue
        amount = sum(ln.order_value for ln in sig.orders)
        n, used = _today_use(conn, m.mandate_id, today)
        if n + 1 > m.daily_orders or used + amount > m.daily_value:
            out.append(AutoResult(m.mandate_id, m.strategy_id, "결재 대기",
                                  f"위임 한도(하루 {m.daily_orders}건, {m.daily_value:,}원)를 넘어 사람이 승인해요"
                                  f" (이번 {amount:,}원, 오늘 쓴 {used:,}원)", tuple(keys)))
            continue
        try:
            with conn.transaction():
                with audit.acting_as("SYSTEM", m.approved_by):
                    approval.approve(books, today, [str(k) for k in keys], now=now, prices=pf.prices)
                for k in keys:
                    conn.execute("insert into mandate_orders (trade_date, request_no, mandate_id, amount, approved_by)"
                                 " values (%s, %s, %s, %s, %s)",
                                 (k.trade_date, k.request_no, m.mandate_id, amount, m.approved_by))
                with audit.acting_as("SYSTEM", m.approved_by):
                    audit.record(conn, "MANDATE_ORDER", account_id=m.account_id, target=m.mandate_id,
                                 detail={"requests": [str(k) for k in keys], "amount": amount})
        except (approval.ApprovalError, OpsError) as e:
            out.append(AutoResult(m.mandate_id, m.strategy_id, "결재 대기", f"위임 승인 검증에 걸렸어요: {e}", tuple(keys)))
            continue
        out.append(AutoResult(m.mandate_id, m.strategy_id, "승인",
                              f"{len(sig.orders)}줄 {amount:,}원을 {m.approved_by} 이름으로 승인했어요"
                              " (다음 영업일에 사후 확인)", tuple(keys)))
    return out


def orders(conn, today: dt.date, *, account_id: str | None = None, mandate_id: str | None = None,
           unconfirmed_only: bool = False) -> list[tuple]:
    """위임 주문: (주문일, 요청 번호, 위임 ID, 전략 ID, 버전, 승인자, 요청 상태, 줄 수, 확인한 사람, 확인 시각, 메모, 기록 시각)."""
    where, args = [], []
    for cond, v in (("q.account_id = %s", account_id), ("o.mandate_id = %s", mandate_id)):
        if v:
            where.append(cond)
            args.append(v)
    if unconfirmed_only:
        where.append("c.confirmed_by is null")
    return conn.execute(
        "select o.trade_date, o.request_no, o.mandate_id, m.strategy_id, m.version, o.approved_by, q.status,"
        " (select count(*) from order_request_lines l where l.trade_date = o.trade_date and l.request_no = o.request_no),"
        " c.confirmed_by, c.confirmed_at, coalesce(c.note, ''), o.created_at"
        " from mandate_orders o join strategy_mandates m using (mandate_id)"
        " join order_requests_v q on q.trade_date = o.trade_date and q.request_no = o.request_no"
        " left join mandate_confirmations c on c.trade_date = o.trade_date and c.request_no = o.request_no"
        + (" where " + " and ".join(where) if where else "") + " order by o.trade_date desc, o.request_no desc",
        args).fetchall()


def confirm(conn, trade_date: dt.date, request_no: int, note: str, today: dt.date) -> None:
    """위임으로 나간 주문을 사람이 확인해요(그 계좌의 주문 승인 권한). 확인 안 한 것이 쌓이면 위임이 멈춰요."""
    user = approval.actor()
    with conn.transaction():
        row = conn.execute("select m.account_id, o.mandate_id from mandate_orders o join strategy_mandates m"
                           " using (mandate_id) where o.trade_date = %s and o.request_no = %s",
                           (trade_date, request_no)).fetchone()
        if row is None:
            raise MandateError(f"위임 주문이 아니에요: {trade_date} 요청 {request_no}")
        approval.require(conn, user, "ORDER_APPROVE", row[0], today)
        if conn.execute("select 1 from mandate_confirmations where trade_date = %s and request_no = %s",
                        (trade_date, request_no)).fetchone():
            raise MandateError("이미 사후 확인했어요")
        conn.execute("insert into mandate_confirmations (trade_date, request_no, note, confirmed_by)"
                     " values (%s, %s, %s, %s)", (trade_date, request_no, (note or "").strip(), user))
        audit.record(conn, "MANDATE_CONFIRM", account_id=row[0], target=row[1],
                     detail={"request": f"{trade_date}-{request_no}", "note": (note or "").strip() or None})
