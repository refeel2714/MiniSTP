"""R-116 `python -m ministp mcp`: MiniSTP as a local MCP server (stdio) with read-only tools only.

The MCP SDK is an optional dependency (`uv sync --extra mcp`); the rest of MiniSTP never imports it.
"""
from .agent_tools import INSTRUCTIONS, OPEN_WORLD, PROMPTS, TITLES, TOOL_NAMES, ReadTools

SERVER_NAME = "ministp"


def build_server(tools: ReadTools):
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer(SERVER_NAME, title="MiniSTP 원장 (읽기 전용)", instructions=INSTRUCTIONS)
    for name in TOOL_NAMES:
        server.add_tool(getattr(tools, name), name=name, title=TITLES[name],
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


def serve(tools: ReadTools) -> None:
    build_server(tools).run("stdio")
