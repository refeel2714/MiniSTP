"""저장 바스켓 (R-159, ERD v2.52).

자주 쓰는 종목·배분 비율 묶음에 이름을 붙여 두고, 바스켓 시뮬레이션(STP-1310)과 그룹 공동 매수(STP-1320)의
처음 구성으로 불러와요. 11/24 바스켓을 정할 때 '게이트 뒤: 저장'으로 미뤄 둔 몫이에요.

* 법인 전체가 같이 써요(계좌가 없어요). 금액·매매구분·주문가 기준은 그때그때 정하는 값이라 저장하지 않아요.
* 바스켓 ID는 S + 네 자리 순번이고, 고치면 다음 판, 삭제는 사용 안 함 판을 쌓아요(지난 판은 그대로).
* 쓰는 판은 배분 비율이 0보다 큰 줄만 남기고 합계가 100이어야 해요(DB도 확인). 0.01% 단위예요.
* 주문 작성 권한(ORDER_WRITE)이 있어야 저장해요. 결재 사용자가 아직 없으면 누구나.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .ops import OpsError

HUNDRED = Decimal(100)
CENT = Decimal("0.01")
MAX_LINES = 200
NAME_MAX = 40
NOTE_MAX = 200


class SavedBasketError(OpsError):
    pass


@dataclass(frozen=True)
class SavedBasket:
    basket_id: str
    version: int
    name: str
    note: str
    in_use: bool
    set_by: str
    created_at: object
    line_count: int

    @property
    def label(self) -> str:
        return f"{self.basket_id} {self.name}"


COLUMNS = "basket_id, version, name, note, in_use, set_by, created_at, line_count"


def baskets(conn, *, include_retired: bool = False) -> list[SavedBasket]:
    rows = conn.execute(f"select {COLUMNS} from saved_baskets_v"
                        + ("" if include_retired else " where in_use") + " order by basket_id").fetchall()
    return [SavedBasket(*r) for r in rows]


def get(conn, basket_id: str) -> SavedBasket:
    row = conn.execute(f"select {COLUMNS} from saved_baskets_v where basket_id = %s",
                       ((basket_id or "").strip().upper(),)).fetchone()
    if row is None:
        raise SavedBasketError(f"없는 바스켓이에요: {basket_id}")
    return SavedBasket(*row)


def lines(conn, basket_id: str, version: int | None = None) -> list[tuple[str, Decimal]]:
    """(종목, 배분 비율) 줄. 판을 비우면 마지막 판이에요. 삭제한 바스켓이면 거부해요."""
    b = get(conn, basket_id)
    if version is None and not b.in_use:
        raise SavedBasketError(f"{b.label}는 삭제된 바스켓이에요")
    return [(s, w) for s, w in conn.execute(
        "select symbol, weight_pct from saved_basket_lines where basket_id = %s and version = %s"
        " order by weight_pct desc, symbol", (b.basket_id, version or b.version))]


def _require_writer(conn, account_id: str, today) -> str:
    from . import approval
    user = approval.actor()
    if approval.has_users(conn):
        approval.require(conn, user, "ORDER_WRITE", account_id, today)
    return user


def _clean(name: str, note: str | None, targets) -> tuple[str, str, list[tuple[str, Decimal]]]:
    name = (name or "").strip()
    note = (note or "").strip()
    if not name:
        raise SavedBasketError("바스켓 이름을 넣어 주세요")
    if len(name) > NAME_MAX:
        raise SavedBasketError(f"바스켓 이름은 {NAME_MAX}자까지예요")
    if len(note) > NOTE_MAX:
        raise SavedBasketError(f"메모는 {NOTE_MAX}자까지예요")
    out: dict[str, Decimal] = {}
    for t in targets:
        sym = t.symbol.strip().upper()
        w = Decimal(t.weight)
        if w < 0:
            raise SavedBasketError(f"배분 비율은 0 이상이에요: {sym} {w}")
        if w == 0:
            continue                     # 0인 줄은 담지 않아요 (화면에서 비율을 0으로 둔 줄)
        if w != w.quantize(CENT):
            raise SavedBasketError(f"배분 비율은 0.01% 단위예요: {sym} {w}")
        if sym in out:
            raise SavedBasketError(f"같은 종목이 두 번 있어요: {sym}")
        out[sym] = w
    if not out:
        raise SavedBasketError("배분 비율이 있는 종목이 없어요")
    if len(out) > MAX_LINES:
        raise SavedBasketError(f"바스켓 하나에 {MAX_LINES}종목까지 담아요")
    total = sum(out.values())
    if total != HUNDRED:
        raise SavedBasketError(f"배분 비율 합계가 100%여야 저장해요 (지금 {total}%)")
    return name, note, sorted(out.items(), key=lambda x: (-x[1], x[0]))


def _known(conn, symbols) -> None:
    """원장이나 받아 둔 종목 마스터(R-115)에 있는 종목만 담아요."""
    found = {s for (s,) in conn.execute(
        "select symbol from instruments where symbol = any(%s)"
        " union select symbol from instrument_master where symbol = any(%s)", (list(symbols), list(symbols)))}
    missing = [s for s in symbols if s not in found]
    if missing:
        raise SavedBasketError(f"원장과 종목 마스터에 없는 종목이에요: {', '.join(missing)}")


def _insert(conn, basket_id: str, version: int, name: str, note: str, in_use: bool, by: str, rows) -> None:
    conn.execute("insert into saved_baskets (basket_id, version, name, note, in_use, set_by)"
                 " values (%s, %s, %s, %s, %s, %s)", (basket_id, version, name, note, in_use, by))
    with conn.cursor() as cur:
        cur.executemany("insert into saved_basket_lines (basket_id, version, symbol, weight_pct) values (%s, %s, %s, %s)",
                        [(basket_id, version, s, w) for s, w in rows])


def _latest(conn, basket_id: str) -> SavedBasket:
    conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"ministp.basket.{basket_id}",))
    b = get(conn, basket_id)
    if not b.in_use:
        raise SavedBasketError(f"{b.label}는 삭제된 바스켓이에요")
    return b


def add(conn, account_id: str, today, name: str, targets, note: str | None = None) -> str:
    """새 바스켓(1판). 같은 이름의 쓰는 바스켓이 있으면 거부해요(불러올 때 헷갈려서)."""
    from . import audit, terms
    name, note, rows = _clean(name, note, targets)
    _known(conn, [s for s, _ in rows])
    with conn.transaction():
        by = _require_writer(conn, account_id, today)
        basket_id = terms.next_id(conn, "basket")
        if conn.execute("select 1 from saved_baskets_v where in_use and name = %s", (name,)).fetchone():
            raise SavedBasketError(f"같은 이름의 바스켓이 있어요: {name}. 고치려면 그 바스켓을 불러와 '바스켓 수정'을 눌러요")
        _insert(conn, basket_id, 1, name, note, True, by, rows)
        audit.record(conn, "BASKET_SAVE", account_id=account_id, target=basket_id,
                     detail={"version": 1, "name": name, "lines": len(rows), "change": "추가"})
    return basket_id


def edit(conn, account_id: str, today, basket_id: str, targets, *, name: str | None = None,
         note: str | None = None) -> int:
    """다음 판. 이름·메모를 비우면 지난 판 그대로예요."""
    from . import audit
    with conn.transaction():
        by = _require_writer(conn, account_id, today)
        old = _latest(conn, (basket_id or "").strip().upper())
        name, note, rows = _clean(name or old.name, old.note if note is None else note, targets)
        _known(conn, [s for s, _ in rows])
        if name != old.name and conn.execute("select 1 from saved_baskets_v where in_use and name = %s"
                                             " and basket_id <> %s", (name, old.basket_id)).fetchone():
            raise SavedBasketError(f"같은 이름의 바스켓이 있어요: {name}")
        _insert(conn, old.basket_id, old.version + 1, name, note, True, by, rows)
        audit.record(conn, "BASKET_SAVE", account_id=account_id, target=old.basket_id,
                     detail={"version": old.version + 1, "name": name, "lines": len(rows), "change": "수정"})
    return old.version + 1


def remove(conn, account_id: str, today, basket_id: str, reason: str | None = None) -> int:
    """삭제 = 줄 없는 사용 안 함 판(지난 판은 그대로 남아요)."""
    from . import audit
    with conn.transaction():
        by = _require_writer(conn, account_id, today)
        old = _latest(conn, (basket_id or "").strip().upper())
        _insert(conn, old.basket_id, old.version + 1, old.name, (reason or "").strip()[:NOTE_MAX] or old.note,
                False, by, [])
        audit.record(conn, "BASKET_SAVE", account_id=account_id, target=old.basket_id,
                     detail={"version": old.version + 1, "name": old.name, "change": "삭제", "reason": reason})
    return old.version + 1
