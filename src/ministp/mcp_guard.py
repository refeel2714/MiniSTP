"""R-116·R-130 MCP 서버의 통제와 기록 (12/10 사용자 "MCP 서버를 AI 통제 안으로").

`ministp mcp`에 붙은 클라이언트(Claude 데스크톱, Claude Code …)가 도구를 부를 때마다 여기를 지나요.
AI 작업자와 같은 통제를 걸어요: 부른 사람에게 그 계좌의 권한이 있어야 하고, 킬 스위치가 꺼져 있어야 하고,
그 계좌 법인의 AI 사용·외부 반출이 켜져 있어야 해요(MCP 클라이언트는 결과를 제 LLM에 넘기므로 외부로 봐요).
결과는 법인 설정대로 마스킹한 뒤 내보내고, 호출마다 `mcp_calls`에 한 행을 남겨요(막음·오류도).
기록을 남기지 못하면 결과를 내보내지 않아요. 이 모듈은 MCP SDK를 쓰지 않아요(`mcp_server`가 묶어요).
"""
import datetime as dt
import json
import os
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

import psycopg
from psycopg.types.json import Jsonb

from . import ai_ops, approval, audit
from .agent_tools import LOCAL_FILES, ReadTools, ToolFailure
from .store import DEFAULT_ACCOUNT

SENT_CHARS = 60000      # 기록에 남기는 반출 내용 상한 (AI 작업자 호출 기록과 같아요)
OUTCOMES = {"OK": "정상", "ERROR": "오류", "BLOCKED": "막음"}
ACCOUNTS_TOOL = "accounts"
GRANT_HINT = ("DB 역할에 기록 권한이 없으면 psql에서 한 번: grant insert on mcp_calls to <역할>; "
              "grant usage on sequence mcp_calls_id_seq to <역할>;")


def session_name(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.UTC)
    return f"mcp-{socket.gethostname()[:20]}-{os.getpid()}-{now:%m%d%H%M%S}"


def rows_out(out) -> int:
    """내보낸 결과의 행 수: 화면 조회 결과의 표마다 행을 더해요(목록을 돌려주는 도구는 그 길이)."""
    if isinstance(out, dict) and isinstance(out.get("results"), list):
        return sum(len(t.get("rows") or []) for r in out["results"] for t in (r.get("data") or {}).values())
    if isinstance(out, dict):
        return sum(len(v) for v in out.values() if isinstance(v, list))
    return 0


def _clip(text: str, n: int = SENT_CHARS) -> str:
    return text if len(text) <= n else text[:n - 1] + "…"


@dataclass
class McpGuard:
    tools: ReadTools
    user: str = ""                       # 부른 사람: 이 PC의 로그인 이름 (화면·명령과 같은 사람)
    session_id: str = field(default_factory=session_name)
    default_account: str | None = None   # `ministp mcp --account`, 없으면 기본 계좌
    environ: Mapping = field(default_factory=lambda: os.environ)
    connect: Callable = psycopg.connect
    client: str = ""                     # MCP 클라이언트 이름 (연결할 때 알려 줘요)
    clock: Callable[[], dt.datetime] | None = None   # 기록 시각 (샘플이 그날로 남길 때만, 보통은 DB 시각)

    def __post_init__(self):
        self.user = self.user or audit.os_user()      # MCP 서버는 이 PC 로그인으로 떠요 (명령과 같은 사람)

    # ---------- 도구 하나 부르기 ----------

    def run(self, tool: str, args: dict, account_id: str | None = None, client: str = "") -> dict:
        """도구 하나: 통제 → 실행 → 마스킹 → 기록 → 결과. 막히면 까닭을 ToolFailure로 알려요."""
        started = time.monotonic()
        account = (account_id or self.default_account or DEFAULT_ACCOUNT).strip()
        args = {k: v for k, v in args.items() if v is not None}
        with self._conn() as conn:
            known = self._known(conn, account)
            log = dict(tool=tool, args=args, account=account if known else None, client=client or self.client)
            why = self._blocked(conn, account, known, tool)
            if why:
                self._record(conn, **log, outcome="BLOCKED", error=why, started=started)
                raise ToolFailure(why)
            setting = ai_ops.company_setting(conn, ai_ops.company_of(conn, account))
            masker = ai_ops.Masker.for_setting(conn, setting, self.environ)
            try:
                out = getattr(replace(self.tools, account_id=account), tool)(**args)
            except (ToolFailure, TypeError) as e:
                self._record(conn, **log, outcome="ERROR", error=str(e), started=started)
                raise ToolFailure(str(e)) from e
            out = masker.data(out)
            if isinstance(out, dict):
                out = {"account_id": account, **out}
            text = json.dumps(out, ensure_ascii=False, default=str)
            self._record(conn, **log, outcome="OK", rows=rows_out(out), masked=masker.count, sent=text,
                         started=started)
            return out

    def accounts(self, client: str = "") -> dict:
        """부른 사람이 볼 수 있는 계좌(권한이 있는 계좌)와 그 법인의 AI 설정. 도구의 account_id에 이 ID를 넣어요."""
        started = time.monotonic()
        with self._conn() as conn:
            today = self.tools.today()
            kill = ai_ops.kill_switch(conn)
            if kill.active:
                why = f"킬 스위치가 켜져 있어요 ({kill.reason}). 권한 관리자가 STP-9300에서 끄면 다시 답해요"
                self._record(conn, ACCOUNTS_TOOL, {}, None, client or self.client, "BLOCKED", error=why,
                             started=started)
                raise ToolFailure(why)
            rows = []
            for aid, alias, company in conn.execute(
                    "select account_id, alias, company_id from trading_accounts order by account_id"):
                rights = approval.rights_of(conn, self.user, aid, today)
                if not rights:
                    continue
                s = ai_ops.company_setting(conn, company)
                state = ("꺼짐" if not s.ai_enabled else "외부 반출 막음" if not s.external_llm else "켜짐")
                rows.append({"account_id": aid, "alias": aid if s.mask_accounts else alias, "company_id": company,
                             "rights": sorted(rights), "ai": state,
                             "default": aid == (self.default_account or DEFAULT_ACCOUNT)})
            out = {"user": self.user, "accounts": rows,
                   "note": "도구마다 account_id로 계좌를 골라요. AI가 '켜짐'인 계좌만 답해요(STP-9300 AI 통제)."}
            self._record(conn, ACCOUNTS_TOOL, {}, None, client or self.client, "OK", rows=len(rows),
                         sent=json.dumps(out, ensure_ascii=False), started=started)
            return out

    # ---------- 통제 ----------

    def _conn(self):
        try:
            return self.connect(self.tools.dsn, autocommit=True)
        except psycopg.Error as e:
            raise ToolFailure(f"DB에 연결하지 못했어요: {type(e).__name__}") from e

    @staticmethod
    def _known(conn, account: str) -> bool:
        return conn.execute("select 1 from trading_accounts where account_id = %s", (account,)).fetchone() is not None

    def _blocked(self, conn, account: str, known: bool, tool: str = "") -> str | None:
        """막을 까닭(없으면 None): 없는 계좌, 권한 없음, 킬 스위치, 법인 AI 사용·외부 반출, (엑셀 장표는) 첨부 허용."""
        if not known:
            return f"없는 계좌예요: {account}. accounts 도구로 볼 수 있는 계좌를 확인해요"
        if not approval.rights_of(conn, self.user, account, self.tools.today()):
            return (f"{self.user}에게 계좌 {account}의 권한이 없어요. 권한 관리자가 STP-5200에서 주면 볼 수 있어요"
                    " (accounts 도구로 볼 수 있는 계좌를 확인해요)")
        kill = ai_ops.kill_switch(conn)
        if kill.active:
            return f"킬 스위치가 켜져 있어요 ({kill.reason}). 권한 관리자가 STP-9300에서 끄면 다시 답해요"
        s = ai_ops.company_setting(conn, ai_ops.company_of(conn, account))
        if not s.ai_enabled:
            return f"법인 {s.company_id}은 AI를 쓰지 않아요 (STP-9300 AI 통제에서 켜야 해요)"
        if not s.external_llm:
            return (f"법인 {s.company_id}은 외부 LLM 반출을 막았어요. MCP 클라이언트는 결과를 제 LLM에 넘기므로"
                    " 답하지 않아요 (STP-9300 AI 통제)")
        if tool in LOCAL_FILES and not s.attach_files:
            return f"법인 {s.company_id}은 첨부 허용이 꺼져 있어 엑셀 장표를 읽지 않아요 (STP-9300 AI 통제)"
        return None

    # ---------- 기록 ----------

    def _record(self, conn, tool: str, args: dict, account: str | None, client: str, outcome: str, *,
                rows: int = 0, masked: int = 0, sent: str = "", error: str = "", started: float) -> None:
        try:
            record(conn, session_id=self.session_id, client=client, called_by=self.user, account_id=account,
                   tool=tool, args=args, rows_out=rows, masked=masked, sent=sent,
                   elapsed_ms=int((time.monotonic() - started) * 1000), outcome=outcome, error=error,
                   called_at=self.clock() if self.clock else None)
        except psycopg.Error as e:
            raise ToolFailure("호출 기록(mcp_calls)을 남기지 못해 결과를 내보내지 않았어요"
                              f" ({e.diag.message_primary or type(e).__name__}). {GRANT_HINT}") from e


def record(conn, *, session_id: str, client: str, called_by: str, account_id: str | None, tool: str, args: dict,
           rows_out: int = 0, masked: int = 0, sent: str = "", elapsed_ms: int = 0, outcome: str = "OK",
           error: str = "", called_at: dt.datetime | None = None) -> None:
    conn.execute(
        "insert into mcp_calls (session_id, client, called_by, account_id, tool, args, rows_out, masked, sent,"
        " elapsed_ms, outcome, error, called_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
        " coalesce(%s, now()))",
        (session_id, client[:100], called_by, account_id, tool, Jsonb(json.loads(json.dumps(args, default=str))),
         rows_out, masked, _clip(sent), elapsed_ms, outcome, (error or "")[:1000], called_at))


def calls(conn, *, day_from: dt.date | None = None, day_to: dt.date | None = None, outcome: str | None = None,
          tool: str | None = None, call_id: int | None = None) -> list[tuple]:
    """MCP 호출 기록: (id, 세션, 클라이언트, 부른 사람, 계좌, 도구, 입력, 행 수, 마스킹, 걸린 ms, 결과, 오류, 시각, 반출 내용),
    새 것부터. 기간은 호출 시각의 서울 날짜예요."""
    where, args = [], []
    for cond, v in (("(called_at at time zone 'Asia/Seoul')::date >= %s", day_from),
                    ("(called_at at time zone 'Asia/Seoul')::date <= %s", day_to),
                    ("outcome = %s", outcome), ("tool = %s", tool), ("id = %s", call_id)):
        if v:
            where.append(cond)
            args.append(v)
    return conn.execute(
        "select id, session_id, client, called_by, account_id, tool, args, rows_out, masked, elapsed_ms, outcome,"
        " error, called_at, sent from mcp_calls" + (" where " + " and ".join(where) if where else "")
        + " order by id desc", args).fetchall()
