"""R-116 에이전트 읽기 도구: the read-only tools `ministp mcp` offers an AI agent (Claude 등).

Every tool runs a screen transaction (`ui.transactions`) on a session opened with
`default_transaction_read_only=on`, so an agent sees the same numbers as STP-UI and every answer names
the screen a person can open to check it. Nothing here can write: no order, approval, cancel, close or
resolve tool exists, the broker client is never built, and the ERP preview never writes a file.
This module does not import the MCP SDK; `mcp_server` binds these methods to it.
"""
import datetime as dt
import decimal
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psycopg

from . import dart, erp
from . import queries as q
from .calendar import BusinessCalendar, CalendarNotLoadedError
from .fees import FeeSchedule
from .ops import OpsError
from .queries import Dataset
from .ui.app import connect_read_only
from .ui.transactions import TxContext, TxError, TxResult, run_tx

DEFAULT_ROWS, MAX_ROWS = 100, 500
CLOSE_LOOKBACK_DAYS = 31


class ToolFailure(ValueError):
    """What the agent is told when a tool cannot answer (bad date, unknown seq, ERP refusal...)."""


def screen_of(tx_id: str) -> str:
    """'STP3100R01' -> 'STP-3100': the screen a person opens to see the same rows."""
    return f"STP-{tx_id[3:7]}"


def plain(v):
    """A JSON value for one cell. Amounts stay exact: Decimal goes out as text, never as float."""
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def numeric(columns, rows) -> list[str]:
    """숫자 칸 (Decimal은 글자로 나가니 여기서 알려요. AI 답에 붙인 표를 엑셀로 만들 때 숫자로 넣어요)."""
    def num(v):
        return isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool)
    return [c for i, c in enumerate(columns) if any(num(r[i]) for r in rows) and all(r[i] is None or num(r[i]) for r in rows)]


def table(ds: Dataset, limit: int) -> dict:
    rows = [{k: plain(v) for k, v in r.items()} for r in ds.records()[:limit]]
    return {"columns": list(ds.columns), "rows": rows, "row_count": len(ds), "truncated": len(ds) > limit,
            "numeric": numeric(ds.columns, ds.rows[:limit])}


def _limit(n: int | None) -> int:
    if n is None:
        return DEFAULT_ROWS
    if n < 1:
        raise ToolFailure("limit은 1 이상이어야 해요")
    return min(n, MAX_ROWS)


def _day(v: str | None, what: str) -> dt.date | None:
    if v in (None, ""):
        return None
    try:
        return dt.date.fromisoformat(v)
    except ValueError as e:
        raise ToolFailure(f"{what}은 YYYY-MM-DD 형식이어야 해요: {v}") from e


@dataclass
class ReadTools:
    """The tool methods. Each docstring is the description the agent reads, so it says what the tool
    answers, which screen shows the same, and what it never does."""
    dsn: str
    calendar: BusinessCalendar
    fees: FeeSchedule
    today: Callable[[], dt.date] = dt.date.today
    master_dir: Path | None = None
    mapping_path: Path | None = None
    connect: Callable = psycopg.connect
    dart_key: str = ""                  # R-117: from MINISTP_DART_KEY, never saved or echoed
    dart_dir: Path = Path("data") / "dart"
    dart_download: Callable[[str], bytes] = dart.urllib_download
    account_id: str | None = None       # R-129: AI 작업자는 맡긴 일의 계좌만 봐요 (None = 기본 계좌)

    # ---------- plumbing ----------

    def _run(self, *calls: tuple[str, dict], limit: int = DEFAULT_ROWS) -> dict:
        """Runs screen transactions in one read-only session and shapes them for the agent."""
        today = self.today()
        out = {"as_of": today.isoformat(), "read_only": True, "results": []}
        try:
            with connect_read_only(self.dsn, self.connect) as conn:
                ctx = TxContext(conn, self.calendar, self.fees, today, master_dir=self.master_dir,
                                **({"account_id": self.account_id} if self.account_id else {}))
                for tx_id, params in calls:
                    clean = {k: v for k, v in params.items() if v not in (None, "")}
                    res: TxResult = run_tx(tx_id, ctx, clean)
                    out["results"].append({"tx": tx_id, "screen": screen_of(tx_id), "params": plain(clean),
                                           "meta": plain(res.meta),
                                           "data": {k: table(ds, limit) for k, ds in res.datasets.items()}})
                conn.rollback()
        except (TxError, OpsError, CalendarNotLoadedError) as e:
            raise ToolFailure(str(e)) from e
        except psycopg.Error as e:
            raise ToolFailure(f"DB 오류: {e.diag.message_primary or type(e).__name__}") from e
        return out

    # ---------- A. 원장 조회 ----------

    def holdings(self, day: str | None = None, limit: int | None = None) -> dict:
        """종목별 보유(수량·장부가·평가금액·평가손익)와 예수금·주문가능금액. 같은 숫자는 STP-1100 보유 현황 화면.
        day(YYYY-MM-DD)를 비우면 오늘. 평가 기준(현재가/최근 종가)은 meta.basis에 있어요."""
        return self._run(("STP1100R01", {"day": _day(day, "day")}), ("STP1100R02", {}), limit=_limit(limit))

    def account_overview(self) -> dict:
        """계좌 요약(예수금, 미수·미지급, 결제 예정, 마지막 대사, 무오류 연속일), 예수금 D+n, 결제 예정 목록.
        같은 숫자는 STP-3400 계좌 화면. 계좌번호와 증권사 키는 DB에 없어서 나오지 않아요."""
        return self._run(("STP3400R01", {}), ("STP3400R02", {}), ("STP3400R03", {}))

    def ledger_events(self, date_from: str | None = None, date_to: str | None = None, event_type: str | None = None,
                      symbol: str | None = None, limit: int | None = None) -> dict:
        """원장 이벤트 목록(체결·결제·평가·입금 등, seq 순). 같은 목록은 STP-3100 원장 조회.
        event_type 예: ExecutionEvent, SettlementEvent, NavEvent. seq를 explain_event에 넘기면 근거를 따라가요."""
        return self._run(("STP3100R01", {"date_from": _day(date_from, "date_from"), "date_to": _day(date_to, "date_to"),
                                         "event_type": event_type, "symbol": symbol}), limit=_limit(limit))

    def explain_event(self, seq: int) -> dict:
        """원장 이벤트 하나의 근거 전체: 이벤트 원문 → 보유·예수금 변동 → 분개(차대 일치 여부) → ERP 증빙번호.
        "이 전표 왜 생겼어?"에 답할 때 씁니다. 같은 내용은 STP-3100(변동)과 STP-3200(분개) 화면."""
        out = self._run(("STP3100R02", {"seq": seq}), ("STP3200R02", {"seq": seq}))
        journal = out["results"][1]["data"]["journal"]["rows"]
        entries = sorted({r["entry_id"] for r in journal if r.get("entry_id") is not None})
        out["erp_doc_nos"] = [erp.doc_no(seq, k) for k in range(1, len(entries) + 1)]
        return out

    def trial_balance(self, day: str | None = None) -> dict:
        """계정별 시산표(차변·대변·잔액)와 차대 합계. 같은 숫자는 STP-3300 시산표. day를 비우면 오늘."""
        return self._run(("STP3300R01", {"day": _day(day, "day")}), limit=MAX_ROWS)

    def order_blotter(self, day: str | None = None, client_id: str | None = None, limit: int | None = None) -> dict:
        """주문·체결 블로터(주문별 접수·체결·결제 진행). client_id(내부 주문번호)를 주면 그 주문의 접수 결과와
        체결별 결제까지. 같은 내용은 STP-1200 화면. 주문을 내거나 취소하는 도구는 없어요."""
        calls = [("STP1200R01", {"day": _day(day, "day")})]
        if client_id:
            calls.append(("STP1200R02", {"client_id": client_id}))
        return self._run(*calls, limit=_limit(limit))

    # ---------- B. 대사·마감 ----------

    def recon_status(self, date_from: str | None = None, date_to: str | None = None, only_breaks: bool = False,
                     limit: int | None = None) -> dict:
        """증권사 대사 결과(항목별 내부 값·증권사 값·차이·원인)와 날짜별 요약, 게이트 진행
        (meta.clean_streak 무오류 연속 영업일, gate_left 남은 날, gate_sell 매도 조건). 같은 내용은 STP-2100.
        불일치 판단(resolve)은 사람이 명령으로만 해요."""
        f, t = _day(date_from, "date_from"), _day(date_to, "date_to")
        return self._run(("STP2100R02", {"date_from": f or self.today() - dt.timedelta(days=CLOSE_LOOKBACK_DAYS),
                                         "date_to": t}),
                         ("STP2100R01", {"date_from": f, "date_to": t, "only_breaks": only_breaks}),
                         limit=_limit(limit))

    def close_check(self, date: str | None = None) -> dict:
        """마감 점검: date(영업일)를 주면 그날 작업 단계별 상태(결제, 주문·체결, 시세, 기준가, 증권사 대사,
        원장 내부 대사)와 막힌 이유, 비우면 최근 한 달 영업일별 요약. 같은 내용은 STP-2400 마감 점검."""
        if date:
            return self._run(("STP2400R02", {"date": _day(date, "date")}))
        return self._run(("STP2400R01", {"date_from": self.today() - dt.timedelta(days=CLOSE_LOOKBACK_DAYS)}),
                         limit=MAX_ROWS)

    def integrity_check(self, title: str | None = None) -> dict:
        """원장 내부 대사(`verify`와 같은 점검): 저장된 행이 원장 재계산과 맞는지 항목별 판정.
        title(점검 항목 이름)을 주면 그 항목의 값 비교 행까지. 같은 내용은 STP-2110."""
        calls = [("STP2110R01", {})]
        if title:
            calls.append(("STP2110R02", {"title": title}))
        return self._run(*calls, limit=MAX_ROWS)

    def nav_change(self, date: str | None = None, limit: int | None = None) -> dict:
        """순자산 변동 원인: date를 주면 그날 순자산 변동을 입출금·수익·비용 계정으로 나눈 상세,
        비우면 날짜별 변동과 설명되지 않은 금액(unexplained). 같은 내용은 STP-2210."""
        if date:
            return self._run(("STP2210R02", {"date": _day(date, "date")}), limit=_limit(limit))
        return self._run(("STP2210R01", {}), limit=_limit(limit))

    def price_alerts(self, date_from: str | None = None, date_to: str | None = None) -> dict:
        """시세 점검: 기간 안 종목별 종가 변동·체결단가 차이 경보(주의/확인 필요)와 기준값(meta).
        같은 내용은 STP-2300. 기간을 비우면 최근 30일."""
        return self._run(("STP2300R01", {"date_from": _day(date_from, "date_from"), "date_to": _day(date_to, "date_to"),
                                         "period": None if date_from else "30일"}), limit=MAX_ROWS)

    # ---------- E. ERP 전표 미리보기 ----------

    def erp_preview(self, date_from: str, date_to: str | None = None, by: str = "entry",
                    limit: int | None = None) -> dict:
        """ERP 일반전표 미리보기(`erp export`와 같은 계산, 파일은 만들지 않음): 전표 수, 차변=대변 합계,
        ERP 계정별 합계(ERP 총계정원장과 맞춰 볼 값), 전표 줄. by는 entry(건별) 또는 day(일별 합계, 일 마감한 날만).
        매핑 누락·차대 불일치·마감 전 날짜면 ok=false와 거부 이유를 돌려줘요."""
        f = _day(date_from, "date_from")
        if f is None:
            raise ToolFailure("date_from이 필요해요")
        t = _day(date_to, "date_to") or f
        n = _limit(limit)
        try:
            mapping = erp.load_mapping(self.mapping_path) if self.mapping_path else None
            with connect_read_only(self.dsn, self.connect) as conn:
                from .ops import load_books
                result = erp.export(conn, mapping, f, t, by, ledger_of=lambda a: load_books(
                    conn, self.calendar, self.fees, a).ledger)
                conn.rollback()
        except erp.ErpError as e:
            return {"as_of": self.today().isoformat(), "read_only": True, "ok": False, "reason": str(e),
                    "same_as": "python -m ministp erp export"}
        except psycopg.Error as e:
            raise ToolFailure(f"DB 오류: {e.diag.message_primary or type(e).__name__}") from e
        lines = [{k: plain(v) for k, v in vars(ln).items()} for ln in result.lines]
        return {"as_of": self.today().isoformat(), "read_only": True, "ok": True, "by": by,
                "mapping": "회사 매핑 파일" if self.mapping_path else "MiniSTP 계정 그대로",
                "documents": result.documents, "debit": result.debit, "credit": result.credit,
                "by_account": [{"erp_code": c, "erp_name": nm, "debit": dr, "credit": cr}
                               for c, nm, dr, cr in result.by_account()],
                "lines": lines[:n], "line_count": len(lines), "truncated": len(lines) > n,
                "same_as": "python -m ministp erp export"}


    # ---------- D. 공시·권리 감시 ----------

    def disclosures(self, days: int = 14, symbol: str | None = None, include_ownership: bool = False) -> dict:
        """보유 종목 발행회사의 최근 공시(DART)를 권리 사건으로 나눠 보여 줘요: 상장폐지·거래정지 위험, 주식분할·병합,
        합병·분할, 감자(높음), 배당, 증자, 자기주식, 주주총회(보통), 정기보고서·기타(낮음). 공시마다 MiniSTP에서
        할 일(action)과 원문 링크(url)가 있어요. days는 오늘부터 거슬러 볼 날 수(최대 90), symbol을 주면 그 종목만
        (보유하지 않은 종목도 됨). ETF는 건너뛰어요. 임원·주요주주·대량보유자의 지분 보고는 건수(ownership_reports)만
        세고 목록에서 빼요(include_ownership=true면 포함). 원장에는 아무것도 쓰지 않아요. 법인 자신의 지분 보고는 이 도구가 아니에요."""
        if not 1 <= days <= dart.MAX_DAYS:
            raise ToolFailure(f"days는 1~{dart.MAX_DAYS}이어야 해요")
        today = self.today()
        base = {"as_of": today.isoformat(), "read_only": True, "source": "DART 전자공시 OpenAPI"}
        try:
            with connect_read_only(self.dsn, self.connect) as conn:
                held = [(r["symbol"], r["instrument_name"], r["asset_type"])
                        for r in q.holdings(conn, today).records()]
                if symbol:
                    held = [h for h in held if h[0] == symbol] or [
                        (symbol, *(conn.execute("select name, asset_type from instruments where symbol = %s",
                                                (symbol,)).fetchone() or ("", "STOCK")))]
                conn.rollback()
        except psycopg.Error as e:
            raise ToolFailure(f"DB 오류: {e.diag.message_primary or type(e).__name__}") from e
        try:
            got = dart.watch(held, self.dart_key, self.dart_dir, today - dt.timedelta(days=days - 1), today, today,
                             self.dart_download)
        except (dart.DartError, *dart.NETWORK_ERRORS) as e:
            return base | {"ok": False, "reason": dart.safe_message(e, self.dart_key)}
        return base | {"ok": True, "holdings": len(held)} | got.record(include_ownership)


    # ---------- F. 전략 운용 (R-129) ----------

    def _query(self, screen: str, sql: str, args: tuple, columns: tuple[str, ...], limit: int) -> dict:
        today = self.today()
        try:
            with connect_read_only(self.dsn, self.connect) as conn:
                rows = conn.execute(sql, args).fetchall()
                conn.rollback()
        except psycopg.Error as e:
            raise ToolFailure(f"DB 오류: {e.diag.message_primary or type(e).__name__}") from e
        data = [{c: plain(v) for c, v in zip(columns, r)} for r in rows[:limit]]
        return {"as_of": today.isoformat(), "read_only": True,
                "results": [{"tx": f"STP{screen[4:]}R00", "screen": screen, "params": {}, "meta": {},
                             "data": {"main": {"columns": list(columns), "rows": data, "row_count": len(rows),
                                               "truncated": len(rows) > limit,
                                               "numeric": numeric(columns, rows[:limit])}}}]}

    def find_instrument(self, query: str, limit: int | None = None) -> dict:
        """종목 이름이나 코드로 종목코드를 찾아요(등록 종목과 종목 마스터, 이름 일부도 돼요). 같은 목록은 STP-7100 종목정보.
        전략 문장의 '삼성전자'를 명세의 005930으로 옮길 때 써요. 찾은 것이 여럿이면 지어내지 말고 운용역에게 물어요."""
        q = (query or "").strip()
        if not q:
            raise ToolFailure("query에 종목 이름이나 코드를 넣어 주세요")
        return self._query(
            "STP-7100",
            "select symbol, name, market, asset_type, registered from ("
            " select symbol, name, market, asset_type, 'Y' registered from instruments"
            " union all select m.symbol, m.name, m.market, m.sec_group, 'N' from ("
            "   select distinct on (symbol) symbol, name, market, sec_group, listed from instrument_master"
            "   order by symbol, valid_from desc, master_id desc) m"
            "   where m.listed and not exists (select 1 from instruments i where i.symbol = m.symbol)"
            ") x where symbol = upper(%s) or name ilike %s order by (symbol = upper(%s)) desc,"
            " (name = %s) desc, registered desc, length(name), symbol",
            (q, f"%{q}%", q, q), ("symbol", "name", "market", "asset_type", "registered"), _limit(limit))

    def guide_limits(self, day: str | None = None) -> dict:
        """계좌에 매핑된 투자 지침과 한도(종목 비중·총 주식·일일 매수 등). 같은 숫자는 STP-5300 투자 지침.
        전략 문장의 '지침 한도 내'는 종목 비중 한도(WEIGHT)를 뜻해요. 명세에서는 cap: GUIDE로 써요."""
        on = _day(day, "day") or self.today()
        return self._query(
            "STP-5300",
            "with g as (select guide_id from account_guides where account_id = %s and effective_from <= %s"
            "           order by effective_from desc, id desc limit 1)"
            " select g.guide_id, i.name, k.kind_code, k.name, k.measure, l.limit_value, l.effective_from"
            " from g join investment_guides i using (guide_id)"
            " join lateral (select distinct on (limit_kind) limit_kind, limit_value, effective_from from guide_limits"
            "   where guide_id = g.guide_id and effective_from <= %s order by limit_kind, effective_from desc, id desc) l"
            "   on true join limit_kinds k on k.kind_code = l.limit_kind where l.limit_value is not null"
            " order by k.sort_order",
            (self.account_id or "A0001", on, on),
            ("guide_id", "guide_name", "kind_code", "kind_name", "measure", "value", "effective_from"), MAX_ROWS)

    def strategies(self) -> dict:
        """계좌의 전략과 지금 상태(운용 중인 버전, 명세 해시). 같은 목록은 STP-8100 전략. 신호는 STP-8300."""
        return self._run(("STP8100R01", {}))


TOOL_NAMES = ("holdings", "account_overview", "ledger_events", "explain_event", "trial_balance", "order_blotter",
              "recon_status", "close_check", "integrity_check", "nav_change", "price_alerts", "erp_preview",
              "disclosures", "find_instrument", "guide_limits", "strategies")

TITLES = {
    "holdings": "보유 현황", "account_overview": "계좌 요약", "ledger_events": "원장 이벤트",
    "explain_event": "이벤트 근거 추적", "trial_balance": "시산표", "order_blotter": "주문·체결 블로터",
    "recon_status": "증권사 대사·게이트", "close_check": "마감 점검", "integrity_check": "원장 내부 대사",
    "nav_change": "순자산 변동 원인", "price_alerts": "시세 점검", "erp_preview": "ERP 전표 미리보기",
    "disclosures": "보유 종목 공시·권리 감시", "find_instrument": "종목 찾기", "guide_limits": "투자 지침 한도",
    "strategies": "전략 목록",
}
# 예정 도구 (R-131): 블록 요청서가 모이면 만들어요. 데이터부터 들여야 해서 아직 도구가 없어요 (STP-9200).
PLANNED = {
    "pair_spread": ("페어 괴리", "롱숏 페어 테이블과 두 종목 괴리율. 페어 정의 데이터가 먼저 필요해요"),
    "financials": ("재무 지표", "PER·PBR·업종 평균. DART 재무제표와 업종 코드를 먼저 들여야 해요"),
    "excel_sheet": ("엑셀 장표 읽기", "운용역이 첨부한 엑셀의 셀·수식 읽기 (매크로는 실행하지 않아요). 첨부 기능 뒤"),
    "price_history": ("가격 이력", "기간 시가·종가 이력. 지금은 원장 평가 종가만 있어 실험실이 다음 날 종가로 체결해요"),
}
OPEN_WORLD = {"disclosures"}     # asks DART on the internet; every other tool reads only the local DB

INSTRUCTIONS = """MiniSTP: 법인 주식투자 원장("체결이 곧 전표다")의 읽기 전용 도구입니다.
- 모든 도구는 읽기 전용 DB 세션에서 화면과 같은 조회를 실행해요. 결과마다 같은 숫자를 볼 수 있는 화면 번호(screen)가 있으니 답할 때 함께 적어 주세요.
- 주문·취소·결재 승인·마감·불일치 판단을 하는 도구는 없습니다. 그런 일이 필요하면 사람이 할 일(명령이나 화면)로 안내하세요.
- 금액은 원 단위 정수(또는 정확한 십진 문자열)입니다. 숫자를 지어내지 말고 도구 결과만 근거로 쓰세요."""

PROMPTS = {
    "daily_close_review": (
        "일 마감 점검",
        ("영업일 {date}의 마감 상태를 점검해 주세요.\n"
        "1) close_check(date={date})로 단계별 상태를 보고, 막힌 단계가 있으면 이유를 적어 주세요.\n"
        "2) recon_status(date_from={date}, date_to={date}, only_breaks=true)로 증권사 대사 불일치를 확인하고, "
        "불일치마다 explain_event나 order_blotter로 근거를 찾아 원인 후보를 적어 주세요.\n"
        "3) integrity_check()로 원장 내부 대사가 모두 일치하는지 확인해 주세요.\n"
        "4) 마지막에 '사람이 할 일' 목록(명령 또는 화면 번호)으로 정리해 주세요. 판단·처리는 직접 하지 말고 제안만 하세요.")),
    "explain_entry": (
        "전표 설명",
        ("원장 이벤트 seq {seq}를 회계 담당자에게 설명해 주세요. explain_event(seq={seq})로 이벤트 원문, "
        "보유·예수금 변동, 분개, ERP 증빙번호를 확인하고, 왜 이 계정들이 차변·대변에 왔는지 한국 회계 기준으로 풀어 주세요. "
        "확인할 수 있는 화면 번호(STP-3100, STP-3200)를 함께 적어 주세요.")),
    "erp_pre_send_review": (
        "ERP 전송 전 검토",
        ("{date_from}~{date_to} 전표를 ERP에 올리기 전에 검토해 주세요.\n"
        "1) erp_preview(date_from={date_from}, date_to={date_to})로 전표 수와 차대 합계, 계정별 합계를 확인해 주세요. "
        "ok=false면 거부 이유와 고칠 방법을 적어 주세요.\n"
        "2) trial_balance(day={date_to})와 계정별 합계가 어떻게 이어지는지 설명해 주세요.\n"
        "3) 기간 안 close_check로 마감 안 된 날이 있는지 확인해 주세요.\n"
        "파일 생성(python -m ministp erp export)은 사람이 해요.")),
    "disclosure_review": (
        "보유 종목 공시 점검",
        ("최근 {days}일 보유 종목 공시를 점검해 주세요.\n"
         "1) disclosures(days={days})로 공시를 받고, ok=false면 이유(인증키·네트워크)를 알려 주세요.\n"
         "2) 우선순위 높음부터 종목별로 무엇이 바뀌는지(수량·단가·현금·거래 가능 여부)와 기준일·효력일을 원문 링크와 함께 정리해 주세요.\n"
         "3) holdings()로 해당 종목의 보유 수량과 장부금액을 확인해 영향 규모를 적어 주세요.\n"
         "4) 마지막에 '사람이 할 일'(권리처리, 대사 때 확인할 점, 결재가 필요한 판단)로 정리해 주세요. 원장 기록은 하지 마세요.")),
}


def describe() -> str:
    """The catalog as text, for `ministp mcp --list` and the README."""
    lines = ["- accounts (내 계좌): 부른 사람이 권한을 가진 계좌와 그 법인의 AI 설정. MCP 서버만 줘요."]
    for name in TOOL_NAMES:
        doc = " ".join((getattr(ReadTools, name).__doc__ or "").split())
        lines.append(f"- {name} ({TITLES[name]}): {doc}")
    lines.append("MCP 서버의 도구는 모두 account_id(볼 계좌)를 받고, 부른 사람의 계좌 권한·킬 스위치·법인 AI 설정을 본 뒤"
                 " 마스킹한 결과를 내보내며 호출마다 mcp_calls에 남겨요 (STP-9310 MCP 탭, mcp --calls).")
    return "\n".join(lines)


def to_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False)
