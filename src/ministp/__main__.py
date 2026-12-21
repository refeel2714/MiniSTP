"""MiniSTP command line, run on the owner's PC.

    python -m ministp db-init                     # 처음 한 번: DB와 테이블 만들기
    python -m ministp open                        # 처음 한 번: 증권사 잔고를 원장 시작값으로
    python -m ministp run                         # 장중: 실시간 체결 반영 + 주문 콘솔 (IBOR)
    python -m ministp order 069500 buy 1          # 장중: 시장가 주문 1건 (--limit 가격)
    python -m ministp daily                       # 매 영업일 장 마감 후(15:40~): 결제, NAV, 대사, 일 마감
    python -m ministp status                      # 보유, 예수금, NAV, 무오류 연속일
    python -m ministp resolve 12 FEE_DIFF "메모"   # 불일치 판단 기록 (새 행으로 추가)
    python -m ministp cost-fix                    # 장부금액 정정 대상 보기 (R-32 v2), --apply --note "메모"로 기록
    python -m ministp close                       # 불일치를 판단한 날의 장부 마감 (깨끗한 날은 daily가 마감)
    python -m ministp sample-db                   # 데모용 샘플 DB(ministp_sample) 만들기, 운영 DB와 별개
    python -m ministp account list                # 계좌 목록. open/run/order/daily/status는 --account 계좌ID
    python -m ministp code list                   # 공통코드 그룹. code list 그룹ID는 그 그룹의 코드와 코드명
    python -m ministp dividend list               # 현금배당 권리와 계좌별 인식·입금 현황 (등록은 dividend add)
    python -m ministp share-change list           # 분할·병합, 무상증자·주식배당 권리와 계좌별 반영 (등록은 split, bonus)
    python -m ministp cash list                   # 입출금·대체 내역과 출금가능금액 (기록은 cash deposit | withdraw | transfer)
    python -m ministp adjust list                 # 수동 조정 내역 (예탁금 이용료, 수수료·세금·배당 차이. 기록은 adjust add)
    python -m ministp audit                       # 감사 로그: 누가 언제 무엇을 했고 어떻게 끝났는지 (거부·실패 포함)
    python -m ministp master fetch                # 시장 전체 종목정보(KIS 마스터 파일) 받아 두기, 키 필요 없음
    python -m ministp master check                # 받은 종목정보 점검: 전일 대비, 등록 종목, 기준가 대조 (읽기 전용)
    python -m ministp master load                 # 받은 종목정보를 DB 이력에 넣기: 바뀐 종목만 (ERD v2.7)
    python -m ministp etf-pdf fetch 069500        # ETF 구성종목(KIS 구성종목시세, 상위 30)을 날짜별 폴더에 그대로 받아 두기 (DB 안 씀)
    python -m ministp etf-pdf load                # 받은 구성종목을 원장에 넣기 (상위 30 + 기타), import는 KRX PDF 엑셀 (전체)
    python -m ministp erp export --from 2026-11-18  # 분개를 ERP 일반전표 업로드 CSV와 통제 파일로 (전송 이력)
    python -m ministp close-check                 # 마감 점검: 오늘 단계별 결과를 보고 이력에 남기기 (단계 기준은 close-step list)
    python -m ministp basket simulate --amount 10000000  # 바스켓 주문 시뮬레이션 (계산만, 주문 안 함)
    python -m ministp dart watch                  # 보유 종목 최근 공시(DART)를 권리 사건으로 (읽기 전용, 인증키 필요)
    python -m ministp mcp                         # AI 에이전트용 읽기 전용 MCP 서버 (stdio, 주문·결재 도구 없음)

Paper (모의투자) only until Phase 4. Keys are asked for and never saved.
"""
import argparse
import datetime as dt
import getpass
import os
import queue
import sys
import threading
import time
import urllib.parse

import psycopg

from . import adjustments, approval, audit, cash, market_hours
from .broker import KisClient, KisConfig, KisError, trading_env
from .calendar import CalendarNotLoadedError
from .cli import ask_missing, krx_calendar
from .fees import FeeSchedule
from .ledger import INITIAL_NAV, LedgerHaltedError, Side
from .oms import OrderStatus
from .accounts import (STATUSES, add_account, add_company, erp_code_on, list_accounts, profile_on, set_erp_code,
                       set_profile, set_status)
from .ops import (IntradayRunner, OpsError, acquire_writer, cancel_order,
                  catch_up, close_books, confirm_order, daily_close, daily_refusal, days_text, gate_status,
                  load_books, missed_days, missed_refusal, open_books, parse_closes,
                  refuse_sample_database, require_current_schema, resolve_break)
from .recon import Cause, Status
from . import dev, rights
from .session import failure_text
from .store import DEFAULT_ACCOUNT, PostgresLedgerStore, SchemaError
from .store import migrate as mg

DB_NAME = "ministp"


def _in_session(calendar, at: dt.datetime) -> bool:
    """주문·취소·장중 run을 받는 때: 영업일 개장부터 주문 마감(평소 09:00~15:20)까지. 거래시간이 바뀐 날은 그날 시간(R-160)."""
    if not calendar.is_business_day(at.date()):
        return False
    h = calendar.hours(at.date())
    return h.open <= at.time() <= h.order_cutoff


def _session_text(calendar, at: dt.datetime) -> str:
    """'영업일 09:00~15:20': 오늘 거래시간이 바뀌었으면 그 시각과 까닭을 함께."""
    from .calendar import REGULAR_HOURS
    day = at.date()
    try:
        h = calendar.hours(day) if calendar.is_business_day(day) else REGULAR_HOURS
    except CalendarNotLoadedError:
        h = REGULAR_HOURS
    note = f", 오늘은 {h.note}" if h.special and h.note else (", 오늘은 거래시간이 바뀐 날" if h.special else "")
    return f"영업일 {h.open:%H:%M}~{h.order_cutoff:%H:%M}{note}"


def _cost_fix(books, today: dt.date, args) -> int:
    """R-32 v2: show (and with --apply, book) the book-cost corrections the new sell-cost rule gives."""
    led = books.ledger
    gaps = led.cost_gaps()
    if not gaps:
        print("정정할 장부금액이 없어요 (보유 종목 모두 새 규칙 R-32 v2 결과와 같아요).")
        return 0
    for sym, amount in gaps.items():
        pos = led.position(sym)
        print(f"  {sym}: 장부금액 {pos.book_cost:,} → {pos.book_cost + amount:,} ({amount:+,}원)")
    if not args.apply:
        print('기록하려면: python -m ministp cost-fix --apply --note "사유"')
        return 0
    if not args.note.strip():
        print("--note로 정정 사유를 적어 주세요.")
        return 2
    led.correct_costs(today, args.note)
    problems = books.store.verify(led)
    if problems:
        raise OpsError(f"DB 원장 검증 실패: {problems}")
    print(f"정정 기록 완료: {len(gaps)}종목, 날짜 {today}.")
    return 0


def since_start(nav) -> float:
    """설정 이후 수익률(%): the NAV against 1,000.00. The screens and the commands show this, not 기준가·좌수."""
    return float(nav.nav_per_1000 / INITIAL_NAV - 1) * 100


def database_url(environ, cmd: str | None = None) -> str:
    """DB 주소. MINISTP_DATABASE_URL이 있으면 그대로, 없으면 비밀번호를 물어요. 평소 명령은 MINISTP_DB_USER에 적은
    앱 전용 계정(`db-role`로 만든 계정, 스펙 v1.81)으로, 스키마를 바꾸는 명령은 언제나 postgres 계정으로 접속해요."""
    from .store.roles import ADMIN_COMMANDS
    url = environ.get("MINISTP_DATABASE_URL")
    if url:
        return url
    user = "postgres" if cmd in ADMIN_COMMANDS else (environ.get("MINISTP_DB_USER") or "postgres")
    pw = getpass.getpass(f"PostgreSQL {user} 계정 비밀번호 (화면에 표시되지 않아요): ").strip()
    return f"postgresql://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pw, safe='')}@localhost:5432/{DB_NAME}"


def _broker(environ, client_factory, acct, others=()):
    """The broker client of one account, from that account's own environment variables.

    Each account reads only the variables that start with its `credential_ref`, so an
    order for one account cannot go out with another account's key by a slip of the hand."""
    prefix = acct.env_prefix
    who = "" if acct.account_id == DEFAULT_ACCOUNT else f"[{acct.account_id} {acct.alias}] "
    env = ask_missing(environ, prefix, who)
    cfg = KisConfig.from_env(env, prefix)
    if cfg.env != "paper" or acct.env != "PAPER":
        raise OpsError("Phase 4 전까지는 모의투자 서버와 모의투자(PAPER) 계좌에서만 실행해요.")
    number = env[f"{prefix}_ACCOUNT"].replace("-", "")[:8]
    for o in others:   # two ledger accounts must not point at one brokerage account
        if o.account_id != acct.account_id and (environ.get(f"{o.env_prefix}_ACCOUNT") or "").replace("-", "")[:8] == number:
            raise OpsError(f"{prefix}_ACCOUNT와 {o.env_prefix}_ACCOUNT가 같은 증권사 계좌예요. "
                           f"계좌 {acct.account_id}와 {o.account_id}의 원장이 섞이지 않게 환경변수를 확인해 주세요.")
    return client_factory(cfg)


def _print_recon(report) -> None:
    for r in report.results:
        mark = "OK   " if r.status is Status.MATCH else "BREAK"
        print(f"  {mark} {r.item:15} {r.key:10} 내부 {r.internal:>15,}  증권사 {r.broker:>15,}"
              + (f"  차이 {r.diff:,} ({r.cause})" if r.status is Status.BREAK else ""))
    for a in report.anomalies:
        print(f"  이상: {a.kind} {a.ref} {a.detail}")


DISCLOSE_ACTIONS = {"rule-add": "DISCLOSE_RULE_ADD", "rule-set": "DISCLOSE_RULE_SET", "due": "DISCLOSE_DUE_SET",
                    "purpose": "HOLD_PURPOSE_SET", "related": "RELATED_HOLDING_SET", "scan": "DISCLOSE_SCAN",
                    "file": "DISCLOSE_FILE", "skip": "DISCLOSE_SKIP"}
CASH_ACTIONS = {"deposit": "CASH_DEPOSIT", "withdraw": "CASH_WITHDRAW", "transfer": "CASH_TRANSFER"}
CODE_ACTIONS = {"rename": "CODE_RENAME", "group-add": "CODE_GROUP_ADD", "add": "CODE_ADD", "use": "CODE_USE"}
REQUEST_ACTIONS = {"approve": "ORDER_APPROVE", "reject": "ORDER_REJECT", "cancel": "ORDER_REQUEST_CANCEL"}
STRATEGY_ACTIONS = {"add": "STRATEGY_ADD", "save": "STRATEGY_VERSION", "request": "STRATEGY_REQUEST",
                    "approve": "STRATEGY_APPROVE", "reject": "STRATEGY_REJECT", "stop": "STRATEGY_STOP",
                    "signal": "STRATEGY_ORDER"}
AI_ACTIONS = {"submit": "AI_REQUEST", "answer": "AI_REQUEST", "cancel": "AI_CANCEL", "review": "AI_REVIEW",
              "setting": "AI_SETTING", "kill": "AI_KILL", "source": "AI_SOURCE", "model": "AI_MODEL",
              "limit": "AI_LIMIT"}
# 개발 요청 (R-158): 목록·보기는 바꾸는 것이 없어요. 나머지는 단계를 넘겨요(DEV_STEP)
DEV_ACTIONS = {"new": "DEV_REQUEST", "edit": "DEV_EDIT", "evidence": "DEV_EVIDENCE", "pr": "DEV_EVIDENCE",
               "deploy": "DEV_DEPLOY"}
MANDATE_ACTIONS = {"request": "MANDATE_REQUEST", "approve": "MANDATE_APPROVE", "reject": "MANDATE_REJECT",
                   "revoke": "MANDATE_REVOKE", "confirm": "MANDATE_CONFIRM", "run": "MANDATE_ORDER"}
INST_ACTIONS = {"add": "INST_ADD", "rename": "INST_PROFILE", "role": "INST_ROLE", "id": "INST_ID", "issuer": "INST_LINK",
                "listing": "INST_LISTING", "industry": "INST_INDUSTRY",
                "stage": "INST_LOAD", "apply": "INST_LOAD_APPLY", "discard": "INST_LOAD_DISCARD"}


def audited(args, today: dt.date):
    """The request a command makes, as the audit log names it: (action, account, target, detail).
    None for a command that changes nothing. Used for the row of a request that was refused or failed;
    a request that goes through is recorded by the function that does it."""
    cmd, what = args.cmd, getattr(args, "what", None)
    if cmd == "open":
        return "OPEN", args.account, today.isoformat(), None
    if cmd == "order":
        return "ORDER", args.account, None, {"symbol": args.symbol, "side": args.side.upper(), "qty": args.qty,
                                             "limit_price": args.limit, "date": today}
    if cmd == "confirm":
        return "ORDER_CONFIRM", args.account, args.order, {"order_no": args.order_no, "not_placed": args.not_placed}
    if cmd in ("daily", "close"):
        return cmd.upper(), args.account, (args.date or today).isoformat(), None
    if cmd == "resolve":
        return "RESOLVE", None, str(args.result_id), {"cause": args.cause, "note": args.note}
    if cmd == "hours" and what in ("set", "clear"):
        return "MARKET_HOURS", None, args.date.isoformat(), (
            {"open": args.open, "close": args.close, "note": args.note} if what == "set" else {"change": "삭제"})
    if cmd == "company" and what == "add":
        return "COMPANY_ADD", None, args.company_id, {"alias": args.alias, "erp_code": args.erp_code,
                                                     "legal_name": args.name}
    if cmd == "company" and what == "erp-code":
        return "COMPANY_ERP_CODE", None, args.company_id, {"erp_code": args.erp_code, "reason": args.reason,
                                                          "effective_from": args.effective_from}
    if cmd == "company" and what == "profile":
        return "COMPANY_PROFILE", None, args.company_id, {"legal_name": args.name, "biz_reg_no": args.biz_no,
                                                         "fiscal_end_month": args.fiscal_end, "reason": args.reason,
                                                         "effective_from": args.effective_from}
    if cmd == "book" and what == "add":
        return "BOOK_ADD", args.account, args.book_id, {"purpose": args.purpose, "name": args.name,
                                                       "fund_source": args.source}
    if cmd == "book" and what == "create":
        return "BOOK_ADD", None, args.book_id, {"company_id": args.company_id, "purpose": args.purpose,
                                               "name": args.name, "fund_source": args.source}
    if cmd == "book" and what in ("map", "unmap"):
        return "BOOK_MAP", args.account, args.book_id, {"mapped": what == "map", "reason": args.reason}
    if cmd == "book" and what == "ratio-add":
        return "RATIO_ADD", args.account, None, {"name": args.name, "books": args.spec, "default": args.default}
    if cmd == "book" and what == "ratio-default":
        return "RATIO_DEFAULT", args.account, args.ratio_id, None
    if cmd == "book" and what == "ratio-stop":
        return "RATIO_STOP", args.account, args.ratio_id, None
    if cmd == "book" and what == "assign":
        return "FILL_ASSIGN", args.account, args.exec_id, {"books": args.alloc, "reason": args.reason}
    if cmd == "book" and what == "fix":
        return "FIX_REQUEST", args.account, args.exec_id, {"from": args.from_book, "to": args.to_book, "qty": args.qty,
                                                           "reason": args.reason}
    if cmd == "book" and what == "cash-move":
        return "BOOK_CASH_MOVE_REQUEST", args.account, None, {"date": args.date or today, "from_book": args.from_book,
                                                              "to_book": args.to_book, "amount": args.amount,
                                                              "memo": args.memo}
    if cmd == "book" and what in ("cash-move-approve", "cash-move-reject"):
        return ("BOOK_CASH_MOVE" if what == "cash-move-approve" else "BOOK_CASH_MOVE_REJECT"), args.account, \
            f"{args.move_date:%Y%m%d}-{args.move_no}", {"reason": args.reason}
    if cmd == "book" and what == "guide":
        return "BOOK_GUIDE", args.account, args.book_id, {"guide_id": args.guide_id, "effective_from": args.effective_from,
                                                         "reason": args.reason}
    if cmd == "book" and what in ("fix-approve", "fix-reject"):
        return ("FIX_APPROVE" if what == "fix-approve" else "FIX_REJECT"), args.account, \
            f"{args.fix_date:%Y%m%d}-{args.fix_no}", {"reason": args.reason}
    if cmd == "account" and what == "add":
        return "ACCOUNT_ADD", args.account_id, args.account_id, {"company_id": args.company_id, "alias": args.alias,
                                                                "credential_ref": args.credential}
    if cmd == "account" and what == "allocation":
        return "ACCOUNT_ALLOCATION", args.account_id, args.account_id, {"uses_books": args.uses.upper(),
                                                                       "reason": args.reason}
    if cmd == "account" and what == "company":
        return "ACCOUNT_COMPANY", args.account_id, args.account_id, {"company_id": args.company_id, "reason": args.reason}
    if cmd == "account" and what == "status":
        return "ACCOUNT_STATUS", args.account_id, args.account_id, {"to": args.status, "reason": args.reason,
                                                                   "effective_from": args.effective_from}
    if cmd == "dividend" and what == "add":
        return "CORPORATE_ACTION_ADD", None, None, {"symbol": args.symbol, "record_date": args.record,
                                                    "pay_date": args.pay, "amount_per_share": args.per_share}
    if cmd == "dividend" and what == "cancel":
        return "CORPORATE_ACTION_CANCEL", None, f"CA-{args.action_id}", {"reason": args.reason}
    if cmd == "share-change" and what == "split":
        return "CORPORATE_ACTION_ADD", None, None, {"symbol": args.symbol, "action_type": "SPLIT", "pay_date": args.date,
                                                    "shares_from": args.shares_from, "shares_to": args.shares_to}
    if cmd == "share-change" and what == "bonus":
        return "CORPORATE_ACTION_ADD", None, None, {"symbol": args.symbol, "action_type": "BONUS",
                                                    "record_date": args.record, "pay_date": args.listing,
                                                    "shares_from": args.per, "shares_to": args.per_share}
    if cmd == "share-change" and what == "cancel":
        return "CORPORATE_ACTION_CANCEL", None, f"CA-{args.action_id}", {"reason": args.reason}
    if cmd == "dividend" and what == "pay":
        return "DIVIDEND_PAY", args.account, f"CA-{args.action_id}", {"gross": args.gross, "tax": args.tax,
                                                                      "date": args.date or today}
    if cmd == "cash" and what in CASH_ACTIONS:
        return CASH_ACTIONS[what], args.account, None, {"date": args.date or today, "amount": args.amount,
                                                       "to": getattr(args, "to", None), "memo": args.memo or None,
                                                       "book": getattr(args, "book", None),
                                                       "from_book": getattr(args, "from_book", None),
                                                       "to_book": getattr(args, "to_book", None)}
    if cmd == "adjust" and what == "add":
        return "ADJUSTMENT_ADD", args.account, None, {"date": args.date or today, "reason": args.reason,
                                                      "amount": args.amount, "tax": args.tax or None,
                                                      "recon_result_id": args.result_id, "memo": args.memo,
                                                      "confirmed": args.confirm or None, "book": args.book}
    if cmd == "adjust" and what == "cancel":
        return "ADJUSTMENT_CANCEL", args.account, f"ADJ-{args.adjustment_id}", {"date": args.date or today,
                                                                                "why": args.reason}
    if cmd == "etf-pdf" and what in ("load", "import"):
        return "ETF_PDF_LOAD", None, getattr(args, "etf", None), None
    if cmd == "master" and args.action == "load":
        return "MASTER_LOAD", None, args.date.isoformat() if args.date else None, None
    if cmd == "user" and what == "add":
        return "USER_ADD", None, args.user_id, {"name": args.name}
    if cmd == "user" and what == "password":
        return "USER_PASSWORD", None, args.user_id, {"reason": args.reason}     # 비밀번호는 감사 로그에 남기지 않아요
    if cmd == "user" and what == "unlock":
        return "USER_UNLOCK", None, args.user_id, {"reason": args.reason}
    if cmd == "right" and what in ("grant", "revoke"):
        return ("RIGHT_GRANT" if what == "grant" else "RIGHT_REVOKE"), args.account_id, args.user_id, {
            "right": args.right, "max_order_value": getattr(args, "max_value", None),
            "self_approve": getattr(args, "self_approve", None) or None, "reason": args.reason}
    if cmd == "upload" and what == "apply":
        return "UPLOAD", None, os.path.basename(args.file), {"kind": args.kind}
    if cmd == "guide" and what == "add":
        return "GUIDE_ADD", None, args.guide_id, {"name": args.name, "description": args.desc}
    if cmd == "guide" and what == "limit":
        return "LIMIT_SET", None, f"{args.guide_id}:{args.kind}", {
            "kind": args.kind, "after": args.value, "reason": args.reason, "effective_from": args.effective_from}
    if cmd == "guide" and what == "kind-add":
        return "LIMIT_KIND_ADD", None, args.code, {"name": args.name, "measure": args.measure, "breach": args.breach}
    if cmd == "guide" and what == "kind-set":
        return "LIMIT_KIND_SET", None, args.code, {"name": args.name, "breach": args.breach, "in_use": args.use}
    if cmd == "guide" and what == "assign":
        return "GUIDE_ASSIGN", args.account, args.account, {
            "after": args.guide_id, "reason": args.reason, "effective_from": args.effective_from}
    if cmd == "alloc" and what == "set":
        return "ASSET_CLASS_SET", None, args.symbol, {"after": [args.class_code, args.subclass], "reason": args.reason,
                                                     "effective_from": args.effective_from}
    if cmd == "alloc" and what == "target":
        return "TARGET_SET", None, args.guide_id, {"targets": args.spec, "reason": args.reason,
                                                   "effective_from": args.effective_from}
    if cmd == "alloc" and what == "symbols":
        return "TARGET_SET", None, args.guide_id, {"class": args.class_code, "symbols": args.weights,
                                                   "reason": args.reason, "effective_from": args.effective_from}
    if cmd == "rebalance" and what == "schedule":
        return "REBALANCE_SCHEDULE", args.account, args.account, {"frequency": args.frequency, "scope": args.scope,
                                                                  "reason": args.reason}
    if cmd == "rebalance" and what == "run":
        return "REBALANCE_RUN", args.account, None, {"scope": args.scope}
    if cmd == "alloc" and what == "rebalance" and args.request:
        return "ORDER_REQUEST", args.account, None, {"rebalance": True, "all": args.all or None}
    if cmd == "strategy" and what in STRATEGY_ACTIONS and (what != "signal" or args.request):
        target = args.request if what == "signal" else getattr(args, "strategy_id", None)
        return STRATEGY_ACTIONS[what], getattr(args, "account", None), target, {
            k: v for k, v in vars(args).items() if k in ("name", "note", "reason", "version") and v not in (None, "")}
    if cmd == "strategy" and what == "lab":
        return "STRATEGY_BACKTEST", None, args.strategy_id, {"from": args.date_from, "to": args.date_to}
    if cmd == "ai" and what in AI_ACTIONS:
        return AI_ACTIONS[what], getattr(args, "account", None), getattr(args, "job", None) or getattr(
            args, "company_id", None), {k: v for k, v in vars(args).items()
                                         if k in ("kind", "model", "scope", "key", "reason", "verdict") and v}
    if cmd == "dev" and what not in ("list", "show"):
        return DEV_ACTIONS.get(what, "DEV_STEP"), None, getattr(args, "request", None) or getattr(args, "title", None), {
            k: v for k, v in vars(args).items() if k in ("kind", "reason", "message", "category") and v}
    if cmd == "mandate" and what in MANDATE_ACTIONS:
        return MANDATE_ACTIONS[what], getattr(args, "account", None), getattr(args, "mandate_id", None) or getattr(
            args, "strategy_id", None) or getattr(args, "request", None), None
    if cmd == "block" and what == "status":
        return "BLOCK_STATUS", None, args.request_id, {"status": args.status}
    if cmd == "term" and what == "product-add":
        return "TERM_PRODUCT", None, None, {"kind": args.kind, "name": args.name}
    if cmd == "term" and what in ("place", "rate", "price", "redeem"):
        return "TERM_RECORD", args.account, getattr(args, "holding_id", None) or getattr(args, "product_id", None), {
            "what": what, "date": args.date or today}
    if cmd == "term" and what == "recon" and args.set:
        return "ASSET_RECON", args.account, None, {"date": args.date or today, "set": args.set}
    if cmd == "bond" and what == "add":
        return "BOND_ISSUE", None, args.isin, {"name": args.name}
    if cmd == "price" and what in ("add", "carry", "load"):
        return "PRICE_ADD", None, getattr(args, "isin", None) or getattr(args, "file", None), {"what": what}
    if cmd == "price" and what in ("accept", "reject"):
        return "PRICE_DECIDE", None, str(args.price_id), {"decision": what.upper()}
    if cmd == "inst" and what in INST_ACTIONS:
        target = {"add": None, "issuer": getattr(args, "inst_id", None)}.get(what, getattr(args, "inst_id", None))
        if what in ("apply", "discard"):
            target = str(args.load_id)
        return INST_ACTIONS[what], None, target, {k: v for k, v in vars(args).items()
                                                   if k not in ("cmd", "what") and v not in (None, [], False)}
    if cmd == "disclose" and what in DISCLOSE_ACTIONS:
        target = {"rule-add": "code", "rule-set": "code", "due": "code", "purpose": "company", "related": "company",
                  "file": "event", "skip": "event", "scan": None}[what]
        return DISCLOSE_ACTIONS[what], None, getattr(args, target, None) if target else None, None
    if cmd == "request" and what == "add":
        return "ORDER_REQUEST", args.account, None, {"lines": args.line, "basket": args.basket or None,
                                                     "alloc": args.alloc or None}
    if cmd == "request" and what in REQUEST_ACTIONS:
        return REQUEST_ACTIONS[what], args.account, ",".join(args.ids), {"reason": getattr(args, "reason", None)}
    if cmd == "code" and what in CODE_ACTIONS:
        target = args.group_id + (f".{args.code}" if what != "group-add" else "")
        return CODE_ACTIONS[what], None, target, {"name": getattr(args, "name", None),
                                                  "state": getattr(args, "state", None)}
    return None



def _upload(conn, args, today: dt.date) -> int:
    """`upload template | check | apply | history | show` (R-108)."""
    from . import upload as up
    if args.what == "template":
        kinds = [up.kind_by_name(k) for k in args.kind] if args.kind else list(up.KINDS.values())
        path = up.write_template(args.out, kinds, conn, today)
        print(f"양식을 만들었어요: {path} ({', '.join(k.sheet for k in kinds)}"
              + (", 지금 DB 값 채움" if conn is not None else "") + ")")
        print("채운 뒤: python -m ministp upload check 파일 → upload apply 파일")
        return 0
    if args.what == "history":
        rows = up.history(conn, args.limit)
        if not rows:
            print("업로드 이력이 없어요.")
        for bid, at, by, name, kinds, outcome, new, changed, same, err in rows:
            print(f"  UPLOAD-{bid} {at:%Y-%m-%d %H:%M} {by} {name} [{kinds}] {up.OUTCOMES[outcome]}"
                  f" 새로 {new} · 바뀜 {changed} · 같음 {same}" + (f" · 오류 {err}" if err else ""))
        return 0
    if args.what == "show":
        for no, kind, sheet_row, key, action, changes, message, warning in up.rows_of(conn, args.batch_id):
            print(f"  {no:>4} {up.KINDS[kind].sheet} {sheet_row:>4}행 {key or '-'}: {up.ACTIONS[action]}"
                  + (f" {_changes_text(changes)}" if changes else "") + (f" - {message}" if message else "")
                  + (f" (경고: {warning})" if warning else ""))
        return 0
    try:
        out = (up.check if args.what == "check" else up.apply)(conn, args.file, today, args.kind)
    except up.UploadError:
        if args.what == "apply":
            out = up.check(conn, args.file, today, args.kind)
            _upload_report(out, up, errors_only=True)
        raise
    _upload_report(out, up)
    if args.what == "check":
        print("미리보기예요. DB에는 아무것도 쓰지 않았어요."
              + (f" 오류 {len(out.errors)}행을 고쳐야 적용할 수 있어요." if out.errors else " upload apply로 넣어요."))
        return 2 if out.errors else 0
    print(f"적용했어요: UPLOAD-{out.batch_id} (upload show {out.batch_id}로 행별 결과)")
    return 0


def _changes_text(changes: dict) -> str:
    return ", ".join(f"{k} {v[0]}→{v[1]}" if isinstance(v, list) else f"{k} {v}" for k, v in changes.items())


def _upload_report(out, up, errors_only: bool = False) -> None:
    print(f"{out.file_name} (SHA-256 {out.sha256[:12]}…)")
    by_kind: dict[str, list] = {}
    for r in out.results:
        by_kind.setdefault(r.kind, []).append(r)
    for kind, rows in by_kind.items():
        counts = " · ".join(f"{up.ACTIONS[a]} {n}" for a in up.ACTIONS if (n := sum(r.action == a for r in rows)))
        print(f"[{up.KINDS[kind].sheet}] {counts}")
        for r in rows:
            if r.action == "SAME" or (errors_only and r.action != "ERROR"):
                continue
            where = f"{r.sheet_row}행" if r.sheet_row else "시트"
            text = (f"[{r.column}] " if r.column else "") + r.message if r.action == "ERROR" else _changes_text(r.changes)
            print(f"  {where} {r.key or ''} {up.ACTIONS[r.action]}: {text}")
            if r.warning and not errors_only:
                print(f"    경고: {r.warning}")

def _inst_fetch(args, environ, started: dt.datetime, download=None, connect=None) -> int:
    """`inst fetch dart|fsc`: on the PC only (it needs the internet and the key). Writes no database row; for DART it
    reads the registered stocks, whose 기업개황 (업종 코드, 상장 시장) it fetches too."""
    from . import institutions as inst
    source = args.source.upper()
    root = inst.default_dir(environ)
    codes: tuple[str, ...] = ()
    if source == "DART" and connect is not None:
        with connect(database_url(environ)) as conn:
            codes = tuple(c for (c,) in conn.execute("select symbol from instruments where asset_type = 'STOCK'"
                                                      " order by symbol"))
    r = inst.fetch(source, root, started.date(), started, environ.get(inst.KEY_ENV[source], ""),
                   **({"download": download} if download else {}), stock_codes=codes)
    print(f"{inst.SOURCE_NAMES[source]}: {r.rows:,}건, {r.folder}"
          + ("" if r.changed else " (오늘 받아 둔 것과 같아요)"))
    print(f"다음: inst stage {args.source} 로 DB와의 차이를 만들어요.")
    return 0


def _etf_pdf_fetch(args, environ, client_factory, connect, started: dt.datetime) -> int:
    """`etf-pdf fetch`: 이 PC에서만 (KIS 키가 필요해요). 종목을 적지 않으면 등록 종목 중 ETF 전부. DB에는 쓰지 않아요 (R-154)."""
    from . import etf_pdf
    symbols = list(dict.fromkeys(args.symbols))
    if not symbols:
        with connect(database_url(environ)) as conn:
            symbols = [s for (s,) in conn.execute("select symbol from instruments where asset_type = 'ETF' order by symbol")]
        if not symbols:
            print("등록 종목에 ETF가 없어요. 종목코드를 적어 주세요 (예: etf-pdf fetch 069500).")
            return 2
    env = ask_missing(environ)
    cfg = KisConfig.from_env(env)
    if cfg.env != "paper":
        print("Phase 4 전까지는 모의투자 서버에서만 실행해요.")
        return 2
    client = client_factory(cfg)
    root = etf_pdf.default_dir(environ)
    failed = 0
    for sym in symbols:
        try:
            body = client.get_etf_components(sym)
        except KisError as exc:
            print(f"  {sym}: 받지 못했어요 ({exc})")
            failed += 1
            continue
        saved = etf_pdf.save(root, started.date(), sym, body, started)
        c = etf_pdf.parse(sym, body)
        nav = f"{c.nav:,.2f}" if c.nav is not None else "-"
        print(f"  {sym}: 구성종목 {len(c.components)}개 (ETF 기본의 구성종목 수 {c.count if c.count is not None else '-'}),"
              f" 비중 합 {c.weight_sum:.2f}%, NAV {nav}, 응답 {len(body.get('ministp_tr_cont') or [1])}쪽"
              f" (연속 표시 {'/'.join(x or '-' for x in body.get('ministp_tr_cont') or [])}), 파일 {saved.path}" + ("" if saved.changed else " (오늘 받아 둔 것과 같아요)"))
        for comp in sorted(c.components, key=lambda x: -(x.weight or 0))[:args.top]:
            print(f"      {comp.code:8} {comp.name[:20]:20} 비중 {comp.weight if comp.weight is not None else '-':>7}%"
                  f"  평가금액 {comp.value if comp.value is not None else '-'}")
        if c.missing:
            print(f"      응답에 없던 필드: {', '.join(c.missing)}")
        if c.count is not None and len(c.components) < c.count:
            print(f"      구성종목이 {c.count - len(c.components)}개 덜 왔어요: KIS는 비중 큰 순으로 일부만 줄 수 있어요."
                  " 전체 구성은 KRX 정보데이터시스템 [13108] PDF 엑셀로 보완해요 (R-154).")
        if args.keys:
            head = body.get("output1") or {}
            rows = body.get("output2") or []
            print(f"      output1 키: {', '.join(sorted(head if isinstance(head, dict) else (head[0] if head else {})))}")
            print(f"      output2 키: {', '.join(sorted(rows[0])) if rows else '(빈 목록)'}")
    return 1 if failed == len(symbols) else 0


def _etf_pdf(conn, args, today: dt.date, environ) -> int:
    """`etf-pdf load | import | list` (R-154, ERD v2.47)."""
    from pathlib import Path

    from . import etf_pdf
    try:
        if args.what == "load":
            for r in etf_pdf.load_saved(conn, etf_pdf.default_dir(environ), args.date or today, set(args.symbols)):
                print(f"  {r.etf} {r.base_date} {r.source}: 적재 {r.load_id}, {r.items}줄"
                      + ("" if r.new else " (같은 파일을 이미 넣어 뒀어요)"))
            return 0
        if args.what == "import":
            r = etf_pdf.import_krx(conn, Path(args.file), args.etf, args.date)
            print(f"  {r.etf} {r.base_date} KRX: 적재 {r.load_id}, {r.items}줄"
                  + ("" if r.new else " (같은 파일을 이미 넣어 뒀어요)") + ". 이 날은 KIS 대신 이 구성을 써요.")
            return 0
    except (etf_pdf.EtfPdfError, OSError) as exc:
        print(f"넣지 않았어요: {exc}")
        return 2
    day = args.date or today
    symbols = args.symbols or [s for (s,) in conn.execute(
        "select distinct etf_symbol from etf_pdf_loads where base_date <= %s order by 1", (day,))]
    if not symbols:
        print("넣어 둔 구성종목이 없어요. etf-pdf fetch 뒤 etf-pdf load를 실행해 주세요.")
        return 0
    for sym in symbols:
        head, rows = etf_pdf.current(conn, sym, day)
        if head is None:
            print(f"  {sym}: {day} 또는 그 전 구성종목이 없어요.")
            continue
        load_id, base, source, count, _ = head
        print(f"  {sym} 기준일 {base} 출처 {source} (적재 {load_id}, 구성종목 수 {count if count is not None else '-'})")
        for code, name, _sh, _val, weight, other in rows[:args.top] + [r for r in rows[args.top:] if r[5]]:
            print(f"      {code or '':8} {name[:24]:24} {float(weight) if weight is not None else 0:7.2f}%" + (" 기타" if other else ""))
    return 0


def _logo_fetch(conn, args, today: dt.date, environ) -> int:
    """`inst logos`: 등록 종목의 로고를 Logo.dev에서 받아 이 PC의 로고 폴더에 (DB는 읽기만)."""
    from . import institutions as inst
    from . import dart, logos
    root = inst.logo_dir(environ)
    domains = logos.parse_domains(args.domain)
    if args.dry_run:
        meta = logos.read_meta(root)
        known = {**meta.get(logos.DOMAINS, {}), **domains}
        ts = logos.targets(conn, today, args.symbols, args.master)
        for t in ts[:200]:
            t.domain = known.get(t.key) or next((known[s] for s, *_ in t.symbols if s in known), None)
            have = logos.existing(root, t.key)
            state = ("사람이 넣은 그림" if t.key not in meta else "받아 둠") if have else "받을 것"
            codes = ", ".join(s for s, *_ in t.symbols[:3]) + (f" 외 {len(t.symbols) - 3}" if len(t.symbols) > 3 else "")
            print(f"  {t.key:8} {state:8} {codes} · 찾기: "
                  + (", ".join(v for _, v in t.queries()) or "물어볼 값 없음"))
        todo = sum(not logos.existing(root, t.key) for t in ts)
        if len(ts) > 200:
            print(f"  ... (앞 200곳만 보였어요)")
        print(f"대상 {len(ts)}곳, 아직 그림 없는 곳 {todo}곳 (로고 한 장 약 $0.02, 성공한 것만). 로고 폴더 {root}. 홈페이지 도메인은 실행할 때 DART 기업개황에서 찾아요"
              f"({dart.KEY_ENV} 있을 때). 받으려면 --dry-run 없이 다시 돌려 주세요.")
        return 0
    dart_key = environ.get(dart.KEY_ENV, "")
    homepage = logos.dart_homepage(conn, today, dart_key, dart.default_dir(environ), today) if dart_key else None
    if not dart_key:
        print(f"{dart.KEY_ENV}가 없어서 홈페이지 도메인은 --domain으로 적은 것만 써요. 나머지는 티커·이름으로 찾아요.")
    limit = args.limit if args.limit is not None else (logos.MASTER_LIMIT if args.master else None)
    out = logos.fetch(conn, root, today, environ.get(logos.KEY_ENV, ""), symbols=args.symbols, master=args.master,
                      limit=limit, refresh=args.refresh, domains=domains, homepage=homepage)
    names = {"GOT": "받음", "KEPT": "이미 있음", "SKIP": "사람이 넣은 그림 그대로", "MISS": "못 찾음", "LATER": "다음에"}
    for o in out:
        if o.state in ("KEPT", "LATER") and args.master:
            continue                       # 종목정보 전체: 이번에 물어본 곳만 줄로
        codes = ", ".join(f"{s} {n}" for s, n, *_ in o.target.symbols[:2]) + (
            f" 외 {len(o.target.symbols) - 2}" if len(o.target.symbols) > 2 else "")
        print(f"  {names[o.state]:6} {o.target.key:8} {codes}" + (f" · {o.query}" if o.query else "")
              + (f" · {o.note}" if o.note else ""))
    asked = [o for o in out if o.state in ("GOT", "MISS")]
    hit = sum(o.state == "GOT" for o in asked)
    print(f"대상 {len(out)}곳: " + ", ".join(f"{names[k]} {n}" for k in names if (n := sum(o.state == k for o in out)))
          + (f". 이번에 물어본 {len(asked)}곳 중 {hit}곳 찾음 ({hit / len(asked):.0%})" if asked else "")
          + f". 로고 폴더 {root}. 화면을 다시 열면 보여요.")
    if any(o.state == "MISS" for o in out):
        print("못 찾은 곳은 글자 배지 그대로예요.")
    if any(o.state == "LATER" for o in out):
        print(f"한 번에 {limit}곳까지만 물었어요. 다시 돌리면 받아 둔 곳은 건너뛰고 이어서 받아요 (--limit으로 조절).")
    print("엉뚱한 회사면 --domain 기관ID=홈페이지도메인 으로 다시, 모양이 마음에 안 들면 회사 공식 CI 파일을 "
          "inst logo 기관ID 파일 로 넣어 주세요 (사람이 넣은 그림은 이 명령이 바꾸지 않아요).")
    return 0


def _bond(conn, args, today: dt.date) -> int:
    """`bond list | show | add | accrued` (R-134)."""
    from decimal import Decimal, InvalidOperation

    from . import bond_issues, bonds
    try:
        if args.what == "list":
            found = bond_issues.load_all(conn)
            if not found:
                print("등록된 채권 종목이 없어요. 등록: python -m ministp bond add 종목번호 종목명 --issue-date … --maturity … --coupon …")
            for isin, (issue, flows) in found.items():
                nxt = next((f.period_end for f in flows if f.period_end > today), None)
                print(f"{isin}  {issue.name}  표면 {issue.coupon_rate}%  만기 {issue.maturity:%Y%m%d}  "
                      f"다음 이자 {nxt:%Y%m%d}" if nxt else f"{isin}  {issue.name}  만기 지남 ({issue.maturity:%Y%m%d})")
            return 0
        if args.what == "add":
            try:
                coupon = Decimal(args.coupon.strip().rstrip("%"))
            except InvalidOperation:
                raise bonds.BondError(f"표면이율은 숫자예요(예: 3.25): {args.coupon}") from None
            issue = bonds.BondIssue(args.isin.strip().upper(), args.name.strip(), bond_issues.parse_date(args.issue_date),
                                    bond_issues.parse_date(args.maturity), coupon, args.months)
            version = bond_issues.register(conn, issue, args.source, audit.origin()[1], args.reason)
            flows = bonds.build_cashflows(issue)
            print(f"채권 종목 등록: {issue.isin} {issue.name} v{version} (표면 {issue.coupon_rate}%, "
                  f"{issue.issue_date:%Y%m%d} ~ {issue.maturity:%Y%m%d}, 이자 {len(flows)}회)")
            return 0
        issue, flows = bond_issues.load(conn, args.isin.strip().upper())
        if args.what == "show":
            print(f"{issue.isin} {issue.name}: 표면 {issue.coupon_rate}%, {issue.interest_months}개월마다, "
                  f"{issue.issue_date:%Y%m%d} 발행, {issue.maturity:%Y%m%d} 만기, 오늘 호가단위 "
                  f"{bonds.tick_size(issue, today) if today < issue.maturity else '-'}원")
            print("회차  이자 기간 시작  약정 지급일  일수  이자(1만원당)  원금(1만원당)")
            for f in flows:
                print(f"{f.seq:>4}  {f.period_start:%Y%m%d}        {f.period_end:%Y%m%d}     {f.days:>4}  "
                      f"{float(f.interest):>12,.4f}  {float(f.principal):>12,.2f}")
            return 0
        day = bond_issues.parse_date(args.date) if args.date else today       # accrued
        accrued = bonds.accrued_interest(flows, args.face, day)
        period = bonds.period_on(flows, day)
        print(f"{issue.name} 액면 {args.face:,} 결제일 {day:%Y%m%d}: 경과이자 {accrued:,}원 "
              f"({period.period_start:%Y%m%d}부터 {(day - period.period_start).days}일 ÷ {period.days}일)")
        if args.price:
            price = bonds.check_price(issue, day, args.price)
            amount = bonds.trade_amount(args.face, price)
            print(f"가격 {price} (호가단위 {bonds.tick_size(issue, day)}원): 체결금액 {amount:,}원 = 채권 {amount - accrued:,} + 경과이자 {accrued:,}")
        return 0
    except bonds.BondError as exc:
        raise OpsError(str(exc)) from None


def _term_products(conn, args) -> int:
    """`term products | product-add` (R-164): 단기금융 상품."""
    from . import term_products
    from .ledger import TermError
    if args.what == "product-add":
        try:
            p = term_products.register(conn, args.kind, args.name, audit.origin()[1], args.inst)
        except TermError as exc:
            raise OpsError(str(exc)) from None
        print(f"단기금융 상품 등록: {p.product_id} {p.name} ({p.kind_name})")
        return 0
    found = term_products.products(conn)
    if not found:
        print("등록된 단기금융 상품이 없어요. 등록: python -m ministp term product-add RP 상품명")
    for p in found.values():
        print(f"{p.product_id}  {p.kind_name:<10} {p.name}" + (f"  기관 {p.inst_id}" if p.inst_id else ""))
    return 0


def _terms(conn, args, books, today: dt.date) -> int:
    """`term list | place | rate | redeem` (R-164): 한 계좌의 단기금융 계약."""
    from . import term_products
    from .ledger import BehindBooksError, CashError, ClosedDayError, TermError
    led = books.ledger
    try:
        if args.what == "place":
            h = term_products.place(books, conn, args.date or today, args.product_id, args.amount, args.rate,
                                    args.maturity, args.maturity_amount, args.holding_id, args.units)
            print(f"단기금융 가입 {h.holding_id} ({h.product_id}): 원금 {h.principal:,}원"
                  + (f", {h.units:,}좌" if h.is_fund else f", 만기 {h.maturity}" if h.maturity else ", 수시")
                  + ". 증권예치금에서 나갔어요.")
            return 0
        if args.what == "price":
            h, amount = term_products.price(books, args.date or today, args.holding_id, args.price)
            print(f"{h.holding_id} 기준가 {h.price}: 평가금액 {h.value:,}원"
                  + (f", 평가손익 {amount:+,}원을 잡았어요." if amount else ", 바뀐 금액이 없어 기록하지 않았어요."))
            return 0
        if args.what == "recon":
            return _term_recon(conn, args, books, today)
        if args.what == "rate":
            h = term_products.set_rate(books, args.date or today, args.holding_id, args.rate)
            print(f"{h.holding_id} 약정 이율 {h.rate}%: {args.date or today}부터의 이자에 써요.")
            return 0
        if args.what == "redeem" and args.proceeds is not None:
            h, gain, tax = term_products.redeem_fund(books, args.date or today, args.holding_id, args.units,
                                                     args.proceeds, args.tax)
            print(f"{h.holding_id} MMF 환매: 손익 {gain:+,}원(원천징수 {tax:,}원)"
                  + (" 계약이 끝났어요." if h.closed_on else f", 남은 {h.units:,}좌."))
            return 0
        if args.what == "redeem":
            h, gross, tax = term_products.redeem(books, args.date or today, args.holding_id, args.principal,
                                                  args.interest, args.tax)
            print(f"{h.holding_id} 상환: 이자 {gross:,}원(원천징수 {tax:,}원)"
                  + (" 계약이 끝났어요." if h.closed_on else f", 남은 원금 {h.principal:,}원."))
            return 0
    except (TermError, CashError, ClosedDayError, BehindBooksError) as exc:
        raise OpsError(f"기록하지 않았어요: {exc}") from None
    names = term_products.products(conn)
    held = led.term_holdings()
    if not held:
        print("단기금융 계약이 없어요. 가입 기록: python -m ministp term place 상품ID 금액 --rate 연이율 --maturity 만기일")
    for hid, h in held.items():
        p = names.get(h.product_id)
        state = f"{h.closed_on} 상환 완료" if h.closed_on else (f"만기 {h.maturity}" if h.maturity else "수시")
        if h.is_fund:
            print(f"{hid}  {p.kind_name if p else ''} {p.name if p else h.product_id}  {h.units:,}좌  원가 {h.principal:,}  "
                  f"평가금액 {h.value:,}  기준가 {h.price or '-'}  {state}")
            continue
        print(f"{hid}  {p.kind_name if p else ''} {p.name if p else h.product_id}  원금 {h.principal:,}  "
              f"미수수익 {h.accrued:,}  이율 {h.rate}%  {state}")
    return 0


def _term_recon(conn, args, books, today: dt.date) -> int:
    """`term recon` (R-167): 증권사 자산현황 숫자를 넣어 맞춰 보거나, 마지막 회차를 보여 줘요."""
    from . import asset_recon as ar
    day = args.date or today
    if args.set:
        try:
            typed = ar.parse_typed(dict(x.split("=", 1) if "=" in x else (x, "") for x in args.set))
            no = ar.record(conn, books.account_id, day, "MANUAL", typed, books.ledger, audit.origin()[1])
        except ar.AssetReconError as exc:
            raise OpsError(f"기록하지 않았어요: {exc}") from None
        print(f"{day} {no}회차를 남겼어요.")
    r = ar.latest(conn, books.account_id, day if args.set or args.date else None)
    if r is None:
        print("맞춰 본 기록이 없어요. 증권사 화면(HTS 0891 계좌 자산비중)의 숫자를 넣어요: term recon --set RP=금액 --set MMF=금액")
        return 0
    for row in r.rows:
        mine = "" if row.ledger is None else f"  원장 {row.ledger:,}  차이 {row.diff:+,}"
        print(f"{row.name:<10} 증권사 {row.broker:,}{mine}  {row.verdict}")
    print(ar.describe(r))
    return 0


def _price(conn, args, today: dt.date) -> int:
    """`price list | add | accept | reject | carry | load` (R-149~R-151): 평가가격 원장."""
    from . import bond_issues, bonds
    from . import valuation_prices as vp

    def line(p) -> str:
        tail = f"  {p.reason}" if p.reason else (f"  {p.note}" if p.note else "")
        return (f"{p.price_id:>5}  {p.base_date:%Y%m%d}  {p.symbol}  {p.price.normalize():>12f}  {vp.PRICE_TYPES[p.price_type]}"
                f"  {vp.SOURCES[p.source]}  서열 {p.fv_level}  {vp.STATUSES[p.status]}{tail}")
    try:
        day = bond_issues.parse_date(args.date) if getattr(args, "date", None) else today
        if args.what == "list":
            found = vp.prices(conn, symbol=args.isin.strip().upper() if args.isin else None,
                              date_from=day if args.date else None, date_to=day if args.date else None,
                              status="HOLD" if args.hold else None)
            if not found:
                print("받은 평가가격이 없어요. 넣기: python -m ministp price add 종목번호 가격 --date YYYYMMDD")
            for p in found[:200]:
                print(line(p))
            return 0
        if args.what == "add":
            p = vp.record(conn, args.isin, day, args.price, source=args.source, price_type=args.type, note=args.note or None)
        elif args.what in ("accept", "reject"):
            p = vp.decide(conn, args.price_id, args.what == "accept", args.reason)
        elif args.what == "carry":
            p = vp.carry(conn, args.isin, day, args.reason)
        else:                                                   # load
            got = vp.load_file(conn, args.file)
            hold = [x for x in got if x.status == "HOLD"]
            print(f"평가가격 {len(got)}건을 받았어요" + (f" (승인 대기 {len(hold)}건)" if hold else "") + ".")
            for x in hold:
                print(line(x))
            return 0
        print(line(p))
        if p.status == "HOLD":
            print(f"직전 채택 가격에서 {vp.HOLD_MOVE_PCT}%보다 많이 움직여 승인 대기예요. 맞는 값이면 "
                  f"price accept {p.price_id} 사유, 아니면 price reject {p.price_id} 사유")
        return 0
    except (vp.PriceError, bonds.BondError, OSError) as exc:
        raise OpsError(str(exc)) from None


def _institutions(conn, args, today: dt.date, environ) -> int:
    """`inst list | show | add | rename | role | id | listing | industry | logo | issuer | stage | loads | apply | discard` (R-113, R-114)."""
    from . import institutions as inst
    day = getattr(args, "effective_from", None) or today
    if args.what == "add":
        ids = {}
        for item in args.ids:
            scheme, sep, value = item.partition("=")
            if not sep:
                raise OpsError(f"식별자는 종류=값 모양이에요: {item}")
            ids[scheme.strip().upper()] = value
        new = inst.add(conn, args.inst_type, args.inst_class, args.name, args.role, day, ids=ids)
        print(f"기관 등록: {new} {args.name} ({inst.CLASSES[args.inst_class.strip().upper()]}, "
              f"{inst.ROLES.get(args.role.upper(), args.role)}, {day}부터)")
        return 0
    if args.what == "listing":
        if args.off:
            inst.set_listing(conn, args.inst_id, None, None, day, args.reason)
            print(f"기관 {args.inst_id.upper()} 상장 폐지 ({day}부터). 이전 상장 정보는 이력에 남아 있어요.")
        else:
            if not (args.market and args.stock_code):
                raise OpsError("상장 시장과 거래코드를 함께 적어 주세요 (예 KOSPI 005930). 상장 폐지는 --off")
            event = inst.set_listing(conn, args.inst_id, args.market, args.stock_code, day, args.reason)
            print(f"기관 {args.inst_id.upper()} {inst.LISTING_EVENTS[event]}: {inst.MARKETS[args.market.upper()]} "
                  f"{args.stock_code} ({day}부터)")
        return 0
    if args.what == "industry":
        inst.set_industry(conn, args.inst_id, args.ksic_code, args.industry_name, day, args.reason,
                          business_type=args.business_type)
        print(f"기관 {args.inst_id.upper()} 업종: {args.ksic_code.upper()} {args.industry_name}"
              + (f", 업태 {args.business_type}" if args.business_type else "") + f" ({day}부터)")
        return 0
    if args.what == "logo":
        from pathlib import Path
        f = inst.set_logo(conn, inst.logo_dir(environ), args.inst_id, Path(args.file))
        print(f"기관 {args.inst_id.upper()} 로고: {f} (이 PC에만 있어요. 화면을 다시 열면 보여요)")
        return 0
    if args.what == "logos":
        return _logo_fetch(conn, args, today, environ)
    if args.what == "rename":
        inst.set_name(conn, args.inst_id, args.name, day, args.reason)
        print(f"기관 {args.inst_id.upper()} 이름: {args.name} ({day}부터). 이전 이름은 이력에 남아 있어요.")
        return 0
    if args.what == "role":
        inst.set_role(conn, args.inst_id, args.role, args.state == "on", day, args.reason)
        print(f"기관 {args.inst_id.upper()} {inst.ROLES[args.role.upper()]} 역할: {'켬' if args.state == 'on' else '끔'} ({day}부터)")
        return 0
    if args.what == "id":
        inst.add_id(conn, args.inst_id, args.scheme, args.value, day, args.reason)
        print(f"기관 {args.inst_id.upper()} {inst.SCHEMES[args.scheme.upper()][0]}: "
              f"{inst.clean_id(args.scheme, args.value)} ({day}부터)")
        return 0
    if args.what == "issuer":
        inst.link_issuer(conn, args.symbol, args.inst_id, day, args.reason)
        print(f"{args.symbol} → 기관 {args.inst_id.upper()} ({day}부터)")
        return 0
    if args.what == "stage":
        kept = inst.read_kept(inst.default_dir(environ), args.source.upper(), args.date)
        load_id, items = inst.stage(conn, kept, today)
        if load_id is None:
            print(f"{inst.SOURCE_NAMES[kept.source]} {kept.day}: DB와 다른 곳이 없어요. 적재를 만들지 않았어요.")
            return 0
        names = {"NEW": "신규", "CHANGE": "변경", "UNMATCHED": "못 맞춤"}
        print(f"적재 {load_id}번 ({inst.SOURCE_NAMES[kept.source]} {kept.day}): "
              + ", ".join(f"{names[k]} {sum(i.kind == k for i in items)}" for k in names))
        for n, i in enumerate(items, 1):
            change = f"{i.before or ''} → {i.after or ''}" if (i.before or i.after) else ""
            print(f"  {n:>3} {names[i.kind]:5} {i.inst_id or '(새 기관)':8} {i.subject} · {i.field} {change} · {i.note}")
        print(f"넣으려면 inst apply {load_id}, 넣지 않으려면 inst discard {load_id} \"사유\" (못 맞춤 줄은 넣지 않아요)")
        return 0
    if args.what == "loads":
        for r in conn.execute("select load_id, source, as_of, status, new_count, change_count, unmatched_count,"
                              " ended_at from institution_loads_v order by load_id desc"):
            print(f"{r[0]:>4} {inst.SOURCE_NAMES[r[1]]} {r[2]} {r[3]:9} 신규 {r[4]} 변경 {r[5]} 못 맞춤 {r[6]}"
                  + (f" ({r[7]:%Y-%m-%d %H:%M})" if r[7] else ""))
        return 0
    if args.what == "apply":
        done = inst.apply(conn, args.load_id, today)
        print(f"적재 {args.load_id}번을 넣었어요: 신규 기관 {done['new']}, 변경 {done['change']} ({today}부터).")
        return 0
    if args.what == "discard":
        inst.discard(conn, args.load_id, args.reason)
        print(f"적재 {args.load_id}번을 버렸어요. 바뀐 것은 없어요.")
        return 0
    if args.what == "show":
        inst_id = args.inst_id.strip().upper()
        if not inst.exists(conn, inst_id):
            raise OpsError(f"등록되지 않은 기관이에요: {inst_id}")
        kind, cls = conn.execute("select inst_type, inst_class from institutions where inst_id = %s",
                                 (inst_id,)).fetchone()
        print(f"{inst_id} {inst.name_on(conn, inst_id, today) or ''} ({inst.TYPE_NAMES[kind]} · {inst.CLASSES[cls]})")
        for ksic, iname, btype, since in conn.execute(
                "select ksic_code, industry_name, business_type, effective_from from institution_industries"
                " where inst_id = %s order by effective_from, id", (inst_id,)):
            sec = inst.section_of(ksic)
            print(f"  업종  {since} {ksic} {iname or '(이름 없음)'}" + (f" [{sec} {inst.KSIC_SECTIONS[sec]}]" if sec else "")
                  + (f" (업태 {btype})" if btype else ""))
        for market, code, event, since in conn.execute(
                "select market, stock_code, event, effective_from from institution_listings where inst_id = %s"
                " order by effective_from, id", (inst_id,)):
            print(f"  상장  {since} {inst.LISTING_EVENTS[event]} {inst.MARKETS[market]} {code}")
        for name, since in conn.execute("select name, effective_from from institution_profiles where inst_id = %s"
                                        " order by effective_from, id", (inst_id,)):
            print(f"  이름  {since} {name}")
        for role, on, since in conn.execute("select role, active, effective_from from institution_roles"
                                            " where inst_id = %s order by effective_from, id", (inst_id,)):
            print(f"  역할  {since} {inst.ROLES[role]} {'켬' if on else '끔'}")
        for scheme, value, source, since in conn.execute(
                "select scheme, value, source, effective_from from institution_ids where inst_id = %s"
                " order by effective_from, id", (inst_id,)):
            print(f"  번호  {since} {inst.SCHEMES[scheme][0]} {value} ({source})")
        for symbol, since in conn.execute("select symbol, effective_from from instrument_issuers where inst_id = %s"
                                          " order by effective_from, id", (inst_id,)):
            print(f"  종목  {since} {symbol}")
        for company, since in conn.execute("select company_id, effective_from from company_institutions"
                                           " where inst_id = %s order by effective_from, id", (inst_id,)):
            print(f"  법인  {since} {company}")
        return 0
    role = args.role.upper() if args.role else None
    for r in inst.list_all(conn, today, role):
        print(f"{r.inst_id} {r.name or '(이름 없음)'} · {inst.TYPE_NAMES[r.inst_type]} {inst.CLASSES[r.inst_class]} · "
              + (", ".join(inst.ROLES[x] for x in r.roles) or "역할 없음"))
    return 0


def _guides(conn, args, today: dt.date) -> int:
    """`guide list | kinds | kind-add | kind-set | add | limit | assign`: 한도 종류, 투자 지침과 계좌 매핑 (R-107)."""
    from . import limits
    if args.what == "kinds":
        print("한도 종류 (계산 방식은 바꾸지 않아요, 위반 기준까지의 차이 GAP은 지침의 한도로 정해요)")
        for k in limits.kinds(conn):
            breach = f"위반 기준 {limits.fmt(k.measure, k.breach)}" if k.breach is not None else "위반 기준 없음"
            used = ", ".join(limits.guides_using(conn, k.code, today)) or "없음"
            print(f"  {k.sort_order:>2} {k.code:16} {k.name:12} {k.scope} {k.measure:16} {breach}"
                  f"{' (' + k.breach_basis + ')' if k.breach_basis else ''} · 값을 넣은 지침 {used}"
                  f"{'' if k.in_use else ' · 사용 안 함'}")
        return 0
    if args.what == "kind-add":
        k = limits.add_kind(conn, args.code, args.name, args.measure, today, args.breach, args.basis, args.desc,
                            args.order)
        print(f"한도 종류를 만들었어요: {k.code} {k.name} ({k.measure}"
              + (f", 위반 기준 {limits.fmt(k.measure, k.breach)}" if k.breach is not None else "") + ")."
              " 값은 guide limit으로 지침마다 넣어요.")
        return 0
    if args.what == "kind-set":
        k = limits.set_kind(conn, args.code, today, name=args.name,
                            **({} if args.breach is None else {"breach": args.breach}), breach_basis=args.basis,
                            in_use=None if args.use is None else args.use == "on", sort_order=args.order,
                            description=args.desc)
        print(f"한도 종류를 바꿨어요: {k.code} {k.name}"
              + (f", 위반 기준 {limits.fmt(k.measure, k.breach)}" if k.breach is not None else ", 위반 기준 없음")
              + ("" if k.in_use else ", 사용 안 함 (지침에 넣은 값도 검증에서 빠져요)") + ".")
        return 0
    if args.what == "add":
        limits.add_guide(conn, args.guide_id, args.name, today, args.desc)
        print(f"지침을 만들었어요: {args.guide_id} {args.name}. 한도는 guide limit, 계좌는 guide assign으로 붙여요.")
        return 0
    if args.what == "limit":
        day = args.effective_from or today
        row = limits.set_limit(conn, args.guide_id, args.kind, args.value, day, args.reason, today)
        n = len(limits.accounts_of(conn, args.guide_id, max(day, today)))
        gap = f", 위반 기준까지 {limits.fmt_gap(row.measure, row.gap)}" if row.gap is not None else ""
        print(f"{args.guide_id} {row.name} 한도: {limits.fmt(row.measure, row.value)} ({day}부터, 매핑된 계좌 {n}개{gap})."
              " 이전 한도는 이력에 남아 있어요.")
        return 0
    if args.what == "assign":
        day = args.effective_from or today
        limits.assign(conn, args.account, args.guide_id, day, args.reason, today)
        gid = limits.assigned_on(conn, args.account, max(day, today))[0]
        print(f"{args.account}: {day}부터 {gid}{' (지침 없음)' if gid == limits.NONE_GUIDE else ''}."
              " 이전 매핑은 이력에 남아 있어요.")
        return 0
    print(f"투자 지침 ({today} 적용)")
    for gid, name, *_ in limits.guides(conn):
        accts = [a for a, *_ in limits.accounts_of(conn, gid, today)]
        print(f"  {gid} {name} · 매핑 계좌 {', '.join(accts) or '없음'}")
        if gid == limits.NONE_GUIDE:
            print("      한도를 걸지 않아요")
            continue
        top = limits.strictest(rows := limits.rows_on(conn, gid, today))
        for r in rows:
            since = f"{r.effective_from}부터, {r.reason} ({r.set_by})" if r.effective_from else "정하지 않음"
            gap = f"  GAP {limits.fmt_gap(r.measure, r.gap)}" if r.gap is not None else ""
            weaker = (f"  (더 엄한 {top[r.measure].name})" if r.value is not None and top[r.measure].kind != r.kind
                      else "")
            print(f"      {r.name:10} {limits.fmt(r.measure, r.value):>16}  {since}{gap}{weaker}")
    gid, since = limits.assigned_on(conn, args.account, today)
    print(f"{args.account}: {gid}" + (" 지침 없음 (지침 한도를 걸지 않아요)" if gid == limits.NONE_GUIDE else "")
          + (f", {since}부터" if since else ""))
    return 0


def _disclose(conn, args, today: dt.date, calendar) -> int:
    """`disclose list | rules | rule-add | rule-set | due | purpose | related | scan | file | skip` (R-123)."""
    from . import disclosures as ds
    w = args.what
    if w == "rules":
        print(f"공시 기준선 ({today} 적용, 막지 않고 보고 기한만 남겨요)")
        for r in ds.rules_on(conn, today, in_use_only=False):
            step = f", 변동폭 {ds.fmt_pct(r.step)}%p" if r.step is not None else ""
            print(f"  {r.code:14} {r.name} {ds.fmt_pct(r.threshold)}% · {ds.METHOD_TEXT[r.method]}{step}"
                  f"{'' if r.in_use else ' · 사용 안 함'} · {r.effective_from}부터 · 근거 {r.basis}")
            for purpose, d in sorted(ds.dues_on(conn, r.code, today).items()):
                print(f"      기한 {ds.PURPOSE_TEXT[purpose]}: {d.text} ({d.effective_from}부터)")
        return 0
    if w == "rule-add":
        r = ds.add_rule(conn, args.code, args.method, args.name, args.threshold, today, step=args.step,
                        basis=args.basis, due_kind=args.due_kind, due_n=args.due_n,
                        effective_from=args.effective_from, in_use=args.use != "off", reason=args.reason)
        print(f"공시 기준선을 만들었어요: {r.code} {r.name} {ds.fmt_pct(r.threshold)}% ({r.effective_from}부터).")
        return 0
    if w == "rule-set":
        kw = {} if args.step is None else {"step": args.step}
        r = ds.set_rule(conn, args.code, today, reason=args.reason, effective_from=args.effective_from,
                        name=args.name, threshold=args.threshold, basis=args.basis,
                        in_use=None if args.use is None else args.use == "on", **kw)
        print(f"공시 기준선을 바꿨어요: {r.code} {r.name} {ds.fmt_pct(r.threshold)}% ({r.effective_from}부터)."
              " 지난 사건은 그때 행으로 남아요.")
        return 0
    if w == "due":
        d = ds.set_due(conn, args.code, args.purpose, args.kind, args.n, today, reason=args.reason,
                       effective_from=args.effective_from)
        print(f"{args.code.upper()} {ds.PURPOSE_TEXT[d.purpose]} 기한: {d.text} ({d.effective_from}부터).")
        return 0
    if w == "purpose":
        ds.set_purpose(conn, args.company, args.purpose, today, reason=args.reason, symbol=args.symbol,
                       effective_from=args.effective_from)
        print(f"{args.company.upper()}{' ' + args.symbol if args.symbol else ''} 보유 목적: "
              f"{ds.PURPOSE_TEXT[args.purpose.upper()]} ({args.effective_from or today}부터).")
        return 0
    if w == "related":
        ds.set_related(conn, args.company, args.symbol, args.holder, args.qty, today, reason=args.reason,
                       effective_from=args.effective_from)
        print(f"{args.company.upper()} {args.symbol} 특별관계자 {args.holder}: {int(str(args.qty).replace(',', '')):,}주"
              f" ({args.effective_from or today}부터). 그날을 다시 찾으려면 disclose scan --from.")
        return 0
    if w == "scan":
        start = args.date_from or today
        found = ds.scan_range(conn, calendar, start, args.date_to or start, args.company, by="disclose scan")
        for line in ds.summary(found.found) + found.notes:
            print(line)
        print(f"찾은 사건 {len(found.found)}건." if found.found else "새로 찾은 사건이 없어요.")
        return 0
    if w == "file":
        e = ds.file(conn, ds.parse_event_no(args.event), args.filed_on, args.dart_no, today, args.note or "")
        late = " (기한 지나서 제출)" if e.due_date and e.filed_on > e.due_date else ""
        print(f"{e.no} {e.title}: 보고함, DART {e.dart_no}, 제출일 {e.filed_on}{late}.")
        return 0
    if w == "skip":
        e = ds.skip(conn, ds.parse_event_no(args.event), args.note, today)
        print(f"{e.no} {e.title}: 보고 불필요로 닫았어요.")
        return 0
    evs = ds.events(conn, company_id=args.company)
    if not args.all:
        evs = [e for e in evs if e.open]
    print(f"공시 보고 사건 ({'전체' if args.all else '보고 대기'}, {len(evs)}건)")
    for e in evs:
        left = ds.business_days_left(calendar, today, e.due_date) if e.due_date else None
        state = ds.FILING_TEXT.get(e.status, "보고 대기")
        when = f"기한 {e.due_date}" + (f" (남은 영업일 {left})" if left is not None and e.open else "")
        print(f"  {e.no} {e.company_id} {e.symbol} {e.title} {e.event_date} · {fmt_pct_pair(e)} · {when} · {state}"
              + (f" · DART {e.dart_no}" if e.dart_no else ""))
    return 0


def fmt_pct_pair(e) -> str:
    from .disclosures import fmt_pct
    return f"{fmt_pct(e.before_pct)}% → {fmt_pct(e.after_pct)}%"


def _approval(conn, args, today: dt.date, day: dt.date) -> int:
    """user, right, request list/approve/reject/cancel. `day`: 요청 번호만 주면 쓰는 주문일 (지금 요청이 나갈 날)."""
    from . import approval
    cmd, what = args.cmd, args.what
    if cmd == "user" and what == "add":
        approval.add_user(conn, args.user_id, args.name, today)
        print(f"사용자 등록: {args.user_id} {args.name}")
        return 0
    if cmd == "user" and what in ("password", "unlock"):
        from . import login
        if what == "unlock":
            login.unlock(conn, args.user_id, today, reason=args.reason)
            print(f"잠금 해제: {args.user_id} (틀린 횟수를 처음부터 다시 세요)")
            return 0
        import getpass
        first = getpass.getpass(f"{args.user_id}의 새 비밀번호: ")
        if getpass.getpass("한 번 더: ") != first:
            print("오류: 두 번 넣은 비밀번호가 서로 달라요")
            return 1
        turned_on = login.set_password(conn, args.user_id, first, today, reason=args.reason,
                                       must_change=False if args.keep else None)
        print(f"비밀번호를 정했어요: {args.user_id}" + (" (첫 로그인 때 바꿔야 해요)" if
              login.status(conn, args.user_id).must_change else ""))
        if turned_on:
            print("이제 화면(ui)이 로그인을 요구해요. 다른 사람의 비밀번호는 사용자·권한(STP-5200)이나 이 명령으로 정해요.")
        return 0
    if cmd == "user":
        for uid, name, by, at in conn.execute("select user_id, name, created_by, created_at from app_users order by user_id"):
            print(f"  {uid:12} {name:10} 등록 {at:%Y-%m-%d} ({by})")
        return 0
    if cmd == "right" and what in ("grant", "revoke"):
        approval.grant(conn, args.user_id, args.right, today, account_id=args.account_id,
                       max_order_value=getattr(args, "max_value", None),
                       self_approve=getattr(args, "self_approve", False), effective_from=args.effective_from,
                       reason=args.reason, revoke=what == "revoke")
        print(f"{'권한 회수' if what == 'revoke' else '권한 부여'}: {args.user_id} {approval.RIGHTS[args.right]}"
              f" ({args.account_id or '모든 계좌'})")
        return 0
    if cmd == "right":
        rows = conn.execute("select user_id, user_name, account_id, right_code, max_order_value, self_approve,"
                            " effective_from from user_rights_v order by user_id, right_code, account_id").fetchall()
        if not rows:
            print("권한이 아직 없어요. user add 다음에 right grant 사용자ID RIGHTS_ADMIN 으로 시작해요.")
        for uid, name, acct, code, limit, self_ok, since in rows:
            extra = ("" if code != "ORDER_APPROVE" else
                     f", 1건 한도 {f'{limit:,}원' if limit else '없음'}, 셀프 승인 {'허용' if self_ok else '안 됨'}")
            print(f"  {uid:12} {name:8} {approval.RIGHTS[code]:6} {acct or '모든 계좌'}{extra} ({since}부터)")
        return 0
    if what == "list":
        reqs = approval.requests(conn, account_id=args.account, trade_date=args.date,
                                 from_date=None if args.date else today)
        if not reqs:
            print("주문 요청이 없어요.")
        for r in reqs:
            who = f" 승인 {r.approved_by}{'(셀프)' if r.self_approved else ''}" if r.approved_by else ""
            print(f"  {r.trade_date} 요청 {r.request_no:<3} {approval.ORDER_TYPES[r.order_type]:3} "
                  f"{approval.STATUSES[r.status]:6} 작성 {r.created_by}{who}"
                  + (f" ({r.last_reason})" if r.last_reason else ""))
            for ln in r.lines:
                price = f"{ln.limit_price:,}" if ln.limit_price else "시장가"
                sent = (f" 주문 {ln.client_id}" if ln.client_id else
                        f" 전송 실패: {ln.send_reason}" if ln.send_outcome == "FAILED" else "")
                print(f"      {ln.line_no}. {ln.symbol} {'매수' if ln.side.value == 'BUY' else '매도'} "
                      f"{ln.qty:>6,}주 @{price:>9}{sent}")
        return 0
    keys = approval.parse_keys(args.ids, args.date or day)
    shown = ", ".join(str(k.request_no) for k in keys)
    if what == "approve":
        from .cli import krx_calendar
        from .fees import FeeSchedule
        from .ops import load_books
        books = load_books(conn, krx_calendar(), FeeSchedule.kis_paper(), args.account)
        approval.approve(books, today, keys)
        print(f"승인: 요청 {shown} ({keys[0].trade_date} 주문). 장중이면 run이 바로 보내요.")
        return 0
    if what == "reject":
        approval.reject(conn, args.account, today, keys, args.reason)
        print(f"반려: 요청 {shown}")
        return 0
    approval.cancel(conn, args.account, keys, args.reason)
    print(f"요청 취소: 요청 {shown}")
    return 0


def order_day(calendar, at: dt.datetime) -> dt.date:
    from .approval import order_day as day
    return day(calendar, at)


def _parse_line(text: str):
    from .approval import Line
    parts = text.split(":")
    try:
        if len(parts) not in (3, 4) or parts[1].lower() not in ("buy", "sell"):
            raise ValueError
        return Line(parts[0].strip(), Side(parts[1].upper()), int(parts[2]), int(parts[3]) if len(parts) == 4 else None)
    except ValueError:
        raise OpsError(f"주문 줄은 종목:buy|sell:수량[:지정가] 모양이에요: {text}") from None


def _request_add(books, args, calendar, started: dt.datetime) -> int:
    from . import approval
    from .allocation import parse_allocation
    lines = [_parse_line(t) for t in args.line]
    allocs = [parse_allocation(t) for t in args.alloc] if args.alloc else None
    day = order_day(calendar, started)
    keys, result = approval.submit(books, started.date(), day, lines, basket=args.basket,
                                   self_approve=args.approve, now=started, allocations=allocs, ratio=args.ratio)
    kind = "바스켓 " if args.basket else ""
    print(f"결재 요청 ({day} 주문): {kind}요청 {', '.join(str(k.request_no) for k in keys)}"
          + (" · 셀프 승인까지 했어요" if args.approve else ""))
    for ln in result.lines:
        w = f", 주문 후 비중 {ln.post_weight}%" if ln.post_weight is not None else ""
        warn = f" · 경고: {approval.issue_text(ln.warnings)}" if ln.warnings else ""
        print(f"  {ln.item.symbol} {'매수' if ln.item.side is Side.BUY else '매도'} {ln.item.qty:,}주: 통과{w}{warn}")
    return 0


def _order_via_approval(books, broker, today: dt.date, args, started: dt.datetime):
    """order 명령도 결재를 거쳐요(11/24): 요청을 올리고, 셀프 승인 허용이 있으면 승인해 바로 보내요.
    없으면 요청만 남기고 (None, None)."""
    from . import approval
    from .ops import session_for
    line = approval.Line(args.symbol, Side(args.side.upper()), args.qty, args.limit)
    right = approval.rights_of(books.conn, approval.actor(), books.account_id, today).get("ORDER_APPROVE")
    self_ok = bool(right and right.self_approve)
    prices = {} if args.limit else {args.symbol: broker.get_price(args.symbol)}   # 시장가는 지금 가격으로 검증
    (key,), _ = approval.submit(books, today, today, [line], self_approve=self_ok, now=started, prices=prices)
    if not self_ok:
        print(f"결재 요청 {key.request_no}을 올렸어요. 다른 승인자가 승인하면 장중 run이 보내요.")
        return None, None
    session = session_for(books, broker, today)
    sent = approval.send_approved(books, session, today, keys=[key], now=started)
    if not sent:      # R-103: 답이 없는 주문이 남아 있어서 전송을 멈춘 상태
        print(f"요청 {key.request_no}은 승인했지만 보내지 않았어요. 접수 결과를 모르는 주문이 있어요: "
              f"{', '.join(session.unacked)}. `confirm`으로 확인하면 장중 run이 이어서 보내요.")
        return session, None
    sent = sent[0]
    if sent.unknown:
        print(f"요청 {key.request_no} 주문 {sent.client_id}: 증권사 답이 없어요. 다시 보내지 않아요. "
              f"다음 조회에서 증권사 주문내역으로 찾거나, `confirm {sent.client_id}`로 확인해 주세요.")
        return session, None
    if sent.client_id is None:
        print(f"주문 실패 (요청 {key.request_no}): {sent.detail}")
        return session, None
    print(f"요청 {key.request_no} 셀프 승인, 주문 {sent.client_id}로 보냈어요.")
    return session, sent.client_id


def _not_now(conn, args, today: dt.date, message: str) -> int:
    """A command asked for at the wrong time: said, and kept as a refused request."""
    print(message)
    action, account_id, target, detail = audited(args, today)
    audit.record_refusal(conn, action, OpsError(message), account_id=account_id, target=target, detail=detail)
    return 2


def _ledger_of(conn):
    """장부 배분 계좌의 ERP 전표(R-120)는 장부별 원장에서 만들어서 계좌 원장이 필요해요."""
    return lambda account_id: load_books(conn, krx_calendar(), FeeSchedule.kis_paper(), account_id).ledger


def _erp_export(url: str, connect, args, today: dt.date) -> int:
    from . import erp
    if args.action == "history":
        with connect(url) as conn:
            rows = erp.history(conn, args.limit)
        if not rows:
            print("ERP로 내보낸 파일이 아직 없어요.")
        for no, acct, f, t, unit, docs, debit, name, status, by, at, why in rows:
            state = "무효" + (f" ({why})" if why else "") if status == "VOIDED" else "내보냄"
            span = f"{f}" if f == t else f"{f}~{t}"
            print(f"{erp.export_ref(no):8} {acct or '모든 계좌':8} {span:23} {'건별' if unit == 'ENTRY' else '일별 합계':5}"
                  f" 전표 {docs:>4}건 차변 {debit:>15,}  {name}  {by} {at:%Y-%m-%d %H:%M}  {state}")
        return 0
    if args.action == "recon":
        return _erp_recon(url, connect, args, today)
    if args.action == "mapping":
        return _erp_mapping(url, connect, args, today)
    if args.action == "void":
        try:
            args.export_id = None if args.export_id is None else int(str(args.export_id).removeprefix("ERP-"))
        except ValueError:
            print(f"내보내기 번호는 숫자예요: {args.export_id}")
            return 2
        if args.export_id is None:
            print("무효로 할 내보내기 번호를 주세요: erp void 3 --reason \"ERP 업로드 오류\"")
            return 2
        try:
            with connect(url) as conn:
                erp.void(conn, args.export_id, args.reason or "")
        except erp.ErpError as e:
            print(f"무효로 하지 않았어요: {e}")
            return 1
        print(f"{erp.export_ref(args.export_id)}을 무효로 했어요. 그 파일의 전표는 다시 내보낼 수 있어요. "
              "ERP 업로드 폴더에 파일이 남아 있으면 직접 치워 주세요.")
        return 0
    date_from = args.date_from or today
    date_to = args.date_to or date_from
    try:
        mapping = erp.load_mapping(args.mapping) if args.mapping else None
        with connect(url) as conn:
            account_id = None if args.all_accounts else args.account
            result = erp.export(conn, mapping, date_from, date_to, args.by, account_id, ledger_of=_ledger_of(conn))
            conn.rollback()
            if not result.lines:
                print(f"{date_from}~{date_to}에 {account_id or '모든 계좌'}의 내보낼 분개가 없어요.")
                return 0
            if args.preview:
                path = None
                found = erp.clashes(conn, result)
                conn.rollback()
            else:
                done = erp.deliver(conn, result, args.out or erp.default_out(date_from, date_to, args.by, account_id),
                                   date_from, date_to, new_only=args.new_only, ledger_of=_ledger_of(conn))
                result, path = done.result, done.csv
    except erp.ErpError as e:
        print(f"내보내지 않았어요: {e}")
        return 1
    kind = "건별" if args.by == "entry" else "일별 합계"
    head = "미리 보기, 파일과 이력은 만들지 않았어요" if path is None else str(path)
    print(f"{head} ({kind}, {account_id or '모든 계좌'}): 전표 {result.documents}건, 줄 {len(result.lines)}개, "
          f"차변 {result.debit:,} = 대변 {result.credit:,}")
    if path is None:
        if found:
            print(f"이미 내보낸 전표와 겹쳐요 {len(found)}건 (내보내면 거부돼요, 새 전표만이면 --new-only).")
    else:
        print(f"통제 파일 {done.control} (SHA-256 {done.sha256[:12]}), 전송 이력 {erp.export_ref(done.export_id)}"
              + (f", 이미 낸 전표 {done.skipped}건은 뺐어요" if done.skipped else ""))
    print("계정별 합계 (ERP 총계정원장과 맞춰 볼 값):")
    for code, name, dr, cr in result.by_account():
        print(f"  {code:10} {name:24} 차변 {dr:>15,}  대변 {cr:>15,}")
    return 0


def _erp_mapping(url: str, connect, args, today: dt.date) -> int:
    """`erp mapping check --company C0002 [--as-of]`: where each MiniSTP account and template line goes (R-109).
    Exit 3 when a line has no company account, co-fitting templates disagree, or the ERP settings are missing."""
    from . import company_chart as cc
    if args.export_id != "check" or not args.company:
        print("사용법: erp mapping check --company C0002 [--as-of 2026-12-21]")
        return 2
    as_of = args.as_of or today
    try:
        with connect(url) as conn:
            r = cc.report(conn, args.company, as_of)
            conn.rollback()
    except cc.MappingError as e:
        print(f"점검하지 않았어요: {e}")
        return 1
    print(f"법인 {r.company_id} 계정 매핑 점검 ({r.as_of} 기준)")
    print("ERP 설정: " + (f"전표유형 {r.setting[0]}, 통화 {r.setting[1]}" if r.setting else "없음 (ERP설정 시트로 넣어요)"))
    print("계정 매핑 (MiniSTP 계정 → 법인 계정):")
    for code, name, mapped, mapped_name, warn in r.accounts:
        print(f"  {code} {name:18} → " + (f"{mapped} {mapped_name}" if mapped else "(없음)")
              + (f"  경고: {warn}" if warn else ""))
    print("분개 모형 줄 (모형 줄 매핑이 계정 매핑보다 먼저):")
    for ln in r.lines:
        res = ln.resolution
        where = f"{res.code} {res.name} [{cc.SOURCES[res.source]}]" + (f" 적요 '{res.memo}'" if res.memo else "") \
            if res else "(빈 줄)"
        asset = f" {ln.asset}" if ln.asset else ""
        print(f"  {ln.template}{asset} {ln.case[:16]:16} {cc.SIDES[ln.side]} {ln.ministp} → {where}")
    print("평가 환입(JT-4001)·조정 취소(JT-7007)는 원 전표의 법인 계정을 차대만 바꿔 써요.")
    for msg in r.conflicts:
        print(f"  충돌: {msg}")
    if r.ok:
        print("빈 줄이 없어요. 이 날의 전표는 모두 법인 계정으로 내보낼 수 있어요.")
        return 0
    print(f"빈 줄 {len(r.gaps)}개, 충돌 {len(r.conflicts)}개" + ("" if r.setting else ", ERP 설정 없음")
          + ". upload로 계정매핑·모형매핑·ERP설정을 채워 주세요.")
    return 3


def _erp_recon(url: str, connect, args, today: dt.date) -> int:
    """`erp recon`: per ERP account, MiniSTP against the ERP and the broker (R-106). Exit 3 when they differ."""
    from . import erp
    if not args.file:
        print("ERP에서 받은 계정별 금액 파일을 주세요: erp recon --file erp잔액.csv --as-of 2026-11-25")
        return 2
    as_of = args.as_of or today
    try:
        mapping = erp.load_mapping(args.mapping) if args.mapping else None
        rows = erp.load_erp_balances(args.file)
        with connect(url) as conn:
            account_id = None if args.all_accounts else args.account
            r = erp.reconcile(conn, mapping, rows, as_of, args.date_from, account_id, ledger_of=_ledger_of(conn))
            conn.rollback()
        if args.out:
            erp.write_recon_csv(r, args.out)
    except erp.ErpError as e:
        print(f"대사하지 않았어요: {e}")
        return 1
    who = r.account_id or "모든 계좌"
    print(f"ERP 3자 대사 {who}, 잔액은 {r.as_of} 기준, 기간은 {r.period_from}~{r.as_of} (차변 +, 대변 −)")
    print(f"증권사: {r.broker_note}")

    def amt(v):
        return "-" if v is None else f"{v:,}"
    for ln in r.lines:
        print(f"  {'OK  ' if ln.ok else '차이'} {ln.erp_code:10} {ln.erp_name:22} {ln.basis}  MiniSTP {ln.ministp:>14,}"
              f"  ERP {amt(ln.erp):>14} (차이 {amt(ln.erp_diff)})"
              + (f"  증권사 {amt(ln.broker):>14} (차이 {amt(ln.broker_diff)})" if ln.broker is not None else ""))
    for code, name, a in r.erp_only:
        print(f"  참고 {code:10} {name:22} ERP에만 {a:,} (MiniSTP 금액 없음)")
    bad = sum(not ln.ok for ln in r.lines)
    if args.out:
        print(f"결과 파일: {args.out}")
    print("세 장부가 모두 같아요." if not bad else f"맞지 않는 ERP 계정 {bad}개. ERP 쪽 누락·중복 전표나 매핑을 먼저 보세요.")
    return 0 if not bad else 3


def _master_dir(environ):
    from . import master
    return master.default_dir(environ)


def _listing(environ, today: dt.date):
    """R-115: the latest market master kept by `master fetch`, where unknown symbols are looked up."""
    from . import master
    try:
        return master.latest_listing(master.default_dir(environ), today)
    except (master.MasterError, OSError, ValueError) as e:
        print(f"주의: 종목 마스터를 읽지 못했어요 ({e}). 원장에 없는 종목은 주문할 수 없어요.")
        return master.Listing()


def _basket(url: str, connect, calendar, fees, args, now: dt.datetime, listing=None) -> int:
    from decimal import Decimal

    from . import basket
    try:
        with connect(url) as conn:
            books = load_books(conn, calendar, fees, listing=listing)
            pf = basket.load_portfolio(books, conn, now.date(), now)
            conn.rollback()
        if args.file:
            with open(args.file, encoding="utf-8-sig") as f:
                targets = basket.read_targets(f.read())
        else:
            targets = basket.default_targets(pf)
            print("바스켓 파일이 없어서 지금 보유 종목을 현재 편입비 그대로 배분 비율로 써요.")
        side = Side.SELL if args.side == "sell" else Side.BUY
        result = basket.simulate(pf, targets, args.amount, side, basket.PriceBasis(args.price), fees,
                                 Decimal(str(args.limit)) if args.limit is not None else None)
    except (basket.BasketError, OSError) as e:
        print(f"계산하지 않았어요: {e}")
        return 1
    print(f"{'매수' if side is Side.BUY else '매도'} 바스켓 {args.amount:,}원 · 주문가 {basket.BASIS_TEXT[result.basis]}"
          f" · 계산 기준 {pf.price_basis or '가격 없음'} · 종목당 한도 "
          f"{'없음' if result.weight_limit is None else f'{result.weight_limit}%'}"
          f" ({'시험값' if args.limit is not None else '투자 지침'})")
    print(f"  {'종목':8} {'현재%':>7} {'배분%':>7} {'주문가':>9} {'수량':>6} {'주문금액':>13} {'실제%':>7} {'차이%p':>7}"
          f" {'수수료':>7} {'주문후%':>7}  검사")
    for ln in result.lines:
        post = "" if ln.post_weight is None else f"{ln.post_weight}"
        price = f"{ln.order_price:,}" if ln.order_price else "-"
        print(f"  {ln.symbol:8} {ln.current_weight:>7} {ln.weight:>7} {price:>9} {ln.qty:>6,} {ln.amount:>13,}"
              f" {ln.actual_weight:>7} {ln.weight_gap:>+7} {ln.commission:>7,} {post:>7}  {basket.issue_text(ln.issues)}")
    print(f"  배정 {result.allocated:,} · 남는 금액 {result.leftover:,} · 예상 수수료 {result.commission:,}"
          + (f" · 예상 세금 {result.taxes:,}" if result.taxes else ""))
    if side is Side.BUY:
        print(f"  필요 금액(여유분 포함) {result.required_cash:,} / 주문가능금액 {result.available_cash:,}"
              f" → {basket.issue_text(result.issues)}")
    print("결과: " + ("결재로 넘길 수 있어요 (결재·전송은 게이트 뒤)." if result.ok else "검사에 걸린 행이 있어요."))
    if args.out is not None:
        path = basket.write_csv(result, args.out or basket.default_out(now.date()))
        print(f"저장: {path}")
    return 0 if result.ok else 2


def run(argv, **kw) -> int:
    """Every audit row this command writes: from the console, by whoever is logged in to this PC."""
    with audit.acting_as("CLI"):
        return _run(argv, **kw)


def _run(argv, *, environ=os.environ, client_factory=KisClient, connect=psycopg.connect,
         now=dt.datetime.now, sleep=time.sleep, feed_factory=None, console=None, master_download=None,
         inst_download=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ministp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("db-init")
    by_account = argparse.ArgumentParser(add_help=False)
    by_account.add_argument("--account", default=DEFAULT_ACCOUNT, metavar="계좌ID",
                            help=f"다룰 계좌 (기본 {DEFAULT_ACCOUNT}). account list로 확인")
    sub.add_parser("open", parents=[by_account])
    p = sub.add_parser("run", parents=[by_account])
    p.add_argument("--move-alert", type=float, default=None, metavar="PCT",
                   help="전일 대비 몇 %%마다 급등락을 알릴지 (기본 5, 0이면 끔, R-121)")
    p = sub.add_parser("order", parents=[by_account])
    p.add_argument("symbol"), p.add_argument("side", choices=["buy", "sell"])
    p.add_argument("qty", type=int), p.add_argument("--limit", type=int)
    p = sub.add_parser("cancel", parents=[by_account],
                       help="오늘 낸 주문의 미체결 잔량 취소 (run이 떠 있으면 run 창에서 cancel)")
    p.add_argument("order", help="주문 번호: 3, S20261124-0003, 또는 증권사 주문번호")
    p = sub.add_parser("confirm", parents=[by_account],
                       help="증권사 답이 없던 오늘 주문을 증권사 주문내역과 맞춰 확인 (R-103, run이 떠 있으면 run 창에서 confirm)")
    p.add_argument("order", help="주문 번호: 3 또는 S20261124-0003")
    found = p.add_mutually_exclusive_group(required=True)
    found.add_argument("--order-no", help="HTS나 증권사 주문내역에서 본 그 주문의 증권사 주문번호")
    found.add_argument("--not-placed", action="store_true", help="증권사에 그런 주문이 없음 (그 줄은 전송 실패로 닫혀요)")
    p = sub.add_parser("daily", parents=[by_account])
    p.add_argument("--date", type=dt.date.fromisoformat, help="지난 영업일을 다시 대사할 때")
    p.add_argument("--close", action="append", default=[], metavar="종목=종가", dest="closes",
                   help="지난 날짜를 그 뒤 장이 열린 다음에 돌릴 때 그날 종가 (종목마다 한 번씩, 예: --close 069500=80540)")
    p.add_argument("--catch-up", action="store_true",
                   help="일 마감을 빠뜨린 지난 영업일을 보여 줘요. --apply를 붙이면 날짜 순서대로 채워요 (R-161)")
    p.add_argument("--apply", action="store_true", help="--catch-up과 함께: 빠진 날을 정말 채워요 (없으면 미리 보기)")
    p.add_argument("--skip-missed", action="store_true",
                   help="앞에 빠진 영업일이 있어도 채우지 않고 이 날을 마감해요 (그 날들은 다시 채울 수 없어요)")
    p = sub.add_parser("close", parents=[by_account],
                       help="장부 마감: 불일치가 있던 날을 원인 판단(resolve) 뒤에 직접 마감 (깨끗한 날은 daily가 마감해요)")
    p.add_argument("--date", type=dt.date.fromisoformat, help="마감할 영업일 (기본: 오늘)")
    p = sub.add_parser("close-check", parents=[by_account],
                       help="마감 점검: 그날 단계별 결과를 보고 점검 이력에 남겨요 (daily·close도 끝에 남겨요, R-105)")
    p.add_argument("--date", type=dt.date.fromisoformat, help="점검할 영업일 (기본: 오늘)")
    p = sub.add_parser("close-step", help="마감 점검 단계 기준: 이름·순서·사용·필수·상세 화면·적용 자산 유형 (R-105)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", help="단계 목록")
    q = what.add_parser("set", help="단계 하나를 바꿔요 (점검 로직은 그대로, 단계는 지우지 않아요)")
    q.add_argument("step_code", metavar="단계코드")
    q.add_argument("--name", help="단계 이름")
    q.add_argument("--order", type=int, help="순서")
    q.add_argument("--use", dest="in_use", action="store_true", default=None, help="사용")
    q.add_argument("--no-use", dest="in_use", action="store_false", help="사용 안 함 (점검에서 빠져요)")
    q.add_argument("--required", dest="required", action="store_true", default=None, help="필수 단계")
    q.add_argument("--optional", dest="required", action="store_false", help="선택 단계 (그날 필수 완료를 막지 않아요)")
    q.add_argument("--screen", help="상세 화면 (빈 값이면 없음)")
    q.add_argument("--asset-type", help="이 자산 유형을 거래·보유한 계좌에만 (빈 값이면 모든 계좌)")
    q.add_argument("--description", help="설명")
    sub.add_parser("status", parents=[by_account])
    p = sub.add_parser("hours", help="날짜별 거래시간: 수능일처럼 장 시간이 바뀌는 날 (R-160). 주문 마감·장중 run·일 마감 시각이 따라가요")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list", help="오늘부터 평소와 다른 날 (등록한 날 + 새해 첫 거래일)")
    q.add_argument("--days", type=int, default=400, metavar="N", help="오늘부터 며칠 안 (기본 400)")
    q.add_argument("--all", action="store_true", help="지난 날과 지운 판까지 등록 이력 전부")
    q = what.add_parser("set", help="그날 개장·마감 시각을 적어요 (있으면 다음 판)")
    q.add_argument("date", type=dt.date.fromisoformat, metavar="날짜")
    q.add_argument("--open", required=True, metavar="HH:MM", help="개장 (예: 10:00)")
    q.add_argument("--close", required=True, metavar="HH:MM", help="마감 (예: 16:30)")
    q.add_argument("--note", required=True, metavar="사유", help="예: 2027학년도 수능")
    q = what.add_parser("clear", help="그날 등록을 지워 평소 시간으로 (지난 판은 남아요)")
    q.add_argument("date", type=dt.date.fromisoformat, metavar="날짜")
    p = sub.add_parser("asset", help="상품 유형과 묶음 (R-162): 증권 계좌가 담을 수 있는 자산 아홉 묶음과 사용 여부")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("types", help="묶음별 상품 유형, 주문 경로(증권사 주문·거래 등록), 계좌 종류, 사용 여부")
    p = sub.add_parser("term", help="단기금융 (R-164·R-167): RP·발행어음·MMF·CP 상품 등록, 가입·이율 변경·기준가·상환 기록, "
                                    "계약 목록, 증권사 자산현황 맞춰 보기")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("products", help="등록된 단기금융 상품")
    q = what.add_parser("product-add", help="상품 등록 (상품 ID는 M + 순번)")
    q.add_argument("kind", metavar="유형", help="RP, 발행어음(NOTE), MMF, CP(BILL: CP·전단채·CD)")
    q.add_argument("name", metavar="상품명")
    q.add_argument("--inst", metavar="기관ID", help="발행·판매 기관 (inst list로 확인)")
    what.add_parser("list", parents=[by_account], help="이 계좌의 계약 (원금·미수수익·만기)")
    q = what.add_parser("place", parents=[by_account], help="가입 기록 (증권예치금에서 나가요). 만기 없는 계약은 같은 계약번호로 추가 입금")
    q.add_argument("product_id", metavar="상품ID"), q.add_argument("amount", type=int, metavar="금액")
    q.add_argument("--rate", metavar="연이율", help="연 %% (RP·발행어음)")
    q.add_argument("--maturity", type=dt.date.fromisoformat, metavar="만기일", help="YYYY-MM-DD (수시 상품은 비워요)")
    q.add_argument("--maturity-amount", type=int, metavar="만기액면", help="CP·전단채·CD: 만기에 받을 액면")
    q.add_argument("--units", type=int, metavar="좌수", help="MMF: 산 좌수 (가입 확인서)")
    q.add_argument("--no", dest="holding_id", metavar="계약번호", help="추가 입금할 계약 (비우면 새 계약번호)")
    q.add_argument("--date", type=dt.date.fromisoformat, help="가입일 (기본: 오늘)")
    q = what.add_parser("rate", parents=[by_account], help="수시 계약의 약정 이율 변경 (그날부터)")
    q.add_argument("holding_id", metavar="계약번호"), q.add_argument("rate", metavar="연이율")
    q.add_argument("--date", type=dt.date.fromisoformat, help="바뀐 날 (기본: 오늘)")
    q = what.add_parser("redeem", parents=[by_account], help="상환·해지·일부 출금 기록 (만기 상환은 일 마감이 해요)")
    q.add_argument("holding_id", metavar="계약번호")
    q.add_argument("--principal", type=int, metavar="원금", help="돌려받은 원금 (기본: 남은 원금 전부)")
    q.add_argument("--interest", type=int, metavar="이자", help="세전 이자 (기본: 약정대로 붙은 이자)")
    q.add_argument("--tax", type=int, metavar="세금", help="원천징수 (기본: 15.4%% 추정)")
    q.add_argument("--units", type=int, metavar="좌수", help="MMF: 환매한 좌수 (기본: 전부)")
    q.add_argument("--proceeds", type=int, metavar="환매대금", help="MMF: 받은 세전 환매 대금")
    q.add_argument("--date", type=dt.date.fromisoformat, help="받은 날 (기본: 오늘)")
    q = what.add_parser("price", parents=[by_account], help="MMF 기준가 반영 (1,000좌당, 평가손익을 잡아요)")
    q.add_argument("holding_id", metavar="계약번호"), q.add_argument("price", metavar="기준가")
    q.add_argument("--date", type=dt.date.fromisoformat, help="기준일 (기본: 오늘)")
    q = what.add_parser("recon", parents=[by_account], help="증권사 자산현황(HTS 0891)과 맞춰 보기: 숫자를 넣거나 마지막 회차 보기")
    q.add_argument("--set", action="append", default=[], metavar="묶음=금액",
                   help="증권사 금액 (예: RP=500000000, MMF=..., CP=..., ELS=..., 기타=...)")
    q.add_argument("--date", type=dt.date.fromisoformat, help="기준일 (기본: 오늘)")
    p = sub.add_parser("company", help="법인 목록·등록, 법인 정보 변경, ERP 회사코드 지정 (장부를 가진 회사)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    q = what.add_parser("add")
    q.add_argument("company_id", metavar="법인ID"), q.add_argument("alias", metavar="별칭")
    q.add_argument("--erp-code", metavar="코드", help="ERP 회사코드 (나중에 company erp-code로 정해도 돼요)")
    q.add_argument("--name", help="법인명 (나중에 company profile로 정해도 돼요)")
    q = what.add_parser("erp-code")
    q.add_argument("company_id", metavar="법인ID"), q.add_argument("erp_code", metavar="ERP회사코드")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("profile", help="법인 정보(법인명·사업자등록번호·결산월)를 바꿔요. 고치지 않고 이력에 새 행으로")
    q.add_argument("company_id", metavar="법인ID"), q.add_argument("reason", metavar="사유")
    q.add_argument("--name", help="법인명 (처음 정할 때는 꼭)")
    q.add_argument("--biz-no", metavar="번호", help="사업자등록번호 10자리 (하이픈은 빼도 돼요)")
    q.add_argument("--fiscal-end", type=int, metavar="월", help="결산월 1~12 (처음 정할 때 기본 12)")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    p = sub.add_parser("account", help="위탁계좌 목록·등록·상태 변경 (계좌번호와 키는 DB에 넣지 않아요)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    q = what.add_parser("add")
    q.add_argument("account_id", metavar="계좌ID"), q.add_argument("company_id", metavar="법인ID")
    q.add_argument("alias", metavar="별칭")
    q.add_argument("--credential", required=True, metavar="이름",
                   help="이 계좌의 환경변수 이름 머리말. KIS_2면 MINISTP_KIS_2_APP_KEY 등을 읽어요")
    q = what.add_parser("status")
    q.add_argument("account_id", metavar="계좌ID"), q.add_argument("status", choices=list(STATUSES))
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("allocation", help="계좌 배분 여부 Y/N: Y인 계좌만 장부를 더하고 비율표를 둬요 (R-120)")
    q.add_argument("account_id", metavar="계좌ID"), q.add_argument("uses", choices=["Y", "N", "y", "n"], metavar="Y|N")
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("company", help="계좌를 법인에 매핑하거나(none이면) 빼요. 거래 전까지만 돼요 (R-125)")
    q.add_argument("account_id", metavar="계좌ID"), q.add_argument("company_id", metavar="법인ID|none")
    q.add_argument("--reason", metavar="사유")
    p = sub.add_parser("user", help="사용자 목록·등록·비밀번호 (주문을 쓰고 승인하는 사람, 화면 로그인 아이디)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    q = what.add_parser("add")
    q.add_argument("user_id", metavar="사용자ID"), q.add_argument("name", metavar="이름")
    q = what.add_parser("password", help="화면 로그인 비밀번호를 정해요 (R-156). 첫 비밀번호는 본인 것부터. 묻는 칸에 두 번 넣어요")
    q.add_argument("user_id", metavar="사용자ID")
    q.add_argument("--reason", metavar="사유")
    q.add_argument("--keep", action="store_true", help="남의 비밀번호여도 첫 로그인 때 바꾸지 않게 (기본은 바꾸게)")
    q = what.add_parser("unlock", help="5번 틀려 잠긴 사용자를 풀어요 (권한 관리자)")
    q.add_argument("user_id", metavar="사용자ID")
    q.add_argument("--reason", metavar="사유")
    p = sub.add_parser("right", help="결재 권한: 주문 작성, 주문 승인(1건 한도, 셀프 승인 허용), 권한 관리, AI 운영, 시스템 관리,"
                                     " 개발 요청·개발 담당·배포 승인 (R-99)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    for name in ("grant", "revoke"):
        q = what.add_parser(name)
        q.add_argument("user_id", metavar="사용자ID"), q.add_argument("right", choices=list(approval.RIGHTS))
        q.add_argument("--account", dest="account_id", metavar="계좌ID", help="이 계좌에만 (없으면 모든 계좌)")
        q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
        q.add_argument("--reason", metavar="사유")
        if name == "grant":
            q.add_argument("--max-value", type=int, metavar="원", help="주문 승인: 1건 승인 한도 (없으면 한도 없음)")
            q.add_argument("--self-approve", action="store_true", help="주문 승인: 자기가 쓴 요청도 승인할 수 있게")
    p = sub.add_parser("guide", help="투자 지침: 한도 종류와 한도 묶음을 만들고 계좌에 매핑 (R-107)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", parents=[by_account], help="지침마다 오늘 한도와 매핑된 계좌, 이 계좌의 지침")
    what.add_parser("kinds", help="한도 종류: 계산 방식, 위반 기준, 값을 넣은 지침")
    q = what.add_parser("kind-add", help="한도 종류를 만들어요 (계산 방식은 바꾸지 않아요)")
    q.add_argument("code", metavar="종류코드", help="영문 대문자로 시작하는 2~30자 (예 OWNERSHIP_RC)")
    q.add_argument("name", metavar="이름")
    q.add_argument("measure", metavar="계산방식", choices=["SYMBOL_WEIGHT", "TOTAL_STOCK", "DAILY_BUY", "ORDER_VALUE",
                                                       "OWNERSHIP", "PRICE_DEVIATION", "FLAGGED_BUY"])
    q.add_argument("--breach", metavar="위반기준", help="법규·거래소·내규의 선 (한도와 같은 단위). 없으면 두지 않음")
    q.add_argument("--basis", metavar="근거", help="위반 기준의 근거")
    q.add_argument("--desc", help="설명")
    q.add_argument("--order", type=int, metavar="순서", help="기본은 맨 뒤")
    q = what.add_parser("kind-set", help="한도 종류의 이름·위반 기준·근거·사용·순서·설명을 바꿔요")
    q.add_argument("code", metavar="종류코드")
    q.add_argument("--name", metavar="이름")
    q.add_argument("--breach", metavar="위반기준", help="none이면 위반 기준을 지워요")
    q.add_argument("--basis", metavar="근거")
    q.add_argument("--use", choices=["on", "off"], help="off면 지침에 넣은 값도 검증에서 빠져요")
    q.add_argument("--order", type=int, metavar="순서")
    q.add_argument("--desc", help="설명")
    q = what.add_parser("add", help="지침을 만들어요 (한도는 guide limit으로)")
    q.add_argument("guide_id", metavar="지침ID", help="G와 숫자 2자리 (예 G02, G00은 지침 없음 자리)")
    q.add_argument("name", metavar="이름")
    q.add_argument("--desc", help="설명")
    q = what.add_parser("limit", help="지침의 한도를 바꿔요. 고치지 않고 이력에 새 행으로")
    q.add_argument("guide_id", metavar="지침ID")
    q.add_argument("kind", metavar="종류코드", help="guide kinds의 종류 코드 (예 OWNERSHIP)")
    q.add_argument("value", metavar="한도", help="비율은 %%, 금액은 원, 주의 종목은 on. none이면 한도 없음."
                   " 위반 기준이 있으면 그 이하")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("assign", parents=[by_account], help="계좌를 지침에 매핑해요 (none이면 지침 없음)")
    q.add_argument("guide_id", metavar="지침ID", help="G01 같은 지침 ID, G00(또는 none)이면 지침 없음")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    p = sub.add_parser("price", help="평가가격 원장: 채권 평가가격을 넣고 판정해요 (R-149~R-151)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list", help="받은 평가가격")
    q.add_argument("isin", nargs="?", metavar="종목번호")
    q.add_argument("--date", metavar="YYYYMMDD", help="기준일 (비우면 전부)")
    q.add_argument("--hold", action="store_true", help="승인 대기만")
    q = what.add_parser("add", help="평가가격을 넣어요 (채권: 액면 10,000원당 원, 경과이자 포함)")
    q.add_argument("isin", metavar="종목번호")
    q.add_argument("price", metavar="가격")
    q.add_argument("--date", metavar="YYYYMMDD", help="기준일 (기본 오늘)")
    q.add_argument("--type", default="CLOSE", choices=["CLOSE", "QUOTE", "MODEL"], help="가격 유형 (기본 CLOSE 종가)")
    q.add_argument("--source", default="MANUAL", choices=["MANUAL", "FSC_KRX"], help="출처 (기본 MANUAL 손 입력)")
    q.add_argument("--note", default="", help="비고")
    for name, text in (("accept", "승인 대기 가격을 채택해요"), ("reject", "승인 대기 가격을 버려요")):
        q = what.add_parser(name, help=text)
        q.add_argument("price_id", type=int, metavar="가격번호")
        q.add_argument("reason", metavar="사유")
    q = what.add_parser("carry", help="그날 가격이 없을 때 직전 채택 가격을 그대로 써요 (전일 가격 이월)")
    q.add_argument("isin", metavar="종목번호")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--date", metavar="YYYYMMDD", help="기준일 (기본 오늘)")
    q = what.add_parser("load", help="CSV 파일의 가격을 받아요 (열: base_date, symbol, price, price_type, note)")
    q.add_argument("file", metavar="파일")
    p = sub.add_parser("bond", help="채권 종목: 발행 조건 등록과 현금흐름표·경과이자 조회 (R-134)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", help="등록된 채권 종목")
    q = what.add_parser("show", help="종목의 발행 조건과 현금흐름표")
    q.add_argument("isin", metavar="종목번호")
    q = what.add_parser("add", help="채권 종목을 등록해요 (국고채 이표채). 이미 있는 종목번호면 --reason과 함께 조건을 바로잡아요")
    q.add_argument("isin", metavar="종목번호", help="ISIN 12자리")
    q.add_argument("name", metavar="종목명")
    q.add_argument("--issue-date", required=True, metavar="YYYYMMDD", help="발행일")
    q.add_argument("--maturity", required=True, metavar="YYYYMMDD", help="만기일")
    q.add_argument("--coupon", required=True, metavar="표면이율", help="연 %% (예 3.25)")
    q.add_argument("--months", type=int, default=6, help="이자 지급 주기 개월 (기본 6)")
    q.add_argument("--source", default="손 입력", help="출처 (기본: 손 입력)")
    q.add_argument("--reason", default="", help="이미 등록된 종목의 조건을 바로잡는 사유")
    q = what.add_parser("accrued", help="액면과 결제일로 경과이자·체결금액을 계산해 봐요 (기록하지 않아요)")
    q.add_argument("isin", metavar="종목번호")
    q.add_argument("face", type=int, metavar="액면")
    q.add_argument("--date", metavar="YYYYMMDD", help="결제일 (기본 오늘)")
    q.add_argument("--price", help="가격 (액면 10,000원당 원). 주면 체결금액과 호가단위도 봐요")
    p = sub.add_parser("inst", help="기관 마스터: 증권사·은행·발행사·운용사·평가사와 우리 법인, 외부 적재 (R-113, R-114)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list", help="기관 목록 (오늘의 이름과 역할)")
    q.add_argument("--role", help="이 역할이 켜진 기관만 (예 ISSUER, BROKER)")
    q = what.add_parser("show", help="기관 하나의 이름·역할·식별자 이력과 연결된 종목·법인")
    q.add_argument("inst_id", metavar="기관ID")
    q = what.add_parser("add", help="기관을 등록해요. ID는 구분 글자 + 상세 분류 글자 + 순번 (예 FS00001 증권사, BC00001 제조업)")
    q.add_argument("inst_type", metavar="구분", help="FIN(F), BIZ(B), PUB(P), FOREIGN(X)")
    q.add_argument("inst_class", metavar="상세분류",
                   help="구분에 맞는 두 글자: FS 증권사, FB 은행, FA 자산운용사, FI 보험사, FC 여신금융, FE 기타 금융 / "
                        "B + KSIC 대분류 글자 (BC 제조업, BJ 정보통신업, BK 금융 및 보험업 ...), 모르면 BZ / "
                        "PX 거래소, PD 예탁·결제, PB 중앙은행, PG 정부·공공 / XF 외국 금융, XB 외국 일반기업")
    q.add_argument("name", metavar="기관명")
    q.add_argument("--role", required=True, help="첫 역할: ISSUER, ASSET_MANAGER, BROKER, BANK, VALUATION, RATING, COUNTERPARTY")
    q.add_argument("--id", dest="ids", action="append", default=[], metavar="종류=값",
                   help="식별자 (예 CRNO=1101110000000, DART=00126380). 여러 번 쓸 수 있어요")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("rename", help="기관명을 바꿔요. 고치지 않고 이력에 새 행으로")
    q.add_argument("inst_id", metavar="기관ID"), q.add_argument("name", metavar="기관명"), q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("role", help="역할을 켜거나 꺼요")
    q.add_argument("inst_id", metavar="기관ID"), q.add_argument("role", metavar="역할")
    q.add_argument("state", choices=["on", "off"]), q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("id", help="식별자를 넣거나 새 값으로 바꿔요 (CRNO, BZNO, DART, FSS, BANK_CODE, LEI, BROKER_CODE)")
    q.add_argument("inst_id", metavar="기관ID"), q.add_argument("scheme", metavar="종류"), q.add_argument("value", metavar="값")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("listing", help="상장 시장과 거래코드(종목코드, 예 005930)를 넣어요: 처음이면 상장, 상장돼 있으면"
                        " 시장 이전·코드 변경. 상장 폐지는 --off")
    q.add_argument("inst_id", metavar="기관ID")
    q.add_argument("market", metavar="상장시장", nargs="?", help="KOSPI, KOSDAQ, KONEX")
    q.add_argument("stock_code", metavar="거래코드", nargs="?")
    q.add_argument("--off", action="store_true", help="상장 폐지 (이력에 폐지 행으로)")
    q.add_argument("--reason", required=True, metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("industry", help="업종(한국표준산업분류 KSIC 코드·업종명)과 업태를 넣거나 바꿔요")
    q.add_argument("inst_id", metavar="기관ID"), q.add_argument("ksic_code", metavar="업종코드", help="예 26410")
    q.add_argument("industry_name", metavar="업종명", help="예 반도체 제조업")
    q.add_argument("--type", dest="business_type", metavar="업태", help="사업자등록증의 업태 (예 제조업)")
    q.add_argument("--reason", required=True, metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("logo", help="로고 그림(png, svg, jpg, webp, 512KB 이하)을 이 PC의 로고 폴더에 넣어요 (DB·저장소에는 안 들어가요)")
    q.add_argument("inst_id", metavar="기관ID"), q.add_argument("file", metavar="파일")
    q = what.add_parser("logos", help="등록 종목의 로고를 Logo.dev API에서 받아 이 PC의 로고 폴더에 넣어요 "
                                      "(비밀 키 MINISTP_LOGO_DEV_KEY, 성공한 조회만 크레딧 차감, DB는 읽기만)")
    q.add_argument("symbols", metavar="종목코드", nargs="*", help="이 종목만 (기본 등록 종목 모두)")
    q.add_argument("--refresh", action="store_true", help="Logo.dev에서 받아 둔 그림도 다시 물어봐요 (사람이 넣은 그림은 그대로)")
    q.add_argument("--dry-run", action="store_true", help="받지 않고 대상과 찾을 값만 보여요 (키 필요 없음)")
    q.add_argument("--master", action="store_true",
                   help="종목정보(종목 마스터)의 상장 회사 전부와 ETF 브랜드(운용사)까지 (거래 많은 순, 한 번에 --limit곳)")
    q.add_argument("--limit", type=int, metavar="N", help="이번에 Logo.dev에 물어볼 최대 곳 수 (--master 기본 240, 무료 크레딧 $5에 맞춤)")
    q.add_argument("--domain", action="append", metavar="기관ID=도메인",
                   help="이 회사는 이 홈페이지 도메인으로 찾아요 (예 FA00002=miraeasset.com, 로고 폴더에 기억, 여러 번 가능)")
    q = what.add_parser("issuer", help="등록 종목을 발행사(ETF는 운용사) 기관에 연결해요")
    q.add_argument("symbol", metavar="종목코드"), q.add_argument("inst_id", metavar="기관ID"), q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("fetch", help="DART 고유번호 파일 또는 금융위 금융회사기본정보를 받아 날짜별 폴더에 그대로 보관 (DB 안 씀)")
    q.add_argument("source", choices=["dart", "fsc"])
    q = what.add_parser("stage", help="받아 둔 파일과 DB의 차이를 적재로 저장 (아직 넣지 않음)")
    q.add_argument("source", choices=["dart", "fsc"])
    q.add_argument("--date", type=dt.date.fromisoformat, help="받아 둔 날 (기본 마지막 날)")
    what.add_parser("loads", help="외부 적재 목록과 상태")
    q = what.add_parser("apply", help="저장한 차이를 한 트랜잭션으로 넣어요 (못 맞춘 줄은 빼고)")
    q.add_argument("load_id", type=int, metavar="적재번호")
    q = what.add_parser("discard", help="저장한 차이를 넣지 않고 끝내요")
    q.add_argument("load_id", type=int, metavar="적재번호"), q.add_argument("reason", metavar="사유")
    p = sub.add_parser("book", help="배분 장부 목록·등록: 법인 × 보유 목적(FVPL·FVOCI) × 자금 출처 (R-120)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list")
    q.add_argument("--account", help="이 계좌의 장부만 (기본: 모든 계좌)")
    what.add_parser("cash", parents=[by_account],
                    help="장부별 예치금: 그 장부로 기록한 입출금·대체·조정, 결제, 배당 (합계 + 장부 미지정 = 계좌 예치금)")
    q = what.add_parser("cash-move", parents=[by_account],
                        help="장부 간 자금 대체 요청: 한 장부의 예치금을 같은 계좌의 다른 장부로 (증권사에서는 움직이지 않아요)."
                             " 요청한 사람이 아닌 승인 권한자가 승인해야 기록돼요")
    q.add_argument("amount", type=int, metavar="금액")
    q.add_argument("--from", dest="from_book", required=True, metavar="장부", help="보내는 장부")
    q.add_argument("--to", dest="to_book", required=True, metavar="장부", help="받는 장부")
    q.add_argument("--memo", required=True, metavar="메모", help="왜 옮기는지")
    q.add_argument("--date", type=dt.date.fromisoformat, help="대체일 (기본: 오늘)")
    what.add_parser("cash-moves", parents=[by_account], help="장부 간 자금 대체 요청과 결정 (승인을 기다리는 것이 먼저)")
    for name, said in (("cash-move-approve", "장부 간 자금 대체 승인 (요청한 사람이 아닌 승인 권한자, 승인하면 원장에 기록)"),
                       ("cash-move-reject", "장부 간 자금 대체 반려 (사유 필수)")):
        q = what.add_parser(name, parents=[by_account], help=said)
        q.add_argument("move_date", metavar="대체일", type=dt.date.fromisoformat)
        q.add_argument("move_no", metavar="대체요청번호", help="M0001 또는 1")
        q.add_argument("--reason", required=name == "cash-move-reject", metavar="사유")
    q = what.add_parser("add", parents=[by_account])
    q.add_argument("purpose", choices=["FVPL", "FVOCI", "fvpl", "fvoci"], metavar="보유목적",
                   help="FVPL 또는 FVOCI. 정한 뒤에는 바꾸지 못해요 (FVOCI 최초 지정은 취소 불가)")
    q.add_argument("name", metavar="장부명")
    q.add_argument("--source", default="GENERAL", metavar="코드", help="자금 출처·사업부 코드 (기본 GENERAL, 예: DIV_NEW)")
    q.add_argument("--id", dest="book_id", metavar="장부ID", help="B와 숫자 4자리 (기본: 다음 번호)")
    q.add_argument("--from", dest="opened_on", type=dt.date.fromisoformat, help="개설일 (기본 오늘)")
    q = what.add_parser("create", help="법인 아래 장부를 만들어요(계좌에는 아직 매핑 안 됨, book map으로 붙여요, R-125)")
    q.add_argument("company_id", metavar="법인ID")
    q.add_argument("purpose", choices=["FVPL", "FVOCI", "fvpl", "fvoci"], metavar="보유목적")
    q.add_argument("name", metavar="장부명")
    q.add_argument("--source", default="GENERAL", metavar="코드", help="자금 출처·사업부 코드 (기본 GENERAL)")
    q.add_argument("--id", dest="book_id", metavar="장부ID", help="B와 숫자 4자리 (기본: 다음 번호)")
    q.add_argument("--from", dest="opened_on", type=dt.date.fromisoformat, help="개설일 (기본 오늘)")
    for name, said in (("map", "장부를 같은 법인 계좌에 매핑 (한 번에 계좌 하나, 기본 장부 아닌 장부는 배분 여부 Y 계좌에만)"),
                       ("unmap", "장부를 계좌에서 빼요 (그 계좌에 배분·정정 기록이 없고 사용 중인 비율표에 없을 때만)")):
        q = what.add_parser(name, parents=[by_account], help=said)
        q.add_argument("book_id", metavar="장부ID")
        q.add_argument("--reason", metavar="사유")
    what.add_parser("ratios", parents=[by_account], help="계좌의 배분 비율표 (장부별 %%, 사용 여부, 계좌 기본)")
    q = what.add_parser("ratio-add", parents=[by_account],
                        help="배분 비율표 등록: 장부를 정하지 않은 매수 줄을 이 비율로 나눠요 (합계 100%%)")
    q.add_argument("name", metavar="비율표명")
    q.add_argument("spec", metavar="장부ID=비율,...", help="예: B0001=60/B0003=40 (%%, 소수 둘째 자리까지)")
    q.add_argument("--default", action="store_true", help="만들면서 계좌 기본 비율표로")
    q = what.add_parser("ratio-default", parents=[by_account],
                        help="계좌 기본 비율표 지정. none이면 기본 없앰 (장부를 정하지 않은 매수 줄은 기본 장부)")
    q.add_argument("ratio_id", metavar="비율표ID|none")
    q = what.add_parser("ratio-stop", parents=[by_account], help="비율표 사용 중지 (이미 나눈 요청 줄의 근거로는 남아요)")
    q.add_argument("ratio_id", metavar="비율표ID")
    what.add_parser("unassigned", parents=[by_account],
                    help="장부를 정하지 않은 미배분 체결 (결재 요청 없이 나간 주문, 그날 마감 전에 규칙대로 확정해요)")
    q = what.add_parser("assign", parents=[by_account],
                        help="미배분 체결을 규칙대로 확정(장부는 고르지 않음, 체결 뒤 FVOCI 금지): 승인 권한자가 사유와 함께, 마감 전에")
    q.add_argument("exec_id", metavar="체결ID")
    q.add_argument("--reason", required=True, metavar="사유")
    what.add_parser("fixes", parents=[by_account], help="배분 정정 요청과 결정 (승인을 기다리는 것이 먼저)")
    q = what.add_parser("fix", parents=[by_account],
                        help="배분 정정 요청: 체결의 장부 몫을 다른 장부로 옮겨요. 마감 전에만, FVOCI 장부로는 못 옮겨요")
    q.add_argument("exec_id", metavar="체결ID")
    q.add_argument("from_book", metavar="빼는장부")
    q.add_argument("to_book", metavar="받는장부")
    q.add_argument("qty", metavar="수량", type=int)
    q.add_argument("--reason", required=True, metavar="사유")
    for name, said in (("fix-approve", "배분 정정 승인 (요청한 사람이 아닌 승인 권한자)"), ("fix-reject", "배분 정정 반려 (사유 필수)")):
        q = what.add_parser(name, parents=[by_account], help=said)
        q.add_argument("fix_date", metavar="요청일", type=dt.date.fromisoformat)
        q.add_argument("fix_no", metavar="정정번호", help="F0001 또는 1")
        q.add_argument("--reason", required=name == "fix-reject", metavar="사유")
    what.add_parser("budgets", parents=[by_account], help="장부 예산: 장부마다 매핑된 지침과 투자 합계·하루 매수 사용")
    q = what.add_parser("guide", parents=[by_account],
                        help="장부에 투자 지침 매핑(장부 예산: 투자 합계·하루 매수 한도를 장부별로). none이면 장부 한도 없음")
    q.add_argument("book_id", metavar="장부ID")
    q.add_argument("guide_id", metavar="지침ID|none")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, metavar="YYYY-MM-DD",
                   help="적용 시작일 (기본 오늘)")
    q.add_argument("--reason", required=True, metavar="사유")
    p = sub.add_parser("alloc", help="목표 자산배분: 종목 자산군, 지침별 목표, 현황, 리밸런싱 주문안 (R-122)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("classes", help="자산군·상세분류 코드와 자산군을 정한 종목")
    q = what.add_parser("set", help="종목의 자산군을 정해요 (적용 시작일이 있는 새 행)")
    q.add_argument("symbol", metavar="종목코드")
    q.add_argument("class_code", metavar="자산군", help="예 KR_EQ, GL_EQ, BOND, ALT, CASH, KR_DRV (alloc classes)")
    q.add_argument("subclass", nargs="?", metavar="상세분류", help="예 BOND_KTB (자산군 코드로 시작)")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("target", help="지침의 목표 자산배분을 한 벌로 정해요 (목표 합계 100%%)")
    q.add_argument("guide_id", metavar="지침ID")
    q.add_argument("spec", metavar="자산군=목표:하한:상한:넘는매수:대표종목,...",
                   help="예: KR_EQ=40:35:45:WARN:069500,BOND=25:20:30::114260,CASH=10:5:15 (넘는 매수 NONE·WARN·BLOCK)")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("targets", help="지침의 오늘 목표와 변경 이력")
    q.add_argument("guide_id", metavar="지침ID")
    q = what.add_parser("symbols", help="자산군 하나의 종목 목표(자산군 안 %%, 합계 100)를 정해요. 비우면 대표 종목으로 돌아가요 (R-152)")
    q.add_argument("guide_id", metavar="지침ID")
    q.add_argument("class_code", metavar="자산군")
    q.add_argument("weights", nargs="?", default="", metavar="종목=비중,...", help="예: 005930=50,000660=30,035420=20")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q.add_argument("--reason", required=True, metavar="사유")
    what.add_parser("status", parents=[by_account], help="계좌의 자산군 비중 대 목표 (보유 평가 + 결제 후 예수금)")
    q = what.add_parser("rebalance", parents=[by_account],
                        help="범위 밖 자산군의 목표까지 금액을 대표 종목 주문안으로. --request면 결재 요청(바스켓)으로 올려요")
    q.add_argument("--all", action="store_true", help="범위 안 자산군도 목표로 맞춰요")
    q.add_argument("--request", action="store_true", help="주문안을 결재 요청(바스켓) 한 건으로 올려요")
    p = sub.add_parser("rebalance", help="정기 리밸런싱: 계좌의 주기·대상, 다음 기준일, 실행 이력, 지금 실행 (R-152)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("schedule", parents=[by_account], help="계좌의 정기 리밸런싱 일정을 정해요 (적용 시작일이 있는 새 행)")
    q.add_argument("frequency", metavar="주기", help="월말·분기말·반기말·연말·끔 (MONTH_END, QUARTER_END, HALF_END, YEAR_END, OFF)"
                   " 또는 매월 N일 (MONTH_DAY:15)")
    q.add_argument("--scope", default="OUT_OF_RANGE", help="범위 밖만(OUT_OF_RANGE, 기본) 또는 전부(ALL)")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q.add_argument("--reason", required=True, metavar="사유")
    what.add_parser("show", parents=[by_account], help="계좌의 일정, 다음 기준일, 최근 실행")
    q = what.add_parser("run", parents=[by_account], help="지금 리밸런싱: 주문안을 계산해 결재 요청(바스켓)까지 올리고 실행을 남겨요")
    q.add_argument("--scope", help="범위 밖만(OUT_OF_RANGE) 또는 전부(ALL). 비우면 일정의 대상, 일정이 없으면 범위 밖만")
    p = sub.add_parser("strategy", help="전략 운용: 전략·버전(원문·명세)·승인, 오늘 신호와 결재 요청 (R-128)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", parents=[by_account], help="계좌의 전략과 버전 상태")
    q = what.add_parser("add", parents=[by_account], help="계좌에 전략을 만들어요 (전략 ID는 T + 순번, 버전은 save로)")
    q.add_argument("name", metavar="전략명")
    q = what.add_parser("save", help="원문과 명세를 새 버전으로 쌓아요 (명세를 검증하고 해시를 남겨요)")
    q.add_argument("strategy_id", metavar="전략ID")
    q.add_argument("--source", required=True, metavar="원문", help="운용역 문장. @파일이면 그 파일(UTF-8)에서 읽어요")
    q.add_argument("--spec", required=True, metavar="명세",
                   help="YAML·JSON 글자 또는 @파일. 예: \"{kind: MAX_WEIGHT, symbol: '005930', cap: GUIDE, buffer_pp: 0.5}\","
                        " \"{kind: TARGET_WEIGHTS, weights: '005930=20/069500=30', band_pp: 2}\"")
    q.add_argument("--note", default="", metavar="바뀐 점")
    q = what.add_parser("show", help="전략의 버전, 규칙 표, 승인 이력, 전략 주문")
    q.add_argument("strategy_id", metavar="전략ID")
    q.add_argument("--version", type=int, metavar="버전", help="규칙 표를 볼 버전 (기본 가장 새 버전)")
    for name, text in (("request", "가장 새 버전을 승인권자에게 올려요 (처음 또는 중지 뒤)"),
                       ("approve", "승인 요청한 버전을 승인해요 (그 버전을 쓴 사람은 못 해요)"),
                       ("reject", "승인 요청한 버전을 반려해요 (사유 필수)"),
                       ("stop", "운용 중인 버전을 멈춰요 (사유 필수, 다시 승인 요청할 수 있어요)")):
        q = what.add_parser(name, help=text)
        q.add_argument("strategy_id", metavar="전략ID")
        q.add_argument("--version", type=int, metavar="버전", help="맞는지 확인할 버전 (기본: 처리할 수 있는 버전)")
        q.add_argument("--reason", required=name in ("reject", "stop"), default="", metavar="사유")
    q = what.add_parser("signal", parents=[by_account],
                        help="운용 중인 전략의 오늘 신호 (계산만). --request 전략ID면 결재 요청(바스켓, 다음 영업일 시가)으로")
    q.add_argument("--request", metavar="전략ID")
    q = what.add_parser("lab", help="전략 실험: 버전의 명세를 원장 종가로 돌려 보고 결과를 남겨요 (R-131, 실험 ID L + 순번)")
    q.add_argument("strategy_id", metavar="전략ID")
    q.add_argument("--from", dest="date_from", required=True, type=dt.date.fromisoformat, metavar="시작일")
    q.add_argument("--to", dest="date_to", required=True, type=dt.date.fromisoformat, metavar="끝일")
    q.add_argument("--capital", type=int, default=100_000_000, metavar="원", help="시작 금액 (기본 1억)")
    q.add_argument("--cost-bps", type=float, default=10, metavar="bp", help="매매 금액에 매기는 거래 비용 (기본 10bp)")
    q.add_argument("--version", type=int, metavar="버전", help="돌릴 버전 (기본 가장 새 버전)")
    p = sub.add_parser("ai", help="AI 지원: 작업 맡기기·작업자·통제·모델·한도 (R-129, R-130). LLM은 매매 루프 밖")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("worker", help="AI 작업자: 대기 작업을 하나씩 Claude에게 보내고 결과를 남겨요 (Ctrl+C로 멈춤)")
    q.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)로")
    q.add_argument("--once", action="store_true", help="지금 쌓인 작업만 처리하고 끝내기")
    q.add_argument("--replay", metavar="파일", help="녹화한 답(JSON)으로 처리 (밖으로 보내지 않아요, 시험용)")
    q.add_argument("--poll", type=float, default=5.0, metavar="초", help="대기 작업을 보는 간격 (기본 5초)")
    q = what.add_parser("try", parents=[by_account],
                        help="전략 문장을 바로 번역해 봐요 (R-166): 맡기고 작업자를 한 번 돌려 결과(초안 규칙·질문·블록 대기)를 보여 줘요")
    q.add_argument("text", nargs="?", metavar="문장", help="운용역 문장. @파일이면 그 파일(UTF-8)에서 읽어요")
    q.add_argument("--name", metavar="전략명", help="새 전략을 만들어 번역해요 (전략 ID는 T + 순번)")
    q.add_argument("--strategy", metavar="전략ID", help="이미 있는 전략에 번역해요")
    q.add_argument("--answer", metavar="작업", help="AI가 되물은 작업(J0001 또는 20261120-J0001)에 문장 자리의 답을 달아 이어서 번역해요")
    q.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)로")
    q.add_argument("--replay", metavar="파일", help="녹화한 답(JSON)으로 (밖으로 보내지 않아요). 예시 3개는 "
                                                   "scripts/ai/strategy_examples.json")
    q = what.add_parser("submit", parents=[by_account], help="AI에게 일을 맡겨요 (처리는 작업자가 따로)")
    q.add_argument("kind", choices=["TRANSLATE", "ASK", "CHECK", "ACTION"], type=str.upper, metavar="종류",
                   help="TRANSLATE 전략 번역 / ASK 질문(사실·의견) / CHECK 회귀 시험(문장 자리에 모델 ID)"
                        " / ACTION 실행 요청(일회성 주문안, 결재 요청은 사람이 STP-1210에서)")
    q.add_argument("text", metavar="문장", help="원문·질문. @파일이면 그 파일(UTF-8)에서 읽어요")
    q.add_argument("--strategy", metavar="전략ID", help="전략 번역은 전략 ID가 있어야 해요")
    q = what.add_parser("answer", help="AI가 되물은 작업에 답을 달아 이어서 맡겨요")
    q.add_argument("job", metavar="작업", help="J0001(오늘) 또는 20261120-J0001")
    q.add_argument("text", metavar="답")
    for name, text in (("cancel", "대기 중인 작업을 거둬요"), ("show", "작업의 요청·결과·호출 기록")):
        q = what.add_parser(name, help=text)
        q.add_argument("job", metavar="작업", help="J0001(오늘) 또는 20261120-J0001")
    q = what.add_parser("review", help="끝난 질문·실행 요청을 채택·보류·기각해요 (주문은 사람이 따로)")
    q.add_argument("job", metavar="작업")
    q.add_argument("verdict", choices=["ADOPT", "HOLD", "DISMISS"], type=str.upper, metavar="판단")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("jobs", help="작업 목록 (기본 오늘)")
    q.add_argument("--date", type=dt.date.fromisoformat, metavar="요청일")
    q = what.add_parser("calls", help="호출 기록: 모델·토큰·비용·결과 (기본 오늘)")
    q.add_argument("--date", type=dt.date.fromisoformat, metavar="요청일")
    what.add_parser("status", help="킬 스위치·법인 설정·모델·한도·작업자·키 상태 (키 값은 보지 않아요)")
    onoff = {"type": lambda v: {"on": True, "off": False}[v.lower()], "metavar": "on|off"}
    q = what.add_parser("setting", help="법인의 AI 사용·외부 반출·마스킹·위임 허용 (권한 관리)")
    q.add_argument("company_id", metavar="법인ID")
    q.add_argument("--ai", dest="ai_enabled", **onoff)
    q.add_argument("--external", dest="external_llm", **onoff, help="Claude API 등 밖으로 보내도 되는지")
    q.add_argument("--mask-accounts", **onoff)
    q.add_argument("--mask-names", **onoff)
    q.add_argument("--files", dest="attach_files", **onoff)
    q.add_argument("--mandates", dest="mandates_allowed", **onoff, help="자동 실행 위임 허용")
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("kill", help="킬 스위치: 모든 AI 호출과 위임 자동 실행을 멈추거나 다시 켬 (권한 관리)")
    q.add_argument("state", choices=["on", "off"])
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("source", help="소스 반출: 개발 해석이 시스템 소스·스펙을 외부 LLM에 보내도 되는지 (권한 관리, R-158)")
    q.add_argument("state", choices=["on", "off"])
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("model", help="작업 종류의 모델·노력 수준·출력 한도 (AI 운영)")
    q.add_argument("kind", type=str.upper, metavar="종류")
    q.add_argument("model", metavar="모델ID")
    q.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    q.add_argument("--max-tokens", type=int, default=16000)
    q.add_argument("--reason", required=True, metavar="사유")
    q = what.add_parser("limit", help="하루 호출 수·비용(원) 한도 (AI 운영). 둘 다 비우면 풀어요")
    q.add_argument("scope", type=str.upper, choices=["ALL", "COMPANY", "USER", "KIND"], metavar="범위")
    q.add_argument("key", nargs="?", default="", metavar="대상", help="법인 ID·사용자 ID·작업 종류 (전체는 비움)")
    q.add_argument("--calls", type=int, metavar="회")
    q.add_argument("--won", type=int, metavar="원")
    q.add_argument("--reason", required=True, metavar="사유")
    p = sub.add_parser("mandate", help="자동 실행 위임: 전략 버전 단위, 다른 승인권자, 한도·기간, 사후 확인 (R-132)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", parents=[by_account], help="계좌의 위임과 사후 확인 안 한 위임 주문")
    q = what.add_parser("request", help="운용 중인 전략 버전에 위임을 요청해요 (주문 작성 권한)")
    q.add_argument("strategy_id", metavar="전략ID")
    q.add_argument("--value", type=int, required=True, metavar="원", help="하루 금액 한도")
    q.add_argument("--orders", type=int, default=1, metavar="건", help="하루 주문 수 한도 (기본 1)")
    q.add_argument("--from", dest="valid_from", type=dt.date.fromisoformat, metavar="시작일", help="기본 오늘")
    q.add_argument("--to", dest="valid_to", type=dt.date.fromisoformat, required=True, metavar="끝일")
    q.add_argument("--note", default="", metavar="메모")
    for name, text in (("approve", "위임을 승인해요 (요청자·버전 작성자가 아닌 주문 승인권자)"),
                       ("reject", "위임을 반려해요 (사유 필수)"), ("revoke", "위임을 해제해요 (사유 필수)")):
        q = what.add_parser(name, help=text)
        q.add_argument("mandate_id", metavar="위임ID")
        q.add_argument("--reason", required=name != "approve", default="", metavar="사유")
    q = what.add_parser("confirm", help="위임으로 나간 주문을 사후 확인해요 (주문 승인 권한)")
    q.add_argument("request", metavar="요청", help="20261123-1 (주문일-요청 번호)")
    q.add_argument("--note", default="", metavar="메모")
    what.add_parser("run", parents=[by_account],
                    help="위임 중인 전략의 오늘 신호를 결재 요청하고 한도 안이면 위임 승인자 이름으로 승인 (장 마감 뒤)")
    p = sub.add_parser("block", help="블록 카탈로그와 블록 요청서: 명세에 없는 블록을 모아 우선순위로 (R-131)")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", help="카탈로그(쓰는 전략 수)와 요청서(기다리는 전략 수 순)")
    q = what.add_parser("show", help="요청서의 근거 문장과 처리 이력")
    q.add_argument("request_id", metavar="요청ID")
    q = what.add_parser("status", help="요청서 처리 상태 (AI 운영)")
    q.add_argument("request_id", metavar="요청ID")
    q.add_argument("status", type=str.upper, choices=["REVIEW", "NEED_DATA", "OUT_OF_SCOPE", "BUILDING", "DONE"],
                   metavar="상태")
    q.add_argument("--note", default="", metavar="메모")
    p = sub.add_parser("dev", help="개발 요청: 현업 요청 → IT 확인 → AI 해석 → 설계·개발 → 테스트 → 운영 배포 (R-158)."
                                   " AI는 해석까지만")
    what = p.add_subparsers(dest="what", required=True)
    no = {"metavar": "요청", "help": "DR-0007 (또는 7)"}
    q = what.add_parser("new", help="개발 요청을 올려요 (개발 요청 권한)")
    q.add_argument("title", metavar="제목")
    q.add_argument("--category", required=True, type=str.upper, choices=list(dev.CATEGORIES), metavar="구분",
                   help=" / ".join(f"{k} {v}" for k, v in dev.CATEGORIES.items()))
    q.add_argument("--body", required=True, metavar="내용", help="배경·근거, 요구 내용, 바라는 결과. @파일이면 그 파일(UTF-8)")
    q.add_argument("--related", default="", metavar="관련", help="계정·모형·화면·규칙 번호를 빈칸으로 (예 \"4030 JT-6001 STP-4500\")")
    q.add_argument("--due", type=dt.date.fromisoformat, metavar="희망 시행일")
    q = what.add_parser("edit", help="요청서를 고쳐요 (요청자, 접수 전이나 보완 요청 때). 보완 요청이면 다시 요청돼요")
    q.add_argument("request", **no)
    q.add_argument("title", metavar="제목")
    q.add_argument("--category", required=True, type=str.upper, choices=list(dev.CATEGORIES), metavar="구분")
    q.add_argument("--body", required=True, metavar="내용")
    q.add_argument("--related", default="", metavar="관련")
    q.add_argument("--due", type=dt.date.fromisoformat, metavar="희망 시행일")
    q = what.add_parser("accept", help="IT가 접수해요 (요청서가 잠겨요)")
    q.add_argument("request", **no)
    q.add_argument("--assignee", metavar="담당", help="개발 담당 권한이 있는 사람 (기본 나)")
    q.add_argument("--message", default="", metavar="의견")
    for name, text in (("return", "요청자에게 보완을 요청해요"), ("reject", "반려해요 (하지 않을 일)"),
                       ("cancel", "요청을 거둬요 (요청자는 접수 전·보완 요청 때, 그 뒤는 IT)"),
                       ("skip", "AI 해석을 건너뛰어요 (사유를 남겨요)"), ("fail", "테스트를 반려해요 (검수자)")):
        q = what.add_parser(name, help=text)
        q.add_argument("request", **no)
        q.add_argument("reason", metavar="사유")
    q = what.add_parser("ai", help="AI에게 해석을 맡겨요 (작업자가 지금 소스를 읽고 해석서를 써요. 코드는 고치지 않아요)")
    q.add_argument("request", **no)
    q.add_argument("--note", default="", metavar="덧붙일 말")
    q = what.add_parser("design", help="설계를 확정해요 (제도 도입·원장·회계 로직은 회의록 증적이 먼저)")
    q.add_argument("request", **no)
    q.add_argument("body", metavar="설계 요지", help="@파일이면 그 파일")
    q.add_argument("--interpretation", type=int, metavar="판", help="채택한 해석서 판 (기본 가장 새 판)")
    q.add_argument("--option", type=int, metavar="대안", help="채택한 대안 번호 (기본 추천 대안)")
    q = what.add_parser("develop", help="개발을 시작해요 (설계 확정 뒤, 테스트 반려 뒤)")
    q.add_argument("request", **no)
    q.add_argument("--pr", type=int, metavar="PR 번호")
    q.add_argument("--branch", default="", metavar="브랜치")
    q.add_argument("--message", default="", metavar="의견")
    q = what.add_parser("pr", help="개발 PR·브랜치·커밋을 더 남겨요 (단계는 그대로)")
    q.add_argument("request", **no)
    q.add_argument("--pr", type=int, metavar="PR 번호")
    q.add_argument("--branch", default="", metavar="브랜치")
    q.add_argument("--commit", default="", metavar="커밋")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("test-request", help="테스트를 요청해요 (검수자 기본 요청자, 개발한 사람은 안 돼요)")
    q.add_argument("request", **no)
    q.add_argument("--tester", metavar="검수자")
    q.add_argument("--message", default="", metavar="테스트할 것")
    for name, text in (("pass", "테스트를 통과시켜요 (검수자)"), ("approve", "배포를 승인해요 (개발하지 않은 배포 승인권자)"),
                       ("close", "배포를 확인하고 끝내요 (요청자나 IT)")):
        q = what.add_parser(name, help=text)
        q.add_argument("request", **no)
        q.add_argument("--message", default="", metavar="의견")
    q = what.add_parser("deploy", help="운영 배포를 남겨요: 이 폴더의 커밋, DB에 적용된 마이그레이션, 스펙·ERD 판, verify 결과"
                                       " (운영 PC에서 git pull·db-migrate 뒤에)")
    q.add_argument("request", **no)
    q.add_argument("--commit", default="", metavar="커밋", help="기본은 이 폴더의 git HEAD")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("evidence", help="증적을 남겨요: 회의록·의견·메일 원문·외부 링크·첨부 파일 (고치거나 지울 수 없어요)")
    q.add_argument("request", **no)
    q.add_argument("kind", type=str.upper, choices=list(dev.EVIDENCE), metavar="종류",
                   help=" / ".join(f"{k} {v}" for k, v in dev.EVIDENCE.items()))
    q.add_argument("--title", default="", metavar="제목")
    q.add_argument("--body", default="", metavar="내용", help="@파일이면 그 파일(UTF-8)")
    q.add_argument("--url", default="", metavar="링크")
    q.add_argument("--file", metavar="파일", help="FILE일 때 붙일 파일 (10MB까지, sha256으로 묶여요)")
    q = what.add_parser("list", help="개발 요청 목록 (끝나지 않은 요청과 기간 안의 요청)")
    q.add_argument("--from", dest="date_from", type=dt.date.fromisoformat, metavar="시작일", help="기본 오늘")
    q.add_argument("--to", dest="date_to", type=dt.date.fromisoformat, metavar="종료일", help="기본 오늘")
    q.add_argument("--mine", action="store_true", help="내 요청만")
    q = what.add_parser("show", help="요청서·단계 이력·가장 새 해석서·증적·개발 기록")
    q.add_argument("request", **no)
    q.add_argument("--save", metavar="파일", help="첨부 파일 증적 하나를 꺼내요: --save 경로 --evidence 번호")
    q.add_argument("--evidence", type=int, metavar="증적 번호")
    p = sub.add_parser("disclose", help="공시 보고 일정: 지분율 기준선(5%%·10%% 등)을 넘은 날과 보고 기한, DART 접수번호 (R-123)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list", help="보고 대기 사건 (--all이면 처리한 사건까지)")
    q.add_argument("--all", action="store_true")
    q.add_argument("--company", metavar="법인ID")
    what.add_parser("rules", help="공시 기준선과 보유 목적별 기한 (오늘 적용)")
    q = what.add_parser("rule-add", help="공시 기준선을 만들어요 (계산 방식은 바꾸지 않아요)")
    q.add_argument("code", metavar="기준선코드")
    q.add_argument("method", metavar="계산방식", choices=["CROSS_STEP", "CROSS_ANY", "CROSS_UP"])
    q.add_argument("name", metavar="이름")
    q.add_argument("threshold", metavar="기준선%")
    q.add_argument("--step", metavar="변동폭%p", help="CROSS_STEP만")
    q.add_argument("--basis", required=True, metavar="근거")
    q.add_argument("--due-kind", default="BUSINESS_DAYS", choices=["BUSINESS_DAYS", "CALENDAR_DAYS", "NEXT_MONTH_DAY"])
    q.add_argument("--due-n", type=int, default=5)
    q.add_argument("--use", choices=["on", "off"], default="on")
    q.add_argument("--reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("rule-set", help="기준선의 이름·기준선·변동폭·근거·사용을 바꿔요 (제도 시행일을 --from으로)")
    q.add_argument("code", metavar="기준선코드")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--name")
    q.add_argument("--threshold", metavar="기준선%")
    q.add_argument("--step", metavar="변동폭%p")
    q.add_argument("--basis", metavar="근거")
    q.add_argument("--use", choices=["on", "off"])
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat, help="적용 시작일 (기본 오늘)")
    q = what.add_parser("due", help="기준선·보유 목적의 보고 기한을 바꿔요")
    q.add_argument("code", metavar="기준선코드")
    q.add_argument("purpose", metavar="보유목적", choices=["ANY", "CONTROL", "GENERAL", "PASSIVE"])
    q.add_argument("kind", metavar="기한방식", choices=["BUSINESS_DAYS", "CALENDAR_DAYS", "NEXT_MONTH_DAY"])
    q.add_argument("n", metavar="N", type=int)
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat)
    q = what.add_parser("purpose", help="법인(또는 법인·종목)의 보유 목적")
    q.add_argument("company", metavar="법인ID")
    q.add_argument("purpose", metavar="보유목적", choices=["CONTROL", "GENERAL", "PASSIVE"])
    q.add_argument("reason", metavar="사유")
    q.add_argument("--symbol", metavar="종목코드", help="비우면 법인의 모든 종목")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat)
    q = what.add_parser("related", help="특별관계자(계열사·임원) 보유 수량. 0이면 그날부터 없음")
    q.add_argument("company", metavar="법인ID")
    q.add_argument("symbol", metavar="종목코드")
    q.add_argument("holder", metavar="관계자")
    q.add_argument("qty", metavar="수량")
    q.add_argument("reason", metavar="사유")
    q.add_argument("--from", dest="effective_from", type=dt.date.fromisoformat)
    q = what.add_parser("scan", help="체결일의 사건을 찾아요 (daily가 그날 자동으로 해요, 지난 날은 --from)")
    q.add_argument("--from", dest="date_from", type=dt.date.fromisoformat)
    q.add_argument("--to", dest="date_to", type=dt.date.fromisoformat)
    q.add_argument("--company", metavar="법인ID")
    q = what.add_parser("file", help="보고함: DART 접수번호(14자리)와 제출일")
    q.add_argument("event", metavar="사건번호", help="E00001")
    q.add_argument("dart_no", metavar="접수번호")
    q.add_argument("--filed-on", type=dt.date.fromisoformat, required=True)
    q.add_argument("--note")
    q = what.add_parser("skip", help="보고 불필요로 닫아요 (까닭)")
    q.add_argument("event", metavar="사건번호")
    q.add_argument("note", metavar="까닭")
    p = sub.add_parser("request", help="주문 결재: 요청 올리기·목록·승인·반려·취소. 승인된 요청은 run이 보내요 (R-100)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("add", parents=[by_account])
    q.add_argument("--line", action="append", required=True, metavar="종목:buy|sell:수량[:지정가]",
                   help="주문 한 줄. 여러 번 쓰면 여러 줄을 한꺼번에 묶음 검증해요")
    q.add_argument("--basket", action="store_true",
                   help="여러 줄을 요청 한 건(바스켓)으로. 없으면 줄마다 단건 요청 한 건 (승인·반려·취소는 요청 단위)")
    q.add_argument("--approve", action="store_true", help="셀프 승인까지 (셀프 승인 허용 권한이 있을 때)")
    q.add_argument("--alloc", action="append", metavar="장부ID=수량,...",
                   help="장부 배분 (R-120). --line마다 하나씩 같은 순서로, 예: B0001=60,B0003=40. "
                        "기본 장부로 둘 줄은 '-'. 없으면 모든 줄이 계좌 기본 장부 몫")
    q.add_argument("--ratio", metavar="비율표ID|NONE",
                   help="장부를 정하지 않은 매수 줄을 나눌 배분 비율표 (기본: 계좌 기본 비율표, NONE이면 안 씀)")
    q = what.add_parser("list", parents=[by_account])
    q.add_argument("--date", type=dt.date.fromisoformat, help="주문일 (기본: 오늘과 그 뒤)")
    for name in ("approve", "reject", "cancel"):
        q = what.add_parser(name, parents=[by_account])
        q.add_argument("ids", nargs="+", metavar="요청번호", help="3 또는 20261120-3 (주문일-요청 번호)")
        q.add_argument("--date", type=dt.date.fromisoformat, help="요청 번호만 줄 때의 주문일 (기본: 지금 요청이 나갈 주문일)")
        if name != "approve":
            q.add_argument("--reason", required=name == "reject", metavar="사유")
    p = sub.add_parser("code", help="공통코드: 코드와 코드명 보기, 코드명 바꾸기, 스키마·프로그램과 대조")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("list", help="코드 그룹 목록. 그룹ID를 주면 그 그룹의 코드")
    q.add_argument("group_id", nargs="?", metavar="그룹ID")
    q = what.add_parser("rename", help="코드명 바꾸기 (코드 자체는 바뀌지 않아요)")
    q.add_argument("group_id", metavar="그룹ID"), q.add_argument("code", metavar="코드")
    q.add_argument("name", metavar="코드명"), q.add_argument("--desc", metavar="설명")
    q = what.add_parser("group-add", help="운영자가 관리하는 코드 그룹 만들기")
    q.add_argument("group_id", metavar="그룹ID"), q.add_argument("name", metavar="그룹명")
    q.add_argument("--desc", default="", metavar="설명")
    q = what.add_parser("add", help="운영자가 관리하는 그룹에 코드 추가")
    q.add_argument("group_id", metavar="그룹ID"), q.add_argument("code", metavar="코드")
    q.add_argument("name", metavar="코드명"), q.add_argument("--desc", default="", metavar="설명")
    q = what.add_parser("use", help="코드 끄기·켜기 (지우지는 않아요)")
    q.add_argument("group_id", metavar="그룹ID"), q.add_argument("code", metavar="코드")
    q.add_argument("state", choices=["on", "off"])
    what.add_parser("check", help="공통코드가 스키마 제약, 프로그램, 저장된 값과 어긋나지 않는지 점검")
    p = sub.add_parser("dividend", help="현금배당(주식 배당금, ETF 분배금): 권리 등록·취소, 계좌별 인식과 입금 현황")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    q = what.add_parser("add", help="권리 등록. 인식과 입금은 그 뒤 각 계좌의 daily가 날짜에 맞춰 반영해요")
    q.add_argument("symbol", metavar="종목코드")
    q.add_argument("--record", required=True, type=dt.date.fromisoformat, metavar="배당기준일")
    q.add_argument("--pay", required=True, type=dt.date.fromisoformat, metavar="지급일")
    q.add_argument("--per-share", required=True, metavar="주당배당금", help="세전, 원")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("cancel", help="잘못 등록했거나 취소된 권리를 무효로 (지우지 않고 취소 행을 더해요)")
    q.add_argument("action_id", type=int, metavar="권리번호"), q.add_argument("reason", metavar="사유")
    q = what.add_parser("pay", parents=[by_account],
                        help="증권사가 실제로 준 금액으로 입금 기록 (예상과 다르거나, 원장 시작 전 보유분의 배당일 때)")
    q.add_argument("action_id", type=int, metavar="권리번호")
    q.add_argument("--gross", type=int, metavar="세전금액"), q.add_argument("--tax", type=int, metavar="세금")
    q.add_argument("--date", type=dt.date.fromisoformat, help="기록할 날짜 (기본: 오늘)")
    p = sub.add_parser("share-change", help="수량이 바뀌는 권리(액면분할·병합, 무상증자·주식배당): 권리 등록·취소, 계좌별 반영 현황")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list")
    q = what.add_parser("split", help="액면분할·병합 등록. 효력일의 첫 주문·체결 전에(늦어도 그날 daily가) 보유 수량에 반영해요")
    q.add_argument("symbol", metavar="종목코드")
    q.add_argument("--date", required=True, type=dt.date.fromisoformat, metavar="효력일", help="새 수량으로 거래되는 첫날 (변경상장일)")
    q.add_argument("--from", required=True, dest="shares_from", metavar="기존주식수", help="예: 1 (1주가 5주로), 10 (10주가 1주로)")
    q.add_argument("--to", required=True, dest="shares_to", metavar="새주식수")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("bonus", help="무상증자·주식배당 등록. 기준일에 결제된 보유에 비례한 신주를 상장일에 보유 수량에 더해요")
    q.add_argument("symbol", metavar="종목코드")
    q.add_argument("--record", required=True, type=dt.date.fromisoformat, metavar="기준일", help="신주배정기준일")
    q.add_argument("--listing", required=True, type=dt.date.fromisoformat, metavar="신주상장일")
    q.add_argument("--per-share", required=True, metavar="주당신주수", help="1주당 받는 신주 수. 예: 0.2")
    q.add_argument("--per", default="1", metavar="기존주식수", help="--per-share를 기존 몇 주당으로 셀지 (기본 1)")
    q.add_argument("--note", default="", metavar="메모")
    q = what.add_parser("cancel", help="잘못 등록했거나 취소된 권리를 무효로 (어느 계좌에도 반영되기 전에만)")
    q.add_argument("action_id", type=int, metavar="권리번호"), q.add_argument("reason", metavar="사유")
    p = sub.add_parser("cash", help="입출금·대체: 증권사에서 넣거나 뺀 돈, 내 계좌끼리 옮긴 돈을 원장에 기록")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", parents=[by_account], help="입출금·대체 내역과 출금가능금액")
    for name, text in (("deposit", "입금 기록"), ("withdraw", "출금 기록 (출금가능금액 안에서)"),
                       ("transfer", "같은 고객의 다른 계좌로 대체 (--account가 보내는 계좌)")):
        q = what.add_parser(name, parents=[by_account], help=text)
        q.add_argument("amount", type=int, metavar="금액")
        if name == "transfer":
            q.add_argument("--to", required=True, metavar="받는계좌")
            q.add_argument("--from-book", metavar="장부", help="보내는 계좌의 어느 장부 돈인지 (기본: 기본 장부)")
            q.add_argument("--to-book", metavar="장부", help="받는 계좌의 어느 장부로 들어가는지 (기본: 기본 장부)")
        else:
            q.add_argument("--book", metavar="장부", help="어느 장부의 돈인지 (기본: 계좌의 기본 장부, book cash로 장부별 예치금)")
        q.add_argument("--date", type=dt.date.fromisoformat, help="돈이 실제로 움직인 날짜 (기본: 오늘)")
        q.add_argument("--memo", default="", metavar="메모")
    p = sub.add_parser("adjust", help="수동 조정: 예탁금 이용료, 증권사와의 수수료·세금·배당 차이를 사유와 함께 기록")
    what = p.add_subparsers(dest="what", required=True)
    what.add_parser("list", parents=[by_account], help="이 계좌의 조정 내역")
    q = what.add_parser("add", parents=[by_account], help="조정 기록. 사유가 상대 계정을 정해요")
    q.add_argument("reason", metavar="사유", type=str.upper, choices=adjustments.REASONS)
    q.add_argument("amount", type=int, metavar="금액", help="세전. 예수금이 늘면 +, 줄면 -")
    q.add_argument("--tax", type=int, default=0, metavar="세금", help="INTEREST에서 뗀 세금")
    q.add_argument("--memo", required=True, metavar="메모", help="왜 조정하는지")
    q.add_argument("--break", dest="result_id", type=int, metavar="불일치행", help="이 조정으로 정리하는 대사 불일치 행")
    q.add_argument("--confirm", action="store_true",
                   help=f"차이 사유로 {adjustments.CONFIRM_ABOVE:,}원을 넘는 금액일 때: 증권사 거래내역과 같은 금액임을 확인했다는 뜻")
    q.add_argument("--date", type=dt.date.fromisoformat, help="기록할 날짜 (기본: 오늘)")
    q.add_argument("--book", metavar="장부", help="어느 장부의 조정인지 (기본: 계좌의 기본 장부. 취소는 그 조정의 장부를 따라가요)")
    q = what.add_parser("cancel", parents=[by_account], help="조정을 반대 전표로 되돌림 (지우지 않아요)")
    q.add_argument("adjustment_id", type=int, metavar="조정번호"), q.add_argument("reason", metavar="사유")
    q.add_argument("--date", type=dt.date.fromisoformat, help="기록할 날짜 (기본: 오늘)")
    p = sub.add_parser("resolve")
    p.add_argument("result_id", type=int), p.add_argument("cause", choices=[c.value for c in Cause])
    p.add_argument("note")
    p = sub.add_parser("cost-fix", parents=[by_account], help="장부금액 정정(R-32 v2): 옛 매도원가 규칙으로 남은 끝전 차이를 보기, --apply면 정정 전표로 기록")
    p.add_argument("--apply", action="store_true", help="보기만 하지 않고 정정 이벤트를 원장에 추가")
    p.add_argument("--note", default="", help="정정 사유 (--apply에 필수)")
    p = sub.add_parser("sample-db")
    p.add_argument("--days", type=int, default=40, help="시뮬레이션할 영업일 수")
    p.add_argument("--accounts", type=int, default=3, choices=[1, 2, 3], help="계좌 수 (기본 3: 고객 2명, 계좌 3개)")
    p = sub.add_parser("audit", help="감사 로그 보기: 처리·거부·실패한 요청을 최근 것부터 (읽기 전용)")
    p.add_argument("--limit", type=int, default=30, metavar="N", help="보여줄 줄 수 (기본 30)")
    p.add_argument("--account", metavar="계좌ID"), p.add_argument("--action", choices=sorted(audit.ACTIONS))
    p.add_argument("--outcome", choices=sorted(audit.OUTCOMES))
    p = sub.add_parser("db-migrate", help="기존 DB를 다음 ERD 버전으로 (기본은 상태와 계획만 보여줘요)")
    how = p.add_mutually_exclusive_group()
    how.add_argument("--dry-run", action="store_true", help="적용해 보고 전부 되돌려요 (리허설)")
    how.add_argument("--apply", action="store_true", help="실제로 적용해요. 리허설이 통과하면 pg_dump 백업을 뜬 뒤에 적용해요")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)에 실행 (백업하지 않아요)")
    p.add_argument("--backup-dir", default="backup", metavar="폴더", help="--apply 전 백업을 둘 폴더 (기본 backup, 실제 데이터가 들어 있어요)")
    p.add_argument("--no-backup", action="store_true", help="--apply 전 백업을 건너뛰어요 (이미 따로 백업했을 때만)")
    p.add_argument("--pg-bin", help=r"pg_dump가 있는 폴더 (예: C:\Program Files\PostgreSQL\18\bin)")
    p = sub.add_parser("db-role", help="앱 전용 DB 계정을 만들고 권한을 맞춰요 (조회·추가만, 트리거를 끌 수 없는 계정). postgres 계정으로 실행")
    p.add_argument("--name", default="ministp_app", help="계정 이름 (기본 ministp_app)")
    p.add_argument("--new-password", action="store_true", help="이미 있는 계정의 비밀번호를 바꿔요")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)에 실행")
    p = sub.add_parser("db-rehearse", help="운영 적용 리허설: 운영 DB를 복사본으로 떠서 복사본에만 마이그레이션을 적용해 보고 보고서를 남겨요. 운영 DB는 읽기만 해요")
    p.add_argument("--target", default="ministp_rehearsal", help="복사본 DB 이름 ('rehearsal'이 들어가야 해요)")
    p.add_argument("--out", default="rehearsal", help="덤프와 보고서를 둘 폴더 (실제 데이터가 들어 있어요)")
    p.add_argument("--replace", action="store_true", help="복사본 DB가 이미 있으면 지우고 다시 만들기")
    p.add_argument("--pg-bin", help=r"pg_dump·pg_restore가 있는 폴더 (예: C:\Program Files\PostgreSQL\18\bin)")
    p.add_argument("--then", action="append", metavar="명령", help='적용 뒤 복사본에 이어서 돌릴 명령. 여러 번 줄 수 있어요 (예: --then "status")')
    p = sub.add_parser("verify", help="원장 무결성 점검: 저장된 행이 이벤트를 다시 계산한 결과와 같은지 (읽기 전용)")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)를 점검")
    p = sub.add_parser("master", help="시장 전체 종목정보: KIS 마스터 파일 받기(fetch), 점검(check), DB 이력에 넣기(load)")
    p.add_argument("action", choices=["fetch", "check", "load"])
    p.add_argument("--date", type=dt.date.fromisoformat,
                   help="check: 점검할 날 (기본은 가장 최근에 받은 날). load: 그날만 (기본은 아직 넣지 않은 날 모두, 날짜 순)")
    p.add_argument("--csv", action="store_true", help="엑셀로 열 수 있게 받은 폴더에 master.csv도 만들기")
    p.add_argument("--no-db", action="store_true", help="check: 등록 종목·기준가 대조 없이 파일만 점검")
    p = sub.add_parser("erp", parents=[by_account],
                       help="분개를 ERP 일반전표 업로드 파일(CSV)과 통제 파일로 내보내기. 계좌 하나씩(--account), "
                            "낸 전표는 전송 이력에 남고 다시 내지 않아요 (R-96, R-104)")
    p.add_argument("action", choices=["export", "history", "void", "recon", "mapping"],
                   help="export: 파일 만들기, history: 전송 이력, void: ERP가 받지 않은 파일을 무효로, "
                        "recon: ERP 계정별 금액 파일과 MiniSTP·증권사를 맞춰 보기 (R-106), "
                        "mapping check: 법인 계정 매핑 표의 빈 줄 점검 (R-109)")
    p.add_argument("--file", help="recon: ERP에서 받은 계정별 금액 CSV (계정코드, 잔액 또는 차변·대변)")
    p.add_argument("--as-of", type=dt.date.fromisoformat, help="recon: 기준일 (기본: 오늘)")
    p.add_argument("export_id", nargs="?", help="void: 무효로 할 내보내기 번호 (history의 ERP-번호). mapping: check")
    p.add_argument("--company", help="mapping check: 법인 ID (예: C0002)")
    p.add_argument("--reason", help="void: 무효 사유")
    p.add_argument("--new-only", action="store_true", help="export: 이미 내보낸 전표는 빼고 새 전표만")
    p.add_argument("--preview", action="store_true", help="export: 합계와 겹치는 전표만 보기 (파일·이력 없음)")
    p.add_argument("--limit", type=int, default=20, help="history: 보여 줄 건수")
    p.add_argument("--all-accounts", action="store_true", help="모든 계좌를 한 파일로 (줄마다 계좌 열로 나눠요)")
    p.add_argument("--from", dest="date_from", type=dt.date.fromisoformat, help="시작일 (기본은 오늘). recon: 기간 시작일 (기본은 그해 1월 1일)")
    p.add_argument("--to", dest="date_to", type=dt.date.fromisoformat, help="종료일 (기본은 시작일)")
    p.add_argument("--by", choices=["entry", "day"], default="entry", help="entry: 분개 1건 = 전표 1건, day: 하루 합계 (일 마감한 날만)")
    p.add_argument("--mapping", help="회사 계정코드 매핑 YAML (없으면 MiniSTP 계정 그대로). 예시: docs/erp/mapping.example.yaml")
    p.add_argument("--out", help="저장할 CSV 경로 (기본 erp-export/전표_날짜_건별.csv)")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)에서 내보내기")
    p = sub.add_parser("basket", help="바스켓 주문 시뮬레이션: 배분 비율로 총 주문금액을 종목별 수량으로 나눠요. DB에 쓰지 않고 주문도 안 내요 (R-97)")
    p.add_argument("action", choices=["simulate"])
    p.add_argument("file", nargs="?", help="바스켓 CSV (종목코드, 배분 비율[, 가격]). 없으면 지금 보유 종목을 현재 편입비 비율 그대로")
    p.add_argument("--amount", type=int, required=True, help="총 주문금액(원)")
    p.add_argument("--side", choices=["buy", "sell"], default="buy")
    p.add_argument("--price", choices=["current", "tick1", "market"], default="current",
                   help="current: 현재가 지정가, tick1: 현재가 +1호가(매도는 -1), market: 시장가")
    p.add_argument("--limit", type=float, default=None,
                   help="종목당 주문 후 비중 한도 시험값(%%). 없으면 계좌의 투자 지침 (guide list)")
    p.add_argument("--out", nargs="?", const="", default=None, help="결과를 CSV로 저장 (경로를 안 주면 basket/바스켓_날짜.csv)")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)로 계산")
    p = sub.add_parser("upload", help="일괄 업로드: 법인·계좌·사용자·권한·한도 종류·투자 지침을 엑셀·CSV 한 파일로 (R-108)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("template", help="양식 만들기 (.xlsx는 종류마다 시트 하나와 안내 시트, .csv는 종류 하나)")
    q.add_argument("--out", default="upload/도입양식.xlsx", help="저장할 파일 (기본 upload/도입양식.xlsx)")
    q.add_argument("--kind", action="append", metavar="종류",
                   help="이 종류만 (여러 번 줄 수 있음): company, account, user, right, limit-kind, guide, guide-limit, account-guide")
    q.add_argument("--current", action="store_true", help="지금 DB 값을 채운 양식 (고쳐서 다시 올리기)")
    for name, text in (("check", "미리보기: 행마다 새로·바뀜·같음·오류 (DB에 쓰지 않아요)"),
                       ("apply", "적용: 오류가 하나도 없을 때만 파일 전체를 넣고 이력에 남겨요")):
        q = what.add_parser(name, help=text)
        q.add_argument("file", metavar="파일", help=".xlsx 또는 .csv")
        q.add_argument("--kind", metavar="종류", help="CSV의 종류(머리글로 알 수 없을 때), .xlsx는 이 시트만")
    q = what.add_parser("history", help="업로드 이력")
    q.add_argument("--limit", type=int, default=20)
    q = what.add_parser("show", help="업로드 한 건의 행별 결과")
    q.add_argument("batch_id", type=int, metavar="업로드번호")
    p = sub.add_parser("ui", help="업무화면(STP-UI)을 이 PC에서만 열기 (기본은 조회 전용)")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)로 열기. 연습용이라 처리 버튼도 켜져요")
    p.add_argument("--write", action="store_true", help="운영 DB에서 화면의 처리 버튼을 켜기 (없으면 조회 전용)")
    p.add_argument("--broker", nargs="*", metavar="계좌", default=None,
                   help="--write와 함께: 마감 점검(STP-2400)의 '일 마감 실행'이 쓸 증권사 키를 이 계좌들 것으로 받아 두기 "
                        "(계좌를 안 적으면 A0001). 키는 이 창의 메모리에만 있고 저장하지 않아요")
    p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("dart", help="보유 종목 발행회사 공시(DART)를 권리 사건으로 나눠 보기 (읽기 전용, DB에 안 씀)")
    p.add_argument("action", choices=["watch"])
    p.add_argument("--days", type=int, default=14, help="오늘부터 거슬러 볼 날 수 (최대 90)")
    p.add_argument("--symbol", help="이 종목만 (보유하지 않은 종목도 됨)")
    p.add_argument("--all", action="store_true", help="임원·주요주주·대량보유자의 지분 보고도 보이기 (기본은 건수만)")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)의 보유 종목으로")
    p = sub.add_parser("etf-pdf", help="ETF 구성종목(PDF): KIS 구성종목시세를 날짜별 폴더에 그대로 받아 두기 (DB 안 씀, R-154)")
    what = p.add_subparsers(dest="what", required=True)
    q = what.add_parser("fetch", help="지금 시점의 구성종목을 받아 data/etf-pdf/날짜/종목코드.json으로")
    q.add_argument("symbols", metavar="종목코드", nargs="*", help="이 ETF만 (기본: 등록 종목 중 ETF 전부)")
    q.add_argument("--top", type=int, default=5, metavar="N", help="비중 큰 구성종목 N개를 보여요 (기본 5)")
    q.add_argument("--keys", action="store_true", help="응답의 필드 이름도 보여요 (첫 실응답 확인용)")
    q = what.add_parser("load", help="받아 둔 KIS 응답을 구성종목 원장에 넣어요: 상위 30 + 남은 비중 '기타' 한 줄 (ERD v2.47)")
    q.add_argument("symbols", metavar="종목코드", nargs="*", help="이 ETF만 (기본: 그날 받은 파일 전부)")
    q.add_argument("--date", type=dt.date.fromisoformat, help="받은 날 (기본 오늘)")
    q = what.add_parser("import", help="KRX 정보데이터시스템 [13108] PDF에서 내려받은 엑셀·CSV를 그날의 전체 구성으로 넣어요")
    q.add_argument("file", metavar="파일", help="내려받은 .xlsx 또는 .csv")
    q.add_argument("--etf", required=True, metavar="종목코드", help="그 파일의 ETF (예: 069500)")
    q.add_argument("--date", required=True, type=dt.date.fromisoformat, help="KRX 화면에서 고른 조회일 (YYYY-MM-DD)")
    q = what.add_parser("list", help="ETF·기준일마다 쓰는 구성종목 (같은 날 KRX가 있으면 KRX)")
    q.add_argument("symbols", metavar="종목코드", nargs="*", help="이 ETF만")
    q.add_argument("--date", type=dt.date.fromisoformat, help="이 날 또는 그 전 가장 가까운 기준일 (기본 오늘)")
    q.add_argument("--top", type=int, default=10, metavar="N", help="구성종목 N줄 (기본 10)")
    p = sub.add_parser("mcp", help="AI 에이전트(Claude 등)용 읽기 전용 MCP 서버 (stdio). 주문·결재·마감 도구 없음")
    p.add_argument("--sample", action="store_true", help="샘플 DB(ministp_sample)로")
    p.add_argument("--mapping", help="ERP 계정 매핑 파일 (erp_preview에 씀, 없으면 MiniSTP 계정 그대로)")
    p.add_argument("--list", action="store_true", help="도구 목록만 보여 주고 끝내기")
    p.add_argument("--account", help="도구가 account_id를 비웠을 때 볼 계좌 (없으면 기본 계좌)")
    p.add_argument("--calls", action="store_true", help="서버를 띄우지 않고 오늘 MCP 호출 기록만 보여 주기 (STP-9310 MCP 탭)")
    args = ap.parse_args(argv)

    started = now()
    today = started.date()
    calendar = krx_calendar()
    fees = FeeSchedule.kis_paper()
    if args.cmd == "mcp":
        return _mcp(environ, calendar, fees, args)
    if args.cmd == "ai" and args.what == "worker":
        return _ai_worker(environ, calendar, fees, args, connect)
    if args.cmd == "ai" and args.what == "try":
        return _ai_try(environ, calendar, fees, args, connect, today)
    if args.cmd == "master" and (args.action == "fetch" or (args.no_db and args.action == "check")):
        return _master(args, environ, None, connect, calendar, fees, started, master_download)
    if args.cmd == "upload" and args.what == "template" and not args.current:
        return _upload(None, args, today)
    if args.cmd == "inst" and args.what == "fetch":
        return _inst_fetch(args, environ, started, inst_download, connect)
    if args.cmd == "etf-pdf" and args.what == "fetch":
        return _etf_pdf_fetch(args, environ, client_factory, connect, started)
    url = database_url(environ, args.cmd)

    try:
        if args.cmd == "db-role":
            return _db_role(url, connect, args)

        if args.cmd == "master" and args.action != "load":
            return _master(args, environ, url, connect, calendar, fees, started, master_download)

        if args.cmd == "db-init":
            _create_database(url, connect)
            with connect(url, autocommit=True) as conn:
                PostgresLedgerStore(conn).init_schema()
            print("DB 준비 완료.")
            return 0

        if args.cmd == "sample-db":
            return _sample_db(url, environ, connect, calendar, args.days, args.accounts)

        if args.cmd == "ui":
            return _ui(url, environ, calendar, fees, args.sample, args.port, write=args.write,
                       broker_accounts=args.broker, client_factory=client_factory, connect=connect)

        if args.cmd == "db-migrate":
            target = url
            if args.sample:
                target = (environ.get("MINISTP_SAMPLE_DATABASE_URL")
                          or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB))
            backup = None if args.sample or args.no_backup else (args.backup_dir, args.pg_bin)
            return _db_migrate(target, connect, calendar, fees, dry_run=args.dry_run, apply=args.apply,
                               backup=backup, environ=environ)

        if args.cmd == "db-rehearse":
            return _db_rehearse(url, environ, connect, args)

        if args.cmd == "erp":
            target = url
            if args.sample:
                target = (environ.get("MINISTP_SAMPLE_DATABASE_URL")
                          or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB))
            return _erp_export(target, connect, args, today)

        if args.cmd == "dart":
            target = url
            if args.sample:
                target = (environ.get("MINISTP_SAMPLE_DATABASE_URL")
                          or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB))
            return _dart(target, environ, connect, calendar, fees, args, today)

        if args.cmd == "basket":
            target = url
            if args.sample:
                target = (environ.get("MINISTP_SAMPLE_DATABASE_URL")
                          or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB))
            return _basket(target, connect, calendar, fees, args, started,
                           None if args.sample else _listing(environ, started.date()))

        if args.cmd == "verify":
            target = url
            if args.sample:
                target = (environ.get("MINISTP_SAMPLE_DATABASE_URL")
                          or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB))
            return _verify(target, connect, calendar, fees)

        # R-86: a request that a rule refuses, or that fails, changes nothing. Its audit row is written here.
        with connect(url, autocommit=True) as conn, audit.refusals(
                conn, lambda: audited(args, today), refused=(OpsError,),
                failed=(KisError, CalendarNotLoadedError, SchemaError, psycopg.Error)):
            require_current_schema(conn)    # v1.95: 모든 명령이 맨 먼저, 어느 DB인지와 함께 (resolve도 빠지지 않게)
            market_hours.attach(conn, calendar)     # R-160: 수능일처럼 거래시간이 바뀐 날은 그 시간으로
            if args.cmd == "audit":
                require_current_schema(conn)
                return _audit(conn, args)

            if args.cmd == "master":   # load: reference data only, but one writer at a time all the same
                require_current_schema(conn)
                acquire_writer(conn)
                return _master_load(conn, args, environ)

            if args.cmd == "upload":
                require_current_schema(conn)
                if args.what == "apply":
                    acquire_writer(conn)        # 계좌·법인을 넣을 수 있어서 다른 쓰기와 함께 돌지 않아요
                return _upload(conn, args, today)
            if args.cmd == "bond":
                require_current_schema(conn)    # 종목 기준정보예요: 원장에 쓰지 않아요
                return _bond(conn, args, today)
            if args.cmd == "price":
                require_current_schema(conn)    # 평가가격은 원장에 쓰지 않아요: 마감이 읽어 가요
                return _price(conn, args, today)
            if args.cmd == "etf-pdf":
                require_current_schema(conn)    # 구성종목은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _etf_pdf(conn, args, today, environ)
            if args.cmd == "inst":
                require_current_schema(conn)    # 기관은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _institutions(conn, args, today, environ)

            if args.cmd == "disclose":
                require_current_schema(conn)    # 공시 기준선·사건은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _disclose(conn, args, today, calendar)

            if args.cmd == "guide":
                require_current_schema(conn)    # 지침은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _guides(conn, args, today)

            if args.cmd == "term" and args.what in ("products", "product-add"):
                require_current_schema(conn)    # 상품은 기준정보예요: 원장에 쓰지 않아요
                return _term_products(conn, args)

            if args.cmd == "asset":             # 상품 유형 표는 읽기만 해요 (R-162)
                require_current_schema(conn)
                return _asset_types(conn)

            if args.cmd == "hours":             # 거래시간은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _hours(conn, args, calendar, today)

            if args.cmd == "book" and args.what not in ("cash-move-approve", "cash-move-reject"):
                require_current_schema(conn)    # 장부 등록은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _books(conn, args, today, calendar, fees)

            if args.cmd == "dev":
                require_current_schema(conn)    # 개발 요청은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _dev(conn, args, today, calendar, fees, environ)

            if args.cmd in ("ai", "block") or (args.cmd == "mandate" and args.what != "run"):
                require_current_schema(conn)    # AI 작업·통제·위임은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _ai(conn, args, today)

            if args.cmd == "strategy" and args.what != "signal":
                require_current_schema(conn)    # 전략은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _strategy(conn, args, today)

            if args.cmd == "alloc" and args.what in ("classes", "set", "target", "targets", "symbols"):
                require_current_schema(conn)    # 자산군·목표는 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _alloc(conn, args, today)

            if args.cmd == "rebalance" and args.what in ("schedule", "show"):
                require_current_schema(conn)    # 일정과 이력은 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _rebalance(conn, args, today, calendar)

            if args.cmd in ("user", "right") or (args.cmd == "request" and args.what != "add"):
                require_current_schema(conn)    # 결재는 원장에 쓰지 않아요: run이 떠 있어도 돼요
                return _approval(conn, args, today, order_day(calendar, started))

            if args.cmd in ("open", "order", "cancel", "confirm", "daily", "close", "run", "resolve", "cost-fix") or (
                    args.cmd in ("dividend", "share-change", "cash", "adjust") and args.what != "list") or (
                    args.cmd == "book" and args.what in ("cash-move-approve", "cash-move-reject")) or (
                    args.cmd in ("account", "company") and args.what != "list") or (
                    args.cmd == "code" and args.what not in ("list", "check")) or (
                    args.cmd == "close-step" and args.what == "set") or (
                    args.cmd == "term" and args.what in ("place", "rate", "redeem", "price", "recon")):
                acquire_writer(conn)

            if args.cmd == "close-step":
                require_current_schema(conn)
                return _close_steps(conn, args)

            if args.cmd == "code":
                require_current_schema(conn)
                return _codes(conn, args)

            if args.cmd in ("company", "account"):
                require_current_schema(conn)
                return _accounts(conn, args, today)

            if args.cmd == "dividend" and args.what != "pay":
                require_current_schema(conn)
                return _dividends(conn, args, calendar)

            if args.cmd == "share-change":
                require_current_schema(conn)
                return _share_changes(conn, args)

            if args.cmd == "resolve":
                rid = resolve_break(conn, args.result_id, Cause(args.cause), args.note)
                print(f"판단 기록 완료 (행 {rid}).")
                return 0

            books = load_books(conn, calendar, fees, args.account, listing=_listing(environ, today))
            accounts = list_accounts(conn)
            acct = next(a for a in accounts if a.account_id == args.account)
            if len(accounts) > 1:   # say whose books these are whenever there is a choice
                print(f"계좌 {acct.account_id} {acct.alias} (법인 {acct.company_id}, {acct.status})")

            if args.cmd == "close-check":
                return _close_check(conn, calendar, fees, today, args.date or today, args.account, "close-check")

            if args.cmd == "request":     # add: 이 계좌의 지금 모습으로 묶음 검증 (R-98)
                return _request_add(books, args, calendar, started)

            if args.cmd == "strategy":    # signal: 바스켓과 같은 계좌의 지금 모습으로
                return _strategy_signal(conn, books, args, calendar, started)

            if args.cmd == "mandate":     # run: 신호와 같은 계좌의 지금 모습으로
                return _mandate_run(conn, books, calendar, started)

            if args.cmd == "alloc":       # status · rebalance: 바스켓과 같은 계좌의 지금 모습으로
                return _alloc_account(conn, books, args, calendar, started)

            if args.cmd == "rebalance":   # run: 바스켓과 같은 계좌의 지금 모습으로 (R-152)
                return _rebalance_run(books, args, calendar, started)

            if args.cmd == "status":
                led = books.ledger
                print(f"예수금 D+0 {led.cash_balance():,}  결제 후 {led.projected_cash():,}  "
                      f"출금가능 {led.withdrawable():,}")
                for sym, pos in led.positions().items():
                    print(f"  {sym} {books.instruments[sym].name}: {pos.qty}주, 매입금액 {pos.book_cost:,}")
                navs = led.nav_history()
                if navs:
                    row = navs[-1]
                    print(f"최근 순자산 {row.date}: {row.net_assets:,} (설정 이후 수익률 {since_start(row):+.2f}%)")
                last = navs[-1].date if navs else today
                print(gate_status(conn, calendar, led, last, args.account).line())
                if led.closed_through:
                    print(f"장부 마감: {led.closed_through}까지 ({len(led.closed_days())}일), "
                          f"그 뒤 이벤트 {len(led.unclosed_events())}건")
                else:
                    print("장부 마감: 아직 마감한 날이 없어요")
                _holiday_deadline(calendar, led, today, always=True)
                missed = missed_days(books, today)       # R-161: 일 마감을 빠뜨린 지난 영업일
                if missed:
                    print(f"일 마감을 하지 않은 지난 영업일 {len(missed)}일: {days_text(missed)}. "
                          "`daily --catch-up`으로 미리 보고 `--apply`로 채우거나, 오늘 일 마감을 `daily --skip-missed`로 돌려 넘어가요.")
                for day, h in market_hours.upcoming(calendar, today, 14):    # R-160: 2주 안에 거래시간이 바뀌는 날
                    print(f"거래시간 변경 {day}: {market_hours.describe(h)} {h.note}")
                return 0

            if args.cmd == "cash":
                return _cash(conn, args, books, calendar, fees, today)

            if args.cmd == "adjust":
                return _adjust(conn, args, books, today)

            if args.cmd == "term":
                return _terms(conn, args, books, today)

            if args.cmd == "book":       # cash-move-approve/reject: 승인하면 원장 이벤트를 쓰니 쓰기 잠금 뒤에서
                no = int(str(args.move_no).upper().lstrip("M") or 0)
                r = cash.decide_book_move(books, args.move_date, no, args.what == "cash-move-approve", args.reason,
                                          today)
                print(f"장부 간 자금 대체 {r.move_date} {r.label} {cash.MOVE_STATUSES[r.status]}: {r.from_book} → "
                      f"{r.to_book} {r.amount:,}원" + (f". 원장에 BM-{r.move_id}로 기록했어요. 계좌 예수금·기준가는 그대로예요."
                                                     if r.status == "APPROVED" else ". 장부는 그대로예요."))
                return 0

            if args.cmd == "dividend":   # pay: one account's books
                day = args.date or today
                paid = rights.record_payment(books, args.action_id, day, args.gross, args.tax, today=today)
                print(f"[{day}] 배당 입금 CA-{paid.action_id} {paid.symbol}: 세전 {paid.paid_gross:,}원, 세금 {paid.tax:,}원, "
                      f"예수금 +{paid.paid_gross - paid.tax:,}원" + (
                          f" (인식했던 {paid.accrued:,}원과의 차이는 배당수익에 반영)" if paid.accrued != paid.paid_gross else ""))
                return 0

            if args.cmd == "close":
                day = args.date or today
                nav = close_books(books, day)
                print(f"[{day}] 장부 마감: 순자산 {nav.net_assets:,}, 기준가 {nav.nav_per_1000}. "
                      "이 날짜까지는 더 기록되지 않아요.")
                _close_check(conn, calendar, fees, today, day, args.account, "close", quiet=True)
                return 0

            if args.cmd == "cost-fix":
                return _cost_fix(books, today, args)

            refuse_sample_database(conn, args.cmd)      # v1.95: 증권사와 통신하는 명령은 샘플 DB에서 실행하지 않아요
            broker = _broker(environ, client_factory, acct, accounts)

            if args.cmd == "open":
                open_books(books, broker, today)
                led = books.ledger
                print(f"원장 시작: 예수금 {led.cash_balance():,}, 보유 {len(led.positions())}종목")
                for sym, pos in led.positions().items():
                    print(f"  {sym}: {pos.qty}주, 매입금액 {pos.book_cost:,}")
                return 0

            if args.cmd == "run":
                if not _in_session(calendar, started):
                    print(f"장중({_session_text(calendar, started)})에 실행해 주세요.")
                    return 2
                return _run_intraday(books, broker, today, environ, feed_factory, console, now, acct.env_prefix,
                                     getattr(args, "move_alert", None))

            if args.cmd == "order":
                if not _in_session(calendar, started):
                    return _not_now(conn, args, today, f"장중({_session_text(calendar, started)})에만 주문해요.")
                polls = iter(range(15))  # up to ~30 seconds

                def wait() -> bool:
                    if next(polls, None) is None:
                        return False
                    sleep(2)
                    return True

                session, cid = _order_via_approval(books, broker, today, args, started)
                if session is None:     # 결재 요청만 올렸어요
                    return 0
                if cid is None:
                    return 1
                while True:
                    session.sync(today)
                    if session.oms.orders[cid].status is OrderStatus.FILLED or not wait():
                        break
                o = session.oms.orders[cid]
                print(f"주문 {cid}: {o.status}, 체결 {o.filled_qty}/{o.qty}주")
                for eid in session.executions_of(cid):
                    r = books.ledger.execution_result(eid)
                    print(f"  체결 {eid}: {r.gross:,}원, 수수료 {r.commission:,}, 세금 "
                          f"{r.tx_tax + r.rural_tax:,}, 결제일 {r.settle_date}")
                if o.status is not OrderStatus.FILLED:
                    print("아직 다 체결되지 않았어요. 남은 체결은 장 마감 후 daily가 반영해요.")
                return 0

            if args.cmd == "cancel":
                if not _in_session(calendar, started):
                    print(f"장중({_session_text(calendar, started)})에만 취소해요.")
                    return 2
                polls = iter(range(10))  # up to ~20 seconds

                def wait() -> bool:
                    if next(polls, None) is None:
                        return False
                    sleep(2)
                    return True

                session, cid = cancel_order(books, broker, today, args.order, wait=wait)
                o = session.oms.orders[cid]
                if o.status is OrderStatus.CANCELED:
                    print(f"주문 {cid} 취소 확인: 체결 {o.filled_qty}주, 취소 {o.qty - o.filled_qty}주")
                elif o.status is OrderStatus.FILLED:
                    print(f"주문 {cid}는 취소 전에 모두 체결됐어요 ({o.filled_qty}주). 체결을 원장에 반영했어요.")
                else:
                    print(f"주문 {cid} 취소 요청을 증권사가 받았어요. 확인은 장중 run이나 장 마감 후 daily가 반영해요.")
                return 0

            if args.cmd == "confirm":
                session, cid, how = confirm_order(books, broker, today, args.order,
                                                  None if args.not_placed else args.order_no)
                o = session.oms.orders[cid]
                if how == "found":
                    print(f"주문 {cid}: 조회로 이미 찾았어요 (증권사 주문 {session._by_client[cid].ack.order_no}, "
                          f"체결 {o.filled_qty}/{o.qty}주). 따로 확인할 것이 없어요.")
                elif how == "not_placed":
                    print(f"주문 {cid}: 증권사에 없는 주문으로 닫았어요. 그 줄은 전송 실패로 남아요. 필요하면 새로 요청해 주세요.")
                else:
                    print(f"주문 {cid}: 증권사 주문 {args.order_no}로 확인했어요 (체결 {o.filled_qty}/{o.qty}주).")
                if not session.unacked:
                    print("답이 없던 주문을 모두 확인했어요. 장중 run이 승인된 요청을 이어서 보내요.")
                return 0

            if args.cmd == "daily" and args.catch_up:
                return _catch_up(conn, calendar, fees, books, broker, args, today, started)

            if args.cmd == "daily":
                day = args.date or today
                if args.apply:
                    raise OpsError("--apply는 --catch-up과 함께 써요.")
                refusal = daily_refusal(calendar, day, started)   # 화면의 '일 마감 실행'과 같은 규칙 (v1.98, v1.110)
                if not refusal and not args.skip_missed:
                    refusal = missed_refusal(books, day, command="daily" + (f" --date {day}" if args.date else ""))
                if refusal:
                    return _not_now(conn, args, today, refusal)
                given = parse_closes(args.closes)
                report = daily_close(books, broker, day, now=started, closes=given)
                _print_daily(conn, calendar, books, args, today, day, report)
                if day == today:              # R-152: 오늘이 정기 리밸런싱 기준일이면 종가로 주문안 → 결재 요청
                    _rebalance_due(books, calendar, day, started)
                _close_check(conn, calendar, fees, today, day, args.account, "daily", quiet=True)
                return 0 if report.clean and not report.needs_closes else 3
    except (OpsError, KisError, CalendarNotLoadedError, SchemaError, mg.MigrationError) as e:
        print(f"오류: {e}")
        return 1
    except LedgerHaltedError as e:
        # v1.95: 저장하지 못한 이벤트가 생기면 원장은 더 쓰지 않고 멈춰요(R-04). DB에는 그 앞까지만 온전히 남아 있어요
        print(f"오류: 원장 기록을 멈췄어요. DB에 저장하지 못한 기록이 생겨서 이 실행은 더 쓰지 않아요 ({e}).")
        print("DB에는 그 앞까지만 남아 있고 반쪽 기록은 없어요. PostgreSQL이 떠 있는지 확인한 뒤 같은 명령을 다시 실행해 주세요.")
        return 1
    except psycopg.OperationalError as e:
        print(db_error_hint(str(e)))
        return 1
    return 0


def _print_daily(conn, calendar, books, args, today: dt.date, day: dt.date, report) -> None:
    print(f"[{day}] 결제 {len(report.settled)}건, 신규 체결 {len(report.booked)}건")
    if report.nav:
        print(f"순자산 {report.nav.net_assets:,} (설정 이후 수익률 {since_start(report.nav):+.2f}%)")
    for n in report.notes:
        print(n)
    print("대사 결과:")
    _print_recon(report)
    verdict = "무오류" if report.clean else "불일치 있음"
    print(f"{verdict}. {gate_status(conn, calendar, books.ledger, day, args.account).line()}")
    if report.closed:
        print(f"장부 마감: {day}까지. 이 날짜로는 더 기록되지 않아요.")
    _holiday_deadline(calendar, books.ledger, today)
    if day == today:                     # R-160: 다음 영업일 거래시간이 평소와 다르면 미리 알려요
        try:
            nxt = calendar.add_business_days(today, 1)
        except CalendarNotLoadedError:
            return
        h = calendar.hours(nxt)
        if h.special:
            print(f"다음 영업일 {nxt} 거래시간: {market_hours.describe(h)} {h.note}")


def _catch_up(conn, calendar, fees, books, broker, args, today: dt.date, started: dt.datetime) -> int:
    """R-161 `daily --catch-up [--apply]`: 일 마감을 빠뜨린 지난 영업일을 보여 주고, --apply면 날짜 순서대로 채워요."""
    if args.date or args.closes or args.skip_missed:
        raise OpsError("--catch-up은 --date·--close·--skip-missed와 함께 쓰지 않아요. 빠진 날을 날짜 순서대로 모두 돌려요.")
    days = missed_days(books, today)
    if not days:
        where = f"{books.ledger.closed_through} 마감 뒤로" if books.ledger.closed_through else "원장을 시작한 뒤로"
        print(f"채울 날이 없어요: {where} 오늘 앞의 영업일은 모두 일 마감을 돌렸어요.")
        return 0
    print(f"일 마감을 하지 않은 지난 영업일 {len(days)}일: {days_text(days)}")
    if not args.apply:
        print("미리 보기예요. 아무것도 기록하지 않았어요. `daily --catch-up --apply`로 날짜 순서대로 채워요: 날마다 결제·체결 반영, "
              "증권사 일자별 시세의 그날 종가로 평가·기준가, 대사, 깨끗하면 마감. 한 날이라도 불일치가 나거나 종가를 받지 못하면 "
              "거기서 멈춰요. 채우지 않고 넘어가려면 오늘 일 마감을 `daily --skip-missed`로 돌려요.")
        return 0

    def show(report):
        _print_daily(conn, calendar, books, args, today, report.day, report)
        _close_check(conn, calendar, fees, today, report.day, args.account, "daily", quiet=True)
        print()

    result = catch_up(books, broker, started, on_day=show)    # 날마다 감사 로그 DAILY 한 행씩 (daily --date와 같아요)
    if result.stopped:
        print(f"멈춤: {result.stopped}")
        if result.left:
            print(f"남은 날 {len(result.left)}일: {days_text(result.left)}")
        return 3
    print(f"빠진 {len(result.reports)}일을 모두 채웠어요. 이제 오늘 일 마감(daily)을 평소처럼 돌리면 돼요.")
    return 0


def _asset_types(conn) -> int:
    """`asset types`: 묶음 아홉과 상품 유형 (R-162). 사용 전 유형은 처리 규칙을 만든 뒤 종목으로 등록할 수 있어요."""
    from . import asset_catalog
    rows = conn.execute("select g.group_no, g.name, t.asset_type, t.name, t.order_route, t.account_type, t.in_use"
                        " from asset_types t join asset_groups g using (group_no)"
                        " order by g.group_no, t.in_use desc, t.asset_type").fetchall()
    last = None
    for no, gname, code, name, route, account, used in rows:
        if no != last:
            print(f"{no} {gname}")
            last = no
        print(f"   {code:<7} {name:<10} {asset_catalog.ORDER_ROUTES[route]:<6} "
              f"{asset_catalog.ACCOUNT_TYPES[account]:<5} {'사용' if used else '사용 전'}")
    print(f"사용 {sum(1 for r in rows if r[6])}개 / 전체 {len(rows)}개. 예수금은 계좌의 현금이에요.")
    return 0


def _hours(conn, args, calendar, today: dt.date) -> int:
    """R-160 날짜별 거래시간."""
    if args.what == "set":
        r = market_hours.set_hours(conn, calendar, args.date, args.open, args.close, args.note, audit.os_user(), today)
        print(f"{r.trade_date} 거래시간 {market_hours.describe(r.hours)}: {r.note} (판 {r.version}). "
              "그날 주문 마감·장중 run·일 마감이 이 시각을 따라요.")
        return 0
    if args.what == "clear":
        r = market_hours.clear(conn, calendar, args.date, audit.os_user(), today)
        print(f"{r.trade_date} 거래시간 등록을 지웠어요 (사용 안 함 판 {r.version}). 그날은 {calendar.hours(r.trade_date).text()}이에요.")
        return 0
    if args.all:
        rows = market_hours.current(conn, None, in_use_only=False)
        if not rows:
            print("등록한 거래시간이 없어요.")
        for r in rows:
            for h in market_hours.history(conn, r.trade_date):
                state = f"{h.open_time:%H:%M}~{h.close_time:%H:%M}" if h.in_use else "지움"
                print(f"{h.trade_date} 판 {h.version}: {state} {h.note} ({h.set_by}, {h.created_at:%Y-%m-%d %H:%M})")
        return 0
    found = market_hours.upcoming(calendar, today, args.days)
    if not found:
        print(f"오늘부터 {args.days}일 안에 거래시간이 평소(09:00~15:30)와 다른 날이 없어요.")
    for day, h in found:
        how = "등록" if h.source == "SET" else "거래소 관례"
        print(f"{day} {market_hours.describe(h)} {h.note} [{how}]")
    return 0


HOLIDAY_WARN_DAYS = 30


def _holiday_deadline(calendar, ledger, today: dt.date, *, always: bool = False) -> None:
    """R-10 v1.119: 휴장일 확인 기한이 다가오면 알려요. 기한 안에 결제되는 마지막 매매일 뒤의 주문은 보내지 않아요.
    `daily`는 그 날이 30일 안일 때만, `status`는 늘 한 줄."""
    last = calendar.last_settleable_trade_day(ledger.settlement_cycle)
    if last is None:
        return
    left = (last - today).days
    if left > HOLIDAY_WARN_DAYS and not always:
        return
    head = "주의: " if left <= HOLIDAY_WARN_DAYS else ""
    print(f"{head}휴장일 확인 기한 {calendar.verified_until}: 주문은 {last} 매매분까지 보낼 수 있어요"
          + (f" ({left}일 남음). 거래소 휴장일 공고를 반영해 기한을 늘려 주세요." if left >= 0 else
             ". 지금은 결제일을 셀 수 없어 주문을 보내지 않아요. 거래소 휴장일 공고를 반영해 기한을 늘려 주세요."))


def db_error_hint(message: str) -> str:
    """Windows PostgreSQL sends Korean messages that the console shows garbled; explain plainly."""
    if "password" in message or "28P01" in message:
        return ("DB 접속 실패: postgres 계정 비밀번호가 맞지 않아요. PostgreSQL 설치 중 정한 비밀번호를 "
                "넣어 주세요 (pgAdmin 마스터 비밀번호와 다를 수 있어요). 한/영 전환 상태도 확인해 주세요.")
    if "refused" in message.lower() or "10061" in message:
        return ("DB 접속 실패: PostgreSQL 서버가 실행 중이 아니에요. Windows 서비스(services.msc)에서 "
                "postgresql 서비스를 시작해 주세요.")
    low = message.lower()
    if any(k in low for k in ("server closed the connection", "terminating connection", "connection is lost",
                              "the connection is closed", "connection was lost", "consuming input failed",
                              "57p01", "57p02", "57p03")):
        return ("DB 연결이 실행 도중 끊겼어요 (PostgreSQL 재시작이나 네트워크 끊김). 끊기기 전에 저장된 기록까지만 남아 있고 "
                "반쪽 기록은 없어요. PostgreSQL이 떠 있는지 확인한 뒤 같은 명령을 다시 실행해 주세요.")
    return f"DB 접속 실패: {message}"




def _run_intraday(books, broker, today, environ, feed_factory, console, now, prefix="MINISTP_KIS",
                  move_alert=None) -> int:
    """Fill notices and console commands share one queue; the runner is the only writer."""
    events = queue.Queue()
    hts_id = environ.get(f"{prefix}_HTS_ID") or input("HTS ID (체결통보 구독용, 저장하지 않아요): ").strip()
    if feed_factory is None:
        from .broker.kis_ws import NoticeFeed

        def feed_factory(q):
            return NoticeFeed(broker.cfg.env, hts_id, broker.approval_key, q)
    feed = feed_factory(events)
    feed.start()
    if console is None:
        def console(q):
            def read():
                while True:
                    try:
                        line = input()
                    except EOFError:
                        q.put(("stop",))
                        return
                    q.put(("command", line, dt.datetime.now()))
            threading.Thread(target=read, daemon=True, name="console").start()
    console(events)
    from .quotes import DEFAULT_MOVE_ALERT
    runner = IntradayRunner(books, broker, today, events, now=now,
                            move_alert=DEFAULT_MOVE_ALERT if move_alert is None else move_alert)
    try:
        runner.run(until=books.ledger.calendar.hours(today).close)   # 장 마감까지 (평소 15:30, R-160)
    finally:
        feed.stop()
    return 0


SAMPLE_DB = "ministp_sample"


def _sample_db(url: str, environ, connect, calendar, days: int, accounts: int = 3) -> int:
    from . import master
    from .sample import SampleError, build_sample
    # 12/4 사용자: 샘플에서도 상장 종목 전체. 이 PC에서 master fetch로 받아 둔 마스터가 있으면 가장 최근 날 것을 넣어요
    root, market, said = master.default_dir(environ), None, None
    kept = master.kept_days(root)
    if kept:
        try:
            market = master.load_day(root, kept[-1])
            said = f"종목 마스터: {root / kept[-1].isoformat()}의 상장 종목 {len(market):,}개를 샘플 종목과 함께 넣었어요."
        except (master.MasterError, OSError, KeyError, ValueError) as e:
            said = f"종목 마스터: {root / kept[-1].isoformat()}를 읽지 못해 샘플 종목만 넣었어요 ({e})."
    else:
        said = (f"종목 마스터: {root}에 받아 둔 파일이 없어 샘플 종목만 넣었어요. "
                "상장 종목 전체를 보려면 먼저 python -m ministp master fetch 뒤 sample-db를 다시 실행해요.")
    sample_url = environ.get("MINISTP_SAMPLE_DATABASE_URL") or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB)
    _create_database(sample_url, connect)
    with connect(sample_url, autocommit=True) as conn:
        try:
            s = build_sample(conn, calendar, FeeSchedule.kis_paper(), days=days, accounts=accounts, market=market)
        except SampleError as e:
            print(f"오류: {e}")
            return 1
        print(f"샘플 DB '{conn.info.dbname}' 생성: {s.first_day} ~ {s.last_day} 영업일 {s.days}일, "
              f"주문 {s.orders}건(취소 {s.canceled}), 체결 {s.fills}건, 불일치 판단 {s.breaks_resolved}건, "
              f"무오류 연속 {s.streak}일")
        for n in s.notes:
            print(f"  {n}")
        for a in s.others:
            print(f"  계좌 {a.account_id} {a.alias}: {a.opened_on} 개설, 주문 {a.orders}건, 체결 {a.fills}건, "
                  f"거부 {a.refused}건, 불일치 판단 {a.breaks_resolved}건, 무오류 연속 {a.streak}일, 상태 {a.status}")
        if s.others:
            print("화면(ui --sample)의 위쪽 막대에서 계좌를 골라 볼 수 있어요.")
        from .sample import SAMPLE_PASSWORD
        print(f"로그인(R-156): 샘플 사용자는 모두 비밀번호 {SAMPLE_PASSWORD}예요. 로그인 화면의 목록에서 골라 권한별로 들어가 보세요.")
        print(said)
    print("운영 DB(ministp)는 건드리지 않았어요. pgAdmin에서 ministp_sample을 열어 보세요.")
    return 0


def _accounts(conn, args, today: dt.date) -> int:
    """`company list | add | profile | erp-code`, `account list | add | status`."""
    if args.cmd == "company":
        return _companies(conn, args, today)
    if args.what == "add":
        a = add_account(conn, args.account_id, args.company_id, args.alias,
                        credential_ref=args.credential, opened_on=today)
        print(f"계좌 등록: {a.account_id} {a.alias} (법인 {a.company_id}, 모의투자, 개설일 {a.opened_on})")
        print(f"이 계좌의 키는 환경변수 {a.env_prefix}_APP_KEY, {a.env_prefix}_APP_SECRET, {a.env_prefix}_ACCOUNT에서 읽어요. "
              "없으면 실행할 때 물어보고 저장하지 않아요.")
        print(f"다음: 종목이 등록돼 있으면 open --account {a.account_id} 로 증권사 잔고를 원장 시작값으로 기록해요.")
        return 0
    if args.what == "allocation":
        from . import allocation
        on = args.uses.upper() == "Y"
        books = load_books(conn, krx_calendar(), FeeSchedule.kis_paper(), args.account_id)
        allocation.set_uses_books(conn, args.account_id, on, args.reason, ledger=books.ledger)
        print(f"계좌 {args.account_id} 배분 여부: {'Y' if on else 'N'}. "
              + ("장부 배분 주문(STP-1230)으로 주문하고, book add로 장부를 더해요." if on else
                 "주식 주문(STP-1210)으로 주문하고, 매수는 모두 기본 장부 몫이에요."))
        return 0
    if args.what == "company":
        from . import accounts as acc, allocation
        to = None if args.company_id.lower() == "none" else args.company_id
        a = acc.set_company(conn, args.account_id, to, reason=args.reason, today=today)
        d = allocation.default_book(conn, a.account_id)
        print(f"계좌 {a.account_id} 법인: " + (f"{a.company_id} (기본 장부 {d.book_id if d else '-'}). 거래가 생기면 법인은 그대로예요."
                                              if a.company_id else "없음. 법인에 매핑하기 전까지 주문을 받지 않아요."))
        return 0
    if args.what == "status":
        a = set_status(conn, args.account_id, args.status, args.effective_from or today, args.reason)
        print(f"계좌 {a.account_id} 상태: {a.status} ({a.status_from}부터). 이전 상태는 이력에 남아 있어요.")
        return 0
    for a in list_accounts(conn):
        n, cash = conn.execute(
            "select (select count(*) from ledger_events where account_id = %(a)s),"
            " (select balance from cash_balance_v where account_id = %(a)s)", {"a": a.account_id}).fetchone()
        print(f"{a.account_id} {a.alias}: 법인 {a.company_id or '없음'}, {a.broker} {a.env}, {a.status} ({a.status_from}부터), "
              f"이벤트 {n:,}건, 예수금 {int(cash):,}원, 환경변수 {a.env_prefix}_*")
    return 0



def _alloc(conn, args, today: dt.date) -> int:
    """`alloc classes | set | target | targets` (R-122)."""
    from . import asset_allocation as aa
    if args.what == "set":
        r = aa.set_class(conn, args.symbol, args.class_code, args.subclass, args.effective_from or today, args.reason,
                         today)
        nm = aa.names(conn)
        print(f"{r.symbol} 자산군: {nm.get(r.class_code, r.class_code)}"
              + (f" · {nm.get(r.subclass_code, r.subclass_code)}" if r.subclass_code else "")
              + f" ({r.effective_from}부터). 이전 값은 이력에 남아요.")
        return 0
    if args.what == "target":
        t = aa.set_targets(conn, args.guide_id, aa.parse_targets(args.spec), args.effective_from or today,
                           args.reason, today)
        print(f"{t.guide_id} 목표 자산배분 ({t.effective_from}부터):")
        _print_targets(conn, t)
        return 0
    if args.what == "symbols":
        t = aa.set_symbol_targets(conn, args.guide_id, args.class_code, aa.parse_weights(args.weights),
                                  args.effective_from or today, args.reason, today)
        print(f"{t.guide_id} 목표 자산배분 ({t.effective_from}부터, 종목 목표를 바꾼 새 한 벌):")
        _print_targets(conn, t)
        return 0
    if args.what == "targets":
        hist = aa.target_history(conn, args.guide_id.upper())
        if not hist:
            print(f"{args.guide_id}에 목표 자산배분이 없어요. alloc target으로 정해요.")
            return 0
        now = aa.targets_on(conn, args.guide_id.upper(), today)
        for t in hist:
            mark = " · 오늘 적용" if now and t.set_id == now.set_id else (" · 예정" if t.effective_from > today else "")
            print(f"[{t.set_id}] {t.effective_from}부터 · {t.reason} · {t.set_by}{mark}")
            _print_targets(conn, t)
        return 0
    nm = aa.names(conn)
    for code, name in aa.class_codes(conn):
        subs = [f"{c} {n}" for c, n in aa.class_codes(conn, "ASSET_SUBCLASS") if c.startswith(code + "_")]
        print(f"{code} {name}: " + (", ".join(subs) or "상세분류 없음"))
    rows = conn.execute("select distinct on (symbol) symbol, class_code, subclass_code, effective_from"
                        " from instrument_asset_classes where effective_from <= %s"
                        " order by symbol, effective_from desc, id desc", (today,)).fetchall()
    print(f"자산군을 정한 종목 {len(rows)}개 (정하지 않은 주권은 국내주식·보통주, 정하지 않은 ETF는 미분류):")
    for symbol, c, sc, since in rows:
        print(f"  {symbol} {nm.get(c, c)}" + (f" · {nm.get(sc, sc)}" if sc else "") + f" ({since}부터)")
    return 0


def _rebalance(conn, args, today: dt.date, calendar) -> int:
    """`rebalance schedule | show` (R-152)."""
    from . import rebalance as rb
    if args.what == "schedule":
        freq, mday = rb.parse_frequency(args.frequency)
        s = rb.set_schedule(conn, args.account, freq, mday, rb.parse_scope(args.scope), args.effective_from or today,
                            args.reason, today)
        nxt = rb.next_base_date(calendar, s, max(today, s.effective_from))
        print(f"계좌 {s.account_id} 정기 리밸런싱: {s.text} · {rb.SCOPES[s.scope]} ({s.effective_from}부터)"
              + (f". 다음 기준일 {nxt}" if nxt else "") + ". 이전 일정은 이력에 남아요.")
        return 0
    s = rb.schedule_on(conn, args.account, today)
    if s is None or not s.on:
        print(f"계좌 {args.account}: 정기 리밸런싱 일정이 없어요" + (" (꺼 둠)" if s else "")
              + ". rebalance schedule 월말 --reason ...으로 정해요. 수동 실행은 rebalance run.")
    else:
        nxt = rb.next_base_date(calendar, s, today)
        print(f"계좌 {args.account} 정기 리밸런싱: {s.text} · {rb.SCOPES[s.scope]} ({s.effective_from}부터, {s.set_by})"
              + (f" · 다음 기준일 {nxt} (그날 일 마감 뒤 종가로 계산, 다음 영업일 시가 주문)" if nxt else " · 다음 기준일은 달력이 없어 몰라요"))
    found = rb.runs(conn, args.account, limit=10)
    if found:
        print("최근 실행:")
    for r in found:
        print(f"  [{r.run_id}] {r.summary}")
    return 0


def _rebalance_run(books, args, calendar, started: dt.datetime) -> int:
    """`rebalance run` (R-152): 수동 실행."""
    from . import rebalance as rb
    from .basket import load_portfolio
    today = started.date()
    sched = rb.schedule_on(books.conn, books.account_id, today)
    pf = load_portfolio(books, books.conn, today, started)
    r = rb.run(books, pf, calendar, started, today, kind="MANUAL",
               scope=rb.parse_scope(args.scope) if args.scope else None, sched=sched if sched and sched.on else None)
    print(f"[{r.run_id}] {r.summary}")
    if r.status == "REQUESTED":
        print("다른 승인자가 주문 승인(STP-5100)에서 승인하면 장중 run이 보내요.")
    return 1 if r.status == "FAILED" else 0


def _rebalance_due(books, calendar, day: dt.date, started: dt.datetime) -> None:
    """일 마감 뒤 정기 리밸런싱 (R-152). 실패해도 일 마감 결과는 그대로예요(실행 이력에 까닭이 남아요)."""
    from . import rebalance as rb
    try:
        r = rb.run_due(books, calendar, day, started)
    except Exception as e:      # noqa: BLE001 - 일 마감은 끝났어요. 리밸런싱은 다시 돌릴 수 있어요
        print(f"정기 리밸런싱을 하지 못했어요: {e}. 고친 뒤 rebalance run으로 돌려 주세요.")
        return
    if r is not None:
        print(f"정기 리밸런싱: {r.summary}")


def _print_targets(conn, t) -> None:
    from . import asset_allocation as aa
    nm = aa.names(conn)
    for x in t.targets:
        print(f"  {nm.get(x.class_code, x.class_code):8} 목표 {x.target}% (범위 {x.lower}~{x.upper}%)"
              f" · 상한 초과 매수 {aa.OVER_BUY[x.over_buy]}" + (f" · 대표 종목 {x.rep_symbol}" if x.rep_symbol else ""))
        for sym, w in t.symbols_of(x.class_code):
            print(f"      종목 목표 {sym} {w}% (자산군 안)")


def _alloc_account(conn, books, args, calendar, started: dt.datetime) -> int:
    """`alloc status | rebalance` (R-122): 바스켓 시뮬레이션과 같은 현재가·보유·결제 후 예수금으로."""
    from . import approval, basket
    from . import asset_allocation as aa
    today = started.date()
    pf = basket.load_portfolio(books, conn, today, started)
    if args.what == "status":
        st = aa.account_status(conn, books, pf, today)
        print(f"계좌 {st.account_id} 자산배분 · 지침 {st.guide_id}"
              + ("" if st.target_set else " (목표 없음)") + f" · 계산 기준 {pf.price_basis or '가격 없음'}")
        print(f"  총자산 {st.total:,} = 보유 평가 {st.holdings_value:,} + 결제 후 예수금 {st.cash:,}"
              + (f" · 목표와 차이 합의 절반 {st.drift}%p" if st.drift is not None else ""))
        for c in st.classes:
            t = c.target
            tt = f"목표 {t.target}% ({t.lower}~{t.upper})" if t else "목표 없음"
            gap = st.to_target(c)
            print(f"  {c.name:8} {c.value:>15,} {c.weight or 0:>7}%  {tt}  {c.state}"
                  + (f"  목표까지 {'+' if gap > 0 else ''}{gap:,}" if gap else ""))
        if st.unpriced:
            print(f"  평가 가격이 없어 셈에 넣지 않은 종목: {', '.join(st.unpriced)}")
        return 0
    try:
        st, lines = aa.plan_for(conn, books, pf, today, all_classes=args.all)
    except aa.AssetAllocationError as e:
        print(f"주문안을 만들지 않았어요: {e}")
        return 1
    if not lines:
        print("범위 밖 자산군이 없어 주문안이 없어요." + ("" if args.all else " 전부 목표로 맞추려면 --all"))
        return 0
    print(f"계좌 {st.account_id} 리밸런싱 주문안 (지침 {st.guide_id}, 총자산 {st.total:,}, 계산 기준 {pf.price_basis}):")
    for ln in lines:
        side = {"BUY": "매수", "SELL": "매도", None: "-"}[ln.side]
        print(f"  {ln.class_name:8} {side} {ln.symbol or '-':8} {ln.instrument_name:16} 목표까지 {ln.amount:>13,}"
              f"  {ln.qty:>6,}주 × {ln.price or 0:>9,} = {ln.order_value:>13,}" + (f"  ({ln.note})" if ln.note else ""))
    after = aa.after_weights(st, lines)
    print("  주문 후 비중: " + ", ".join(f"{c.name} {after.get(c.class_code)}%" for c in st.classes))
    orders = [approval.Line(ln.symbol, Side(ln.side), ln.qty, None) for ln in lines if ln.side and ln.qty]
    if not args.request:
        print("결재 요청으로 올리려면 --request (바스켓 한 건, 시장가, 묶음 검증을 통과해야 올라가요)")
        return 0
    if not orders:
        print("올릴 줄이 없어요.")
        return 1
    day = order_day(calendar, started)
    keys, _ = approval.submit(books, today, day, orders, basket=True, now=started, prices=pf.prices)
    print(f"결재 요청 ({day} 주문): 바스켓 요청 {keys[0].request_no} ({len(orders)}줄). 다른 승인자가 승인하면 run이 보내요.")
    return 0


def _text_arg(value: str) -> str:
    """`@파일`이면 그 파일(UTF-8)의 글자, 아니면 그대로."""
    if value.startswith("@"):
        with open(value[1:], encoding="utf-8") as f:
            return f.read()
    return value


def _strategy(conn, args, today: dt.date) -> int:
    """`strategy list | add | save | show | request | approve | reject | stop` (R-128)."""
    from . import strategy_ops as so
    if args.what == "list":
        found = so.load(conn, account_id=args.account)
        if not found:
            print(f"계좌 {args.account}에 전략이 없어요. strategy add로 만들어요.")
        for s in found:
            act = s.active
            print(f"{s.strategy_id} {s.name} · {so.STATUSES[s.status]}"
                  + (f" · 운용 v{act.version} ({so.KINDS[act.kind]}, 해시 {act.short_hash})" if act else "")
                  + (f" · 최근 v{s.latest.version} {so.STATUSES[s.latest.status]}" if s.latest and s.latest is not act else ""))
        for problem in so.check(conn):
            print(f"점검: {problem}")
        return 0
    if args.what == "lab":
        from decimal import Decimal

        from . import strategy_lab
        rid = strategy_lab.run(conn, args.strategy_id, today, date_from=args.date_from, date_to=args.date_to,
                               capital=args.capital, version=args.version, cost_bps=Decimal(str(args.cost_bps)))
        r = strategy_lab.get(conn, rid)[7]
        print(f"실험 {rid}: {r['days']}일, 수익률 {r['return_pct']}%, 최대 낙폭 {r['max_drawdown_pct']}%, 매매 {r['trades']}건,"
              f" 비용 {r['fees']:,}원 ({r['fill']}). 주문·원장과는 상관없어요.")
        return 0
    if args.what == "add":
        sid = so.add(conn, args.account, args.name, today)
        print(f"전략 {sid} {args.name.strip()}을 만들었어요 (계좌 {args.account}). strategy save로 원문과 명세를 넣어요.")
        return 0
    if args.what == "save":
        v = so.save_version(conn, args.strategy_id, _text_arg(args.source), _text_arg(args.spec), today, args.note)
        print(f"{v.strategy_id} v{v.version} 저장 ({so.KINDS[v.kind]}, 명세 해시 {v.spec_hash}). 작성 중이에요."
              " strategy request로 승인 요청해요.")
        return 0
    if args.what == "show":
        s = so.get(conn, args.strategy_id)
        print(f"{s.strategy_id} {s.name} · 계좌 {s.account_id} · {so.STATUSES[s.status]} · 만든 사람 {s.created_by}")
        for v in s.versions:
            print(f"  v{v.version} {so.STATUSES[v.status]:5} {so.KINDS[v.kind]} · 해시 {v.short_hash} · {v.written_by}"
                  + (f" · 승인 {v.approved_by}" if v.approved_by else "") + (f" · {v.note}" if v.note else ""))
        if s.versions:
            v = s.version(args.version)
            print(f"v{v.version} 원문: {v.source_text}")
            for block, item, value in so.rules(v.spec):
                print(f"  {block:6} {item:8} {value}")
        for _, no, action, reason, by, at in so.events(conn, s.strategy_id):
            print(f"  {at:%Y-%m-%d %H:%M} v{no} {so.EVENTS[action]} · {by}" + (f" · {reason}" if reason else ""))
        for row in so.orders(conn, strategy_id=s.strategy_id):
            print(f"  전략 주문 {row[0]} 요청 {row[1]} · v{row[3]} · 신호일 {row[5]} · {row[6]} · {row[7]}줄")
        return 0
    fn = {"request": so.request, "approve": so.approve, "reject": so.reject, "stop": so.stop}[args.what]
    if args.what in ("reject", "stop"):
        v = fn(conn, args.strategy_id, today, args.reason, version=args.version)
    else:
        v = fn(conn, args.strategy_id, today, version=args.version, reason=args.reason)
    tail = {"REQUESTED": " 그 버전을 쓴 사람이 아닌 승인권자가 strategy approve로 승인해요.",
            "ACTIVE": " 이제 이 버전만 매일 신호를 계산해요 (strategy signal).",
            "STOPPED": " 신호를 계산하지 않아요. 다시 쓰려면 strategy request."}.get(v.status, "")
    print(f"{v.strategy_id} v{v.version}: {so.STATUSES[v.status]}.{tail}")
    return 0


def _job_key(text: str, today: dt.date) -> tuple[dt.date, int]:
    """`J0001`(오늘) 또는 `20261120-J0001` → (요청일, 작업 번호)."""
    t = (text or "").strip().upper()
    day, _, no = t.rpartition("-")
    try:
        return (dt.datetime.strptime(day, "%Y%m%d").date() if day else today), int(no.lstrip("J"))
    except ValueError:
        raise OpsError(f"작업은 J0001 또는 20261120-J0001 모양이에요: {text}") from None


def _ai(conn, args, today: dt.date) -> int:
    """`ai …`(작업·통제·운영), `mandate …`(run 말고), `block …` (R-129~R-132)."""
    from . import ai_ops, blocks, mandates
    if args.cmd == "block":
        if args.what == "list":
            use = blocks.usage(conn)
            print("블록 카탈로그 (쓰는 버전 수 / 운용 중인 전략 수)")
            for b in blocks.CATALOG:
                print(f"  {b.code:22} {blocks.KINDS[b.kind]:5} {b.name} · {use[b.code][0]} / {use[b.code][1]} · {b.spec}")
            reqs = blocks.requests(conn)
            print("블록 요청서 (기다리는 전략이 많은 것부터)" if reqs else "블록 요청서 없음")
            for r in reqs:
                print(f"  {r.request_id} {r.block_code} ({blocks.KINDS[r.block_kind]}) · {blocks.STATUSES[r.status]}"
                      f" · 전략 {r.strategies} · 문장 {r.links} · {r.summary}")
            return 0
        if args.what == "show":
            r = blocks.get(conn, args.request_id)
            print(f"{r.request_id} {r.block_code} ({blocks.KINDS[r.block_kind]}) · {blocks.STATUSES[r.status]} · {r.summary}")
            for sid, name, jd, jn, quote, by, _ in blocks.links(conn, r.request_id):
                print(f"  {sid or '-'} {name or ''} · {f'{jd:%Y%m%d}-J{jn:04d}' if jn else ''} · {by} · \"{quote}\"")
            for status, note, by, at in blocks.history(conn, r.request_id):
                print(f"  {at:%Y-%m-%d %H:%M} {blocks.STATUSES[status]} · {by}" + (f" · {note}" if note else ""))
            return 0
        r = blocks.set_status(conn, args.request_id, args.status, args.note, today)
        print(f"{r.request_id} {r.block_code}: {blocks.STATUSES[r.status]}.")
        return 0
    if args.cmd == "mandate":
        if args.what == "list":
            for m in mandates.load(conn, today, account_id=args.account):
                print(f"{m.mandate_id} {m.strategy_id} v{m.version} · {mandates.STATUSES[m.status]}"
                      + (f" ({m.why})" if m.why else "") + f" · 하루 {m.daily_value:,}원 {m.daily_orders}건 · {m.period}"
                      f" · 요청 {m.requested_by}" + (f" · 승인 {m.approved_by}" if m.approved_by else "")
                      + f" · 위임 주문 {m.orders} (확인 안 함 {m.unconfirmed})")
            for row in mandates.orders(conn, today, account_id=args.account, unconfirmed_only=True):
                print(f"  사후 확인 대기: {row[0]:%Y%m%d}-{row[1]} · {row[2]} {row[3]} v{row[4]} · 승인 {row[5]} · {row[6]}")
            return 0
        if args.what == "request":
            m = mandates.request(conn, args.strategy_id, today, daily_value=args.value, daily_orders=args.orders,
                                 valid_from=args.valid_from or today, valid_to=args.valid_to, note=args.note)
            print(f"위임 {m.mandate_id}을 요청했어요 ({m.strategy_id} v{m.version}, {m.period}). 요청자·버전 작성자가 아닌"
                  " 주문 승인권자가 mandate approve로 승인해요.")
            return 0
        if args.what == "confirm":
            from .approval import parse_key
            key = parse_key(args.request, today)
            mandates.confirm(conn, key.trade_date, key.request_no, args.note, today)
            print(f"위임 주문 {key}을 사후 확인했어요.")
            return 0
        fn = {"approve": mandates.approve, "reject": mandates.reject, "revoke": mandates.revoke}[args.what]
        m = fn(conn, args.mandate_id, today, args.reason) if args.what == "approve" else fn(
            conn, args.mandate_id, args.reason, today)
        print(f"{m.mandate_id}: {mandates.STATUSES[m.status]}" + (f" ({m.why})" if m.why else "") + ".")
        return 0
    if args.what == "submit":
        j = ai_ops.submit(conn, args.kind, _text_arg(args.text), today, account_id=args.account,
                          strategy_id=args.strategy)
        print(f"{j.job_date:%Y%m%d}-{j.label} {ai_ops.KINDS[j.kind]}을 맡겼어요. 작업자(ai worker)가 처리해요.")
        return 0
    if args.what == "answer":
        j = ai_ops.answer(conn, *_job_key(args.job, today), args.text, today)
        print(f"답을 달아 {j.job_date:%Y%m%d}-{j.label}로 이어서 맡겼어요.")
        return 0
    if args.what in ("cancel", "show", "review"):
        day, no = _job_key(args.job, today)
        if args.what == "cancel":
            j = ai_ops.cancel(conn, day, no, today)
        elif args.what == "review":
            j = ai_ops.review(conn, day, no, args.verdict, args.note, today)
        else:
            j = ai_ops.get_job(conn, day, no)
        print(f"{j.job_date:%Y%m%d}-{j.label} {ai_ops.KINDS[j.kind]} · {ai_ops.STATUSES[j.status]} · 요청 {j.requested_by}"
              + (f" · 계좌 {j.account_id}" if j.account_id else "") + (f" · 전략 {j.strategy_id}" if j.strategy_id else "")
              + (f" · 검토 {ai_ops.REVIEWS[j.verdict]}" if j.verdict else ""))
        if args.what == "show":
            print(f"요청: {j.prompt}")
            if j.message:
                print(f"결과: {j.message}")
            if j.result.get("plan"):
                from . import strategy_ops as so
                print(f"주문안: {so.plan_text(j.result['plan'])} (수량·묶음 검증은 STP-9100 주문안 표, 결재 요청은 STP-1210)")
            if j.result.get("text"):
                print(j.result["text"])
            for c in ai_ops.calls(conn, job=(day, no)):
                print(f"  호출 {c[6]} {c[8]} · 왕복 {c[9]} · 도구 {', '.join(c[10]) or '-'} · 토큰 {c[12]:,}+{c[13]:,}"
                      f" · {c[16]:,}원 · {ai_ops.OUTCOMES[c[18]]}" + (f" · {c[19]}" if c[19] else ""))
        return 0
    if args.what in ("jobs", "calls"):
        day = args.date or today
        if args.what == "jobs":
            found = ai_ops.jobs(conn, day_from=day, day_to=day)
            print(f"{day} AI 작업 {len(found)}건")
            for j in found:
                print(f"  {j.label} {ai_ops.KINDS[j.kind]:5} {ai_ops.STATUSES[j.status]:5} · {j.requested_by}"
                      f" · {j.prompt[:40]}" + (f" → {j.message[:60]}" if j.message else ""))
        else:
            rows = ai_ops.calls(conn, day_from=day, day_to=day)
            print(f"{day} 호출 {len(rows)}건, {sum(r[16] for r in rows):,}원 (추정 환율 {ai_ops.USD_KRW}원/달러)")
            for c in rows:
                print(f"  J{c[2]:04d} {c[6]} · {c[12]:,}+{c[13]:,} 토큰 · {c[16]:,}원 · 마스킹 {c[11]} · "
                      f"{ai_ops.OUTCOMES[c[18]]}" + (f" · {c[19]}" if c[19] else ""))
        return 0
    if args.what == "status":
        kill = ai_ops.kill_switch(conn)
        print(f"킬 스위치: {'켜짐 (' + kill.reason + ')' if kill.active else '꺼짐'}")
        src = ai_ops.source_export(conn)
        print(f"소스 반출 (개발 해석): {'허용 (' + src.reason + ')' if src.allowed else '차단'}")
        for s in ai_ops.company_settings(conn):
            yn = lambda v: "Y" if v else "N"  # noqa: E731
            print(f"  {s.company_id} AI {yn(s.ai_enabled)} · 외부 반출 {yn(s.external_llm)} · 계좌 가림 {yn(s.mask_accounts)}"
                  f" · 이름 가림 {yn(s.mask_names)} · 위임 {yn(s.mandates_allowed)}" + ("" if s.stored else " (설정 없음)"))
        for m in ai_ops.model_settings(conn):
            print(f"  {ai_ops.KINDS[m.kind]:5} {m.model} · {ai_ops.EFFORTS[m.effort]} · 출력 {m.max_tokens:,} · {m.reason}")
        for lim in ai_ops.limits(conn):
            print(f"  한도 {ai_ops.LIMIT_SCOPES[lim.scope]} {lim.scope_key} · 하루 {lim.daily_calls or '-'}회 · "
                  f"{lim.daily_cost_won or '-'}원")
        for wid, host, start, last, ev, alive, done in ai_ops.workers(conn):
            print(f"  작업자 {wid} · {'살아 있음' if alive else '멈춤'} · 마지막 {last:%m-%d %H:%M} · 처리 {done}건")
        for item, state, note in ai_ops.key_status():
            print(f"  {item}: {state} · {note}")
        return 0
    if args.what == "setting":
        s = ai_ops.set_company(conn, args.company_id, today, reason=args.reason, ai_enabled=args.ai_enabled,
                               external_llm=args.external_llm, mask_accounts=args.mask_accounts,
                               mask_names=args.mask_names, attach_files=args.attach_files,
                               mandates_allowed=args.mandates_allowed)
        print(f"{s.company_id}: AI {'켬' if s.ai_enabled else '끔'}, 외부 반출 {'허용' if s.external_llm else '막음'},"
              f" 위임 {'허용' if s.mandates_allowed else '막음'}.")
        return 0
    if args.what == "source":
        x = ai_ops.set_source_export(conn, args.state == "on", args.reason, today)
        print("소스 반출을 켰어요: 개발 해석이 소스·스펙(.env·키·거래 원장 빼고)을 외부 LLM에 보내요." if x.allowed
              else "소스 반출을 껐어요: 개발 해석은 외부 LLM으로 보내지 않아요.")
        return 0
    if args.what == "kill":
        k = ai_ops.set_kill(conn, args.state == "on", args.reason, today)
        print("킬 스위치를 켰어요: AI 호출과 위임 자동 실행이 멈춰요." if k.active else "킬 스위치를 껐어요.")
        return 0
    if args.what == "model":
        m = ai_ops.set_model(conn, args.kind, args.model, args.effort, args.max_tokens, args.reason, today)
        print(f"{ai_ops.KINDS[m.kind]}: {m.model} · {ai_ops.EFFORTS[m.effort]} · 출력 {m.max_tokens:,}.")
        return 0
    ai_ops.set_limit(conn, args.scope, args.key, args.calls, args.won, args.reason, today)
    print(f"{ai_ops.LIMIT_SCOPES[args.scope]} {args.key} 한도: 하루 {args.calls or '-'}회, {args.won or '-'}원.")
    return 0


def _dev(conn, args, today: dt.date, calendar, fees, environ) -> int:
    """`dev …` 개발 요청 (R-158): 화면 STP-9500(현업)·9510(IT)과 같은 함수예요. `dev deploy`는 운영 폴더에서 돌려요."""
    from . import ai_ops
    w = args.what
    if w == "list":
        from .approval import actor
        found = dev.requests(conn, day_from=args.date_from or today, day_to=args.date_to or today, with_open=True,
                             requested_by=actor() if args.mine else None)
        print(f"개발 요청 {len(found)}건 (끝나지 않은 요청은 기간과 상관없이)" if found else "개발 요청이 없어요")
        for r in found:
            print(f"  {r.label} {dev.STATUSES[r.status]:7} ({dev.stage_text(r.status)}) · {dev.CATEGORIES[r.category]}"
                  f" · {r.title} · 요청 {r.requested_by} {r.requested_on}" + (f" · 담당 {r.assignee}" if r.assignee else "")
                  + (f" · 검수 {r.tester}" if r.tester else ""))
        return 0
    if w == "show":
        r = dev.get(conn, args.request)
        if args.save or args.evidence is not None:
            if not (args.save and args.evidence is not None):
                raise dev.DevError("첨부를 꺼낼 때는 --save 경로와 --evidence 번호를 함께 넣어요")
            name, data = dev.evidence_file(conn, args.evidence)
            with open(args.save, "wb") as f:
                f.write(data)
            print(f"{name} ({len(data):,}바이트)를 {args.save}에 꺼냈어요.")
            return 0
        print(dev.request_text(r))
        print(f"\n상태: {dev.STATUSES[r.status]} ({dev.stage_text(r.status)})")
        print("\n단계 이력")
        for _, status, msg, assignee, tester, jd, jn, tv, same, by, at in dev.events(conn, r.no):
            extra = " · ".join(x for x in (f"담당 {assignee}" if assignee else "", f"검수 {tester}" if tester else "",
                                           f"{jd:%Y%m%d}-{ai_ops.job_label(jn)}" if jn else "",
                                           f"요청서 {tv}판" if tv else "", "개발자 승인" if same else "") if x)
            print(f"  {at:%Y-%m-%d %H:%M} {by} · {dev.STATUSES[status]}" + (f" · {msg}" if msg else "")
                  + (f" · {extra}" if extra else ""))
        found = dev.interpretations(conn, r.no)
        if found:
            it = found[-1]
            print(f"\n가장 새 해석서 {it.version}판 ({dev.INTERPRETATION_STATUSES[it.status]}, 소스 {it.source_commit})")
            print(it.body)
        ev = dev.evidence(conn, r.no)
        if ev:
            print("\n증적")
        for eid, kind, title, body, url, fname, size, digest, by, at in ev:
            print(f"  [{eid}] {at:%Y-%m-%d %H:%M} {by} · {dev.EVIDENCE[kind]}" + (f" · {title}" if title else "")
                  + (f" · {url}" if url else "") + (f" · {fname} {size:,}바이트 sha256 {digest[:12]}" if fname else ""))
        recs = dev.records(conn, r.no)
        if recs:
            print("\n개발 기록")
        for _, kind, iv, opt, body, pr, branch, commit, migs, spec, erd, verify, by, at in recs:
            parts = [f"해석서 {iv}판 대안 {opt}" if iv else "", f"PR #{pr}" if pr else "", branch, commit,
                     f"마이그레이션 {len(migs)}개" if migs else "", f"스펙 v{spec}" if spec else "",
                     f"ERD v{erd}" if erd else "", ("verify OK" if verify.get("ok") else "") if verify else "",
                     " ".join((body or "").split())[:80]]
            print(f"  {at:%Y-%m-%d %H:%M} {by} · {dev.RECORDS[kind]} · " + " · ".join(x for x in parts if x))
        return 0
    if w == "new":
        r = dev.add(conn, args.title, args.category, _text_arg(args.body), today, related=args.related,
                    due_date=args.due)
        print(f"{r.label}로 요청했어요. IT가 확인해 접수하면 요청서는 잠겨요 (개발 관리 STP-9510).")
        return 0
    if w == "edit":
        r = dev.edit(conn, args.request, args.title, args.category, _text_arg(args.body), today, related=args.related,
                     due_date=args.due)
        print(f"{r.label} 요청서를 {r.version}판으로 고쳤어요. 지금 상태 {dev.STATUSES[r.status]}.")
        return 0
    if w == "accept":
        r = dev.accept(conn, args.request, today, assignee=args.assignee, message=args.message)
        print(f"{r.label}을 접수했어요 (담당 {r.assignee}). 다음은 dev ai 또는 dev skip이에요.")
        return 0
    steps = {"return": dev.ret, "reject": dev.reject, "cancel": dev.cancel, "skip": dev.skip_ai}
    if w in steps:
        r = steps[w](conn, args.request, args.reason, today)
        print(f"{r.label}: {dev.STATUSES[r.status]}.")
        return 0
    if w == "ai":
        r = dev.request_ai(conn, args.request, today, note=_text_arg(args.note))
        print(f"{r.label} 해석을 {r.job_date:%Y%m%d}-{ai_ops.job_label(r.job_no)}로 맡겼어요. `ai worker`가 소스를 읽고"
              " 해석서를 써요 (코드는 고치지 않아요).")
        return 0
    if w == "design":
        r = dev.design(conn, args.request, _text_arg(args.body), today, interpretation=args.interpretation,
                       option=args.option)
        print(f"{r.label} 설계를 확정했어요. 다음은 dev develop이에요.")
        return 0
    if w == "develop":
        r = dev.develop(conn, args.request, today, pr_no=args.pr, branch=args.branch, message=args.message)
        print(f"{r.label} 개발을 시작했어요. 끝나면 dev test-request.")
        return 0
    if w == "pr":
        r = dev.add_pr(conn, args.request, today, pr_no=args.pr, branch=args.branch, commit=args.commit, note=args.note)
        print(f"{r.label}에 개발 기록을 남겼어요.")
        return 0
    if w == "test-request":
        r = dev.request_test(conn, args.request, today, tester=args.tester, message=args.message)
        print(f"{r.label} 테스트를 {r.tester}에게 요청했어요.")
        return 0
    if w in ("pass", "fail"):
        r = dev.test_result(conn, args.request, w == "pass", args.message if w == "pass" else args.reason, today)
        print(f"{r.label}: {dev.STATUSES[r.status]}.")
        return 0
    if w == "approve":
        r = dev.approve_release(conn, args.request, today, message=args.message)
        print(f"{r.label} 배포를 승인했어요. 운영 PC에서 git pull·db-migrate 뒤에 dev deploy {r.label}.")
        return 0
    if w == "close":
        r = dev.close(conn, args.request, today, message=args.message)
        print(f"{r.label}을 끝냈어요.")
        return 0
    if w == "evidence":
        data, name = None, ""
        if args.file:
            import pathlib
            path = pathlib.Path(args.file)
            data, name = path.read_bytes(), path.name
        eid = dev.add_evidence(conn, args.request, args.kind, today, title=args.title, body=_text_arg(args.body),
                               url=args.url, file_name=name, data=data)
        print(f"{dev.label(dev.parse_no(args.request))}에 {dev.EVIDENCE[args.kind]} 증적 [{eid}]을 남겼어요.")
        return 0
    return _dev_deploy(conn, args, today, calendar, fees, environ)


def _dev_deploy(conn, args, today: dt.date, calendar, fees, environ) -> int:
    """`dev deploy DR-xxxx`: 이 폴더의 커밋, 이 DB에 적용된 마이그레이션, 스펙·ERD 판, 원장 무결성 점검(verify)을 모아 배포 기록으로
    남겨요. verify에 문제가 있으면 남기지 않아요 (배포 완료가 되지 않아요)."""
    from . import dev_tools
    from .ops import load_instruments
    from .store.integrity import integrity_report
    root = dev_tools.source_root(environ)
    commit = (args.commit or dev_tools._git(root, "rev-parse", "HEAD")).strip()
    if not commit:
        raise dev.DevError(f"{root}의 git 커밋을 읽지 못했어요. --commit으로 넣어 주세요")
    if mg.pending(conn, mg.discover()):
        raise dev.DevError("이 DB에 아직 적용하지 않은 마이그레이션이 있어요. db-migrate --apply 뒤에 남겨요")
    migrations = [f"{v:04d}_{name}" for v, (name, _c) in sorted(mg.applied(conn).items())]
    checks = integrity_report(conn, calendar, fees, load_instruments(conn))
    bad = [c for c in checks if not c.ok]
    _print_checks(checks)
    verify = {"ok": not bad, "checks": len(checks), "bad": len(bad)}
    r = dev.deploy(conn, args.request, today, commit=commit, migrations=migrations,
                   spec_version=dev_tools.spec_version(root), erd_version=dev_tools.erd_version(root), verify=verify,
                   note=args.note)
    print(f"{r.label}: 운영 배포를 남겼어요 (커밋 {commit[:8]}, 마이그레이션 {len(migrations)}개, verify {len(checks)}개 이상 없음)."
          " 요청자가 확인하고 dev close.")
    return 0


def _ai_provider(args):
    """녹화 답(--replay) 또는 Claude API. 준비가 안 되면 (None, 오류 글)."""
    from . import ai_worker
    if args.replay:
        return ai_worker.ReplayProvider.from_file(args.replay), ""
    try:
        return ai_worker.AnthropicProvider(), ""
    except ImportError:
        return None, "오류: Anthropic SDK가 없어요. pip install -e .[ai] 로 설치해 주세요."
    except Exception as e:      # 인증 정보가 없을 때 SDK가 내는 오류 (키 값은 담기지 않아요)
        return None, (f"오류: Claude API에 연결할 준비가 안 됐어요 ({type(e).__name__}). ant auth login으로 로그인하거나"
                      " 이 창에 ANTHROPIC_API_KEY를 넣어 주세요.")


def _ai_worker(environ, calendar, fees, args, connect) -> int:
    """`ai worker` (R-129): 화면·주문과 따로 도는 작업자. 키는 이 PC의 로그인(ant auth login)이나 ANTHROPIC_API_KEY."""
    from . import ai_worker
    from .agent_tools import ReadTools
    from .ui.app import sample_today
    dsn = mcp_database_url(environ, args.sample) if args.sample else database_url(environ)
    if not dsn:
        print("오류: 샘플 DB 주소가 없어요. MINISTP_SAMPLE_DATABASE_URL을 넣어 주세요.")
        return 1
    provider, why = _ai_provider(args)
    if provider is None:
        print(why)
        return 1
    today = sample_today(dsn) if args.sample else dt.date.today
    tools = ReadTools(dsn, calendar, fees, today=today)
    print(f"AI 작업자 시작 ({provider.name}, {'샘플 DB' if args.sample else '운영 DB'}). 끝낼 때 Ctrl+C")
    with connect(dsn, autocommit=True) as conn:
        require_current_schema(conn)
        done = ai_worker.serve(conn, provider, read_tools=tools, once=args.once, poll_seconds=args.poll, today=today)
    print(f"처리한 작업 {done}건.")
    return 0


def _ai_try(environ, calendar, fees, args, connect, today: dt.date) -> int:
    """`ai try` (R-166): 전략 문장을 맡기고 작업자를 이 자리에서 한 번 돌려 번역 결과를 보여 줘요.
    작업·호출 기록·초안 버전·블록 요청서는 `ai submit` + `ai worker`와 똑같이 남아요(승인은 다른 사람이 STP-8100에서)."""
    from . import ai_ops, ai_worker
    from . import strategy_ops as so
    from .agent_tools import ReadTools
    from .ui.app import sample_today
    if not args.text:
        print("오류: 번역할 문장(또는 --answer의 답)을 넣어 주세요.")
        return 1
    if not args.answer and bool(args.name) == bool(args.strategy):
        print("오류: 새 전략이면 --name 전략명, 있는 전략이면 --strategy 전략ID 가운데 하나를 넣어 주세요.")
        return 1
    dsn = mcp_database_url(environ, args.sample) if args.sample else database_url(environ)
    if not dsn:
        print("오류: 샘플 DB 주소가 없어요. MINISTP_SAMPLE_DATABASE_URL을 넣어 주세요.")
        return 1
    provider, why = _ai_provider(args)
    if provider is None:
        print(why)
        return 1
    today_fn = sample_today(dsn) if args.sample else (lambda: today)
    today = today_fn()
    tools = ReadTools(dsn, calendar, fees, today=today_fn)
    with connect(dsn, autocommit=True) as conn, audit.acting_as("CLI"):
        require_current_schema(conn)
        try:
            if args.answer:
                job = ai_ops.answer(conn, *_job_key(args.answer, today), _text_arg(args.text), today)
            else:
                sid = args.strategy or so.add(conn, args.account, args.name, today)
                job = ai_ops.submit(conn, "TRANSLATE", _text_arg(args.text), today, strategy_id=sid)
        except (so.StrategyError, ai_ops.AiError) as e:
            print(f"오류: {e}")
            return 1
        print(f"{job.job_date:%Y%m%d}-{job.label} 전략 번역을 맡겼어요 ({job.strategy_id}, {provider.name}).")
        ai_worker.serve(conn, provider, read_tools=tools, once=True, today=today_fn, log=lambda *_: None)
        _print_translation(conn, ai_ops.get_job(conn, job.job_date, job.job_no))
    return 0


def _print_translation(conn, job) -> None:
    """번역 결과를 사람이 읽는 모양으로: 초안이면 규칙 표와 문장 대응, 질문이면 질문과 답하는 법, 블록이 없으면 블록 대기."""
    from . import ai_ops, blocks
    from . import strategy_ops as so
    r = job.result or {}
    label = f"{job.job_date:%Y%m%d}-{job.label}"
    print(f"결과: {ai_ops.STATUSES[job.status]} · {job.message}")
    if job.status == "QUESTION":
        for q in r.get("questions") or [job.message]:
            print(f"  질문: {q}")
        print(f'답하려면: ai try --answer {label} "답" (화면은 AI 작업함 STP-9100)')
    elif r.get("status") == "draft":
        spec = r["spec"]
        print(f"초안 명세 ({so.KINDS[spec['kind']]}, 해시 {r['spec_hash'][:8]}…)"
              + (f" → {job.strategy_id} v{r['version']} 작성 중" if r.get("version") else ""))
        for block, item, value in so.rules(spec):
            print(f"  {block:5} {item:10} {value}")
        for m in r.get("mapping") or []:
            print(f"  \"{m.get('quote')}\" → {m.get('field')}" + (f" = {m.get('value')}" if m.get("value") else ""))
        if r.get("note"):
            print(f"  비고: {r['note']}")
        print("승인 요청은 운용역이, 승인은 다른 승인권자가 해요 (STP-8100, strategy request·approve). 실험은 strategy lab.")
    elif r.get("status") == "blocked":
        for rid in r.get("requests") or []:
            b = blocks.get(conn, rid)
            print(f"  블록 요청 {b.request_id} {b.block_code} ({blocks.KINDS[b.block_kind]}) · {b.summary}"
                  f" · 기다리는 전략 {b.strategies}")
        if job.strategy_id:
            s = so.get(conn, job.strategy_id)
            print(f"전략 {s.strategy_id}: {so.STATUSES[s.status]}. 블록이 생기면 같은 문장으로 다시 번역해요 (block list).")
    if job.status == "FAILED":
        print("실패 내용은 ai show와 호출 기록(ai calls, STP-9310)에서 봐요.")


def _mandate_run(conn, books, calendar, started: dt.datetime) -> int:
    """`mandate run` (R-132): 위임 중인 전략의 오늘 신호 → 결재 요청 → 한도 안이면 위임 승인자 이름으로 승인."""
    from . import basket, mandates
    today = started.date()
    pf = basket.load_portfolio(books, conn, today, started)
    found = mandates.run(books, pf, today, calendar, started)
    if not found:
        print(f"계좌 {books.account_id}에 위임 중인 전략이 없어요.")
    for r in found:
        print(f"{r.mandate_id} {r.strategy_id}: {r.outcome} · {r.message}"
              + (f" (요청 {', '.join(str(k) for k in r.keys)})" if r.keys else ""))
    return 0


def _strategy_signal(conn, books, args, calendar, started: dt.datetime) -> int:
    """`strategy signal [--request 전략ID]` (R-128): 운용 중인 전략의 오늘 신호, 또는 그 신호를 결재 요청으로."""
    from . import basket
    from . import strategy_ops as so
    today = started.date()
    pf = basket.load_portfolio(books, conn, today, started)
    if args.request:
        keys, sig = so.request_signal(books, pf, args.request, today, calendar, started)
        print(f"{sig.strategy.strategy_id} v{sig.version.version} 신호를 결재 요청했어요: {keys[0].trade_date} 주문"
              f" 바스켓 요청 {keys[0].request_no} ({len(sig.orders)}줄, 시장가). 다른 승인자가 승인하면 run이 보내요.")
        return 0
    found = so.signals(books, pf, today, calendar, started)
    if not found:
        print(f"계좌 {books.account_id}에 운용 중인 전략이 없어요.")
        return 0
    print(f"계좌 {books.account_id} 오늘 신호 ({today}, 계산 기준 {pf.price_basis or '가격 없음'}, 총자산 {pf.total_assets:,})"
          + (" · 장중이라 결재 요청은 장 마감 뒤에" if found[0].intraday else ""))
    sides = {"BUY": "매수", "SELL": "매도", None: "-"}
    for sig in found:
        print(f"{sig.strategy.strategy_id} {sig.strategy.name} v{sig.version.version}: {sig.summary}"
              + (f" · 묶음 검증 {sig.check}" if sig.check else "") + (f" · 이미 요청 {sig.requested}" if sig.requested else ""))
        for ln in sig.lines:
            print(f"  {sides[ln.side]} {ln.symbol} {ln.name} {ln.qty:,}주 × {ln.price or 0:,} · 비중 {ln.weight}% → {ln.after}%"
                  f" (목표 {ln.target}%)" + (f" · {ln.note}" if ln.note else ""))
    if any(s.can_request for s in found):
        print("결재 요청으로 올리려면 strategy signal --request 전략ID")
    return 0


def _books(conn, args, today: dt.date, calendar=None, fees=None) -> int:
    """`book list | add | ratio-* | unassigned | assign | fixes | fix | fix-approve | fix-reject | guide | budgets |
    cash | cash-move | cash-moves` (R-120)."""
    from . import allocation
    if args.what == "unassigned":
        rows = allocation.unallocated(conn, args.account)
        if not rows:
            print(f"계좌 {args.account}에 장부를 정하지 않은 체결이 없어요.")
        for u in rows:
            print(f"{u.exec_id} {u.trade_date} {u.symbol} {'매수' if u.side == 'BUY' else '매도'} {u.qty:,}주"
                  " · 결재 요청 없이 낸 주문 (book assign으로 규칙대로 확정)")
        return 0
    if args.what == "cash":
        books = load_books(conn, calendar, fees, args.account)
        bl = allocation.book_ledger(conn, books.ledger, args.account)
        c = allocation.book_cash(books.ledger, bl)
        for b, amt in sorted(c.books.items()):
            print(f"{b} {bl.books[b].name}: 예치금 {amt:,}원")
        if c.unassigned:
            print(f"장부 미지정: {c.unassigned:,}원 (장부를 남기기 전에 기록한 입출금·대체·조정)")
        print(f"계좌 {args.account} 예치금 {c.account:,}원" + ("" if c.ok else
              f" · 장부 합계 {sum(c.books.values()) + c.unassigned:,}원과 달라요. verify로 확인해 주세요."))
        for m in books.ledger.book_cash_moves().values():
            print(f"  {m.date} BM-{m.move_id} {m.from_book} → {m.to_book} {m.amount:,}원 ({m.memo})")
        return 0 if c.ok else 1
    if args.what == "guide":
        allocation.assign_book_guide(conn, args.book_id, args.guide_id, args.effective_from or today, args.reason, today)
        gid, since = allocation.book_guide_on(conn, args.book_id, args.effective_from or today)
        print(f"장부 지침 매핑: {args.book_id} → {gid} ({since}부터). 결재 요청 때 이 장부 몫의 투자 합계·하루 매수를 검사해요.")
        return 0
    if args.what == "budgets":
        books = load_books(conn, calendar, fees, args.account)
        for x in allocation.book_budgets(conn, books.ledger, args.account, today).values():
            lim = (f"투자 합계 {x.used:,} / {x.total_limit:,}원" if x.total_limit is not None else f"투자 합계 {x.used:,}원 (한도 없음)")
            day = (f" · 오늘 매수 {x.bought_today + x.pending_buy:,} / {x.daily_limit:,}원" if x.daily_limit is not None else "")
            print(f"{x.book_id} 지침 {x.guide_id} {x.guide_name} · {lim}{day}")
        return 0
    if args.what == "cash-move":
        from . import cash
        books = load_books(conn, calendar, fees, args.account)
        r = cash.request_book_move(books, args.date or today, args.from_book, args.to_book, args.amount, args.memo,
                                   today)
        print(f"장부 간 자금 대체 요청: {r.move_date} {r.label} {r.from_book} → {r.to_book} {r.amount:,}원. "
              "요청한 사람이 아닌 승인 권한자가 승인해야 기록되고, 결정 전에는 그날 마감이 막혀요.")
        return 0
    if args.what == "cash-moves":
        from . import cash
        rows = cash.book_move_requests(conn, args.account)
        if not rows:
            print(f"계좌 {args.account}에 장부 간 자금 대체 요청이 없어요.")
        for r in sorted(rows, key=lambda r: (r.status != "PENDING", r.move_date, r.move_no)):
            tail = f" · {r.decided_by} {r.decision_reason or ''}".rstrip() if r.decided_by else ""
            done = f" · BM-{r.move_id}" if r.move_id else ""
            print(f"{r.move_date} {r.label} {cash.MOVE_STATUSES[r.status]} · {r.from_book} → {r.to_book} {r.amount:,}원"
                  f" · {r.requested_by}: {r.memo}{tail}{done}")
        return 0
    if args.what == "fixes":
        rows = allocation.fixes(conn, args.account)
        if not rows:
            print(f"계좌 {args.account}에 배분 정정이 없어요.")
        for f in sorted(rows, key=lambda f: (f.status != "PENDING", f.fix_date, f.fix_no)):
            tail = f" · {f.decided_by} {f.decision_reason or ''}".rstrip() if f.decided_by else ""
            print(f"{f.fix_date} {f.label} {allocation.FIX_STATUSES[f.status]} · {f.exec_id} {f.from_book} → {f.to_book}"
                  f" {f.qty:,}주 · {f.requested_by}: {f.reason}{tail}")
        return 0
    if args.what == "fix":
        books = load_books(conn, calendar, fees, args.account)
        f = allocation.request_fix(conn, books.ledger, args.account, args.exec_id, args.from_book, args.to_book,
                                   args.qty, args.reason, today)
        print(f"배분 정정 요청: {f.fix_date} {f.label} {f.from_book} → {f.to_book} {f.qty:,}주. "
              "요청한 사람이 아닌 승인 권한자가 승인해야 장부에 반영되고, 결정 전에는 그날 마감이 막혀요.")
        return 0
    if args.what in ("fix-approve", "fix-reject"):
        books = load_books(conn, calendar, fees, args.account)
        no = int(str(args.fix_no).upper().lstrip("F") or 0)
        f = allocation.decide_fix(conn, books.ledger, args.account, args.fix_date, no, args.what == "fix-approve",
                                  args.reason, today)
        print(f"배분 정정 {f.label} {allocation.FIX_STATUSES[f.status]}: {f.from_book} → {f.to_book} {f.qty:,}주"
              + (". 장부별 원장에 반영됐어요." if f.status == "APPROVED" else ". 장부는 그대로예요."))
        return 0
    if args.what == "assign":
        books = load_books(conn, calendar, fees, args.account)
        done = allocation.assign_execution(conn, books.ledger, args.account, args.exec_id, args.reason, today)
        print(f"규칙대로 확정: {args.exec_id} → " + ", ".join(f"{b} {q:,}주" for b, q in done.items())
              + ". 확정은 바꾸지 못하고 확정한 사람·사유가 체결 배분에 남아요.")
        return 0
    if args.what == "add":
        b = allocation.add_book(conn, args.account, args.purpose, args.name, opened_on=args.opened_on or today,
                                fund_source=args.source, book_id=args.book_id)
        print(f"장부 등록: {b.book_id} {b.name} (계좌 {b.account_id}, 법인 {b.company_id}, "
              f"{b.purpose} {allocation.PURPOSES[b.purpose]}, 자금 출처 {b.fund_source}, {b.opened_on}부터)")
        print("보유 목적은 바꾸지 못해요. 주문 요청 때 request add --alloc 으로 이 장부 몫을 적어요.")
        return 0
    if args.what == "create":
        b = allocation.create_book(conn, args.company_id.upper(), args.purpose, args.name,
                                   opened_on=args.opened_on or today, fund_source=args.source, book_id=args.book_id)
        print(f"장부 등록: {b.book_id} {b.name} (법인 {b.company_id}, {b.purpose} {allocation.PURPOSES[b.purpose]}, "
              f"자금 출처 {b.fund_source}, {b.opened_on}부터). 계좌에는 book map {b.book_id} --account 계좌ID 로 매핑해요.")
        return 0
    if args.what == "map":
        b = allocation.map_book(conn, args.account, args.book_id, args.reason)
        print(f"장부 매핑: {b.book_id} {b.name} → 계좌 {b.account_id}. 이 계좌 주문의 장부 배분에 쓸 수 있어요.")
        return 0
    if args.what == "unmap":
        b = allocation.unmap_book(conn, args.account, args.book_id, args.reason)
        print(f"장부 매핑 해제: {b.book_id} {b.name}는 계좌 {args.account}에서 빠지고 법인 {b.company_id} 아래 그대로 있어요.")
        return 0
    if args.what == "ratio-add":
        r = allocation.add_ratio(conn, args.account, args.name, allocation.parse_ratio(args.spec),
                                 make_default=args.default)
        print(f"배분 비율표 등록: {r.ratio_id} {r.name} (계좌 {r.account_id}): {r.text()}"
              + (" · 계좌 기본" if r.is_default else ". 계좌 기본으로 쓰려면 book ratio-default " + r.ratio_id))
        return 0
    if args.what == "ratio-default":
        none = args.ratio_id.lower() == "none"
        r = allocation.set_default(conn, args.account, None if none else args.ratio_id)
        print(f"계좌 {args.account} 기본 비율표: " + ("없음. 장부를 정하지 않은 매수 줄은 기본 장부 몫이에요." if r is None
                                                   else f"{r.ratio_id} {r.name} ({r.text()})"))
        return 0
    if args.what == "ratio-stop":
        r = allocation.stop_ratio(conn, args.account, args.ratio_id)
        print(f"비율표 사용 중지: {r.ratio_id} {r.name}. 이미 나눈 요청 줄은 그대로예요.")
        return 0
    if args.what == "ratios":
        rows = allocation.ratios(conn, args.account)
        if not rows:
            print(f"계좌 {args.account}에 배분 비율표가 없어요. 장부를 정하지 않은 매수 줄은 기본 장부 몫이에요.")
        for r in rows:
            print(f"{r.ratio_id} {r.name}: {r.text()}" + (" · 계좌 기본" if r.is_default else "")
                  + ("" if r.in_use else " · 사용 중지"))
        return 0
    rows = allocation.books(conn, account_id=args.account)
    if not rows:
        print("장부가 없어요.")
    for b in rows:
        print(f"{b.book_id} {b.name}: 계좌 {b.account_id or '매핑 안 됨'}, 법인 {b.company_id}, {b.purpose}, 자금 출처 {b.fund_source}, "
              f"{b.opened_on}부터" + (" · 기본 장부" if b.is_default else ""))
    return 0


def _companies(conn, args, today: dt.date) -> int:
    if args.what == "add":
        add_company(conn, args.company_id, args.alias, erp_code=args.erp_code, effective_from=today,
                    legal_name=args.name)
        print(f"법인 등록: {args.company_id} {args.name or args.alias}"
              + (f" (ERP 회사코드 {args.erp_code}, {today}부터)" if args.erp_code else
                 ". ERP로 전표를 보낼 법인이면 company erp-code로 회사코드를 정해 주세요."))
        return 0
    if args.what == "erp-code":
        day = args.effective_from or today
        set_erp_code(conn, args.company_id, args.erp_code, day, args.reason)
        print(f"법인 {args.company_id} ERP 회사코드: {args.erp_code} ({day}부터). 이전 코드는 이력에 남아 있어요.")
        return 0
    if args.what == "profile":
        day = args.effective_from or today
        p = set_profile(conn, args.company_id, day, args.reason, legal_name=args.name, biz_reg_no=args.biz_no,
                        fiscal_end_month=args.fiscal_end)
        print(f"법인 {args.company_id} 정보: {p.legal_name}, 사업자등록번호 {_biz_no(p.biz_reg_no)}, "
              f"결산 {p.fiscal_end_month}월 ({day}부터). 이전 정보는 이력에 남아 있어요.")
        return 0
    for cid, alias, n in conn.execute(
            "select c.company_id, c.alias, count(t.account_id) from companies c"
            " left join trading_accounts t using (company_id) group by 1, 2 order by 1"):
        code, p = erp_code_on(conn, cid, today), profile_on(conn, cid, today)
        who = (f"{p.legal_name} (별칭 {alias}), 결산 {p.fiscal_end_month}월" if p else
               f"{alias} (법인 정보 없음: company profile로 법인명을 정해 주세요)")
        print(f"{cid} {who}: 계좌 {n}개, ERP 회사코드 {code or '없음'}")
    return 0


def _biz_no(no: str | None) -> str:
    return f"{no[:3]}-{no[3:5]}-{no[5:]}" if no else "없음"


def _dividends(conn, args, calendar) -> int:
    """`dividend list | add | cancel`."""
    if args.what == "add":
        try:
            a = rights.add_dividend(conn, args.symbol, args.record, args.pay, args.per_share, args.note)
        except ArithmeticError:
            raise OpsError(f"주당 배당금은 숫자예요. 받은 값: {args.per_share}") from None
        print(f"권리 등록 {a.ref}: {a.symbol} 현금배당 주당 {rights._won(a.amount_per_share)}원, "
              f"기준일 {a.record_date}, 지급일 {a.pay_date}")
        print(f"각 계좌의 daily가 {a.accrual_date(calendar)}부터 기준일 보유분을 미수배당금으로 인식하고, "
              "지급일에 세금을 떼고 입금으로 기록해요.")
        return 0
    if args.what == "cancel":
        a = rights.cancel_action(conn, args.action_id, args.reason)
        print(f"권리 취소 {a.ref}: {a.symbol} 기준일 {a.record_date}. 등록 행은 그대로 두고 취소 행을 더했어요.")
        print("이미 인식한 계좌는 다음 daily가 인식을 되돌려요.")
        return 0
    actions, booked = rights.list_actions(conn), rights.account_dividends(conn)
    names = dict(conn.execute("select symbol, name from instruments").fetchall())
    for a in actions:
        print(f"{a.ref}  {a.symbol} {names.get(a.symbol, '')}: 주당 {rights._won(a.amount_per_share)}원, "
              f"기준일 {a.record_date}, 지급일 {a.pay_date}" + (f"  [취소: {a.cancel_reason}]" if a.canceled else "")
              + (f"  ({a.note})" if a.note else ""))
        for acct, _, _, qty, accrued, accrued_on, paid_gross, tax, paid_on, canceled_on, status in (
                r for r in booked if r[1] == a.action_id):
            line = f"    {acct}: " + (f"{qty:,}주, 인식 {accrued:,}원 ({accrued_on})" if accrued_on else "인식 없음")
            if status == "PAID":
                line += f", 입금 {paid_gross - tax:,}원 (세전 {paid_gross:,}, 세금 {tax:,}, {paid_on})"
            elif status == "CANCELED":
                line += f", 인식 취소 ({canceled_on})"
            print(line)
    if not actions:
        print("등록된 권리가 없어요. dividend add 종목코드 --record 기준일 --pay 지급일 --per-share 주당배당금")
    return 0


def _share_changes(conn, args) -> int:
    """`share-change list | split | bonus | cancel` (R-126)."""
    if args.what == "split":
        a = rights.add_split(conn, args.symbol, args.date, args.shares_from, args.shares_to, args.note)
        print(f"권리 등록 {a.ref}: {a.symbol} 분할·병합 {a.ratio_text}, 효력일 {a.pay_date}")
        print("각 계좌가 효력일의 첫 주문·체결 전에(늦어도 그날 daily에서) 보유 수량을 바꿔요. 장부금액은 그대로예요.")
        return 0
    if args.what == "bonus":
        a = rights.add_bonus(conn, args.symbol, args.record, args.listing, args.per_share, args.note, per=args.per)
        print(f"권리 등록 {a.ref}: {a.symbol} 무상증자·주식배당 {a.ratio_text}, 기준일 {a.record_date}, 신주 상장일 {a.pay_date}")
        print("각 계좌가 상장일에 기준일 결제 보유분에 비례한 신주를 보유 수량에 더해요. 장부금액은 그대로예요.")
        return 0
    if args.what == "cancel":
        a = rights.cancel_action(conn, args.action_id, args.reason)
        print(f"권리 취소 {a.ref}: {a.symbol} {rights.SHARE_ACTION_NAMES.get(a.action_type, a.action_type)}. "
              "등록 행은 그대로 두고 취소 행을 더했어요.")
        return 0
    actions, booked = rights.list_share_actions(conn), rights.account_share_changes(conn)
    names = dict(conn.execute("select symbol, name from instruments").fetchall())
    for a in actions:
        when = f"효력일 {a.pay_date}" if a.action_type == "SPLIT" else f"기준일 {a.record_date}, 신주 상장일 {a.pay_date}"
        print(f"{a.ref}  {a.symbol} {names.get(a.symbol, '')}: {rights.SHARE_ACTION_NAMES[a.action_type]} {a.ratio_text}, "
              f"{when}" + (f"  [취소: {a.cancel_reason}]" if a.canceled else "") + (f"  ({a.note})" if a.note else ""))
        for acct, _, _, _, _, booked_on, base, delta in (r for r in booked if r[1] == a.action_id):
            print(f"    {acct}: 대상 {base:,}주에 {delta:+,}주 ({booked_on} 반영)")
    if not actions:
        print("등록된 수량 변경 권리가 없어요. share-change split 종목코드 --date 효력일 --from 1 --to 5, "
              "share-change bonus 종목코드 --record 기준일 --listing 신주상장일 --per-share 0.2")
    return 0


CASH_KIND_NAMES = {"DEPOSIT": "입금", "WITHDRAWAL": "출금", "TRANSFER_IN": "대체 입금", "TRANSFER_OUT": "대체 출금"}


def _cash(conn, args, books, calendar, fees, today: dt.date) -> int:
    """`cash list | deposit | withdraw | transfer` on the books of `--account`."""
    led, acct = books.ledger, books.account_id

    def units(m) -> str:
        return f"좌수 {m.units:+,}좌 (기준가 {m.nav_per_1000} 적용)"

    if args.what == "list":
        print(f"예수금 D+0 {led.cash_balance():,}  결제 후 {led.projected_cash():,}  "
              f"출금가능 {led.withdrawable():,}  좌수 {led.units:,}")
        for m in led.cash_movements():
            other = ""
            if m.transfer_id is not None:
                other = f" TR-{m.transfer_id} " + ("← " if m.amount > 0 else "→ ") + m.counter_account
            print(f"  {m.date}  {CASH_KIND_NAMES[m.kind]}{other}  {m.amount:+,}원  {units(m)}")
        if not led.cash_movements():
            print("입출금 기록이 아직 없어요.")
        return 0
    day = args.date or today
    if args.what == "transfer":
        to = load_books(conn, calendar, fees, args.to)
        t, sent, got = cash.transfer(books, to, day, args.amount, args.memo, today, args.from_book, args.to_book)
        print(f"[{day}] 대체 {t.ref}: {t.from_account} → {t.to_account} {t.amount:,}원")
        print(f"  {t.from_account}: 예수금 {led.cash_balance():,}원, {units(sent)}")
        print(f"  {t.to_account}: 예수금 {to.ledger.cash_balance():,}원, {units(got)}")
    elif args.what == "deposit":
        m = cash.deposit(books, day, args.amount, args.memo, today, args.book)
        print(f"[{day}] 입금 {args.amount:,}원 ({acct}): 예수금 {led.cash_balance():,}원, {units(m)}")
    else:
        m = cash.withdraw(books, day, args.amount, args.memo, today, args.book)
        print(f"[{day}] 출금 {args.amount:,}원 ({acct}): 예수금 {led.cash_balance():,}원, "
              f"출금가능 {led.withdrawable():,}원, {units(m)}")
    print("증권사 잔고와는 다음 daily의 대사에서 맞춰 봐요. 오늘 기준가를 이미 산출했다면 daily가 다시 산출해요.")
    return 0


def _adjust(conn, args, books, today: dt.date) -> int:
    """`adjust list | add | cancel` on the books of `--account`."""
    from . import codes
    names = {code: name for code, name, *_ in codes.list_codes(conn, "ADJUSTMENT_REASON")}

    def said(a) -> str:
        tax = f"세전 {a.amount:+,}원, 세금 {a.tax:,}원, " if a.tax else ""
        return f"{a.ref} {names.get(a.reason, a.reason)}: {tax}예수금 {a.cash:+,}원"

    if args.what == "list":
        booked = books.ledger.adjustments().values()
        for a in booked:
            print(f"  {a.date}  {said(a)}  ({a.memo})"
                  + (f"  불일치 행 {a.recon_result_id}" if a.recon_result_id is not None else "")
                  + (f"  [취소 {a.canceled_on}: {a.cancel_memo}]" if a.canceled_on else ""))
        if not booked:
            print("수동 조정이 아직 없어요. adjust add 사유 금액 --memo 메모")
        return 0
    day = args.date or today
    if args.what == "add":
        a = adjustments.add(books, day, args.reason, args.amount, args.tax, args.memo, args.result_id, today,
                            confirmed=args.confirm, book=args.book)
        print(f"[{day}] 조정 {said(a)} ({books.account_id})")
    else:
        a = adjustments.cancel(books, args.adjustment_id, day, args.reason, today)
        print(f"[{day}] 조정 취소 {a.ref} ({books.account_id}): 예수금 {-a.cash:+,}원. 조정 전표는 그대로 두고 반대 전표를 더했어요.")
    print(f"예수금 {books.ledger.cash_balance():,}원. 증권사 잔고와는 다음 daily의 대사에서 맞춰 봐요.")
    return 0


def _close_check(conn, calendar, fees, today: dt.date, day: dt.date, account_id: str, command: str,
                 quiet: bool = False) -> int:
    """마감 점검 (STP-2400) for one day, kept in the check history (R-105). After `daily` and `close` it prints one
    line; a failure to keep it is said and does not undo what the command did."""
    from . import closeboard as cb
    from . import queries as q
    try:
        steps = q.close_day_steps(conn, calendar, fees, today, day, account_id)
        check_id = cb.record(conn, account_id, day, steps, command)
    except KeyError as e:
        print(f"마감 점검: {e.args[0]}")
        return 0 if quiet else 1
    except psycopg.Error as e:
        print(f"마감 점검 결과를 이력에 남기지 못했어요: {e}")
        return 0 if quiet else 1
    state = cb.day_state(steps)
    print(f"마감 점검 [{day}] {state}: 필수 단계 {cb.required(steps)}개 중 {cb.finished(steps)}개 끝남"
          f" (점검 이력 {check_id}번)")
    if not quiet:
        for st in steps:
            mark = "" if st.required else " (선택)"
            print(f"  {st.no}. {st.name}{mark}: {st.state} - {st.detail}")
    else:
        for st in steps:
            if st.required and st.state in (cb.BAD, cb.MISSING):
                print(f"  {st.name}: {st.state} - {st.detail}")
    return 0


def _close_steps(conn, args) -> int:
    from . import closeboard as cb
    if args.what == "list":
        for d in cb.load_steps(conn):
            flags = ("사용" if d.in_use else "사용 안 함") + (", 필수" if d.required else ", 선택")
            extra = (f", {d.asset_type}만" if d.asset_type else "") + (f", 화면 {d.screen}" if d.screen else "")
            print(f"{d.sort_order:>2}. {d.code:12} {d.name:10} ({flags}{extra}) {d.description}")
        return 0
    try:
        d = cb.set_step(conn, args.step_code, name=args.name, sort_order=args.order, in_use=args.in_use,
                        required=args.required, screen=args.screen, asset_type=args.asset_type,
                        description=args.description)
    except cb.CloseStepError as e:
        print(f"바꾸지 않았어요: {e}")
        return 1
    print(f"{d.code} {d.name}: 순서 {d.sort_order}, {'사용' if d.in_use else '사용 안 함'}, "
          f"{'필수' if d.required else '선택'}, 화면 {d.screen or '없음'}, 자산 유형 {d.asset_type or '모두'}")
    return 0


def _codes(conn, args) -> int:
    """`code list | rename | group-add | add | use | check`."""
    from . import codes
    if args.what == "rename":
        old = codes.rename(conn, args.group_id, args.code, args.name, args.desc)
        print(f"코드명 변경: {args.group_id} {args.code} '{old}' → '{args.name}'. 코드와 이미 저장된 값은 그대로예요.")
        return 0
    if args.what == "group-add":
        codes.add_group(conn, args.group_id, args.name, args.desc)
        print(f"코드 그룹 등록: {args.group_id} {args.name}. code add {args.group_id} 코드 코드명 으로 코드를 넣어요.")
        return 0
    if args.what == "add":
        codes.add_code(conn, args.group_id, args.code, args.name, args.desc)
        print(f"코드 등록: {args.group_id} {args.code} {args.name}")
        return 0
    if args.what == "use":
        codes.set_in_use(conn, args.group_id, args.code, args.state == "on")
        print(f"{args.group_id} {args.code}: {'사용' if args.state == 'on' else '사용 안 함'}. 코드는 지우지 않아요.")
        return 0
    if args.what == "check":
        problems = codes.check(conn)
        for line in problems:
            print(f"  문제  {line}")
        groups = codes.list_groups(conn)
        if not problems:
            print(f"공통코드 {len(groups)}개 그룹, 코드 {sum(g[5] + g[6] for g in groups)}개가 "
                  "스키마 제약, 프로그램, 저장된 값과 어긋나지 않아요.")
        return 1 if problems else 0
    if args.group_id:
        for code, name, desc, in_use in codes.list_codes(conn, args.group_id):
            print(f"{code}  {name}" + (f"  ({desc})" if desc else "") + ("" if in_use else "  [사용 안 함]"))
        return 0
    for gid, name, _, used_by, fixed, on, off in codes.list_groups(conn):
        print(f"{gid}  {name}: 코드 {on}개" + (f" (끈 코드 {off}개)" if off else "")
              + (f", 쓰는 곳 {used_by}" if used_by else "") + ("" if fixed else ", 운영자 관리"))
    print("계정과목은 원장이 직접 참조하는 코드라서 전용 테이블(accounts_chart)에 있어요.")
    return 0


AUDIT_KEYS = ("tx", "symbol", "side", "qty", "limit_price", "order_no", "date", "reason", "from", "to")


def _audit(conn, args) -> int:
    """`audit`: the latest rows, newest first, then where the chain ends."""
    from . import codes
    found = audit.rows(conn, limit=args.limit, account_id=args.account, action=args.action, outcome=args.outcome)
    action_names = codes.names(conn, "AUDIT_ACTION")
    for r in found:
        about = " ".join(x for x in (r.account_id, r.target) if x)
        said = "  ".join(f"{k}={v}" for k, v in sorted(   # jsonb keeps no key order: the order a person reads in
            r.detail.items(), key=lambda kv: (AUDIT_KEYS.index(kv[0]) if kv[0] in AUDIT_KEYS else len(AUDIT_KEYS), kv[0])))
        print(f"{r.id:>6}  {r.at.astimezone():%Y-%m-%d %H:%M:%S}  {audit.CHANNELS[r.channel]} {r.actor}  "
              f"{audit.OUTCOMES[r.outcome]}  {action_names.get(r.action, r.action)}" + (f"  {about}" if about else ""))
        if said:
            print(f"        {said}")
        if r.message:
            print(f"        → {r.message}")
    n, last, bad = audit.chain_problems(conn)
    if not n:
        print("감사 로그가 아직 비어 있어요.")
        return 0
    if not found:
        print("조건에 맞는 줄이 없어요.")
    if bad:
        print(f"주의: 해시 사슬이 이어지지 않는 줄이 있어요 ({', '.join(map(str, bad))}번). verify로 확인해 주세요.")
        return 1
    print(f"전체 {n:,}줄, 마지막 줄 {n:,}번의 해시 {last[:16]}. 이 값을 따로 적어 두면 나중에 끝이 잘렸는지도 알 수 있어요.")
    return 0


def _print_checks(checks) -> None:
    many = len({c.account for c in checks if c.account}) > 1
    for c in checks:
        who = f"[{c.account}] " if many and c.account else ""
        print(f"  {'OK  ' if c.ok else '문제'}  {who}{c.title}: {c.detail}")


def _db_role(url: str, connect, args) -> int:
    """`db-role`: 앱 전용 계정을 만들거나 권한을 다시 맞춰요. 비밀번호는 숨김 입력으로만 받아요."""
    from .store import roles
    target = psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB) if args.sample else url
    try:
        with connect(target, autocommit=True) as conn:
            exists = conn.execute("select 1 from pg_roles where rolname = %s", (args.name,)).fetchone() is not None
            password = None
            if not exists or args.new_password:
                password = getpass.getpass(f"{args.name} 계정에 쓸 새 비밀번호 (화면에 표시되지 않아요): ").strip()
                if password != getpass.getpass("한 번 더: ").strip():
                    print("오류: 두 번 입력한 비밀번호가 달라요.")
                    return 1
            for line in roles.grant_app_role(conn, args.name, password):
                print(line)
    except roles.RoleError as e:
        print(f"오류: {e}")
        return 1
    except psycopg.errors.InsufficientPrivilege:
        print("오류: 계정을 만들 권한이 없어요. postgres 계정으로 실행해 주세요.")
        return 1
    print(f"이제 평소 명령은 이 계정으로 접속해요. PowerShell: setx MINISTP_DB_USER {args.name} (새 창부터 적용). "
          "db-init, db-migrate, db-rehearse, sample-db, db-role은 계속 postgres 계정 비밀번호를 물어요.")
    return 0


def _verify(url: str, connect, calendar, fees) -> int:
    """Print the integrity report. Takes no writer lock and writes nothing, so it can run beside `run`."""
    from .ops import load_instruments
    from .store.integrity import integrity_report
    with connect(url, autocommit=True) as conn:
        if not mg._has_table(conn, "ledger_events"):
            print("오류: 원장 테이블이 없어요. 먼저 db-init을 실행해 주세요.")
            return 1
        todo = mg.pending(conn, mg.discover())
        if todo:
            print(f"오류: DB 스키마가 이 버전의 코드보다 오래돼서 점검할 수 없어요 (남은 마이그레이션 {len(todo)}개). "
                  "db-migrate --dry-run이 적용한 상태에서 같은 점검을 하고 되돌려요.")
            return 1
        checks = integrity_report(conn, calendar, fees, load_instruments(conn))
        print(f"DB '{conn.info.dbname}' 원장 무결성 점검 (읽기만 해요)")
        _print_checks(checks)
        from .store import roles
        print(roles.connection_note(conn))
        bad = [c for c in checks if not c.ok]
        if bad:
            print(f"문제 {len(bad)}건. 원장을 쓰는 명령(run, order, daily)을 멈추고 원인을 먼저 확인해 주세요.")
            return 1
        print("이상 없음: 저장된 원장이 이벤트를 처음부터 다시 계산한 결과와 같아요.")
        return 0


def _master_load(conn, args, environ) -> int:
    """R-94: the fetched days not yet in the history, oldest first (or the one day asked for)."""
    from . import master, master_db
    root = master.default_dir(environ)
    days = master.kept_days(root)
    last = master_db.last_load(conn)
    if args.date:
        if args.date not in days:
            raise OpsError(f"{root}에 {args.date} 파일이 없어요. 먼저 python -m ministp master fetch")
        todo = [args.date]
    else:
        todo = [d for d in days if last is None or d > last.base_date]
        if not todo:
            print(f"넣을 날이 없어요: 받은 날 {len(days)}일" + (f", 마지막 적재 {last.ref} {last.base_date}" if last else ""))
            return 0 if days else 1
    for day in todo:
        try:
            rows = master.load_day(root, day)
            kept = master.kept_day(root, day)
        except (master.MasterError, OSError, ValueError, KeyError) as e:
            raise OpsError(f"{day} 파일을 읽지 못했어요: {e}") from e
        got = master_db.load(conn, kept, rows)
        if got.already:
            print(f"[{day}] 이미 적재한 파일이에요 ({got.ref}, 기준일 {got.base_date})")
            continue
        print(f"[{day}] 적재 {got.ref}: {got.rows_total:,}종목 중 신규 {got.rows_new:,}, 변경 {got.rows_changed:,}, "
              f"빠짐 {got.rows_delisted:,} (바뀐 종목만 이력에 들어가요)")
    off = [m for m in master_db.matches(conn) if m[3] != "MATCH"]
    for sym, name, mname, status in off:
        print(f"  등록 종목 {sym} {name}: {status}" + (f" (마스터 '{mname}')" if mname and mname != name else ""))
    print("등록 종목 대조: " + ("모두 일치" if not off else f"{len(off)}종목 확인 필요"))
    return 0


def _master(args, environ, url, connect, calendar, fees, started, download=None) -> int:
    """R-90~92: market master files. Reads the DB only for `check` and never writes to it."""
    import urllib.error

    from . import master
    from .pricecheck import closes_by_day
    root = master.default_dir(environ)
    try:
        if args.action == "fetch":
            got = master.fetch(root, started.date(), started, download or master.urllib_download)
            rows = ", ".join(f"{m} {n:,}종목" for m, n in got.rows.items())
            print(f"{'받음' if got.changed else '오늘 받은 파일과 같아요'}: {got.folder} ({rows})")
            if args.csv:
                master.write_csv(master.load_day(root, started.date()), got.folder / "master.csv")
                print(f"엑셀용: {got.folder / 'master.csv'}")
            print("점검: python -m ministp master check")
            return 0

        days = master.kept_days(root)
        day = args.date or (days[-1] if days else None)
        if day is None or day not in days:
            print(f"오류: {root}에 {'받은 파일이 없어요' if day is None else f'{day} 파일이 없어요'}. "
                  "먼저 python -m ministp master fetch")
            return 1
        rows = master.load_day(root, day)
        prev_day = next((d for d in reversed(days) if d < day), None)
        prev = master.load_day(root, prev_day) if prev_day else None
        instruments, held, closes = {}, set(), {}
        if url is not None:
            with connect(url, autocommit=True) as conn:
                books = load_books(conn, calendar, fees)
            instruments, held = books.instruments, set(books.ledger.positions())
            closes = {d: v[0] or v[1] for d, v in closes_by_day(books.ledger).items()}
        rep = master.check(day, rows, prev_day, prev, instruments, held, closes)
        if args.csv:
            master.write_csv(rows, root / day.isoformat() / "master.csv")
    except (master.MasterError, OSError, urllib.error.URLError) as e:
        print(f"오류: {e}")
        return 1

    print(f"시장 종목정보 {day} (KIS 마스터 파일, 읽기만 해요)")
    for (mkt, group), n in sorted(rep.counts.items(), key=lambda kv: (kv[0][0], -kv[1])):
        print(f"  {mkt:6} {master.ljust_wide(group, 16)} {n:>6,}")
    print("  상태: " + ", ".join(f"{k} {v:,}" for k, v in rep.flags.items()))
    if prev is None:
        print("전일 대비: 비교할 이전 파일이 없어요 (내일부터 비교해요)")
    else:
        print(f"전일 대비 ({prev_day}): 신규 {len(rep.new)}, 빠짐 {len(rep.gone)}, 이름 변경 {len(rep.renamed)}")
        for r in rep.new[:20]:
            print(f"  + {r.symbol} {r.name} ({r.market.value} {r.group_name})")
        for r in rep.gone[:20]:
            print(f"  - {r.symbol} {r.name} ({r.market.value} {r.group_name})")
        for a, b in rep.renamed[:20]:
            print(f"  ~ {a.symbol} {a.name} → {b.name}")
    if url is None:
        print("등록 종목·기준가 대조: 건너뜀 (--no-db)")
    for f in rep.findings:
        print(f"  [{f.level}] {f.topic}: {f.text}")
    print(f"결과: {rep.level}")
    return 1 if rep.level == master.BAD else 0


def _db_migrate(url: str, connect, calendar, fees, *, dry_run: bool, apply: bool, backup=None, environ=None) -> int:
    """Status and plan by default; `--dry-run` rehearses and rolls back; `--apply` rehearses, then applies.

    `backup`: (folder, pg_bin) to dump the database into before `--apply` changes it (v1.83), once the
    rehearsal has passed. No dump, no apply. None: no backup (the sample database, or `--no-backup`).

    A rehearsal also runs the ledger integrity checks on the migrated state, so `--apply`
    never changes a database whose ledger would not verify afterwards."""
    from .ops import load_instruments
    from .store import erd
    from .store.integrity import integrity_report

    def ledger_still_verifies(conn) -> str:
        checks = integrity_report(conn, calendar, fees, load_instruments(conn))
        bad = [c for c in checks if not c.ok]
        if bad:
            _print_checks(bad)
            raise mg.MigrationError(f"적용한 상태에서 원장 무결성 점검 {len(bad)}건이 어긋나서 되돌렸어요.")
        accounts = len({c.account for c in checks if c.account})
        return f"원장 무결성 점검 {len(checks)}개 통과 (계좌 {accounts}개)"

    try:
        migrations = mg.discover()
        asked = []   # what --apply was about to apply, for the audit row of a failure
        with connect(url, autocommit=True) as conn, audit.refusals(
                conn, lambda: ("DB_MIGRATE", None, None, {"pending": asked}) if apply and asked else None,
                refused=(OpsError,), failed=(mg.MigrationError, psycopg.Error)):
            todo = mg.pending(conn, migrations)
            asked += [m.label for m in todo]
            done = mg.applied(conn)
            print(f"DB '{conn.info.dbname}': 적용된 마이그레이션 {len(done)}개, 남은 것 {len(todo)}개 "
                  f"(코드의 ERD v{erd.schema_version(erd.schema_sql())})")
            for m in todo:
                print(f"  대기: {m.label}" + (f" → ERD v{m.erd_version}" if m.erd_version else ""))
            if not todo:
                print("적용할 마이그레이션이 없어요.")
                return 0
            if not (dry_run or apply):
                print("리허설은 --dry-run (적용해 보고 되돌려요), 실제 적용은 --apply 예요. --apply는 적용 직전에 pg_dump 백업을 떠요.")
                return 0
            acquire_writer(conn)
            verified = []
            for r in mg.migrate(conn, migrations, dry_run=True, after=lambda c: verified.append(ledger_still_verifies(c))):
                print(f"리허설(되돌림): {r.migration.label}")
                for t in r.tables:
                    if t.rows_before is None:
                        print(f"  새 테이블 {t.table}")
                    elif t.unchanged:
                        print(f"  {t.table}: 기존 {t.rows_before:,}행 그대로")
                    else:
                        print(f"  {t.table}: {t.rows_before:,}행 → {t.rows_after if t.rows_after is not None else '없음'} "
                              "(파일에 적힌 의도한 변경)")
            print(f"  적용한 상태에서 {verified[0]}")
            print("리허설 통과: DB는 바뀌지 않았어요.")
            if dry_run:
                return 0
            if backup is not None:   # v1.83: 적용 직전의 DB를 덤프로. 덤프가 없으면 적용하지 않아요
                from pathlib import Path

                from . import rehearse as rh
                try:
                    dump = rh.backup(url, Path(backup[0]), environ=environ or os.environ, connect=connect,
                                     pg_bin=backup[1], label=f"before_{todo[0].version:04d}")
                except rh.RehearsalError as e:
                    raise OpsError(f"적용 전 백업을 만들지 못해서 적용하지 않았어요. {e} "
                                   "이미 따로 백업했다면 --no-backup으로 적용할 수 있어요.") from None
                print(f"백업: {dump} ({dump.stat().st_size:,}바이트). 되돌릴 일이 생기면 pg_restore로 복원해요. "
                      "실제 데이터가 들어 있으니 확인이 끝나면 안전한 곳으로 옮기거나 지워 주세요.")
            else:
                print("백업은 건너뛰었어요 (샘플 DB이거나 --no-backup).")
            for r in mg.migrate(conn, migrations):
                print(f"적용: {r.migration.label}")
            print(f"  적용된 DB에서 {ledger_still_verifies(conn)}")
            if audit.has_log(conn):   # from ERD v2.3 on; the migration that creates the log is its first row
                audit.record(conn, "DB_MIGRATE", target=f"ERD v{erd.schema_version(erd.schema_sql())}",
                             detail={"applied": asked})
            print("마이그레이션 완료.")
            return 0
    except (mg.MigrationError, OpsError) as e:
        print(f"오류: {e}")
        return 1


def _db_rehearse(url: str, environ, connect, args) -> int:
    """운영 DB(url)는 pg_dump로 읽기만 하고, 복사본에만 db-migrate·verify를 돌려요."""
    from pathlib import Path

    from . import rehearse as rh
    out = Path(args.out)
    print(f"원본 {rh.masked(url)} → 복사본 {args.target} (운영 DB는 읽기만 해요)")
    try:
        report = rh.rehearse(
            url, args.target, out, environ=environ, connect=connect, replace=args.replace, pg_bin=args.pg_bin,
            then=args.then or [], run_cli=lambda argv, environ: run(argv, environ=environ, connect=connect),
            on_step=lambda i, s: print(f"{i:>2}. {'통과' if s.ok else '실패'}  {s.title} ({s.seconds:.1f}초)"
                                       + ("" if s.ok else "\n" + "\n".join("      " + ln for ln in s.output.splitlines()[-10:]))))
    except rh.RehearsalError as e:
        print(f"오류: {e}")
        return 1
    path = out / f"리허설_{report.started:%Y%m%d_%H%M}.md"
    path.write_text(rh.render(report, rh.code_label(Path(__file__).resolve().parents[2]), url), encoding="utf-8")
    print(("리허설 통과" if report.ok else "리허설 실패: 보고서에서 실패한 단계의 출력을 확인해 주세요") + f". 보고서: {path}")
    print(f"덤프 {out / (report.source_db + '.dump')}에는 실제 데이터가 있어요. 확인이 끝나면 지워 주세요.")
    return 0 if report.ok else 1


def ui_database_url(url: str, environ, sample: bool) -> str:
    if sample:
        return environ.get("MINISTP_SAMPLE_DATABASE_URL") or psycopg.conninfo.make_conninfo(url, dbname=SAMPLE_DB)
    return environ.get("MINISTP_UI_DATABASE_URL") or url


def _ui_brokers(url: str, environ, connect, client_factory, wanted: list[str]):
    """v1.110 `ui --write --broker [계좌...]`: the broker clients STP-2400 '일 마감 실행' calls, made once here the way
    every command makes them (`_broker`: the account's own environment variables, asked for when missing, never saved).
    A screen request for another account is refused in plain words."""
    with connect(url, autocommit=True) as conn:
        require_current_schema(conn)
        refuse_sample_database(conn, "ui --broker")
        accounts = list_accounts(conn)
    known = {a.account_id: a for a in accounts}
    clients = {}
    for account_id in wanted or [DEFAULT_ACCOUNT]:
        if account_id not in known:
            raise OpsError(f"없는 계좌예요: {account_id}")
        clients[account_id] = _broker(environ, client_factory, known[account_id], accounts)

    def broker(books, day):
        if books.account_id not in clients:
            raise OpsError(f"계좌 {books.account_id}의 증권사 키는 화면을 열 때 받지 않았어요. 화면을 "
                           f"`ui --write --broker {' '.join([*clients, books.account_id])}`로 다시 열거나 명령 창에서 "
                           f"`daily --account {books.account_id}`를 실행해 주세요. 아무것도 기록하지 않았어요.")
        return clients[books.account_id]
    return broker, sorted(clients)


def _ui(url: str, environ, calendar, fees, sample: bool, port: int, serve=None, write: bool = False,
        broker_accounts: list[str] | None = None, client_factory=KisClient, connect=psycopg.connect) -> int:
    """Screens read on `dsn` (read-only session). 처리 buttons write only on the sample DB or with --write,
    and then through the normal DB URL, the one the CLI writes with."""
    from .institutions import logo_dir
    from .ui.app import create_app, sample_today
    from .ui.definitions import DefinitionError
    dsn = ui_database_url(url, environ, sample)
    write_dsn = dsn if sample else url if write else None
    broker, linked = None, []
    if sample:      # 연습용 증권사: 장부를 그대로 비춰요 (v1.110). 진짜 증권사는 샘플 DB에서 부르지 않아요
        from .sample import practice_broker
        broker = lambda books, day: practice_broker(books, fees, day)  # noqa: E731
    elif broker_accounts is not None:
        if not write:
            print("오류: --broker는 처리 버튼을 켜는 --write와 함께 써요 (ui --write --broker).")
            return 1
        try:
            broker, linked = _ui_brokers(url, environ, connect, client_factory, broker_accounts)
        except (OpsError, KisError, SchemaError) as e:
            print(f"오류: {e}")
            return 1
    try:
        # 실전 테두리: the sample DB is never a broker's; otherwise the screens follow the same
        # environment variable the commands read, so a shell set up for 실전 opens 실전 screens.
        env = "sample" if sample else trading_env(environ)
        app = create_app(dsn, calendar=calendar, fees=fees, today=sample_today(dsn) if sample else None,
                         label="샘플" if sample else "", write_dsn=write_dsn, env=env,
                         logo_dir=logo_dir(environ),
                         master_dir=None if sample else _master_dir(environ),
                         dart_key=environ.get("MINISTP_DART_KEY", ""), dart_dir=_dart_dir(environ),
                         broker=broker,
                         # 로그인 (R-156): 비밀번호가 한 사람이라도 있으면 로그인 화면부터. 기록은 명령과 같은 DB URL로 남겨요
                         login=None, auth_dsn=dsn if sample else url)
    except KisError:
        print("오류: MINISTP_KIS_ENV는 paper(모의)나 live(실전)여야 해요.")
        return 1
    except DefinitionError as e:
        print(f"오류: {e}")
        return 1
    mode = "처리 버튼 켜짐" if write_dsn else "조회 전용, 처리 버튼은 ui --write"
    if linked:
        mode += f", 일 마감 실행 증권사 연결: {', '.join(linked)}"
    elif sample:
        mode += ", 일 마감 실행은 연습용 증권사"
    if env == "live":
        print("주의: 실전 환경(MINISTP_KIS_ENV=live)으로 열어요. 모든 화면에 실전 테두리가 보여요.")
    print(f"STP-UI: http://127.0.0.1:{port}  ({mode}. 이 PC에서만 열려요. 끝낼 때 Ctrl+C)")
    if serve is None:
        import uvicorn
        serve = lambda a: uvicorn.run(a, host="127.0.0.1", port=port, log_level="warning",  # noqa: E731
                                     timeout_graceful_shutdown=1)  # live screens keep a stream open
    serve(app)
    return 0


def _dart_dir(environ):
    from . import dart
    return dart.default_dir(environ)


def _dart(url: str, environ, connect, calendar, fees, args, today: dt.date, download=None) -> int:
    """R-117: holdings from the DB (read-only session), filings from DART. Asks for the key if it is not set."""
    from . import dart
    from .agent_tools import ReadTools, ToolFailure
    key = environ.get(dart.KEY_ENV) or getpass.getpass(
        "DART 인증키 (opendart.fss.or.kr 무료 발급, 화면에 표시되지 않고 저장하지 않아요): ").strip()
    tools = ReadTools(url, calendar, fees, today=lambda: today, connect=connect, dart_key=key,
                      dart_dir=dart.default_dir(environ), dart_download=download or dart.urllib_download)
    try:
        got = tools.disclosures(args.days, args.symbol, getattr(args, "all", False))
    except ToolFailure as e:
        print(f"오류: {e}")
        return 1
    if not got["ok"]:
        print(f"공시를 받지 못했어요: {got['reason']}")
        return 1
    what = f"{args.symbol} 공시" if args.symbol else "보유 종목 공시"
    print(f"{what} {got['date_from']}~{got['date_to']} (DART, 고유번호 목록 {got['corp_codes_day'] or '-'}): "
          + ", ".join(f"{p} {n}건" for p, n in got["by_priority"].items()))
    for f in got["filings"]:
        tag = f" [{f['correction']}]" if f["correction"] else ""
        print(f"  {f['priority']:2} {f['rcept_dt']} {f['symbol']} {f['name']:12} {f['category_name']:14} "
              f"{f['report_nm']}{tag}{' (철회)' if f['withdrawn'] else ''}")
        if f["priority"] != "낮음":
            print(f"       할 일: {f['action']}")
            print(f"       원문: {f['url']}")
    for s in got["skipped"]:
        print(f"  건너뜀 {s['symbol']} {s['name']}: {s['reason']}")
    if got["ownership_reports"] and not got["ownership_shown"]:
        print(f"  임원·주요주주·대량보유자의 지분 보고 {got['ownership_reports']}건은 숨겼어요 (--all로 보기).")
    if not got["filings"]:
        print("  기간 안 권리 관련 공시가 없어요.")
    return 0


def mcp_database_url(environ, sample: bool) -> str | None:
    """R-116: the MCP server talks over stdin/stdout, so it cannot ask for a password; the URL comes from the
    environment. MINISTP_MCP_DATABASE_URL first (a read-only DB role is recommended), then the screens' URL."""
    if sample:
        base = environ.get("MINISTP_MCP_DATABASE_URL") or environ.get("MINISTP_DATABASE_URL")
        return environ.get("MINISTP_SAMPLE_DATABASE_URL") or (
            psycopg.conninfo.make_conninfo(base, dbname=SAMPLE_DB) if base else None)
    return (environ.get("MINISTP_MCP_DATABASE_URL") or environ.get("MINISTP_UI_DATABASE_URL")
            or environ.get("MINISTP_DATABASE_URL"))


def _mcp(environ, calendar, fees, args, serve=None) -> int:
    """stdout belongs to the MCP protocol: every message for the person goes to stderr."""
    from pathlib import Path

    from .agent_tools import ATTACH_ENV, ReadTools, describe
    if args.list:
        print(describe())
        return 0
    dsn = mcp_database_url(environ, args.sample)
    if not dsn:
        print("오류: MCP 서버는 비밀번호를 물을 수 없어요. MINISTP_MCP_DATABASE_URL"
              "(또는 MINISTP_DATABASE_URL) 환경변수에 DB 주소를 넣어 주세요.", file=sys.stderr)
        return 1
    from .ui.app import sample_today
    from . import dart
    from .mcp_guard import McpGuard
    tools = ReadTools(dsn, calendar, fees, today=sample_today(dsn) if args.sample else dt.date.today,
                      master_dir=None if args.sample else _master_dir(environ),
                      mapping_path=Path(args.mapping) if args.mapping else None,
                      dart_key=environ.get(dart.KEY_ENV, ""), dart_dir=dart.default_dir(environ),
                      attach_dir=Path(environ.get(ATTACH_ENV) or Path("data") / "attachments"))
    if getattr(args, "calls", False):
        return _mcp_calls(dsn, tools.today())
    # R-130: 도구마다 부른 사람의 계좌 권한·킬 스위치·법인 AI 설정을 보고, 마스킹하고, mcp_calls에 남겨요
    guard = McpGuard(tools, default_account=getattr(args, "account", None) or None, environ=environ)
    if serve is None:
        try:
            import mcp  # noqa: F401  (optional: uv sync --extra mcp)
        except ImportError:
            print("오류: MCP SDK가 없어요. uv sync --extra mcp 로 설치해 주세요.", file=sys.stderr)
            return 1
        from .mcp_server import serve
    print("MiniSTP MCP 서버 (읽기 전용, " + ("샘플 DB" if args.sample else "운영 DB")
          + f", 부른 사람 {guard.user}, 기본 계좌 {guard.default_account or DEFAULT_ACCOUNT}, 호출은 STP-9310에 기록)."
          " 끝낼 때 Ctrl+C", file=sys.stderr)
    serve(guard)
    return 0


def _mcp_calls(dsn: str, today: dt.date) -> int:
    """`mcp --calls`: 오늘 MCP 호출 기록 (새 것부터 50건). 같은 것을 STP-9310 MCP 탭에서 봐요."""
    from .mcp_guard import OUTCOMES, calls
    seoul = dt.timezone(dt.timedelta(hours=9))
    with psycopg.connect(dsn) as conn:
        found = calls(conn, day_from=today, day_to=today)
    if not found:
        print(f"{today} MCP 호출 기록이 없어요.")
        return 0
    print(f"{today} MCP 호출 {len(found):,}건 (새 것부터 50건)")
    for cid, _, client, by, acct, tool, _, rows, masked, ms, outcome, error, at, _ in found[:50]:
        print(f"  {cid:>6} {at.astimezone(seoul):%H:%M:%S} {by} {acct or '-'} {tool} {OUTCOMES[outcome]}"
              f" {rows:,}행 마스킹 {masked} {ms:,}ms" + (f" {client}" if client else "")
              + (f" — {' '.join(error.split())[:120]}" if error else ""))
    return 0


def _create_database(url: str, connect) -> None:
    info = psycopg.conninfo.conninfo_to_dict(url)
    name = info.get("dbname", DB_NAME)
    admin = psycopg.conninfo.make_conninfo(url, dbname="postgres")
    with connect(admin, autocommit=True) as conn:
        if not conn.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
            conn.execute(f'create database "{name}"')


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
