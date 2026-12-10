"""R-116 `python -m ministp mcp`: MiniSTP as a local MCP server (stdio) with read-only tools only.

Every tool goes through `mcp_guard.McpGuard` (R-130, 12/10 사용자 "MCP 서버를 AI 통제 안으로"): the caller's
rights on the account, the kill switch and the company's AI settings, masking, and one `mcp_calls` row per call.
The MCP SDK is an optional dependency (`uv sync --extra mcp`); the rest of MiniSTP never imports it.
"""
import inspect
import typing

from .agent_tools import INSTRUCTIONS, OPEN_WORLD, PROMPTS, TITLES, TOOL_NAMES, ReadTools, ToolFailure
from .mcp_guard import ACCOUNTS_TOOL, McpGuard

SERVER_NAME = "ministp"
ACCOUNT_NOTE = (" account_id: 볼 계좌 ID (비우면 기본 계좌). 부른 사람에게 권한이 있고 법인 AI가 켜진 계좌만 답해요."
                " 고를 수 있는 계좌는 accounts 도구로 봐요.")
GUARD_NOTE = ("\n- 도구마다 account_id로 계좌를 골라요(비우면 기본 계좌). 부른 사람에게 권한이 있는 계좌만, 그 법인의 AI 설정이"
              " 켜져 있을 때만 답하고, 법인 설정대로 이름·계좌를 가린 결과를 내보내요. 호출은 모두 기록돼요(STP-9310).")


def _client(ctx) -> str:
    """연결한 MCP 클라이언트의 이름·버전 (요청 밖이거나 알려 주지 않으면 빈 글)."""
    try:
        info = ctx.session.client_params.client_info
        return f"{info.name} {info.version}".strip()
    except Exception:       # noqa: BLE001 - 시험처럼 요청 밖에서 부르면 문맥이 없어요
        return ""


def told(fn):
    """도구가 답하지 못한 까닭(막음·입력 오류)은 클라이언트에 그대로 알려요. 그 밖의 예외는 SDK가 감춰요."""
    from mcp.server.mcpserver.exceptions import ToolError
    try:
        return fn()
    except ToolFailure as e:
        raise ToolError(str(e)) from e


def guarded(guard: McpGuard, name: str, context_type):
    """ReadTools 메서드 하나를 통제를 거치는 도구로: 원래 입력 + account_id, MCP 문맥은 클라이언트 이름에만 써요."""
    fn = getattr(ReadTools, name)
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn)
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values() if p.name != "self"]
    params += [inspect.Parameter("account_id", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None),
               inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=context_type)]

    def call(**kw):
        ctx = kw.pop("ctx", None)
        account = kw.pop("account_id", None)
        return told(lambda: guard.run(name, kw, account_id=account, client=_client(ctx)))
    call.__name__ = name
    call.__doc__ = (fn.__doc__ or name).rstrip() + ACCOUNT_NOTE
    call.__signature__ = sig.replace(parameters=params, return_annotation=dict)
    call.__annotations__ = {**{p.name: p.annotation for p in params}, "return": dict}
    return call


def build_server(guard: McpGuard):
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer(SERVER_NAME, title="MiniSTP 원장 (읽기 전용)", instructions=INSTRUCTIONS + GUARD_NOTE)

    def accounts(ctx: Context | None = None) -> dict:
        """부른 사람이 볼 수 있는 계좌(권한이 있는 계좌)와 그 법인의 AI 설정(켜짐·꺼짐·외부 반출 막음).
        다른 도구의 account_id에 여기 나온 ID를 넣어요."""
        return told(lambda: guard.accounts(client=_client(ctx)))
    server.add_tool(accounts, name=ACCOUNTS_TOOL, title="내 계좌",
                    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                                openWorldHint=False))
    for name in TOOL_NAMES:
        server.add_tool(guarded(guard, name, Context), name=name, title=TITLES[name],
                        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                                    openWorldHint=name in OPEN_WORLD))

    title, text = PROMPTS["daily_close_review"]

    @server.prompt(name="daily_close_review", title=title)
    def daily_close_review(date: str) -> str:
        """영업일 하나의 마감 상태를 단계·대사·내부 점검 순서로 점검하고 사람이 할 일로 정리해요."""
        return text.format(date=date)

    title2, text2 = PROMPTS["explain_entry"]

    @server.prompt(name="explain_entry", title=title2)
    def explain_entry(seq: str) -> str:
        """원장 이벤트 하나의 분개를 회계 담당자에게 근거와 함께 설명해요."""
        return text2.format(seq=seq)

    title3, text3 = PROMPTS["erp_pre_send_review"]

    @server.prompt(name="erp_pre_send_review", title=title3)
    def erp_pre_send_review(date_from: str, date_to: str) -> str:
        """ERP에 올리기 전에 기간 전표의 차대·계정별 합계·마감 여부를 검토해요."""
        return text3.format(date_from=date_from, date_to=date_to)

    title4, text4 = PROMPTS["disclosure_review"]

    @server.prompt(name="disclosure_review", title=title4)
    def disclosure_review(days: str = "14") -> str:
        """보유 종목 최근 공시를 우선순위별로 보고 권리처리·대사·결재로 사람이 할 일을 정리해요."""
        return text4.format(days=days)

    return server


def serve(guard: McpGuard) -> None:
    build_server(guard).run("stdio")
