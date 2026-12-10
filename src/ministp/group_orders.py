"""그룹 공동 매수 (스펙 R-127, ERD v2.32, 12/1 사용자 활용 ③, 12/5 결정 '전원 승인 뒤 함께 전송').

한 바스켓을 그룹 법인들의 계좌로 **주문 전에** 나눠요. 한 계좌에서 사서 나중에 법인끼리 나누지 않아요(12/1 결정).
계좌마다 같은 배분 비율·같은 주문가 기준으로 바스켓 시뮬레이션(R-97)을 하고, 모든 계좌가 검사를 통과해야 그룹 주문
하나 아래 계좌마다 바스켓 결재 요청 한 건을 남겨요(하나라도 걸리면 아무것도 남기지 않아요). 결재는 계좌(법인)마다
지금처럼 하고, 묶인 요청이 모두 승인돼야 어느 계좌든 보내요(`held_back`, 전송 직전 `approval.send_approved`가 봐요).
한 계좌라도 반려·취소·만료되면 그룹은 막히고 나머지 요청도 보내지 않아 주문일 끝에 만료돼요(새로 요청).
장부 배분은 계좌마다 그 계좌의 기본 비율표(없으면 기본 장부)로 결재 요청 때 고정돼요."""
import datetime as dt
from dataclasses import dataclass

import psycopg

from . import audit

STATUSES = {"WAITING": "승인 대기", "READY": "전송 가능", "SENT": "전송", "BLOCKED": "막힘"}


class GroupOrderError(ValueError):
    pass


@dataclass(frozen=True)
class Member:
    """그룹 주문의 계좌 하나: 그 계좌의 바스켓 요청."""
    account_id: str
    amount: int
    trade_date: dt.date
    request_no: int
    status: str            # 요청 상태 (approval.STATUSES)


@dataclass(frozen=True)
class GroupOrder:
    group_date: dt.date
    group_no: int
    side: str
    total_amount: int
    created_by: str
    created_at: dt.datetime
    status: str            # STATUSES
    members: tuple[Member, ...] = ()

    @property
    def label(self) -> str:
        """화면 번호: 그룹 주문일과 따로 보이는 G + 4자리 (그룹 주문일마다 1부터)."""
        return f"G{self.group_no:04d}"


def _has_table(conn) -> bool:
    return conn.execute("select to_regclass('group_orders_v') is not null").fetchone()[0]


def groups(conn: psycopg.Connection, *, group_date: dt.date | None = None, account_id: str | None = None
           ) -> list[GroupOrder]:
    """그룹 주문, 최근 것부터. `account_id`면 그 계좌가 들어간 그룹만."""
    if not _has_table(conn):
        return []
    heads = conn.execute(
        "select g.group_date, g.group_no, g.side, g.total_amount, g.created_by, g.created_at, g.status"
        " from group_orders_v g where (%s::date is null or g.group_date = %s)"
        " and (%s::text is null or exists (select 1 from group_order_requests r where r.group_date = g.group_date"
        "      and r.group_no = g.group_no and r.account_id = %s))"
        " order by g.group_date desc, g.group_no desc", (group_date, group_date, account_id, account_id)).fetchall()
    out = []
    for h in heads:
        members = tuple(Member(*m) for m in conn.execute(
            "select r.account_id, r.amount, r.trade_date, r.request_no, q.status from group_order_requests r"
            " join order_requests_v q using (trade_date, request_no) where r.group_date = %s and r.group_no = %s"
            " order by r.account_id", h[:2]))
        out.append(GroupOrder(*h, members=members))
    return out


def group_of(conn: psycopg.Connection, trade_date: dt.date, request_no: int) -> GroupOrder | None:
    """이 요청이 묶인 그룹 주문 (없으면 None)."""
    if not _has_table(conn):
        return None
    row = conn.execute("select group_date, group_no from group_order_requests where trade_date = %s and request_no = %s",
                       (trade_date, request_no)).fetchone()
    if row is None:
        return None
    return next(g for g in groups(conn, group_date=row[0]) if g.group_no == row[1])


def held_back(conn: psycopg.Connection, keys) -> dict:
    """보내면 안 되는 요청과 그 이유: 묶인 그룹이 아직 전원 승인이 아니거나(승인 대기) 막혔을 때 (12/5 결정)."""
    out = {}
    for k in keys:
        g = group_of(conn, k.trade_date, k.request_no)
        if g is None or g.status in ("READY", "SENT"):
            continue
        waiting = [m.account_id for m in g.members if m.status == "PENDING"]
        stopped = [m.account_id for m in g.members if m.status in ("REJECTED", "CANCELED", "EXPIRED")]
        out[k] = (f"그룹 주문 {g.label}: " + (f"{', '.join(stopped)} 요청이 반려·취소·만료돼 함께 보내지 않아요"
                                            if stopped else f"{', '.join(waiting)} 승인을 기다려요 (전원 승인 뒤 함께 보내요)"))
    return out


def parse_amounts(text: str | None) -> dict[str, int]:
    """`A0001=20000000/A0003=10000000` → 계좌별 금액 (비운 계좌는 빠져요)."""
    out: dict[str, int] = {}
    for part in (text or "").replace(",", "/").split("/"):
        part = part.strip()
        if not part:
            continue
        acct, _, amt = part.partition("=")
        acct = acct.strip().upper()
        amt = amt.strip().replace("_", "")
        if not amt:
            continue
        try:
            value = int(amt)
        except ValueError:
            raise GroupOrderError(f"계좌 금액은 숫자예요: {part}") from None
        if value <= 0:
            raise GroupOrderError(f"계좌 금액은 1원 이상이에요: {part}")
        if acct in out:
            raise GroupOrderError(f"같은 계좌를 두 번 적었어요: {acct}")
        out[acct] = value
    return out


def simulate(conn: psycopg.Connection, calendar, fees, today: dt.date, amounts: dict[str, int], targets,
             side, basis, now: dt.datetime | None = None) -> dict[str, object]:
    """계좌마다 바스켓 시뮬레이션 (basket.Result). 같은 배분 비율·같은 주문가 기준, 금액만 계좌마다."""
    from .basket import load_portfolio, simulate as basket_simulate
    from .fee_rates import for_account
    from .ops import load_books
    if len(amounts) < 2:
        raise GroupOrderError("그룹 공동 매수는 계좌가 둘 이상이에요. 한 계좌면 바스켓 시뮬레이션(STP-1310)을 써요.")
    out = {}
    for acct, amount in amounts.items():
        books = load_books(conn, calendar, fees, acct)
        pf = load_portfolio(books, conn, today, now)
        out[acct] = basket_simulate(pf, targets, amount, side, basis, for_account(conn, fees, acct).on(today))
    return out


def submit(conn: psycopg.Connection, calendar, fees, today: dt.date, trade_date: dt.date, amounts: dict[str, int],
           targets, side, basis, now: dt.datetime | None = None) -> GroupOrder:
    """그룹 공동 매수 결재 요청: 모든 계좌가 검사를 통과해야 계좌마다 바스켓 요청을 남기고 그룹 주문으로 묶어요.
    요청은 계좌마다 지금의 결재 요청(`approval.submit`, 작성 권한·묶음 검증·장부 배분)과 같은 길로 남아요."""
    from . import approval
    from .basket import issue_text
    from .ops import load_books
    user = approval.actor()
    plans = simulate(conn, calendar, fees, today, amounts, targets, side, basis, now)
    bad = [f"{a}: " + ", ".join([issue_text(r.issues)] * bool(r.issues)
                                + [f"{ln.symbol} {issue_text(ln.issues)}" for ln in r.lines if ln.blocked])
           for a, r in plans.items() if not r.ok]
    if bad:
        raise GroupOrderError("검사에 걸린 계좌가 있어 아무 요청도 만들지 않았어요. " + " / ".join(bad))
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.group_no'))")
        no = conn.execute("select coalesce(max(group_no), 0) + 1 from group_orders where group_date = %s",
                          (today,)).fetchone()[0]
        conn.execute("insert into group_orders (group_date, group_no, side, total_amount, created_by)"
                     " values (%s, %s, %s, %s, %s)", (today, no, side.value, sum(amounts.values()), user))
        made = {}
        for acct, r in plans.items():
            lines = [approval.Line(ln.symbol, side, ln.qty, ln.limit_price) for ln in r.lines if ln.qty > 0]
            if not lines:
                raise GroupOrderError(f"{acct}: 금액이 작아 살 수 있는 종목이 없어요.")
            books = load_books(conn, calendar, fees, acct)
            keys, _ = approval.submit(books, today, trade_date, lines, basket=True, now=now,
                                      prices={ln.symbol: ln.order_price for ln in r.lines if ln.order_price})
            (key,) = keys
            conn.execute("insert into group_order_requests (trade_date, request_no, group_date, group_no, account_id,"
                         " amount) values (%s, %s, %s, %s, %s, %s)",
                         (key.trade_date, key.request_no, today, no, acct, amounts[acct]))
            made[acct] = str(key)
        audit.record(conn, "GROUP_ORDER", target=f"{today:%Y%m%d}-G{no:04d}",
                     detail={"side": side.value, "amounts": amounts, "requests": made,
                             "basket": {t.symbol: str(t.weight) for t in targets}})
    return next(g for g in groups(conn, group_date=today) if g.group_no == no)
