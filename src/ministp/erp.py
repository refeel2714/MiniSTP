"""ERP 일반전표 내보내기 (spec D9, R-96): the journal, as a general-journal upload file for the company ERP.

Reads `journal_entries` / `journal_lines` and writes a CSV. What it writes to the DB is only the send history
(R-104, ERD v2.11): one `erp_exports` row per file and one `erp_export_docs` row per document in it, so a
document already exported is never exported again (the DB refuses it) until that export is voided. The file is
written under a temporary name and renamed when complete, then a control file (`.ctl`: count, totals, SHA-256)
follows it, so whatever picks the file up (an SFTP job, a person) never sees half a file.
Where the documents' accounts come from (R-109, ERD v2.19):
- A company with mapping tables (`company_chart`: its chart, account maps and template line maps, uploaded) gets
  its own accounts line by line: the template line map, else the account map. A reversal takes the accounts of
  the entry it reverses, sides swapped. A mapping file is refused for such a company.
- Otherwise a mapping file (YAML) turns MiniSTP's codes into the company's, account by account, and without one
  the documents carry MiniSTP's own chart (`accounts_chart`) as is.
Either way a file is written only when every line in the range is mapped. Every document must balance.

Two shapes:
- 건별 (`entry`): one document per journal entry. 증빙번호 `MSTP-<이벤트 번호>-<k>` (k-th entry the event
  wrote), so the ERP can refuse a document it already has. A reversal points at the document it reverses.
- 일별 합계 (`day`): one document per day and account, net amount per ERP account. Only for days the account's
  books are closed through (R-77 일 마감, `day_closes`): a day still open can gain entries (a late fill, a
  dividend) and its total would change. A close locks every day up to its date, so one close covers them all.

One account at a time by default (the CLI's `--account`); `account_id=None` takes every account into one file.
Every line carries its account (계좌, 계좌명) and, when the entry is about one stock, the stock (종목코드): the
관리항목 an ERP keeps beside the account code, so one ERP account can still be split by brokerage account and stock.
"""
import csv
import datetime as dt
import hashlib
import io
import os
import pathlib
from collections import defaultdict
from dataclasses import dataclass, replace

import psycopg
import yaml

from . import audit, company_chart
from .accounting import Account
from .journal_templates import REVERSALS, TEMPLATES_BY_CODE, fitting
from .store import DEFAULT_ACCOUNT

BY = ("entry", "day")
UNITS = {"entry": "ENTRY", "day": "DAY"}          # erp_exports.unit (공통코드 ERP_EXPORT_UNIT)
EXPORT_STATUSES = ("EXPORTED", "VOIDED")          # erp_exports_v.status (공통코드 ERP_EXPORT_STATUS)
HEADER = ["회사코드", "전표유형", "증빙번호", "전표일자", "통화", "줄번호", "계정코드", "계정명", "차변", "대변", "적요",
          "계좌", "계좌명", "종목코드", "MiniSTP계정", "원장이벤트", "반대전표대상", "장부", "장부명", "보유목적"]
KIND_NAMES = {"DEPOSIT": "본사 자금 입금", "OPENING": "기초 보유", "EXECUTION": "체결", "SETTLEMENT": "결제",
              "VALUATION": "공정가치 평가", "VALUATION_REVERSAL": "전일 평가 역분개",
              "LATE_EXECUTION": "마감 후 체결", "DIVIDEND_ACCRUAL": "배당 인식", "DIVIDEND": "배당 입금",
              "DIVIDEND_CANCEL": "배당 인식 취소", "WITHDRAWAL": "출금", "TRANSFER_OUT": "대체 출금",
              "TRANSFER_IN": "대체 입금", "ADJUSTMENT": "수동 조정", "ADJUSTMENT_CANCEL": "수동 조정 취소",
              "COST_CORRECTION": "장부금액 정정", "BOOK_CASH_MOVE": "장부 간 자금 대체",
              "BOOK_COST_MOVE": "병합 장부금액 대체", "INTEREST_ACCRUAL": "채권 이자 발생", "COUPON": "채권 이자 지급",
              "REDEMPTION": "채권 만기 상환", "BOND_VALUATION": "채권 공정가치 평가",
              "BOND_VALUATION_REVERSAL": "전일 채권 평가 역분개",
              "BOND_AMORTIZATION": "채권 상각", "TERM_PLACEMENT": "단기금융 가입",
              "TERM_ACCRUAL": "단기금융 이자 발생", "TERM_REDEMPTION": "단기금융 상환", "TERM_VALUATION": "MMF 평가"}
# The 적요 of a reversal names the kind of the entry it is; the code table (JOURNAL_KIND) wins over these.
SIDE_NAMES = {"BUY": "매수", "SELL": "매도"}
MINISTP_NAMES = {a.code: a.value[1] for a in Account}


class ErpError(ValueError):
    pass


@dataclass(frozen=True)
class Mapping:
    company: str
    document_type: str
    currency: str
    accounts: dict[str, tuple[str, str]]       # MiniSTP code -> (ERP code, ERP name)
    sha256: str | None = None                  # of the mapping file; None for MiniSTP's own chart


def load_mapping(path: str | pathlib.Path) -> Mapping:
    p = pathlib.Path(path)
    if not p.exists():
        raise ErpError(f"계정 매핑 파일 {p}이 없어요. docs/erp/mapping.example.yaml을 복사해 회사 계정코드로 고쳐 쓰세요.")
    data = p.read_bytes()
    raw = yaml.safe_load(data.decode("utf-8")) or {}
    missing = [k for k in ("company", "document_type", "accounts") if not raw.get(k)]
    if missing:
        raise ErpError(f"매핑 파일에 {', '.join(missing)} 항목이 없어요.")
    accounts = {}
    for code, v in raw["accounts"].items():
        if not isinstance(v, dict) or not v.get("code"):
            raise ErpError(f"매핑 파일의 계정 {code}에 code가 없어요.")
        accounts[str(code)] = (str(v["code"]), str(v.get("name", "")))
    return Mapping(str(raw["company"]), str(raw["document_type"]), str(raw.get("currency", "KRW")), accounts,
                   hashlib.sha256(data).hexdigest())


@dataclass(frozen=True)
class DocLine:
    doc_no: str
    date: dt.date
    line_no: int
    erp_code: str
    erp_name: str
    debit: int
    credit: int
    memo: str
    ministp_accounts: str
    events: str
    reverses: str = ""
    account_id: str = ""
    account_name: str = ""
    symbol: str = ""
    company: str = ""          # 회사코드: the account's company's ERP code that day, else the mapping's (v2.14)
    document_type: str = ""    # 전표유형·통화 from the company's ERP settings that day (v2.19), else the mapping's
    currency: str = ""
    book_id: str = ""          # 장부 배분 계좌(R-120): 그 줄의 장부, 장부명, 보유 목적 (ERP 관리항목)
    book_name: str = ""
    purpose: str = ""


@dataclass
class Export:
    by: str
    lines: list[DocLine]
    mapping: Mapping
    account_id: str | None = DEFAULT_ACCOUNT     # None: every account

    @property
    def company(self) -> str:
        """회사코드 of the file: one code, or several joined by ", " when the accounts belong to several companies."""
        return ", ".join(sorted({ln.company for ln in self.lines if ln.company})) or self.mapping.company

    @property
    def document_type(self) -> str:
        return ", ".join(sorted({ln.document_type for ln in self.lines if ln.document_type})) or self.mapping.document_type

    @property
    def documents(self) -> int:
        return len({ln.doc_no for ln in self.lines})

    @property
    def debit(self) -> int:
        return sum(ln.debit for ln in self.lines)

    @property
    def credit(self) -> int:
        return sum(ln.credit for ln in self.lines)

    def by_account(self) -> list[tuple[str, str, int, int]]:
        """(ERP code, name, debit, credit) per ERP account: the totals to tie out against the ERP ledger."""
        acc: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        for ln in self.lines:
            acc[(ln.erp_code, ln.erp_name)][0] += ln.debit
            acc[(ln.erp_code, ln.erp_name)][1] += ln.credit
        return [(c, n, dr, cr) for (c, n), (dr, cr) in sorted(acc.items())]


_LINES_SQL = """
with numbered as (
    select entry_id, event_seq, date, kind, source_id, reverses_entry_id, account_id,
           row_number() over (partition by event_seq order by entry_id) as k
      from journal_entries)
select n.entry_id, n.event_seq, n.k, n.date, n.kind, n.source_id,
       r.event_seq as rev_seq, r.k as rev_k, l.account_code, l.debit, l.credit, n.account_id, n.reverses_entry_id
  from numbered n
  join journal_lines l using (entry_id)
  left join numbered r on r.entry_id = n.reverses_entry_id
 where n.date between %(f)s and %(t)s
   and (%(a)s::text is null or n.account_id = %(a)s)
   and (not %(o)s or not exists (select 1 from account_openings o where o.account_id = n.account_id
                                     and n.event_seq between o.first_seq and o.last_seq))
 order by n.account_id, n.date, n.event_seq, n.entry_id, l.line_id
"""


def doc_no(seq: int, k: int) -> str:
    """Event numbers run across all accounts, so a 건별 number is unique without the account in it."""
    return f"MSTP-{seq}-{k}"


def day_doc_no(date: dt.date, account_id: str) -> str:
    return f"MSTP-D{date:%Y%m%d}-{account_id}"


def book_accounts(conn: psycopg.Connection, accounts) -> set[str]:
    """장부 배분 계좌(R-120: 배분 여부 Y이고 기본 장부 말고 장부가 있는 계좌). 이 계좌의 공식 전표는 장부 단위예요."""
    from .allocation import _has_books
    return {a for a in accounts if a and _has_books(conn, a)}


def _book_rows(conn, account_id: str, ledger, date_from: dt.date, date_to: dt.date, openings: bool,
               closed_only: bool = False):
    """장부별 원장(R-120)의 분개를 `_LINES_SQL`과 같은 모양의 행으로: 전표 번호는 계좌 원장 이벤트 번호와 그 이벤트가
    만든 장부 전표의 차례(MSTP-<이벤트>-<k>, `allocation.book_vouchers`). 행의 전표 ID는 음수(계좌 전표 번호와 겹치지
    않게). 평가 환입은 같은 장부의 직전 평가 전표를 되돌리는 전표로 가리켜요.
    일 마감 때 확정 저장한 전표(`book_journal_entries`, v1.79)가 다시 계산한 값과 다르면 만들지 않아요. `closed_only`
    (ERP 내보내기)면 기간 안에 마감 전인 날의 전표가 있어도 만들지 않아요: 마감 전 전표는 배분 정정으로 바뀔 수 있어요.
    (행, 전표 ID → _Entry, 전표 ID → (장부, 장부명, 보유 목적))."""
    from .allocation import (UNALLOCATED, AllocationError, book_journal_drift, book_ledger, book_vouchers,
                             stored_book_journal, unallocated)
    if unallocated(conn, account_id, upto=date_to):
        raise ErpError(f"계좌 {account_id}에 장부를 정하지 않은 미배분 체결이 있어 장부 단위 전표를 만들 수 없어요. "
                       "체결 배분(STP-1220)이나 book assign으로 먼저 장부를 지정해 주세요.")
    bl = book_ledger(conn, ledger, account_id)
    try:
        vouchers = book_vouchers(conn, ledger, account_id, bl)
    except AllocationError as e:
        raise ErpError(str(e)) from e
    stored = stored_book_journal(conn, account_id)
    drift = book_journal_drift(conn, ledger, account_id, vouchers, stored)
    if drift:
        raise ErpError(f"계좌 {account_id}의 확정 저장한 장부 전표가 다시 계산한 값과 달라 전표를 만들지 않았어요: "
                       f"{_some(drift)}. verify로 확인해 주세요.")
    skip = [] if not openings else conn.execute(
        "select first_seq, last_seq from account_openings where account_id = %s", (account_id,)).fetchall()
    through = _closed_through(conn).get(account_id, dt.date.min)
    eid_of = {v.key: -(i + 1) for i, v in enumerate(vouchers)}
    rows, entries, books, open_days = [], {}, {}, set()
    for v in vouchers:
        e, seq, k, eid = v.entry, v.seq, v.k, eid_of[v.key]
        rev_eid = eid_of[v.reverses] if v.reverses else None
        b = bl.books[e.book_id]
        books[eid] = ("" if e.book_id == UNALLOCATED else e.book_id, b.name, b.purpose)
        entries[eid] = _Entry(e.kind, e.date, seq, account_id, rev_eid, [(ln.code, ln.debit > 0) for ln in e.lines])
        if not (date_from <= e.date <= date_to) or any(f <= seq <= t for f, t in skip):
            continue
        if e.date > through:
            open_days.add(e.date)
        for ln in e.lines:
            rows.append((eid, seq, k, e.date, e.kind, e.source_id, *(v.reverses or (None, None)),
                         ln.code, ln.debit, ln.credit, account_id, rev_eid))
    if closed_only and open_days:
        raise ErpError(f"계좌 {account_id}의 장부 전표는 일 마감한 날의 것만 내보내요(마감 전에는 배분 정정으로 바뀔 수 "
                       "있어요). close 명령이나 daily로 마감한 뒤 내보내세요: "
                       + _some([d.isoformat() for d in sorted(open_days)]))
    return rows, entries, books


ACCOUNT_COMMON = frozenset({"DEPOSIT", "WITHDRAWAL", "TRANSFER_OUT", "TRANSFER_IN", "ADJUSTMENT", "ADJUSTMENT_CANCEL"})
# 입출금·대체·조정의 계좌 원장 전표. 12/2 '6번'에는 장부로 나누지 않았어요(장부 칸 빈칸, 계좌 공통). v1.84(12/5)부터는
# 기록할 때 장부 하나를 `cash_allocations`에 남기고, 그런 이벤트는 장부별 원장이 같은 분개의 장부 전표를 만들어요.
# 장부를 남기지 않은 예전 기록만 계좌 공통으로 장부 칸을 비워 그대로 내보내요.


def _journal_rows(conn, date_from: dt.date, date_to: dt.date, account_id: str | None, openings: bool, ledger_of,
                  closed_only: bool = False):
    """전표 줄: 계좌 공식 전표(`journal_entries`), 장부 배분 계좌는 장부별 원장의 전표로 바꿔서 (R-120, 12/2).
    단 입출금·대체·조정(ACCOUNT_COMMON)은 장부 배분 계좌도 계좌 공식 전표 그대로(장부 칸 빈칸).
    (행, 다시 계산한 전표의 _Entry, 전표 ID → 장부)."""
    rows = conn.execute(_LINES_SQL, {"f": date_from, "t": date_to, "a": account_id, "o": openings}).fetchall()
    accounts = {r[11] for r in rows} | ({account_id} if account_id else set())
    by_book = book_accounts(conn, accounts)
    if not by_book:
        return rows, {}, {}
    if ledger_of is None:
        raise ErpError(f"장부 배분 계좌({', '.join(sorted(by_book))})는 장부 단위로 내보내는데 원장을 불러오지 못했어요.")
    booked = {q for (q,) in conn.execute("select event_seq from cash_allocations where account_id = any(%s)",
                                         (sorted(by_book),))}
    # 입출금·대체·조정은 장부를 남긴 것(v1.84, `cash_allocations`)이면 그 장부의 전표로, 아니면 계좌 공통으로
    rows = [r for r in rows if r[11] not in by_book or (r[4] in ACCOUNT_COMMON and r[1] not in booked)]
    entries, books = {}, {}
    for a in sorted(by_book):
        brows, bents, bks = _book_rows(conn, a, ledger_of(a), date_from, date_to, openings, closed_only)
        rows += brows
        entries.update(bents)
        books.update(bks)
    rows.sort(key=lambda r: (r[11], r[3], r[1], r[2]))      # 계좌, 날짜, 이벤트, 이벤트 안 차례 (줄 순서는 그대로)
    return rows, entries, books


def _symbols(conn: psycopg.Connection, seqs: set[int]) -> dict[int, str]:
    """The stock an event is about (관리항목 종목), if it is about one: its own `symbol`, or a settlement's fill's."""
    if not seqs:
        return {}
    out, exec_of = {}, {}
    for seq, t, p in conn.execute("select seq, event_type, payload from ledger_events where seq = any(%s)", (sorted(seqs),)):
        if p.get("symbol"):
            out[seq] = p["symbol"]
        elif t == "SettlementEvent" and p.get("exec_id"):
            exec_of[seq] = p["exec_id"]
    if exec_of:
        sym = dict(conn.execute("select payload->>'exec_id', payload->>'symbol' from ledger_events"
                                " where event_type in ('ExecutionEvent', 'LateExecutionEvent', 'BondExecutionEvent')"
                                " and payload->>'exec_id' = any(%s)", (sorted(set(exec_of.values())),)).fetchall())
        out.update({seq: sym[e] for seq, e in exec_of.items() if e in sym})
    return out


def _aliases(conn: psycopg.Connection) -> dict[str, str]:
    return dict(conn.execute("select account_id, alias from trading_accounts").fetchall())


def _memos(conn: psycopg.Connection, seqs: set[int]) -> dict[int, str]:
    """A short 적요 per event: what happened, which stock, how many at what price."""
    if not seqs:
        return {}
    names = dict(conn.execute("select symbol, name from instruments").fetchall())
    events = {s: (t, p) for s, t, p in conn.execute(
        "select seq, event_type, payload from ledger_events where seq = any(%s)", (sorted(seqs),))}
    exec_ids = [p["exec_id"] for t, p in events.values() if t == "SettlementEvent"]
    fills = {p["exec_id"]: p for (p,) in conn.execute(
        "select payload from ledger_events where event_type in ('ExecutionEvent', 'LateExecutionEvent', 'BondExecutionEvent')"
        " and payload->>'exec_id' = any(%s)",
        (exec_ids,))} if exec_ids else {}

    def stock(sym: str) -> str:
        return f"{sym} {names.get(sym, '')}".strip()

    reasons = dict(conn.execute("select code, name from common_codes where group_id = 'ADJUSTMENT_REASON'").fetchall())

    out = {}
    for seq, (t, p) in events.items():
        if t in ("ExecutionEvent", "LateExecutionEvent"):
            late = f" (마감 후 체결, 매매일 {p['trade_date']})" if t == "LateExecutionEvent" else ""
            out[seq] = f"{SIDE_NAMES.get(p['side'], p['side'])} 체결 {stock(p['symbol'])} {p['qty']:,}주 @{p['price']:,}{late}"
        elif t == "SettlementEvent":
            f = fills.get(p["exec_id"])
            size = "" if not f else f"채권 액면 {f['face']:,}원" if "face" in f else f"{f['qty']:,}주"   # 채권은 액면 (R-135)
            what = f"{SIDE_NAMES.get(f['side'], f['side'])} 결제 {stock(f['symbol'])} {size}" if f else "결제"
            out[seq] = f"{what} (체결 {p['exec_id']})"
        elif t == "DepositEvent":
            out[seq] = "본사 자금 입금"
        elif t == "OpeningPositionEvent":
            out[seq] = f"기초 보유 {stock(p['symbol'])} {p['qty']:,}주"
        elif t == "BondExecutionEvent":     # R-135: 수량은 액면, 가격은 액면 1만원당
            late = f" (마감 후 체결, 매매일 {p['trade_date']})" if p.get("booked_on") else ""
            out[seq] = (f"{SIDE_NAMES.get(p['side'], p['side'])} 체결 {stock(p['symbol'])} 채권 액면 {p['face']:,}원 "
                        f"@{p['price']} (경과이자 {p['accrued']:,}원){late}")
        elif t == "BondAccrualEvent":
            out[seq] = f"채권 이자 발생 {stock(p['symbol'])} ({p['period_end']} 지급분)"
        elif t == "BondCouponEvent":
            out[seq] = f"채권 이자 지급 {stock(p['symbol'])} ({p['period_end']} 지급분, 원천징수 {p.get('tax', 0):,}원)"
        elif t == "BondRedemptionEvent":
            out[seq] = f"채권 만기 상환 {stock(p['symbol'])} 액면 {p['face']:,}원"
        elif t == "BookCashMoveEvent":
            out[seq] = f"장부 간 자금 대체 {p['from_book']} → {p['to_book']} {p['amount']:,}원 ({p['memo']})"
        elif t == "ShareChangeEvent":
            out[seq] = f"권리 수량 변경 {stock(p['symbol'])} {p['qty_delta']:+,}주 (권리 {p['action_id']})"
        elif t == "CostCorrectionEvent":
            out[seq] = f"매입원가 정정 {stock(p['symbol'])} {p['amount']:+,}원 ({p['note']})"
        elif t in ("NavEvent", "RevaluationEvent"):
            out[seq] = f"{p['date']} 종가 공정가치 평가"
        elif t == "WithdrawalEvent":
            out[seq] = "본사 자금 출금"
        elif t == "TransferOutEvent":
            out[seq] = f"계좌 대체 출금 → {p['to_account']} (대체 {p['transfer_id']})"
        elif t == "TransferInEvent":
            out[seq] = f"계좌 대체 입금 ← {p['from_account']} (대체 {p['transfer_id']})"
        elif t == "DividendAccrualEvent":
            out[seq] = f"배당 인식 {stock(p['symbol'])} {p['qty']:,}주 (권리 {p['action_id']})"
        elif t == "DividendPaymentEvent":
            out[seq] = f"배당 입금 {stock(p['symbol'])} (권리 {p['action_id']}, 원천징수 {p['tax']:,})"
        elif t == "DividendCancelEvent":
            out[seq] = f"배당 인식 취소 {stock(p['symbol'])} (권리 {p['action_id']})"
        elif t == "AdjustmentEvent":
            out[seq] = f"수동 조정 {reasons.get(p['reason'], p['reason'])} (조정 {p['adjustment_id']}): {p['memo']}"
        elif t == "AdjustmentCancelEvent":
            out[seq] = f"수동 조정 취소 (조정 {p['adjustment_id']}): {p['memo']}"
    return out


def _closed_through(conn: psycopg.Connection) -> dict[str, dt.date]:
    """Per account, the last day its books are closed (R-77). Every day up to it is closed too."""
    return dict(conn.execute("select account_id, max(date) from day_closes group by account_id").fetchall())


def _kind_names(conn: psycopg.Connection) -> dict[str, str]:
    """전표 유형 names from the code table (JOURNAL_KIND), so a kind added later is named without a release."""
    names = dict(KIND_NAMES)
    names.update(conn.execute("select code, name from common_codes where group_id = 'JOURNAL_KIND'").fetchall())
    return names


def own_chart(conn: psycopg.Connection) -> Mapping:
    """MiniSTP's chart as the mapping: each account to itself. Used when no mapping file is given."""
    return Mapping("", "", "KRW", {c: (c, n) for c, n in conn.execute("select code, name from accounts_chart_v")})


def export(conn: psycopg.Connection, mapping: Mapping | None, date_from: dt.date, date_to: dt.date,
           by: str = "entry", account_id: str | None = DEFAULT_ACCOUNT, ledger_of=None) -> Export:
    """The documents for [date_from, date_to] of one account (`account_id`), or of all of them (None).
    Raises ErpError instead of returning a file that would mislead. `mapping` None means MiniSTP's own codes.
    장부 배분 계좌(R-120)는 장부별 원장의 전표를 내보내요: `ledger_of(계좌)`가 그 계좌의 원장을 줘요."""
    mapping = mapping or own_chart(conn)
    if by not in BY:
        raise ErpError(f"by는 {', '.join(BY)} 중 하나예요.")
    if date_from > date_to:
        raise ErpError("시작일이 종료일보다 늦어요.")
    aliases = _aliases(conn)
    if account_id is not None and account_id not in aliases:
        raise ErpError(f"계좌 {account_id}가 없어요. account list로 확인하세요.")
    # 기초 잔고(R-110)의 전표는 이미 ERP 장부에 있어서 내보내지 않아요. 3자 대사(reconcile)는 넣어요.
    rows, entries, books = _journal_rows(conn, date_from, date_to, account_id, True, ledger_of, closed_only=True)
    subs = sub_accounts(conn, rows, entries)
    tables = _tables(conn, rows, mapping, account_id)
    if tables is not None:
        codes, settings = _table_codes(conn, rows, tables, entries=entries, subs=subs)
        mapping = Mapping("", "", "KRW", {}, company_chart.fingerprint(list(tables.values()), date_to))
    else:
        # 세목(R-153)에 매핑이 있으면 세목, 없으면 그 기본 계정의 매핑. 자체 계정과목표면 세목 그대로예요.
        keys = [s if (s := _sub_of(subs, r)) in mapping.accounts else r[8] for r in rows]
        unmapped = sorted(set(keys) - set(mapping.accounts))
        if unmapped:
            raise ErpError("매핑이 없는 계정이 있어 파일을 만들지 않았어요: "
                           + ", ".join(f"{c} {MINISTP_NAMES.get(c, '')}".strip() for c in unmapped))
        codes, settings = [mapping.accounts[k] + (None,) for k in keys], None
    rows = [r[:8] + (_sub_of(subs, r),) + r[9:] for r in rows]     # MiniSTP계정 열은 보여 줄 계정(세목)으로
    if by == "entry":
        result = Export(by, _by_entry(conn, rows, codes, aliases, books), mapping, account_id)
    else:
        through = _closed_through(conn)
        open_days = sorted({(r[11], r[3]) for r in rows if r[3] > through.get(r[11], dt.date.min)})
        if open_days:
            raise ErpError("일 마감 전인 날은 일별 합계를 만들 수 없어요(마감 후 체결·배당으로 전표가 더 생길 수 있어요). "
                           "close 명령이나 daily로 마감한 뒤 내보내세요: "
                           + ", ".join(f"{a} {d.isoformat()}" for a, d in open_days))
        result = Export(by, _by_day(rows, codes, aliases, books), mapping, account_id)
    _check_balanced(result.lines)
    result.lines = _with_company(conn, result.lines, mapping)
    if settings is not None:
        result.lines = [replace(ln, document_type=d, currency=c) for ln in result.lines
                        for d, c in [settings[(ln.account_id, ln.date)]]]
    return result


def sub_accounts(conn, rows, extra: dict | None = None) -> dict[int, dict[tuple[str, bool], str]]:
    """전표 ID → {(기본 계정, 차변인가): 보여 줄 계정} (R-153 분개 모형·세목 관리). 관리하는 모형이 없으면 빈 dict."""
    from .journal_master import Book, line_accounts
    book = Book(conn)
    if book.empty or not rows:
        return {}
    entries = _entries(conn, {r[0] for r in rows if r[0] > 0})
    entries.update(extra or {})
    return line_accounts(conn, entries, book)


def _sub_of(subs: dict, row) -> str:
    return subs.get(row[0], {}).get((row[8], row[9] > 0), row[8])


def _owners(conn) -> dict[str, str]:
    return dict(conn.execute("select account_id, company_id from trading_accounts").fetchall())


def _tables(conn, rows, mapping: Mapping | None, account_id: str | None) -> dict[str, company_chart.Resolver] | None:
    """The mapping tables of the companies in the range, or None when none of them has any (R-109).
    A mapping file is refused for a company that has tables, and one file does not mix the two."""
    owner = _owners(conn)
    companies = {owner[r[11]] for r in rows} | ({owner[account_id]} if account_id in owner else set())
    resolvers = {c: company_chart.Resolver(conn, c) for c in sorted(companies)}
    with_tables = {c for c, r in resolvers.items() if r.has_maps}
    if not with_tables:
        return None
    if mapping is not None and mapping.sha256 is not None:
        raise ErpError(f"법인 {', '.join(sorted(with_tables))}은 매핑 표(R-109)가 있어서 매핑 파일을 쓰지 않아요. "
                       "--mapping을 빼고 내보내세요. 매핑은 upload로 고쳐요.")
    without = sorted(companies - with_tables)
    if without:
        raise ErpError(f"매핑 표가 있는 법인({', '.join(sorted(with_tables))})과 없는 법인({', '.join(without)})을 "
                       "한 파일에 섞지 않아요. --account로 나눠 내세요.")
    return resolvers


@dataclass(frozen=True)
class _Entry:
    kind: str
    date: dt.date
    seq: int
    account_id: str
    reverses: int | None
    lines: list[tuple[str, bool]]          # (MiniSTP code, is debit)


def _entries(conn, ids: set[int]) -> dict[int, _Entry]:
    """The entries with these ids and, for each reversal among them, the entry it reverses (and so on)."""
    out: dict[int, _Entry] = {}
    todo = set(ids)
    while todo:
        found: dict[int, list] = {}
        for eid, kind, day, seq, acct, rev, code, dr in conn.execute(
                "select e.entry_id, e.kind, e.date, e.event_seq, e.account_id, e.reverses_entry_id, l.account_code,"
                " l.debit > 0 from journal_entries e join journal_lines l using (entry_id)"
                " where e.entry_id = any(%s) order by e.entry_id, l.line_id", (sorted(todo),)):
            found.setdefault(eid, [kind, day, seq, acct, rev, []])[5].append((code, dr))
        for eid, (kind, day, seq, acct, rev, lines) in found.items():
            out[eid] = _Entry(kind, day, seq, acct, rev, lines)
        todo = {e.reverses for e in out.values() if e.reverses is not None and e.reverses not in out}
    return out


def _resolve_entries(conn, ids: set[int], tables: dict[str, company_chart.Resolver], extra: dict | None = None,
                     subs: dict | None = None):
    """Per entry id, {(MiniSTP code, is debit): Resolution} from its company's tables (R-109), and the lines that
    have none. A reversal takes the accounts of the entry it reverses, sides swapped. `extra`: 다시 계산한
    장부 전표(음수 ID, R-120)."""
    owner = _owners(conn)
    entries = _entries(conn, {i for i in ids if i > 0})
    entries.update(extra or {})
    symbols = _symbols(conn, {e.seq for e in entries.values()})
    assets = dict(conn.execute("select symbol, asset_type from instruments").fetchall())
    resolved: dict[int, dict[tuple[str, bool], company_chart.Resolution]] = {}
    gaps: list[str] = []

    def resolve(eid: int) -> dict[tuple[str, bool], company_chart.Resolution]:
        if eid in resolved:
            return resolved[eid]
        e = entries[eid]
        out: dict[tuple[str, bool], company_chart.Resolution] = {}
        resolved[eid] = out
        r = tables.get(owner[e.account_id])
        if r is None:
            return out
        if e.reverses is not None:
            # 평가 환입·조정 취소: 원 전표가 쓴 법인 계정을 차대만 바꿔서. 그사이 매핑이 바뀌어도 원 전표와 같은 계정으로 지워요.
            original = resolve(e.reverses)
            for code, debit in e.lines:
                if (code, not debit) in original:
                    out[(code, debit)] = replace(original[(code, not debit)], memo=None)
                else:
                    gaps.append(f"반대전표 {doc_no(e.seq, 1)}의 {company_chart.SIDES['D' if debit else 'C']} {code} "
                                "줄을 원 전표에서 정하지 못했어요")
            return out
        asset = assets.get(symbols.get(e.seq, ""))
        fits = fitting(e.kind, e.lines, asset)
        if not fits:
            gaps.append(f"전표 {doc_no(e.seq, 1)}({e.kind})에 맞는 분개 모형이 없어요")
            return out
        for code, debit in e.lines:
            side = "D" if debit else "C"
            sub = (subs or {}).get(eid, {}).get((code, debit))
            found = [r.resolve(t.code, side, code, asset, e.date, sub) for t in fits]
            if found[0] is None:
                gaps.append(f"법인 {r.company_id} {fits[0].code} {company_chart.SIDES[side]} {code} "
                            f"{MINISTP_NAMES.get(code, '')} ({e.date})")
                continue
            if any(f is None or f.code != found[0].code for f in found[1:]):
                gaps.append(f"법인 {r.company_id} {'·'.join(t.code for t in fits)} {company_chart.SIDES[side]} {code}이 "
                            "모형마다 다른 법인 계정으로 가요")
                continue
            out[(code, debit)] = found[0]
        return out

    for eid in sorted(ids):
        resolve(eid)
    return resolved, gaps


def company_lines(conn: psycopg.Connection, ids: set[int]) -> dict[tuple[int, str, bool], company_chart.Resolution]:
    """Screens (STP-3200): the company account of each line of these entries, for companies that keep mapping
    tables. A line with none is left out; nothing is refused here (the export is where a gap stops things)."""
    if not ids:
        return {}
    owner = _owners(conn)
    cids = {owner[a] for (a,) in conn.execute("select distinct account_id from journal_entries where entry_id = any(%s)",
                                               (sorted(ids),))}
    tables = {c: r for c in cids if (r := company_chart.Resolver(conn, c)).has_maps}
    if not tables:
        return {}
    from .journal_master import Book, line_accounts
    book = Book(conn)
    subs = {} if book.empty else line_accounts(conn, _entries(conn, ids), book)
    resolved, _ = _resolve_entries(conn, ids, tables, subs=subs)
    return {(eid, code, debit): res for eid, lines in resolved.items() for (code, debit), res in lines.items()}


def _table_codes(conn, rows, tables: dict[str, company_chart.Resolver], need_settings: bool = True,
                 entries: dict | None = None, subs: dict | None = None):
    """Per row, (company account, its name, 적요 or None) from the company's tables (R-109), and per (account, day)
    the company's (전표유형, 통화). Raises ErpError naming every line or day that has nothing."""
    owner = _owners(conn)
    resolved, gaps = _resolve_entries(conn, {r[0] for r in rows}, tables, entries, subs)

    codes = []
    for row in rows:
        got = resolved[row[0]].get((row[8], row[9] > 0))
        codes.append((got.code, got.name, got.memo) if got else None)
    settings = {}
    for acct, day in sorted({(r[11], r[3]) for r in rows} if need_settings else ()):
        s = tables[owner[acct]].setting(day)
        if s is None:
            gaps.insert(0, f"법인 {owner[acct]}의 ERP설정(전표유형·통화)이 {day}에 없어요")
        settings[(acct, day)] = s
    if gaps:
        seen = list(dict.fromkeys(gaps))
        raise ErpError("법인 계정 매핑이 없는 줄이 있어 파일을 만들지 않았어요: " + _some(seen, 8)
                       + ". erp mapping check --company로 빈 줄을 보고 upload로 채워 주세요.")
    return codes, settings


def _with_company(conn, lines: list[DocLine], mapping: Mapping) -> list[DocLine]:
    """Each line's 회사코드 (v2.14): the ERP code its account's company had on the line's day. A company without
    one (or before its first) takes the mapping file's `company`, so one mapping can serve a single company."""
    owner = dict(conn.execute("select account_id, company_id from trading_accounts").fetchall())
    history: dict[str, list[tuple[dt.date, str]]] = defaultdict(list)
    for cid, day, code in conn.execute("select company_id, effective_from, erp_company_code from company_erp_codes"
                                       " order by company_id, effective_from, id"):
        history[cid].append((day, code))

    def code_on(acct: str, day: dt.date) -> str:
        found = [c for start, c in history.get(owner.get(acct, ""), []) if start <= day]
        return found[-1] if found else mapping.company

    return [replace(ln, company=code_on(ln.account_id, ln.date)) for ln in lines]


def _by_entry(conn, rows, codes: list[tuple], aliases: dict[str, str], books: dict | None = None) -> list[DocLine]:
    """`codes`: per row, (ERP code, ERP name, 적요 from a template line map or None). `books`: 장부 전표의 장부."""
    books = books or {}
    seqs = {r[1] for r in rows}
    memos, symbols, kinds = _memos(conn, seqs), _symbols(conn, seqs), _kind_names(conn)
    out, line_no, current = [], 0, None
    for (entry_id, seq, k, date, kind, source_id, rev_seq, rev_k, code, dr, cr, acct, _), (erp_code, erp_name, line_memo) \
            in zip(rows, codes):
        if entry_id != current:
            current, line_no = entry_id, 0
        line_no += 1
        memo = memos.get(seq) or kinds.get(kind, kind)
        if line_memo:
            memo = line_memo               # 모형매핑의 적요 (R-109): 법인이 정한 문구가 이겨요
        reverses = doc_no(rev_seq, rev_k) if rev_seq is not None else ""
        if reverses:
            memo = f"{kinds.get(kind, kind)} (반대전표: {reverses})"
        book = books.get(entry_id, ("", "", ""))
        out.append(DocLine(doc_no(seq, k), date, line_no, erp_code, erp_name, dr, cr, memo, code, str(seq), reverses,
                           acct, aliases.get(acct, ""), symbols.get(seq, ""), book_id=book[0], book_name=book[1],
                           purpose=book[2]))
    return out


def _by_day(rows, codes: list[tuple], aliases: dict[str, str], books: dict | None = None) -> list[DocLine]:
    """One document per (account, day): an ERP posts each brokerage account's day on its own. Lines add up per
    ERP account, so several MiniSTP accounts (or template lines) mapped to one company account make one line.
    장부 배분 계좌는 ERP 계정과 장부마다 한 줄이에요(장부가 관리항목)."""
    books = books or {}
    days: dict[tuple[str, dt.date], dict] = {}
    for (entry_id, seq, k, date, kind, source_id, rev_seq, rev_k, code, dr, cr, acct, _), c in zip(rows, codes):
        d = days.setdefault((acct, date), {"net": defaultdict(int), "src": defaultdict(set), "entries": set(), "seqs": set()})
        erp = (c[0], c[1], *books.get(entry_id, ("", "", "")))
        d["net"][erp] += dr - cr
        d["src"][erp].add(code)
        d["entries"].add(entry_id)
        d["seqs"].add(seq)
    out = []
    for acct, date in sorted(days):
        d = days[(acct, date)]
        no = day_doc_no(date, acct)
        memo = f"MiniSTP {acct} {date.isoformat()} 일계 (전표 {len(d['entries'])}건)"
        events = f"{min(d['seqs'])}~{max(d['seqs'])}"
        line_no = 0
        for (erp_code, erp_name, book_id, book_name, purpose), net in sorted(d["net"].items()):
            if net == 0:
                continue
            line_no += 1
            out.append(DocLine(no, date, line_no, erp_code, erp_name, max(net, 0), max(-net, 0), memo,
                               ",".join(sorted(d["src"][(erp_code, erp_name, book_id, book_name, purpose)])), events, "",
                               acct, aliases.get(acct, ""), book_id=book_id, book_name=book_name, purpose=purpose))
    return out


def _check_balanced(lines: list[DocLine]) -> None:
    docs: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for ln in lines:
        docs[ln.doc_no][0] += ln.debit
        docs[ln.doc_no][1] += ln.credit
    bad = [f"{no} 차변 {dr:,} 대변 {cr:,}" for no, (dr, cr) in docs.items() if dr != cr]
    if bad:
        raise ErpError("차대가 맞지 않는 전표가 있어 파일을 만들지 않았어요: " + "; ".join(bad))


def render_csv(result: Export) -> bytes:
    """The upload file: UTF-8 with BOM so Excel opens the Korean headers."""
    mapping = result.mapping
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(HEADER)
    for ln in result.lines:
        w.writerow([ln.company or mapping.company, ln.document_type or mapping.document_type, ln.doc_no,
                    ln.date.isoformat(), ln.currency or mapping.currency,
                    ln.line_no, ln.erp_code, ln.erp_name, ln.debit, ln.credit, ln.memo,
                    ln.account_id, ln.account_name, ln.symbol, ln.ministp_accounts, ln.events, ln.reverses,
                    ln.book_id, ln.book_name, ln.purpose])
    return buf.getvalue().encode("utf-8-sig")


def _refuse_existing(*paths: pathlib.Path) -> None:
    for p in paths:
        if p.exists():
            raise ErpError(f"{p}이 이미 있어요. 같은 전표를 두 번 올리지 않도록 덮어쓰지 않아요. 지우거나 --out으로 다른 이름을 주세요.")


def _publish(path: pathlib.Path, data: bytes) -> pathlib.Path:
    """Write under `<name>.tmp`, flush to disk, then give it its name in one step. Never replaces a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        os.link(tmp, path)                 # fails if the name is taken, unlike a rename on POSIX
    except FileExistsError:
        raise ErpError(f"{path}이 이미 있어요. 덮어쓰지 않아요.") from None
    finally:
        tmp.unlink(missing_ok=True)
    return path


def write_csv(result: Export, path: str | pathlib.Path) -> pathlib.Path:
    """The upload file alone, written then renamed. Refuses to overwrite: a second file for the same range is
    how a document gets posted twice. `deliver` is what the command uses: it also keeps the send history."""
    p = pathlib.Path(path)
    _refuse_existing(p)
    return _publish(p, render_csv(result))


def control_path(path: str | pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(path)
    return p.with_suffix(".ctl")


def control_text(result: Export, file_name: str, sha256: str, size: int, export_id: int, date_from: dt.date,
                 date_to: dt.date, created_at: dt.datetime) -> str:
    """The control file: what the receiver checks before posting. Plain `key=value` lines, UTF-8 without BOM."""
    rows = [("file", file_name), ("sha256", sha256), ("bytes", size), ("export_id", export_id),
            ("account", result.account_id or "ALL"), ("from", date_from.isoformat()), ("to", date_to.isoformat()),
            ("unit", UNITS[result.by]), ("company", result.company),
            ("document_type", result.document_type), ("documents", result.documents),
            ("lines", len(result.lines)), ("debit", result.debit), ("credit", result.credit),
            ("created_at", created_at.isoformat(timespec="seconds"))]
    return "".join(f"{k}={v}\n" for k, v in rows)


@dataclass(frozen=True)
class Clash:
    doc_no: str             # the document of this export
    sent_as: str            # the document already exported
    export_id: int
    same_document: bool     # False: the same account and day went out in the other unit


def _docs(result: Export) -> dict[str, tuple[str, dt.date]]:
    """doc_no -> (account, date) of each document of the export."""
    out: dict[str, tuple[str, dt.date]] = {}
    for ln in result.lines:
        out.setdefault(ln.doc_no, (ln.account_id, ln.date))
    return out


def clashes(conn: psycopg.Connection, result: Export) -> list[Clash]:
    """Documents of `result` that an export not voided already holds, or whose account and day it holds in the
    other unit (건별 and 일별 합계 of the same day would post that day twice)."""
    docs = _docs(result)
    if not docs:
        return []
    nos = list(docs)
    rows = conn.execute(
        "select x.doc_no, d.doc_no, d.export_id, d.doc_no = x.doc_no"
        "  from unnest(%s::text[], %s::text[], %s::date[]) as x (doc_no, account_id, doc_date)"
        "  join erp_export_docs d on d.doc_no = x.doc_no or (d.account_id = x.account_id and d.doc_date = x.doc_date)"
        "  join erp_exports e on e.export_id = d.export_id"
        " where not exists (select 1 from erp_export_voids v where v.export_id = d.export_id)"
        "   and (d.doc_no = x.doc_no or e.unit <> %s)"
        " order by x.doc_no, d.export_id",
        (nos, [docs[n][0] for n in nos], [docs[n][1] for n in nos], UNITS[result.by])).fetchall()
    return [Clash(*r) for r in rows]


def without(result: Export, doc_nos: set[str]) -> Export:
    return Export(result.by, [ln for ln in result.lines if ln.doc_no not in doc_nos], result.mapping, result.account_id)


@dataclass(frozen=True)
class Delivered:
    export_id: int
    result: Export
    csv: pathlib.Path
    control: pathlib.Path
    sha256: str
    skipped: int            # documents left out because they were already exported (`new_only`)


def deliver(conn: psycopg.Connection, result: Export, path: str | pathlib.Path, date_from: dt.date, date_to: dt.date,
            new_only: bool = False, ledger_of=None) -> Delivered:
    """`erp export`: the upload file, its control file and the send history, all or nothing (R-104).

    장부 배분 계좌(R-120): 내보내는 장부 전표는 마감한 날의 것이에요. 그 가운데 아직 확정 저장하지 않은 전표(이 기능 전에
    마감했거나 마감 뒤에 장부를 더한 계좌)는 `ledger_of`가 있으면 같은 트랜잭션에서 저장해요: ERP로 나간 장부 전표는
    `book_journal_entries`에 있어요.

    A document an export not voided already holds stops the export, unless `new_only`, which leaves those out.
    The same account and day in the other unit always stops it. The files are published inside the
    transaction and removed again if it does not commit, so a file on disk always has its history row."""
    p = pathlib.Path(path)
    ctl = control_path(p)
    _refuse_existing(p, ctl)
    skipped = 0
    with conn.transaction():
        found = clashes(conn, result)
        other_unit = [c for c in found if not c.same_document]
        if other_unit:
            raise ErpError("같은 계좌·날짜를 다른 단위(건별/일별 합계)로 이미 내보냈어요. ERP에 그날이 두 번 잡혀요: "
                           + _some([f"{c.doc_no} ↔ {c.sent_as} (내보내기 {c.export_id})" for c in other_unit])
                           + ". 먼저 낸 파일을 ERP가 받지 않았다면 erp void로 무효로 하세요.")
        if found and not new_only:
            raise ErpError(f"이미 내보낸 전표 {len({c.doc_no for c in found})}건이 들어 있어요: "
                           + _some([f"{c.doc_no} (내보내기 {c.export_id})" for c in found])
                           + ". 새 전표만 내려면 --new-only, ERP가 받지 않은 파일이면 erp void로 무효로 하세요.")
        if found:
            sent = {c.doc_no for c in found}
            skipped, result = len(sent), without(result, sent)
            if not result.lines:
                raise ErpError(f"새로 낼 전표가 없어요. 이 기간의 전표 {skipped}건은 모두 이미 내보냈어요.")
        if ledger_of is not None:
            from .allocation import AllocationError, store_book_journal
            through = _closed_through(conn)
            for a in sorted(book_accounts(conn, {ln.account_id for ln in result.lines})):
                if a in through:
                    try:
                        store_book_journal(conn, ledger_of(a), a, through[a])
                    except AllocationError as e:
                        raise ErpError(str(e)) from e
        data = render_csv(result)
        digest = hashlib.sha256(data).hexdigest()
        _, actor, _ = audit.origin()
        export_id, created_at = conn.execute(
            "insert into erp_exports (account_id, date_from, date_to, unit, company_code, document_type, mapping_sha256,"
            " documents, lines, debit_total, credit_total, file_name, file_sha256, created_by)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning export_id, created_at",
            (result.account_id, date_from, date_to, UNITS[result.by], result.company,
             result.document_type, result.mapping.sha256, result.documents, len(result.lines),
             result.debit, result.credit, p.name, digest, actor)).fetchone()
        with conn.cursor() as cur:
            cur.executemany("insert into erp_export_docs (export_id, doc_no, account_id, doc_date) values (%s, %s, %s, %s)",
                            [(export_id, no, a, d) for no, (a, d) in _docs(result).items()])
        audit.record(conn, "ERP_EXPORT", account_id=result.account_id, target=export_ref(export_id),
                     detail={"file": p.name, "sha256": digest, "unit": UNITS[result.by], "from": date_from,
                             "to": date_to, "documents": result.documents, "lines": len(result.lines),
                             "debit": result.debit, "skipped": skipped, "mapping_sha256": result.mapping.sha256})
        written = []
        try:
            written.append(_publish(p, data))
            written.append(_publish(ctl, control_text(result, p.name, digest, len(data), export_id, date_from,
                                                      date_to, created_at).encode("utf-8")))
        except BaseException:
            for w in written:
                w.unlink(missing_ok=True)
            raise
    return Delivered(export_id, result, p, ctl, digest, skipped)


def export_ref(export_id: int) -> str:
    return f"ERP-{export_id}"


def _some(items: list[str], n: int = 5) -> str:
    return ", ".join(items[:n]) + (f" 외 {len(items) - n}건" if len(items) > n else "")


def void(conn: psycopg.Connection, export_id: int, reason: str) -> None:
    """`erp void`: the ERP did not take this file, so its documents may be exported again (R-104).
    The history row stays; only a void row is added. Removing the file itself is the person's job."""
    if not (reason or "").strip():
        raise ErpError("무효 사유를 적어 주세요 (--reason).")
    with conn.transaction():
        row = conn.execute("select account_id, status from erp_exports_v where export_id = %s", (export_id,)).fetchone()
        if row is None:
            raise ErpError(f"내보내기 {export_id}번이 없어요. erp history로 확인하세요.")
        if row[1] == "VOIDED":
            raise ErpError(f"내보내기 {export_id}번은 이미 무효예요.")
        _, actor, _ = audit.origin()
        conn.execute("insert into erp_export_voids (export_id, reason, voided_by) values (%s, %s, %s)",
                     (export_id, reason.strip(), actor))
        audit.record(conn, "ERP_EXPORT_VOID", account_id=row[0], target=export_ref(export_id),
                     detail={"reason": reason.strip()})


def history(conn: psycopg.Connection, limit: int = 20) -> list[tuple]:
    """(번호, 계좌, 시작일, 종료일, 단위, 전표 수, 차변 합계, 파일, 상태, 내보낸 사람, 시각, 무효 사유), newest first."""
    return conn.execute(
        "select export_id, account_id, date_from, date_to, unit, documents, debit_total, file_name, status,"
        " created_by, created_at, void_reason from erp_exports_v order by export_id desc limit %s", (limit,)).fetchall()


def problems(conn: psycopg.Connection) -> list[str]:
    """Where the send history does not hold together: an export whose document rows do not match its count,
    or a document in two exports that are not voided (the trigger refuses it; this finds drift)."""
    bad = [f"내보내기 {i}: 전표 {n}건인데 전표 행 {m}개" for i, n, m in conn.execute(
        "select e.export_id, e.documents, count(d.doc_no) from erp_exports e"
        " left join erp_export_docs d using (export_id) group by e.export_id, e.documents"
        " having count(d.doc_no) <> e.documents order by 1")]
    bad += [f"{no}: 내보내기 {ids}" for no, ids in conn.execute(
        "select d.doc_no, string_agg(d.export_id::text, ', ' order by d.export_id) from erp_export_docs d"
        " where not exists (select 1 from erp_export_voids v where v.export_id = d.export_id)"
        " group by d.doc_no having count(*) > 1 order by 1")]
    return bad


def default_out(date_from: dt.date, date_to: dt.date, by: str, account_id: str | None = DEFAULT_ACCOUNT) -> pathlib.Path:
    kind = "건별" if by == "entry" else "일별"
    span = f"{date_from:%Y%m%d}" if date_from == date_to else f"{date_from:%Y%m%d}-{date_to:%Y%m%d}"
    return pathlib.Path("erp-export") / f"전표_{account_id or '전체계좌'}_{span}_{kind}.csv"


# ---------- ERP 3자 대사 (R-106): MiniSTP 장부, ERP 총계정원장, 증권사 ----------
# The ERP keeps the company's books; MiniSTP keeps one brokerage account's part of them; the broker keeps the
# account itself. They agree when, account by ERP account, the three say the same amount.
# - 잔액 (balance on the as-of date) for assets and liabilities, 기간 (amount booked in the period) for the rest:
#   the ERP closes its income accounts every year, MiniSTP does not. 선납세금 (1040) is a period amount too: the
#   ERP sets it off against the year's corporate tax at year end. 본사 자금 대체 (3010) is what moved between the
#   company's bank and the brokerage account in the period.
# - The broker's side exists for two accounts only: 증권예치금 (1010) against the broker's 예수금 and FVPL 금융자산
#   (1100) against its 매입금액, both from the last daily recon of the day (R-70). The rest the broker does not keep.
# Amounts are signed debit-positive (차변 +, 대변 −), the way an ERP trial balance lists them. Nothing is written.

PERIOD_ACCOUNTS = {"1040"}           # assets read as a period amount (see above)
BROKER_ITEMS = {"1010": "CASH_D0", "1100": "BOOK_COST"}
ERP_HEADERS = {"code": ("계정코드", "ERP계정", "code"), "name": ("계정명", "name"), "amount": ("잔액", "금액", "amount"),
               "debit": ("차변", "debit"), "credit": ("대변", "credit")}


def _is_period(ministp_code: str) -> bool:
    return ministp_code[0] in "345" or ministp_code in PERIOD_ACCOUNTS


@dataclass(frozen=True)
class ReconLine:
    erp_code: str
    erp_name: str
    basis: str                  # "잔액" or "기간"
    ministp: int
    erp: int | None             # None: the ERP file does not have the account (counted as 0: ERPs leave out zero balances)
    broker: int | None          # None: the broker does not keep this account (or no recon that day)
    ministp_accounts: str

    @property
    def erp_diff(self) -> int | None:
        return (self.erp or 0) - self.ministp

    @property
    def broker_diff(self) -> int | None:
        return None if self.broker is None else self.broker - self.ministp

    @property
    def ok(self) -> bool:
        return self.erp_diff == 0 and self.broker_diff in (None, 0)


@dataclass
class Recon:
    as_of: dt.date
    period_from: dt.date
    account_id: str | None
    lines: list[ReconLine]
    erp_only: list[tuple[str, str, int]]    # ERP rows of a mapped code with no MiniSTP amount... or not mapped at all
    broker_note: str

    @property
    def ok(self) -> bool:
        return all(ln.ok for ln in self.lines)


def load_erp_balances(path: str | pathlib.Path) -> dict[str, tuple[str, int]]:
    """The ERP side: a CSV of ERP account code and amount (잔액, or 차변 and 대변), debit-positive, as the ERP's
    계정별 원장/시산표 exports it. Codes that appear twice are added up. UTF-8 with or without BOM."""
    p = pathlib.Path(path)
    if not p.exists():
        raise ErpError(f"ERP 잔액 파일 {p}이 없어요.")
    rows = list(csv.reader(p.read_text(encoding="utf-8-sig").splitlines()))
    if not rows:
        raise ErpError(f"{p}이 비어 있어요.")
    head = [h.strip() for h in rows[0]]

    def col(key):
        return next((head.index(h) for h in ERP_HEADERS[key] if h in head), None)
    code_i, name_i, amt_i, dr_i, cr_i = col("code"), col("name"), col("amount"), col("debit"), col("credit")
    if code_i is None or (amt_i is None and (dr_i is None or cr_i is None)):
        raise ErpError(f"{p}의 머리글에 계정코드와 잔액(또는 차변·대변) 열이 있어야 해요: 지금 {', '.join(head)}")

    def num(v: str, line: int) -> int:
        t = (v or "").strip().replace(",", "")
        if t in ("", "-"):
            return 0
        try:
            return int(t)
        except ValueError:
            raise ErpError(f"{p} {line}번째 줄의 금액 {v!r}이 원 단위 정수가 아니에요.") from None
    out: dict[str, tuple[str, int]] = {}
    for i, r in enumerate(rows[1:], start=2):
        if not r or not r[code_i].strip():
            continue
        code = r[code_i].strip()
        amount = num(r[amt_i], i) if amt_i is not None else num(r[dr_i], i) - num(r[cr_i], i)
        name = r[name_i].strip() if name_i is not None and name_i < len(r) else ""
        prev = out.get(code, (name, 0))
        out[code] = (prev[0] or name, prev[1] + amount)
    return out


def reconcile(conn: psycopg.Connection, mapping: Mapping | None, erp_rows: dict[str, tuple[str, int]],
              as_of: dt.date, period_from: dt.date | None = None, account_id: str | None = None,
              ledger_of=None) -> Recon:
    """`erp recon`: MiniSTP against the ERP file and the broker, per ERP account (R-106). `account_id` None takes
    every brokerage account together, as the ERP keeps them."""
    mapping = mapping or own_chart(conn)
    period_from = period_from or dt.date(as_of.year, 1, 1)
    if period_from > as_of:
        raise ErpError("기간 시작일이 기준일보다 늦어요.")
    if account_id is not None and account_id not in _aliases(conn):
        raise ErpError(f"계좌 {account_id}가 없어요. account list로 확인하세요.")
    lines_all, entries, books = _journal_rows(conn, dt.date.min, as_of, account_id, False, ledger_of)
    subs = sub_accounts(conn, lines_all, entries)      # 내보낸 전표와 같은 계정으로 모아요 (R-153 세목)
    tables = _tables(conn, lines_all, mapping, account_id)
    amounts: dict[tuple[str, str, str], list[int]] = defaultdict(lambda: [0, 0])     # (MiniSTP, ERP code, name)
    if tables is not None:
        # 법인 매핑 표(R-109): 줄마다 정한 법인 계정으로 모아요. 모형 줄 예외가 있으면 MiniSTP 계정 하나가 둘로 갈려요.
        codes, _ = _table_codes(conn, lines_all, tables, need_settings=False, entries=entries, subs=subs)
        mapped = {c for r in tables.values() for c in r.accounts}
        for r, c in zip(lines_all, codes):
            a = amounts[(_sub_of(subs, r), c[0], c[1])]
            a[0] += r[9] - r[10]
            a[1] += (r[9] - r[10]) if r[3] >= period_from else 0
    else:
        per_code: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for r in lines_all:
            k = s if (s := _sub_of(subs, r)) in mapping.accounts else r[8]
            per_code[k][0] += r[9] - r[10]
            per_code[k][1] += (r[9] - r[10]) if r[3] >= period_from else 0
        unmapped = sorted({c for c, (bal, per) in per_code.items() if bal or per} - set(mapping.accounts))
        if unmapped:
            raise ErpError("매핑이 없는 계정이 있어 대사하지 않았어요: "
                           + ", ".join(f"{c} {MINISTP_NAMES.get(c, '')}".strip() for c in unmapped))
        mapped = {v[0] for v in mapping.accounts.values()}
        for c, v in per_code.items():
            if c in mapping.accounts:
                amounts[(c,) + mapping.accounts[c]] = v
    erp_side: dict[tuple[str, str], dict] = {}
    for (code, erp_code, erp_name), (balance, period) in sorted(amounts.items()):
        if not (balance or period):
            continue
        basis = "기간" if _is_period(code) else "잔액"
        d = erp_side.setdefault((erp_code, erp_name), {"basis": basis, "amount": 0, "src": set()})
        if d["basis"] != basis:
            raise ErpError(f"ERP 계정 {erp_code}에 잔액으로 볼 계정과 기간으로 볼 계정이 함께 매핑돼 있어요. "
                           "3자 대사를 하려면 매핑을 나눠 주세요.")
        d["amount"] += int(period if basis == "기간" else balance)
        d["src"].add(code)
    broker, note = _broker_side(conn, as_of, account_id)
    if books and "1100" in broker:     # 장부 배분 계좌: 1100은 FVPL 장부 몫뿐이라 증권사 매입금액(계좌 전체)과 바로 맞추지 않아요
        broker.pop("1100")
        note = (note + " " if note else "") + ("장부 배분 계좌는 매입금액이 장부(1100 FVPL·1120 FVOCI)로 나뉘어 증권사 "
                                               "매입금액은 계좌 원장 대사(STP-2100)와 장부 대사(STP-2120)에서 맞춰요.")
    lines = []
    for (erp_code, erp_name), d in sorted(erp_side.items()):
        src = sorted(d["src"])
        legs = [broker[c] for c in src if c in BROKER_ITEMS and c in broker]
        has_broker = bool(legs) and all(c in BROKER_ITEMS for c in src)
        e = erp_rows.get(erp_code)
        lines.append(ReconLine(erp_code, erp_name or (e[0] if e else ""), d["basis"], d["amount"],
                               e[1] if e else None, sum(legs) if has_broker else None, ",".join(src)))
    seen = {ln.erp_code for ln in lines}
    erp_only = [(c, n, a) for c, (n, a) in sorted(erp_rows.items()) if c not in seen and c in mapped and a]
    return Recon(as_of, period_from, account_id, lines, erp_only, note)


def _broker_side(conn: psycopg.Connection, as_of: dt.date, account_id: str | None) -> tuple[dict[str, int], str]:
    """The broker's 예수금 and 매입금액 from each account's last daily recon of the as-of date (R-70)."""
    rows = conn.execute(
        "with last as (select account_id, max(run_id) as run_id from recon_results"
        "               where date = %(d)s and item in ('CASH_D0', 'BOOK_COST')"
        "                 and (%(a)s::text is null or account_id = %(a)s) group by account_id)"
        " select r.item, sum(r.broker_value), count(distinct r.account_id)"
        "   from recon_results r join last using (account_id, run_id)"
        "  where r.item in ('CASH_D0', 'BOOK_COST') and r.supersedes_id is null group by r.item",
        {"d": as_of, "a": account_id}).fetchall()
    wanted = 1 if account_id else conn.execute("select count(*) from trading_accounts").fetchone()[0]
    got = {item: (int(v), n) for item, v, n in rows}
    if not got:
        return {}, f"{as_of} 일 마감 대사가 없어 증권사 쪽은 비워 뒀어요."
    out = {}
    for code, item in BROKER_ITEMS.items():
        if item in got and got[item][1] == wanted:
            out[code] = got[item][0]
    if not out:
        return {}, f"{as_of} 일 마감 대사가 모든 계좌에 있지 않아 증권사 쪽은 비워 뒀어요."
    return out, f"{as_of} 일 마감 대사의 증권사 예수금·매입금액"


RECON_HEADER = ["ERP계정", "계정명", "기준", "MiniSTP", "ERP", "ERP차이", "증권사", "증권사차이", "결과", "MiniSTP계정"]


def write_recon_csv(recon: Recon, path: str | pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(path)
    _refuse_existing(p)
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(RECON_HEADER)
    for ln in recon.lines:
        w.writerow([ln.erp_code, ln.erp_name, ln.basis, ln.ministp, "" if ln.erp is None else ln.erp,
                    "" if ln.erp_diff is None else ln.erp_diff, "" if ln.broker is None else ln.broker,
                    "" if ln.broker_diff is None else ln.broker_diff, "일치" if ln.ok else "불일치", ln.ministp_accounts])
    return _publish(p, buf.getvalue().encode("utf-8-sig"))
