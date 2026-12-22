"""Screen definitions (YAML) and the validator that ties them to the DB schema.

A definition says what a screen shows, never how: search conditions, grids, the
transaction each grid calls and, for every column, the DB column it comes from.
Korean column names are not typed into the definition; they are read from the
schema COMMENTs, so the ERD, pgAdmin and the screens always use the same words.
"""
import re
from dataclasses import asdict, dataclass, field
from importlib.resources import files

import yaml

from .. import asset_catalog
from .actions import ACTIONS
from .transactions import TRANSACTIONS

FORMATS = {"text", "code", "number", "money", "rate", "date", "datetime", "time", "json", "series", "steps"}
RIGHT = {"number", "money", "rate"}
COLORS = {None, "sign", "side", "status", "verdict", "check"}  # verdict: the row's ok field · check: 통과 초록, 걸린 사유 빨강
# 셀 표시 유형: how a cell is drawn on top of its value. The value stays; the picture sits next to it.
#   badge  종목 배지: 이름 첫 글자, 아래에 코드. 색은 코드에서 정해지고 모양은 자산 유형
#   screen 화면코드 링크: 값(STP-xxxx)을 누르면 그 화면이 열려요. 볼 권한이 없는 화면은 흐리게 (화면 안내 STP-0100)
#   tour   설명 보기 링크: 그 화면을 열면서 설명 단계를 바로 시작해요 (?guide=1)
#   bar    셀 안 막대: 이 열에서 가장 큰 값 대비 크기
#   meter  비율 막대: 0~1 값을 %와 막대로 (of가 없으면 막대 끝은 그 목록에서 가장 큰 값)
#   spark  추세선: 숫자열(오래된 값부터)
#   pill   상태 표시: 색 규칙이 고른 색의 둥근 표시
#   steps  진행 단계: 단계마다 점 하나 (끝 · 진행 중 · 멈춤 · 전), 값은 단계별 상태의 목록
#   link   바깥 원문 링크: http(s) 주소만 새 창으로 열어요 (공시 원문, 회사 홈페이지). 다른 값은 글자 그대로
DISPLAYS = {None, "badge", "bar", "meter", "spark", "pill", "steps", "link", "pop", "target", "screen", "tour"}
DISPLAY_FORMATS = {"badge": {"text"}, "bar": {"number", "money"}, "meter": {"rate", "number"}, "spark": {"series"},
                   "pill": {"text", "code"}, "steps": {"steps"}, "link": {"text"}, "pop": {"text"}, "target": {"rate"},
                   "screen": {"code"}, "tour": {"code"}}
# pop: 칸에는 요약('장부 3개')만 적고, 누르면 `pop` 열(json: title, head, num, rows, foot)의 작은 표가 떠요.
# 여러 값을 한 칸에 늘어놓지 않으려고 써요.
#   target 목표 막대: 0~1 비중을 막대로, 같은 행의 목표·하한·상한 열(goal)을 검은 선과 옅은 띠로 (목표 자산배분 R-122)
DRAWN_ONLY = {"series": "spark", "steps": "steps"}   # formats that have no text form: they are always drawn
STEP_STATES = {"done", "now", "stop", "wait"}
MAX_STEPS = 6
LINKISH = {"link", "screen", "tour"}   # 카드 보기에서도 그대로 링크인 표시 유형
PILL_COLORS = {"status", "side", "verdict", "check"}
# 그리드 보기: grid 표 · cards 한 행 요약 카드 · calendar 달력(하루가 한 칸, 칸 색은 상태 열의 색 규칙)
#            · taccount 분개(처음엔 전표 보기: ERP 전표처럼 차변 계정·과목·금액과 대변 계정·과목·금액을 나란히. T계정과 표로 바꿔 볼 수 있음)
#            · map 구성 지도(행 하나가 타일 하나, 면적은 크기 열, 색은 부호 열. 표 보기의 그리드에 map만 적으면 바꿔 보는 보기로 붙음)
#            · doc 문서(12/10 사용자 "결과값을 그리드로 표기하니 한계, LLM이 답하듯 줄글로, 문서화는 내보내기"): 행 하나가 글 한
#              덩어리. 사람이 쓴 글은 쓴 그대로, AI·시스템 글은 마크다운(제목·문단·목록·굵게·코드·표·인용)으로 그려요.
#              머리의 '내보내기'로 Markdown 파일·인쇄(PDF)·복사.
VIEWS = {"grid", "cards", "calendar", "taccount", "map", "doc"}
VIEW_NAMES = {"cards": "카드", "calendar": "달력", "taccount": "T계정", "map": "구성 지도", "doc": "문서"}
DOC_NEEDS = {"who", "text"}           # who: 누가 쓴 글인지(DOC_WHO) 열 · text: 글 열
DOC_KEYS = DOC_NEEDS | {"head", "title", "sheets", "links"}   # head: 글 머리 열 · title: 내보낼 때 문서 제목이 되는 트랜잭션 meta 키
# links: 글 아래에 붙는 화면 바로가기 열 ([{screen, label, params}], 12/21 사용자: 효력이 생기는 일은 업무 화면에서)
# · sheets: 엑셀 시트가 든 데이터셋 열 ([{name, head, number, rows, note, source}], 보이지 않아 그리드 열로는 적지 않아요):
#   그 열에 표가 있으면 내보내기에 엑셀이 생겨요(시트마다 표 하나)
DOC_WHO = {"person": "사람이 쓴 글 (쓴 그대로)", "ai": "AI 글 (마크다운)", "system": "시스템 글 (마크다운, 흐리게)",
           "wait": "AI 차례 기다림 (잔잔한 표시와 짧은 안내)",
           "think": "AI 생각 중 (반짝이는 표시와 짧은 안내, 답이 오면 그 자리에 답이 차례로 나타나요)"}
MAP_NEEDS = {"label", "size"}       # map: 타일의 이름 열, 면적이 되는 열
MAP_KEYS = MAP_NEEDS | {"tone"}     # tone: 색이 되는 열 (크기 대비 +는 빨강, -는 파랑)
TACCOUNT_NEEDS = {"account", "debit", "credit"}       # view: taccount 에 꼭 적는 열
TACCOUNT_KEYS = TACCOUNT_NEEDS | {"name", "entry"}     # name: 계정명 열 · entry: 전표를 가르는 열
LOADS = {"search", "open", "master", "input"}
# 체크박스(pick): 행 앞의 체크박스로 여러 행을 골라요. {param[, when][, group]}
#   param 체크한 행의 키(쉼표로 이음)를 받는 조건이자 처리 트랜잭션의 입력 · when 체크할 수 있는 행인지(참·거짓 열)
#   · group 같은 값의 행을 함께 체크·해제하는 열(묶음은 전부 아니면 전무)
PICK_KEYS = {"param", "when", "group"}
# 화살표(transfer, 12/5 사용자 STP-4420): 가로 칸(탭 layout: row)에서 바로 왼쪽 그리드와 이 그리드 사이에 → ← 를 둬요.
#   {from, add, remove}  from 바로 왼쪽 그리드 · add → 왼쪽에서 체크한 행을 이 그리드로 넣는 처리 · remove ← 이 그리드에서
#   체크한 행을 빼는 처리. 입력 창 없이 바로 처리하고, 두 그리드 다 체크박스(pick)가 있어야 해요. 처리는 체크한 행(그 그리드의
#   pick param)과 그리드가 열린 값(link)만 받아요.
TRANSFER_KEYS = {"from", "add", "remove"}
# 화면에서 쓰는 줄(draft): 입력 창으로 한 줄씩 더하는 행. 저장하지 않고, 줄들이 `줄번호:값:값,…`로 param 조건이 돼요.
#   {param, fields}  fields 입력 창 항목(순서대로 값이 이어져요). 버튼은 공통 버튼 셋(추가·삭제·초기화)이라 적지 않아요.
DRAFT_NEEDS = {"param", "fields"}
DRAFT_KEYS = DRAFT_NEEDS
# 다른 화면으로 넘기기(handoff): 모든 행의 한 열 값을 이어 다른 화면의 화면에서 쓰는 줄로 보내요. {label, screen, column, param}
HANDOFF_KEYS = {"label", "screen", "column", "param"}
# 요청 쓰는 상자(compose, 12/10 사용자 "요청은 줄글로 풀어 쓸 수 있게, 자유도를 많이"): 그리드 위에 따로 놓인 큰 글 상자.
#   {button, text[, title][, rows][, placeholder][, examples][, max]}  title 상자 제목 · button 그 그리드의 처리 버튼(입력 창 대신 이 상자로 열려요,
#   행을 고르지 않는 버튼) · text 그 버튼에서 줄글을 받는 항목(type: textarea) · rows 처음 높이(줄) · examples 눌러 채우는 보기 문장
#   · max 글자 수 한도(세는 것만 보여 줘요, 서버가 다시 검사)
#   · ai: true 면 AI에게 맡기는 상자(12/10 사용자 "AI 관련 트랜지션은 AI 친화적 UI"): AI 표시(✦)와 AI 색, 보내는 동안 반짝임
COMPOSE_NEEDS = {"button", "text"}
COMPOSE_KEYS = COMPOSE_NEEDS | {"title", "rows", "placeholder", "examples", "max", "ai"}
EDIT_NEEDS = {"column", "base", "param"}
EDIT_KEYS = EDIT_NEEDS | {"add"}   # 버튼은 공통 버튼(추가는 add가 있을 때, 삭제·초기화는 늘)

# 공통 버튼 (12/4 사용자): 입력·관리 화면의 버튼 이름은 이 넷으로 통일해요. 조회조건 줄에는 [초기화][조회]가 늘 있고,
# 화면에서 쓰는 줄(draft)·입력 그리드(edit)는 추가·삭제·초기화를 플랫폼이 그려요. 처리 버튼(actions)은
#   추가·수정·삭제 그대로, 한 그리드에 같은 종류가 여럿이면 '항목 + 추가|수정|삭제'(예 식별자 추가, 상태 수정),
#   그 밖의 업무 동작은 BUSINESS_BUTTONS의 이름만 써요(등록·변경·지정·바꾸기·입력·회수 같은 말은 쓰지 않아요).
# 원장과 기준정보는 지우지 않아서 삭제는 '사용 안 함·해지·회수·지침 없음' 같은 새 이력 행이에요. 정의 순서는 추가 → 수정 → 삭제 → 업무이고, 화면은 플랫폼이 붙이는 초기화·저장을 끼워 추가 → 수정 → 초기화 → 저장 → 삭제 → 업무로 그리드 머리 오른쪽에 놓아요(12/4).
COMMON_BUTTONS = ("추가", "수정", "삭제", "초기화")
BUSINESS_BUTTONS = {
    "결재 요청", "승인하고 전송", "승인", "반려", "요청 취소", "주문 취소",   # 주문 결재 (주문 취소: 나간 주문의 미체결 잔량)
    "원인 판단", "배분 정정 요청", "규칙대로 확정",                     # 대사·배분
    "기본 지정", "기본 해제", "복원", "추천 적용", "종목 연결",          # 기준정보
    "적용", "폐기",                                                  # 외부 적재
    "보고 완료", "보고 불필요", "다시 찾기",                           # 공시 보고
    "승인 요청", "중지",                                              # 전략 운용 (R-128)
    "AI 번역", "답 달기", "검토", "재개", "해제", "사후 확인", "보내기",   # AI 지원 (R-129~R-132)
    "전일 가격 이월",                                                # 평가가격 (R-151)
    "일 마감 실행", "장부 마감",                                       # 일 마감 (v1.110): 명령 창의 daily·close
    "상환", "환매", "기준가 반영", "증권사에서 받기",                    # 단기금융 (R-164, R-167)
    "잠금 해제",                                                     # 로그인 (R-156)
    "허용", "차단",                                                  # AI 소스 반출 (R-158)
    "요청", "접수", "보완 요청", "AI 해석", "해석 생략", "설계 확정",     # 개발 요청 (R-158): 여섯 단계를 넘기는 동작
    "개발 시작", "테스트 요청", "테스트 통과", "테스트 반려", "배포 승인", "종료",
}


def button_rank(label: str) -> int | None:
    """공통 버튼 순서(추가 0, 수정 1, 삭제 2, 업무 3). 규칙에 맞지 않는 이름이면 None."""
    if label in BUSINESS_BUTTONS:
        return 3
    head, _, verb = label.rpartition(" ")
    if verb in COMMON_BUTTONS[:3] and label == label.strip() and "  " not in label:
        return COMMON_BUTTONS.index(verb)
    return None
TAB_LAYOUTS = ("split", "stack", "row")   # 탭마다: 좌우(기본) · 위아래 · 가로 칸
MAX_ROW = 4
LAYOUTS = {"stack", "split"}   # stack: grids one under another · split: 목록 왼쪽, 상세 오른쪽
RIGHT_LAYOUTS = {"stack", "tabs"}   # split의 오른쪽: 상세를 위아래로 나눠 쌓기 · 탭으로 하나씩(탭 머리에 건수)
MAX_DETAILS = 3                # a split screen shows at most this many detail grids next to its list
CONDITION_TYPES = {"date", "text", "select", "bool", "number", "account"}
# account: 화면이 보는 계좌(맨 위 계좌 선택과 같은 값)를 조회조건 맨 앞에 둬요. 트랜잭션 조건이 아니고 바꾸면 화면을 다시 열어요.
# an input window takes the same kinds of value as a search condition, and one more: textarea, 여러 줄 글 (요청·답처럼 줄글)
FIELD_TYPES = (CONDITION_TYPES - {"account"}) | {"textarea", "password"}   # password: 비밀번호 칸 (R-156)
FIELD_KINDS = {"date": {"date"}, "text": {"text", "select", "textarea"}, "int": {"number", "text", "select"}, "bool": {"bool"},
               "secret": {"password"}}   # secret: 감사 로그와 오류에 값을 남기지 않는 입력 (비밀번호)
SCREEN_ID = re.compile(r"^STP-\d{4}$")


class DefinitionError(ValueError):
    pass


# 계좌가 쓰는 기능: 화면의 조건·그리드·열·입력 항목에 `feature`를 적으면 그 기능을 쓰는 계좌에서만 보여요.
#   allocation  배분 장부 (R-120): 계좌에 기본 장부 말고 장부가 있거나 배분 비율표가 있을 때
FEATURES = {"allocation": "배분 장부 (계좌 마스터의 배분 여부가 Y인 계좌)"}


@dataclass
class Column:
    name: str
    source: str | None = None   # table.column whose COMMENT gives the label
    label: str | None = None    # only for values that have no DB column (computed)
    format: str = "text"
    color: str | None = None
    width: int | None = None
    display: str | None = None  # 셀 표시 유형 (DISPLAYS)
    # badge: two other columns of the same grid are drawn inside the badge cell instead of as columns of their own
    code: str | None = None     # the column written under the name (종목코드); it also picks the colour
    shape: str | None = None    # the column whose value picks the shape (자산유형)
    # meter on a quantity: the column that is the whole ("4 / 10"); it is drawn inside this cell too
    of: str | None = None
    steps: list[str] = field(default_factory=list)   # steps: the name of each step, in order
    goal: list[str] = field(default_factory=list)    # target: [목표, 하한, 상한] 열 이름 (같은 그리드의 rate 열)
    sub: str | None = None      # another column written small under this value (its time, its rate); drawn here
    hidden: bool = False        # in the rows (row key, link, button values) but not drawn as a column
    # 코드명: the 공통코드 group whose names this column is shown with. A column whose source is the column a group
    # is stored in (code_groups.used_by) gets it by itself; write it only for a value that has no such source.
    codes: str | None = None
    help: str | None = None     # 열 머리에 머물면 뜨는 설명. 없으면 DB 주석을 써요(화면 계산 값은 여기에 적어요)
    feature: str | None = None  # 이 기능을 쓰는 계좌에서만 보여요 (FEATURES)
    pop: str | None = None      # display: pop의 작은 창 내용이 든 숨긴 json 열
    # display: pill 중 AI가 일하는 중인 값(처리 중 …): AI 색으로 반짝이는 상태 표시 (12/10 사용자 "AI 친화적 UI")
    working: list[str] = field(default_factory=list)

    @property
    def align(self) -> str:
        return "right" if self.format in RIGHT and self.display != "meter" else "left"


@dataclass(frozen=True)
class CellLink:
    """셀 두 번 누르기의 갈 곳 (12/5 사용자: 열의 성격마다 그 화면으로. 종목 → 종목정보, 계좌 ID → 계좌 관리 …).

    열의 source나 이름으로 성격을 알아봐요. 이름 열(종목명·계좌 별칭 …)은 같은 그리드의 ID 열 값을 넘겨요.
    by: 넘기는 방식. 갈 화면의 조회조건 이름이면 그 조건으로 조회해서 열고, account면 위쪽 계좌를 그 계좌로 바꿔 열고,
    row면 그 화면 목록에서 그 키의 행을 골라 열어요(장부 관리는 그 행의 계좌로)."""
    kind: str
    screen: str
    by: str
    ids: frozenset[str]                       # ID가 든 열 (source 또는 열 이름)
    names: frozenset[str] = frozenset()       # 이름이 든 열: 같은 그리드의 ID 열 값을 써요


CELL_LINKS = (
    CellLink("종목", "STP-7100", "keyword", frozenset({"instruments.symbol", "order_request_lines.symbol", "symbol"}),
             frozenset({"instruments.name", "instrument_name"})),
    CellLink("계좌", "STP-4400", "account",
             frozenset({"trading_accounts.account_id", "account_guides.account_id", "user_rights.account_id", "account_id"}),
             frozenset({"trading_accounts.alias", "account_alias"})),
    CellLink("법인", "STP-4421", "company_id", frozenset({"companies.company_id", "company_id"}),
             frozenset({"companies.alias", "company_alias", "company_profiles.legal_name"})),
    CellLink("장부", "STP-4410", "row", frozenset({"ledger_books.book_id", "book_id"}),
             frozenset({"ledger_books.name", "book_name"})),
    CellLink("기관", "STP-4700", "row", frozenset({"institutions.inst_id", "inst_id"})),
    CellLink("원장 이벤트", "STP-3200", "seq", frozenset({"ledger_events.seq"})),
    CellLink("주문지", "STP-5101", "request_key", frozenset({"request_key"}), frozenset({"request_label"})),
)
LINK_BY = {"account", "row"}   # 조회조건이 아닌 넘기는 방식


def cell_link(c: "Column", g: "Grid", screen_id: str) -> dict | None:
    """이 열의 셀을 두 번 누르면 갈 곳: {kind, screen, by, from[, account]}. 이 화면 자신이면 없어요(그리드의 drill로 가요)."""
    keys = {c.source, c.name} - {None}
    for k in CELL_LINKS:
        if keys & k.ids:
            src = c.name
        elif keys & k.names:
            src = c.code if c.code and next((x for x in g.columns if x.name == c.code and {x.source, x.name} & k.ids),
                                            None) else next((x.name for x in g.columns if {x.source, x.name} & k.ids), None)
        else:
            continue
        if src is None or k.screen == screen_id:
            return None
        out = {"kind": k.kind, "screen": k.screen, "by": k.by, "from": src}
        if k.by == "row":   # 장부는 계좌마다라 그 행의 계좌로 열어요
            acct = next((x.name for x in g.columns if {x.source, x.name} & {"trading_accounts.account_id", "account_id"}), None)
            if acct and acct != src:
                out["account"] = acct
        return out
    return None


def cell_link_problems(screens: dict[str, "Screen"]) -> list[str]:
    """셀 연결이 가는 화면이 있고, 조회조건으로 넘기면 그 화면에 그 조건이 있어야 해요."""
    errs = []
    for k in CELL_LINKS:
        target = screens.get(k.screen)
        if target is None:
            errs.append(f"셀 연결 {k.kind}: 갈 화면 {k.screen}이 없어요")
        elif k.by not in LINK_BY and k.by not in {c.name for c in target.conditions}:
            errs.append(f"셀 연결 {k.kind}: {k.screen}에 조회조건 {k.by}가 없어요")
    return errs


def code_group(x) -> str | None:
    """The 공통코드 group a column or a 조회조건 is named from: the one it says, or the one stored in its source."""
    from ..codes import SAME_CODES, SEED, SUBSET_CODES
    explicit = getattr(x, "codes", None)
    if explicit:
        return explicit
    # 그룹의 일부 코드만 저장되는 컬럼(단기금융 상품 유형 등)도 그 그룹의 이름으로 보여요
    return (next((g.group_id for g in SEED if g.used_by and g.used_by == x.source), None) or SAME_CODES.get(x.source)
            or SUBSET_CODES.get(x.source))


@dataclass
class Field:
    """One input of a 처리 button's window."""
    name: str                   # the 처리 transaction parameter it fills
    type: str = "text"
    source: str | None = None   # table.column whose COMMENT gives the label
    label: str | None = None
    column: str | None = None   # starts with this column of the selected row (or the value the grid was opened with)
    readonly: bool = False      # shown, not typed: the key of the row being changed
    options: list[str] = field(default_factory=list)
    default: str | None = None  # "today" or a literal
    lookup: str | None = None   # 찾기 팝업: a name in lookups.yaml
    lookup_params: dict[str, str] = field(default_factory=dict)   # fixed parameters of that list
    optional: bool = False      # 화면에서 쓰는 줄의 항목만: 비워도 돼요 (예: 지정가가 비면 시장가)
    feature: str | None = None  # 이 기능을 쓰는 계좌에서만 보여요 (FEATURES)
    at: str | None = None       # 추가의 새 행: 이 항목을 쓰는 칸(그리드 열). 없으면 이름·DB 컬럼이 같은 열, 그것도 없으면 행 아래 줄
    # 자동 채번 칸 (12/4 사용자): 키는 사용자가 넣지 않아요. 보이기만 하고 보내지 않으며, 서버가 저장할 때 정해요.
    # 순번 키(company·account·guide)는 다음 번호를, 영어 코드(group·code·limit_kind·rule)는 auto_from 항목의 한글 이름을
    # 용어 사전으로 바꾼 코드를 미리 보여 줘요 (terms.py, STP4610R02).
    auto: str | None = None
    auto_from: str | None = None
    # 화면에서 쓰는 줄의 숫자 칸 (12/6 사용자 1210 피드백)
    integer: bool = False       # 양의 정수만 (수량): 숫자 아닌 글자는 칸에 들어가지 않아요
    # 가격 조건 콤보: 칸 앞에 고르는 목록을 두고, manual을 고를 때만 칸에 직접 써요. blank를 고르면 값을 비워 보내고(시장가),
    # 그 밖의 항목은 그 이름을 보내 서버가 그때의 값으로 바꿔요(현재가·상한가·하한가).
    presets: list[str] = field(default_factory=list)
    manual: str | None = None
    blank: str | None = None


@dataclass
class Button:
    """처리 버튼: shown at the top right of its grid, opens an input window, calls one 처리 transaction."""
    id: str
    label: str
    tx: str
    fields: list[Field] = field(default_factory=list)
    needs_row: bool = False     # works on the selected row; off until a row is picked
    when: dict[str, list] = field(default_factory=dict)   # only for rows whose column holds one of these values
    shows: list[str] = field(default_factory=list)        # columns of that row shown at the top of the window
    note: str | None = None     # one line in the window: what pressing 확인 does
    reload: bool = False        # open the page again afterwards: it changed what the top bar shows (계좌 선택)
    # 잠금: 그리드 트랜잭션이 주는 상태값(meta)의 이름. 값이 빈 글자가 아니면 버튼이 잠기고 그 글이 이유로 보여요
    # (권한이 없거나 묶음 검증에 걸렸을 때). 서버는 누를 때 같은 검사를 다시 해요.
    lock: str | None = None
    clears: bool = False        # 끝나면 화면에서 쓰는 줄 가운데 체크한 줄을 지워요 (요청으로 넘어갔으니까)
    # 바로 실행 (12/12 사용자): 누르면 입력 창 없이 고른 행의 값(readonly·column 칸)으로 처리해요. 서버가 더 물을 때(ask)만
    # 그 까닭과 함께 창을 띄우고, 거부되면 알림으로 보여요. 그래서 행의 값이 아닌 칸은 비워도 되는 칸이어야 해요.
    direct: bool = False


@dataclass
class Lookup:
    """찾기 팝업: a list a field opens to pick a code from, shared by every screen (lookups.yaml)."""
    name: str
    title: str
    tx: str                     # a read transaction (of any screen)
    value: str                  # the column that goes into the field
    columns: list[Column]
    shows: str | None = None    # the column shown next to the field once a row is picked (the code's name)
    # 나눠 담기 팝업: 행 여러 개를 체크하고 행마다 수량을 적어 `ID=수량/ID=수량`을 넣어요. 값은 같은 입력 창의
    # 이 항목(수량)을 나눈 것이고, 하나만 체크하면 그 수량 전부예요 (장부 배분 R-120).
    split: str | None = None
    # 나눠 담기의 합계가 입력 항목이 아니라 정해진 값일 때 (비율표: 100%). 그러면 split은 단위 글자예요.
    split_total: int | None = None
    split_unit: str = "주"
    jump: bool = True           # 바로 가기 창에 코드로 나오나 (계좌마다 다른 선택지, 예: 배분 비율표는 아니에요)
    from_form: dict[str, str] = field(default_factory=dict)   # tx param -> 같은 입력 창의 다른 항목 (예: 종목)
    # 합계가 정해지지 않은 나눠 담기 (장부 금액): 적은 값의 합계가 곧 전체예요. 행마다 값을 꼭 적고, 입력 칸 대신
    # '장부 N개 · 합계' 요약과 '설정' 버튼이 보여요. sum_to는 그 합계를 넣고 잠그는 같은 화면의 다른 조건,
    # split_fill은 '기본 비율표로 채우기'가 넣을 값이 든 열이에요.
    split_free: bool = False
    sum_to: str | None = None
    split_fill: str | None = None
    split_noun: str = "장부"    # 요약 '장부 N개 · 합계'의 이름 (그룹 공동 매수: 계좌)


@dataclass
class Grid:
    id: str
    title: str
    tx: str
    columns: list[Column]
    dataset: str = "main"
    load: str = "search"        # search: 조회 button · open: on screen open · master: on master row
                                # · input: again on every condition change (주문가능 재계산)
    master: str | None = None
    link: dict[str, str] = field(default_factory=dict)   # tx param -> master column
    about: list[str] = field(default_factory=list)       # 상세 제목 옆에 보일 마스터 열 (없으면 link 열)
    totals: list[str] = field(default_factory=list)
    view: str = "grid"          # VIEWS: grid | cards (one-row summaries) | calendar (a cell a day) | taccount
    calendar: dict | None = None  # view: calendar: {date: column, state: column}; the rest show on hover
    taccount: dict | None = None  # view: taccount: {account, debit, credit[, name][, entry]}: columns of this grid
    doc: dict | None = None       # view: doc: {who, text[, head][, title][, sheets][, links]} (DOC_KEYS)
    map: dict | None = None       # 구성 지도: {label, size[, tone]}. With view: grid it is a second view next to the table
    meta: dict[str, str] = field(default_factory=dict)   # tx meta key -> label
    drill: dict | None = None   # {screen: STP-xxxx, params: {cond: column}, account: column}
                                # or {grid: id, params: {tx param: column}}: the same screen's grid read again with them
                                # or {by: column, screens: [...], params}: the row names the screen it opens
                                # account: open the target screen for the account in that column
    chart: dict | None = None   # {x: column, y: column}: a line over the rows · {kind: pie, label, value, target?}: 원형 그래프
    live: bool = False          # reload when the DB changes (SSE), changed rows highlighted
    key: str | None = None      # column that identifies a row across reloads (default: first column)
    weight: int = 1             # split layout: this grid's share of its side's height · 가로 탭(layout: row): its share of the width
    actions: list[Button] = field(default_factory=list)   # 처리 버튼, top right of the grid
    # 입력 그리드: one column is typed in on the screen (nothing is saved). {column, base, param[, add]}
    #   column 고쳐 쓰는 열 · base 되돌아갈 값이 있는 열 · param 이 열의 값들을 받는 같은 화면 트랜잭션의 조건
    #   (`행키:값,행키:값`) · add 행을 더할 때 여는 찾기 팝업
    edit: dict | None = None
    pick: dict | None = None      # 체크박스 (PICK_KEYS)
    transfer: dict | None = None  # 화살표 → ← (TRANSFER_KEYS): 가로 칸에서 바로 왼쪽 그리드와 이 그리드 사이
    draft: dict | None = None     # 화면에서 쓰는 줄 (DRAFT_KEYS); fields는 Field 목록
    handoff: dict | None = None   # 다른 화면으로 넘기기 (HANDOFF_KEYS)
    # 다시 읽기 버튼 (12/6 사용자 '현재가 불러오기'): 이 이름의 버튼이 그리드 머리에 붙어 쓰던 줄은 그대로 두고 그리드만 다시 읽어요
    refresh: str | None = None
    compose: dict | None = None   # 요청 쓰는 상자 (COMPOSE_KEYS): 처리 버튼 하나를 입력 창 대신 그리드 위 큰 글 상자로
    # 묶음 머리: a row over the column headers, [{label, span}] covering the visible columns left to right
    #   (시산표의 차변 | 계정과목 | 대변). The table is then read in its own order and not sorted.
    bands: list[dict] = field(default_factory=list)
    emphasis: str | None = None   # a column whose value is the row's level: class and total rows are drawn bold
    tab: str | None = None        # 탭: the id of the screen tab this grid is on (screens with `tabs`)
    feature: str | None = None    # 이 기능을 쓰는 계좌에서만 보여요 (FEATURES)
    # 고정 조회조건: 이 그리드가 늘 같은 값으로 보내는 트랜잭션 조건 (12/4: 종목정보 자산별 탭이 같은 조회를 자산군만 달리 불러요)
    fixed: dict[str, str] = field(default_factory=dict)
    # 자산 탭이 거르는 열 (화면에 assets가 있을 때): 종목코드 열이나 상품 유형 열. 고른 묶음의 줄만 남아요
    # (상품 유형을 모르는 줄, 예 예수금은 늘 남아요). 비우면 이 그리드는 자산 탭과 무관하게 같은 줄이에요.
    asset_col: str | None = None


@dataclass
class Condition:
    name: str
    type: str = "text"
    source: str | None = None
    label: str | None = None
    options: list[str] = field(default_factory=list)
    default: str | None = None  # "today" or a literal
    required: bool = False      # grids are not loaded until it has a value
    lookup: str | None = None   # 찾기 팝업: a name in lookups.yaml
    lookup_params: dict[str, str] = field(default_factory=dict)
    feature: str | None = None  # 이 기능을 쓰는 계좌에서만 보여요 (FEATURES)
    # 계좌 조건(type account)만: 콤보에 둘 계좌. 기능 이름이면 그 기능을 쓰는 계좌만, '!기능'이면 쓰지 않는 계좌만.
    # 지금 계좌가 맞지 않으면 other 화면으로 같은 조회조건을 들고 옮겨 가요 (주식 주문 ↔ 장부 배분 주문).
    accounts: str | None = None
    other: str | None = None
    # 계좌 조건만 (12/6 사용자): 이 화면을 연 사람이 이 권한(approval.RIGHTS)을 가진 계좌만 콤보에 나와요. 예: 주문 계좌는 ORDER_WRITE
    right: str | None = None
    # 탭 화면만: 이 탭에서만 보이는 조건(12/3, 예 1220 체결의 장부별 몫 탭의 기간·종목·장부). 비우면 모든 탭에서 보여요.
    tab: str | None = None


@dataclass
class GuideStep:
    """설명 보기(화면 투어)의 한 단계: 화면의 한 곳을 밝히고 그 옆에 말풍선을 띄워요.

    target  conditions | cond.<조건> | grid.<그리드> | grid.<그리드>.col.<열> | grid.<그리드>.tools | grid.<그리드>.meta.<키>
    text    **굵게**와 `코드`만 써요(그 밖은 글자 그대로).
    """
    target: str
    title: str
    text: str
    rule: str | None = None     # 근거 요건 번호 (R-97 등), 말풍선 오른쪽 위에 작게


@dataclass
class Screen:
    id: str
    title: str
    purpose: str
    conditions: list[Condition]
    grids: list[Grid]
    file: str = ""
    layout: str = "stack"       # split: the list that has details on the left, its details on the right
    left: int = 45              # split: width of the left side in percent
    # 탭: [{id, title[, layout: stack | row]}]. Each grid names its tab; each tab is laid out on its own (split: its list left,
    # details right; a tab with layout stack is laid out top to bottom, its last list reaching the bottom of the window;
    # a tab with layout row puts its grids side by side, e.g. 법인 | 계좌 | 장부 where each follows the one on its left)
    tabs: list[dict] = field(default_factory=list)
    summary: str = ""           # 제목 아래 한 줄. 있으면 purpose 대신 보이고, purpose는 화면정의서 본문으로 남아요
    guide: list[GuideStep] = field(default_factory=list)   # 설명 보기 단계
    # split의 오른쪽 (RIGHT_LAYOUTS): stack 상세를 위아래로 나눠 쌓아요(weight만큼) · tabs 상세를 탭으로 하나씩 보여요.
    # 성격이 다른 표(문서·주문안·호출)를 쌓지 않을 때 (12/3·12/10 사용자: 세로로 쌓지 말고 탭으로)
    right: str = "stack"
    # 처음 연 날 (YYYY-MM-DD): 화면 안내(STP-0100)의 '새 화면' 표시와 추가일 열. 저장소 기록이 11/26에 시작해 그 전 화면은 11/26이에요
    added: str = ""
    # 자산 탭 (12/17 화면 원칙: 조회·종목·결재·대사는 한 화면에 자산 탭, 주문 입력과 보유 상세는 자산별 화면):
    # 이 화면이 보여 주는 자산 묶음 번호(asset_catalog.GROUPS, 0은 전체). 사용 중인 유형이 있는 묶음만 탭으로 나와요.
    # 탭(tabs)에 assets: [묶음…]을 적으면 그 탭은 그 묶음에서만 보여요. 보이는 탭이 하나면 탭 머리는 숨어요.
    assets: list[int] = field(default_factory=list)


def _build(raw: dict, file: str) -> Screen:
    try:
        grids = [Grid(**{**g, "columns": [Column(**c) for c in g["columns"]],
                         "actions": [Button(**{**a, "fields": [Field(**f) for f in a.get("fields", [])]})
                                     for a in g.get("actions", [])],
                         "draft": {**g["draft"], "fields": [Field(**f) for f in g["draft"].get("fields", [])]}
                         if g.get("draft") else None}) for g in raw["grids"]]
        conds = [Condition(**c) for c in raw.get("conditions", [])]
        guide = [GuideStep(**x) for x in raw.get("guide", [])]
        return Screen(raw["id"], raw["title"], raw.get("purpose", ""), conds, grids, file,
                      raw.get("layout", "stack"), raw.get("left", 45), raw.get("tabs", []),
                      raw.get("summary", ""), guide, raw.get("right", "stack"),
                      str(raw.get("added", "")), list(raw.get("assets", [])))
    except (KeyError, TypeError) as e:
        raise DefinitionError(f"{file}: 형식 오류 {e}") from e


def load_screens(directory=None) -> dict[str, Screen]:
    base = directory or files("ministp.ui").joinpath("screens")
    out = {}
    for f in sorted(base.iterdir(), key=lambda p: p.name):
        if f.name.endswith(".yaml"):
            s = _build(yaml.safe_load(f.read_text(encoding="utf-8")), f.name)
            if s.id in out:
                raise DefinitionError(f"화면번호 중복: {s.id}")
            out[s.id] = s
    return out


def load_lookups(path=None) -> dict[str, Lookup]:
    f = path or files("ministp.ui").joinpath("lookups.yaml")
    raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    try:
        return {name: Lookup(name, **{**d, "columns": [Column(**c) for c in d["columns"]]}) for name, d in raw.items()}
    except (KeyError, TypeError) as e:
        raise DefinitionError(f"lookups.yaml: 형식 오류 {e}") from e


# ---------- 화면 분류 (menu.yaml) ----------
# 화면번호 STP-ABCD: A 대분류, AB 중분류, C 그 안의 순번, D 0이면 대표 화면이고 1~9면 그 화면(ABC0)에서
# 들어가는 딸린 화면. 딸린 화면은 메뉴트리에 따로 나오지 않고 대표 화면 아래에 매달려요. The number is the classification, so the
# menu tree, the breadcrumb and the 화면정의서 cannot disagree about where a screen belongs.

@dataclass(frozen=True)
class MenuGroup:
    id: str                     # 중분류: two digits, the first is its 대분류
    name: str
    first: tuple[str, ...] = ()  # screens shown first, in this order (the rest follow in number order)
    # 소제목 (12/21 사용자: 주문·체결이 번잡하니 자산별로): ((소제목, (화면, …)), …). 적으면 그 중분류의 대표 화면을
    # 소제목 순서대로 모두 나눠 담아요. 화면 번호는 그대로라 권한·북마크·트랜잭션이 바뀌지 않아요.
    sections: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class MenuArea:
    id: str                     # 대분류: one digit
    name: str
    note: str
    groups: tuple[MenuGroup, ...]


def load_menu(path=None) -> list[MenuArea]:
    f = path or files("ministp.ui").joinpath("menu.yaml")
    raw = yaml.safe_load(f.read_text(encoding="utf-8")) or []
    def group(g: dict) -> MenuGroup:
        sections = tuple((str(x["name"]), tuple(x["screens"])) for x in g.get("sections") or ())
        return MenuGroup(str(g["id"]), g["name"], tuple(g.get("first", ())), sections)
    try:
        return [MenuArea(str(a["id"]), a["name"], a.get("note", ""), tuple(group(g) for g in a["groups"])) for a in raw]
    except (KeyError, TypeError) as e:
        raise DefinitionError(f"menu.yaml: 형식 오류 {e}") from e


def parent_id(screen_id: str) -> str | None:
    """The representative screen a 딸린 화면 (last digit 1~9) hangs from; None for a representative screen."""
    digits = screen_id.removeprefix("STP-")
    return None if digits.endswith("0") else f"STP-{digits[:3]}0"


def _grid_drill_problems(g: Grid, s: Screen, gw: str) -> list[str]:
    """같은 화면의 다른 그리드로 가는 이동 {grid, params} (12/12 사용자: 모형 이력을 두 번 누르면 위 분개 모형을 그 버전으로):
    그 그리드를 지금 조건에 이 행의 값(params: 그 그리드 트랜잭션의 조건 → 이 그리드의 열)을 더해 다시 읽어요."""
    errs = []
    if set(g.drill) - {"grid", "params", "label"}:
        errs.append(f"{gw}: 같은 화면 그리드로 가는 이동은 grid·params(·label 줄 메뉴 이름)만 적어요")
    target = next((x for x in s.grids if x.id == g.drill["grid"]), None)
    if target is None or target.id == g.id:
        return errs + [f"{gw}: 이동할 그리드 {g.drill['grid']}가 이 화면의 다른 그리드가 아니에요"]
    if target.tab != g.tab:
        errs.append(f"{gw}: 이동할 그리드 {target.id}는 같은 탭에 있어야 해요")
    params = g.drill.get("params") or {}
    if not params:
        errs.append(f"{gw}: 그리드 이동은 보낼 값(params)이 있어야 해요")
    ttx = TRANSACTIONS.get(target.tx)
    names = {c.name for c in g.columns}
    for param, col in params.items():
        if ttx is not None and param not in ttx.params:
            errs.append(f"{gw}: {target.tx}에 없는 조회조건 {param}로 이동")
        if col not in names:
            errs.append(f"{gw}: 이동 값 {col}이 열에 없어요")
    return errs


def _drills_to(screen: Screen, target: str) -> bool:
    return any(g.drill and target in ([g.drill.get("screen")] + list(g.drill.get("screens") or []))
               for g in screen.grids)


def menu_problems(menu: list[MenuArea], screens: dict[str, Screen]) -> list[str]:
    """Every screen number falls in one 대분류 and one 중분류 of menu.yaml, and nothing there is empty.
    A 딸린 화면 has its representative screen, and that screen opens it (else nothing leads there)."""
    errs = []
    areas = [a.id for a in menu]
    groups = [g.id for a in menu for g in a.groups]
    for a in menu:
        if not re.fullmatch(r"[0-9]", a.id):   # 0은 시작하기(화면 안내), 업무 메뉴 앞
            errs.append(f"menu.yaml: 대분류 번호는 0~9 한 자리 ({a.id} {a.name})")
        for g in a.groups:
            if not re.fullmatch(r"[0-9][0-9]", g.id) or g.id[0] != a.id:
                errs.append(f"menu.yaml: 중분류 {g.id} {g.name}은 대분류 {a.id}로 시작하는 두 자리여야 해요")
    errs += [f"menu.yaml: 대분류 번호 중복 {x}" for x in sorted({x for x in areas if areas.count(x) > 1})]
    errs += [f"menu.yaml: 중분류 번호 중복 {x}" for x in sorted({x for x in groups if groups.count(x) > 1})]
    used = set()
    for s in screens.values():
        if not SCREEN_ID.match(s.id):
            continue                                    # validate() reports the number's format
        digits = s.id.removeprefix("STP-")
        if digits[0] not in areas:
            errs.append(f"{s.id} {s.title}: 대분류 {digits[0]}이 menu.yaml에 없어요")
        elif digits[:2] not in groups:
            errs.append(f"{s.id} {s.title}: 중분류 {digits[:2]}가 menu.yaml에 없어요")
        used.add(digits[:2])
        parent = parent_id(s.id)
        if parent and parent not in screens:
            errs.append(f"{s.id} {s.title}: 딸린 화면인데 대표 화면 {parent}가 없어요")
        elif parent and not _drills_to(screens[parent], s.id):
            errs.append(f"{s.id} {s.title}: 대표 화면 {parent}에서 이 화면으로 가는 이동(drill)이 없어요")
    errs += [f"menu.yaml: 중분류 {g.id} {g.name}에 화면이 없어요" for a in menu for g in a.groups if g.id not in used]
    errs += [f"menu.yaml: 중분류 {g.id}의 first에 적은 {sid}는 그 중분류의 화면이 아니에요"
             for a in menu for g in a.groups for sid in g.first
             if sid not in screens or sid.removeprefix("STP-")[:2] != g.id]
    for a in menu:
        for g in a.groups:
            errs += _section_problems(g, screens)
    return errs


def _section_problems(g: MenuGroup, screens: dict[str, Screen]) -> list[str]:
    """소제목은 그 중분류의 대표 화면을 한 번씩 빠짐없이 나눠 담아요(새 화면이 소제목 없이 끼지 않게)."""
    if not g.sections:
        return []
    errs, where = [], f"menu.yaml: 중분류 {g.id} {g.name}"
    if g.first:
        errs.append(f"{where}: 소제목(sections)이 순서를 정하니 first는 함께 적지 않아요")
    names = [n for n, _ in g.sections]
    errs += [f"{where}: 소제목 이름이 비었어요" for n in names if not n.strip()]
    errs += [f"{where}: 소제목 {n}이 두 번 있어요" for n in sorted({n for n in names if names.count(n) > 1})]
    placed = [sid for _, ids in g.sections for sid in ids]
    errs += [f"{where}: 소제목 {n}에 화면이 없어요" for n, ids in g.sections if not ids]
    errs += [f"{where}: 소제목에 적은 {sid}는 그 중분류의 대표 화면이 아니에요" for sid in dict.fromkeys(placed)
             if sid not in screens or sid.removeprefix("STP-")[:2] != g.id or parent_id(sid)]
    errs += [f"{where}: {sid}가 소제목에 두 번 있어요" for sid in sorted({x for x in placed if placed.count(x) > 1})]
    own = sorted(s.id for s in screens.values()
                 if SCREEN_ID.match(s.id) and s.id.removeprefix("STP-")[:2] == g.id and not parent_id(s.id))
    errs += [f"{where}: {sid} {screens[sid].title}가 어느 소제목에도 없어요" for sid in own if sid not in placed]
    return errs


def menu_tree(menu: list[MenuArea], screens: dict[str, Screen]) -> list[dict]:
    """대분류 → 중분류 → 화면 in menu.yaml's order (a group's `first` screens, then the rest in number order;
    with `sections`, in section order and each screen carries its "section" name): what the left menu, the home page and the index doc draw.
    A 딸린 화면 is not a line of its own: it sits in its representative screen's "subs"."""
    by_group: dict[str, list[dict]] = {}
    subs: dict[str, list[dict]] = {}
    for s in sorted(screens.values(), key=lambda s: s.id):
        if parent_id(s.id):
            subs.setdefault(parent_id(s.id), []).append({"id": s.id, "title": s.title})
    for s in sorted(screens.values(), key=lambda s: s.id):
        if not parent_id(s.id):
            by_group.setdefault(s.id.removeprefix("STP-")[:2], []).append(
                {"id": s.id, "title": s.title, "subs": subs.get(s.id, [])})

    def ordered(g: MenuGroup) -> list[dict]:
        listed = by_group.get(g.id, [])
        order = g.first or tuple(sid for _, ids in g.sections for sid in ids)
        section = {sid: name for name, ids in g.sections for sid in ids}
        rank = {sid: i for i, sid in enumerate(order)}
        return [{**x, "section": section.get(x["id"])}
                for x in sorted(listed, key=lambda x: (rank.get(x["id"], len(rank)), x["id"]))]
    return [{"id": a.id, "name": a.name, "note": a.note,
             "groups": [{"id": g.id, "name": g.name, "screens": ordered(g)} for g in a.groups]}
            for a in menu]


def menu_path(menu: list[MenuArea], screen_id: str) -> list[str]:
    """[대분류 이름, 중분류 이름] of a screen number; empty when menu.yaml does not hold it."""
    digits = screen_id.removeprefix("STP-")
    for a in menu:
        for g in a.groups:
            if g.id == digits[:2]:
                return [a.name, g.name]
    return []


def short(comment: str | None) -> str:
    return (comment or "").split(" (")[0].strip()


def column_comment(catalog: dict, source: str) -> str | None:
    table, _, col = source.partition(".")
    info = catalog.get(table)
    if not info:
        return None
    return next((c["comment"] for c in info["columns"] if c["name"] == col), None)


def edit_params(screen: Screen) -> set[str]:
    """Values the screen fills itself (입력 그리드, 체크박스, 화면에서 쓰는 줄), not 조회조건."""
    return ({g.edit["param"] for g in screen.grids if g.edit and "param" in g.edit}
            | {g.pick["param"] for g in screen.grids if g.pick and "param" in g.pick}
            | {g.draft["param"] for g in screen.grids if g.draft and "param" in g.draft})


def grid_params(g: Grid) -> set[str]:
    """The values this grid itself gives its buttons: what is checked and the lines written on the screen."""
    return {x["param"] for x in (g.pick, g.draft) if x and "param" in x}


def follows_edit(g: Grid, screen: Screen) -> bool:
    """A grid recomputed from what is typed into an 입력 그리드 of the same screen."""
    return g.load == "input" and bool(edit_params(screen) & set(TRANSACTIONS[g.tx].params if g.tx in TRANSACTIONS else ()))


def tab_groups(screen: Screen) -> list[tuple[dict | None, list[Grid]]]:
    """The screen's grids by tab, in tab order: [(tab, grids)]. A screen without tabs is one group (None, all)."""
    if not screen.tabs:
        return [(None, screen.grids)]
    return [(t, [g for g in screen.grids if g.tab == t.get("id")]) for t in screen.tabs]


def split_sides(screen: Screen, grids: list[Grid] | None = None) -> tuple[list[Grid], list[Grid], list[Grid]]:
    """A split screen's grids (or one tab's `grids`) as (left: the list with details, right: its details,
    below: the rest).

    An 입력 그리드 is a list too: what is typed there on the left, what it works out to on the right."""
    grids = screen.grids if grids is None else grids
    masters = {g.master for g in grids if g.load == "master"}
    left = [g for g in grids if g.id in masters or g.edit or g.draft]
    right = [g for g in grids if g not in left and (g.load == "master" or follows_edit(g, screen))]
    below = [g for g in grids if g not in left and g not in right]
    return left, right, below


def _tab_problems(s: Screen, where: str) -> list[str]:
    if not s.tabs:
        return ([f"{where} 그리드 {g.id}: 탭이 없는 화면에서 tab을 썼어요" for g in s.grids if g.tab]
                + [f"{where} 조건 {c.name}: 탭이 없는 화면에서 tab을 썼어요" for c in s.conditions if c.tab])
    errs = []
    ids = [t.get("id") for t in s.tabs]
    if any(not isinstance(t, dict) or not {"id", "title"} <= set(t) <= {"id", "title", "layout", "assets"} or not t["id"]
           or not t["title"] or t.get("layout", "split") not in TAB_LAYOUTS for t in s.tabs):
        errs.append(f"{where}: tabs의 탭마다 id와 title이 있어야 해요 (더 적을 수 있는 건 layout: stack 또는 row, assets뿐)")
    if len(set(ids)) != len(ids) or len(ids) < 2:
        errs.append(f"{where}: 탭은 둘 이상이고 id가 겹치지 않아야 해요")
    by_id = {g.id: g for g in s.grids}
    for g in s.grids:
        if g.tab not in ids:
            errs.append(f"{where} 그리드 {g.id}: tab은 {ids} 중 하나여야 해요")
        elif g.load == "master" and g.master in by_id and by_id[g.master].tab != g.tab:
            errs.append(f"{where} 그리드 {g.id}: 마스터 그리드 {g.master}와 같은 탭에 있어야 해요")
    for c in s.conditions:
        if c.tab is None:
            continue
        if c.tab not in ids:
            errs.append(f"{where} 조건 {c.name}: tab은 {ids} 중 하나여야 해요")
    for t, grids in tab_groups(s):
        if not grids:
            errs.append(f"{where}: 탭 {t.get('id')}에 그리드가 없어요")
    return errs


def asset_tabs(screen: Screen) -> list[dict]:
    """화면의 자산 탭: [{no, name}]. 사용 중인 상품 유형이 있는 묶음만(새 자산을 구현하면 저절로 나와요), 0은 전체."""
    live = {t.group_no for t in asset_catalog.TYPES if t.in_use}
    return [{"no": 0, "name": "전체"} if n == 0 else {"no": n, "name": asset_catalog.group(n).name}
            for n in screen.assets if n == 0 or n in live]


def _asset_problems(s: Screen, where: str) -> list[str]:
    known = {0} | {g.group_no for g in asset_catalog.GROUPS}
    errs = []
    if not s.assets:
        errs += [f"{where} 그리드 {g.id}: 자산 탭(assets)이 없는 화면에서 asset_col을 썼어요" for g in s.grids if g.asset_col]
        errs += [f"{where} 탭 {t.get('id')}: 자산 탭(assets)이 없는 화면에서 탭에 assets를 썼어요"
                 for t in s.tabs if isinstance(t, dict) and "assets" in t]
        return errs
    if (not all(isinstance(n, int) for n in s.assets) or not set(s.assets) <= known
            or len(set(s.assets)) != len(s.assets)):
        errs.append(f"{where}: assets는 겹치지 않는 자산 묶음 번호 0~9 (0은 전체)")
        return errs
    if len(asset_tabs(s)) < 2:
        errs.append(f"{where}: 자산 탭은 사용 중인 묶음이 둘 이상일 때 써요")
    for g in s.grids:
        if g.asset_col and g.asset_col not in {c.name for c in g.columns}:
            errs.append(f"{where} 그리드 {g.id}: asset_col {g.asset_col}은 이 그리드의 열이어야 해요")
    for t in s.tabs:
        if isinstance(t, dict) and "assets" in t and (not isinstance(t["assets"], list) or not t["assets"]
                                                    or not set(t["assets"]) <= set(s.assets)):
            errs.append(f"{where} 탭 {t.get('id')}: assets는 화면의 assets {s.assets} 가운데에서 골라요")
    if s.tabs:
        for a in asset_tabs(s):
            if not any("assets" not in t or a["no"] in t["assets"] for t in s.tabs if isinstance(t, dict)):
                errs.append(f"{where}: 자산 탭 {a['name']}에서 보이는 탭이 없어요")
    return errs


def _layout_problems(s: Screen, where: str) -> list[str]:
    if s.layout not in LAYOUTS:
        return [f"{where}: layout은 {sorted(LAYOUTS)} 중 하나"]
    if s.right not in RIGHT_LAYOUTS:
        return [f"{where}: right(오른쪽 상세)는 {sorted(RIGHT_LAYOUTS)} 중 하나"]
    if s.layout != "split":
        return [f"{where}: right: tabs는 좌우 구성(layout: split)에만 써요"] if s.right == "tabs" else []
    errs = []
    for t, grids in tab_groups(s):
        if t and t.get("layout") == "stack":   # 좌우 화면의 한 탭만 위아래로 (상세가 딸리지 않은 넓은 목록, 예 1220 체결의 장부별 몫)
            continue
        if t and t.get("layout") == "row":     # 가로 칸 (12/4 1400 구조 탭: 법인 | 계좌 | 장부)
            if not 2 <= len(grids) <= MAX_ROW:
                errs.append(f"{where} 탭 {t.get('id')}: 가로 칸(row)은 그리드 2~{MAX_ROW}개예요 (지금 {len(grids)}개)")
            continue
        at = f"{where}" + (f" 탭 {t.get('id')}" if t else "")
        left, right, _ = split_sides(s, grids)
        if len(left) != 1:
            errs.append(f"{at}: 좌우 구성(split)은 상세가 딸린 목록 그리드가 하나여야 해요 (지금 {len(left)}개)")
        if len(right) > MAX_DETAILS:
            errs.append(f"{at}: 좌우 구성의 상세 그리드는 {MAX_DETAILS}개까지예요 (지금 {len(right)}개). 화면을 나눠 주세요")
        if s.right == "tabs" and len(right) < 2:
            errs.append(f"{at}: right: tabs는 오른쪽 상세가 둘 이상일 때 써요 (지금 {len(right)}개)")
    if not isinstance(s.left, int) or not 25 <= s.left <= 75:
        errs.append(f"{where}: left(왼쪽 너비 %)는 25~75 사이 정수")
    return errs


SUMMARY_MAX = 80


def visible_columns(g: Grid) -> list[str]:
    """The columns drawn as their own column: not hidden, not drawn inside another (code, shape, sub)."""
    inside = {x for c in g.columns for x in (c.code, c.shape, c.of, c.sub) if x}
    return [c.name for c in g.columns if not c.hidden and c.name not in inside]


def _feature_problems(s: Screen, where: str) -> list[str]:
    """`feature`는 FEATURES 가운데 하나. 기능을 끈 계좌에서 사라지는 열은 같은 그리드의 다른 칸이 기대지 않아야 해요."""
    errs, named = [], [(f"조건 {c.name}", c.feature) for c in s.conditions]
    for g in s.grids:
        named.append((f"그리드 {g.id}", g.feature))
        named += [(f"그리드 {g.id}.{c.name}", c.feature) for c in g.columns]
        named += [(f"그리드 {g.id} 줄 항목 {f.name}", f.feature) for f in (g.draft or {}).get("fields", [])]
        named += [(f"그리드 {g.id} 버튼 {b.id}.{f.name}", f.feature) for b in g.actions for f in b.fields]
        gone = {c.name for c in g.columns if c.feature}
        errs += [f"{where} 그리드 {g.id}.{c.name}: 기능을 끈 계좌에서 사라지는 열을 칸 안에 그려요"
                 for c in g.columns if not c.feature and {c.code, c.shape, c.of, c.sub, c.pop} & gone]
    return errs + [f"{where} {what}: 없는 기능 {f} ({', '.join(FEATURES)} 가운데 하나)" for what, f in named
                   if f and f not in FEATURES]


def _guide_problems(s: Screen, where: str) -> list[str]:
    """설명 보기의 단계마다 가리키는 곳이 이 화면에 실제로 있어야 해요. 열이나 버튼이 없어지면 서버가 서지 않아서
    설명이 화면과 어긋난 채로 남지 않아요."""
    errs = []
    if len(s.summary) > SUMMARY_MAX:
        errs.append(f"{where} summary: 한 줄 요약은 {SUMMARY_MAX}자까지 ({len(s.summary)}자)")
    if s.guide and not s.summary:
        errs.append(f"{where} guide: 설명 단계가 있으면 summary(한 줄 요약)도 있어야 해요")
    grids = {g.id: g for g in s.grids}
    conds = {c.name for c in s.conditions}
    for i, st in enumerate(s.guide, 1):
        sw = f"{where} guide {i}단계 ({st.target})"
        if not st.title.strip() or not st.text.strip():
            errs.append(f"{sw}: 제목과 설명이 필요해요")
        parts = st.target.split(".")
        if parts == ["conditions"]:
            if not conds:
                errs.append(f"{sw}: 이 화면에는 조회조건이 없어요")
        elif parts[0] == "cond" and len(parts) == 2:
            if parts[1] not in conds:
                errs.append(f"{sw}: 없는 조회조건 {parts[1]}")
        elif parts[0] == "grid" and len(parts) >= 2:
            g = grids.get(parts[1])
            rest = parts[2:]
            if g is None:
                errs.append(f"{sw}: 없는 그리드 {parts[1]}")
            elif rest == []:
                pass
            elif rest[0] == "col" and len(rest) == 2:
                if rest[1] not in [c.name for c in g.columns]:
                    errs.append(f"{sw}: 그리드 {g.id}에 없는 열 {rest[1]}")
                elif rest[1] not in visible_columns(g):
                    errs.append(f"{sw}: 열 {rest[1]}은 화면에 따로 보이지 않아요(숨김이거나 다른 열 안에 표시)")
                elif g.view and g.view != "grid":
                    errs.append(f"{sw}: 그리드 {g.id}는 표가 아니라 {g.view} 보기라 열을 가리킬 수 없어요")
            elif rest == ["tools"]:
                if not (g.actions or g.edit or g.draft):
                    errs.append(f"{sw}: 그리드 {g.id}에 버튼이 없어요")
            elif rest == ["compose"]:
                if not g.compose:
                    errs.append(f"{sw}: 그리드 {g.id}에 요청 상자(compose)가 없어요")
            elif rest[0] == "meta" and len(rest) == 2:
                if rest[1] not in (g.meta or {}):
                    errs.append(f"{sw}: 그리드 {g.id}의 상태 표시(meta)에 없는 키 {rest[1]}")
            else:
                errs.append(f"{sw}: 대상 형식은 grid.<그리드>[.col.<열> | .tools | .compose | .meta.<키>]")
        else:
            errs.append(f"{sw}: 대상 형식은 conditions, cond.<조건>, grid.<그리드>[.col.<열> | .tools | .meta.<키>]")
    return errs


def _column_problems(c: Column, where: str, catalog: dict) -> list[str]:
    errs = []
    if c.format not in FORMATS:
        errs.append(f"{where}.{c.name}: 없는 형식 {c.format}")
    if c.color not in COLORS:
        errs.append(f"{where}.{c.name}: 없는 색 규칙 {c.color}")
    if c.source:
        if column_comment(catalog, c.source) is None:
            errs.append(f"{where}.{c.name}: DB에 없는 컬럼 {c.source}")
        if c.label:
            errs.append(f"{where}.{c.name}: DB 컬럼이 있으면 한글명은 DB 주석을 써요 (label 제거)")
    elif not c.label:
        errs.append(f"{where}.{c.name}: source(DB 컬럼)나 label 중 하나가 필요해요")
    if c.codes:
        from ..codes import SEED
        if c.codes not in {g.group_id for g in SEED}:
            errs.append(f"{where}.{c.name}: 없는 코드 그룹 {c.codes}")
        elif c.format not in ("code", "text"):
            errs.append(f"{where}.{c.name}: 코드명은 코드나 글자 열에만 붙여요 (형식 {c.format})")
        elif any(g.used_by == c.source for g in SEED if g.group_id == c.codes):
            errs.append(f"{where}.{c.name}: {c.source}는 {c.codes} 코드가 저장되는 컬럼이라 codes를 적지 않아도 돼요")
    return errs + _display_problems(c, where)


def _display_problems(c: Column, where: str) -> list[str]:
    at = f"{where}.{c.name}"
    if c.display not in DISPLAYS:
        return [f"{at}: 없는 표시 유형 {c.display}"]
    errs = []
    if c.format == "series" and c.display != "spark":
        errs.append(f"{at}: 숫자열(series)은 추세선(display: spark)으로만 보여요")
    if c.format == "steps" and c.display != "steps":
        errs.append(f"{at}: 단계 상태(steps)는 진행 단계(display: steps)로만 보여요")
    if c.display and c.format not in DISPLAY_FORMATS[c.display]:
        errs.append(f"{at}: 표시 유형 {c.display}의 형식은 {sorted(DISPLAY_FORMATS[c.display])} 중 하나예요 (지금 {c.format})")
    if c.display == "pill" and c.color not in PILL_COLORS:
        errs.append(f"{at}: 상태 표시(pill)는 색 규칙이 있어야 해요 ({sorted(PILL_COLORS)} 중 하나)")
    if c.display != "badge" and (c.code or c.shape):
        errs.append(f"{at}: code와 shape는 배지(display: badge)에만 써요")
    if c.of and c.display != "meter":
        errs.append(f"{at}: of(전체가 되는 열)는 비율 막대(display: meter)에만 써요")
    if c.display == "meter" and (c.format == "number") != bool(c.of):
        errs.append(f"{at}: 비율 막대는 비율(rate)이거나, 수량(number)에 of로 전체가 되는 열을 적어요")
    if c.display == "steps" and not 2 <= len(c.steps) <= MAX_STEPS:
        errs.append(f"{at}: 진행 단계는 steps에 단계 이름을 2~{MAX_STEPS}개 적어요")
    if c.display == "target" and len(c.goal) != 3:
        errs.append(f"{at}: 목표 막대는 goal에 [목표, 하한, 상한] 열 이름 셋을 적어요")
    if c.display != "target" and c.goal:
        errs.append(f"{at}: goal(목표·하한·상한 열)은 목표 막대(display: target)에만 써요")
    if c.display != "steps" and c.steps:
        errs.append(f"{at}: steps(단계 이름)는 진행 단계(display: steps)에만 써요")
    if c.hidden and c.display:
        errs.append(f"{at}: 숨긴 열에는 표시 유형을 쓰지 않아요")
    return errs


def _calendar_problems(g: Grid, gw: str) -> list[str]:
    if g.view != "calendar":
        return [f"{gw}: calendar는 달력 보기(view: calendar)에만 써요"] if g.calendar else []
    cal = g.calendar or {}
    if not {"date", "state"} <= set(cal) <= {"date", "state", "lines"}:
        return [f"{gw}: 달력 보기는 calendar에 date(날짜 열)와 state(상태 열)를 적어요 (lines: 칸에 적을 제목 목록 열은 골라서)"]
    errs = []
    cols = {c.name: c for c in g.columns}
    day, state = cols.get(cal["date"]), cols.get(cal["state"])
    if day is None or day.format != "date":
        errs.append(f"{gw}: 달력의 날짜 열 {cal['date']}는 이 그리드의 날짜(date) 형식 열이어야 해요")
    if state is None or state.color != "status":
        errs.append(f"{gw}: 달력의 상태 열 {cal['state']}는 색 규칙이 status인 이 그리드의 열이어야 해요")
    if "lines" in cal and (cal["lines"] not in cols or cols[cal["lines"]].format != "json"):
        errs.append(f"{gw}: 달력 칸에 적을 제목 열 {cal['lines']}는 이 그리드의 json(글자 목록) 열이어야 해요")
    if (g.key or g.columns[0].name) != cal["date"]:
        errs.append(f"{gw}: 달력은 하루가 한 칸이라 행 식별 열(key)이 날짜 열이어야 해요")
    if g.totals or g.chart or g.drill:
        errs.append(f"{gw}: 달력 보기에는 합계·차트·화면 이동을 쓰지 않아요")
    return errs


def _doc_problems(g: Grid, s: Screen, gw: str) -> list[str]:
    if g.view != "doc":
        return [f"{gw}: doc는 문서 보기(view: doc)에만 써요"] if g.doc else []
    d = g.doc or {}
    if not DOC_NEEDS <= set(d) <= DOC_KEYS:
        return [f"{gw}: 문서 보기는 doc에 who(누가 쓴 글인지 열)와 text(글 열)를 적어요"
                " (head 머리 열, title 제목 meta 키, sheets 엑셀 시트 열, links 화면 바로가기 열은 있으면)"]
    cols = {c.name for c in g.columns}
    errs = [f"{gw}: 문서의 {role} 열 {d[role]}가 이 그리드에 없어요" for role in ("who", "text", "head", "links")
            if role in d and d[role] not in cols]
    if g.totals or g.chart or g.drill or g.edit or g.pick or g.draft or g.handoff or g.map:
        errs.append(f"{gw}: 문서 보기에는 합계·차트·화면 이동·입력·체크·넘기기·지도를 쓰지 않아요")
    if any(b.needs_row for b in g.actions) or any(x.master == g.id for x in s.grids):
        errs.append(f"{gw}: 문서 보기는 행을 고르지 않아요. 고른 행에 쓰는 버튼이나 이 그리드를 목록으로 삼는 상세를 둘 수 없어요")
    return errs


def _taccount_problems(g: Grid, s: Screen, gw: str) -> list[str]:
    if g.view != "taccount":
        return [f"{gw}: taccount는 T계정 보기(view: taccount)에만 써요"] if g.taccount else []
    t = g.taccount or {}
    if not TACCOUNT_NEEDS <= set(t) <= TACCOUNT_KEYS:
        return [f"{gw}: T계정 보기는 taccount에 account(계정 열), debit(차변 열), credit(대변 열)을 적어요"
                " (name 계정명 열, entry 전표를 가르는 열은 있으면)"]
    errs = []
    cols = {c.name: c for c in g.columns}
    for role, name in t.items():
        if name not in cols:
            errs.append(f"{gw}: T계정의 {role} 열 {name}가 이 그리드에 없어요")
        elif role in ("debit", "credit") and cols[name].format != "money":
            errs.append(f"{gw}: T계정의 {role} 열 {name}는 금액(money) 형식이어야 해요")
    if len(set(t.values())) != len(t):
        errs.append(f"{gw}: T계정의 열은 서로 달라야 해요")
    if g.chart or g.drill:
        errs.append(f"{gw}: T계정 보기에는 차트·화면 이동을 쓰지 않아요")
    # a T shows an account, not a row: nothing can hang on a picked row
    if any(b.needs_row for b in g.actions) or any(x.master == g.id for x in s.grids):
        errs.append(f"{gw}: T계정 보기는 행을 고르지 않아요. 고른 행에 쓰는 버튼이나 이 그리드를 목록으로 삼는 상세를 둘 수 없어요")
    return errs


def _map_problems(g: Grid, gw: str) -> list[str]:
    if g.map is None:
        return [f"{gw}: 구성 지도 보기는 map에 label(이름 열)과 size(면적이 되는 열)를 적어요"] if g.view == "map" else []
    if g.view not in ("grid", "map"):
        return [f"{gw}: map(구성 지도)은 표 보기나 구성 지도 보기의 그리드에만 써요"]
    if not MAP_NEEDS <= set(g.map) <= MAP_KEYS:
        return [f"{gw}: 구성 지도는 map에 label(이름 열)과 size(면적이 되는 열)를 적어요 (tone 색이 되는 열은 있으면)"]
    errs = []
    cols = {c.name: c for c in g.columns}
    for role, name in g.map.items():
        if name not in cols:
            errs.append(f"{gw}: 구성 지도의 {role} 열 {name}가 이 그리드에 없어요")
        elif role != "label" and cols[name].format not in ("number", "money"):
            errs.append(f"{gw}: 구성 지도의 {role} 열 {name}는 수량(number)이나 금액(money) 형식이어야 해요")
    if len(set(g.map.values())) != len(g.map):
        errs.append(f"{gw}: 구성 지도의 열은 서로 달라야 해요")
    if g.chart:
        errs.append(f"{gw}: 구성 지도와 차트를 한 그리드에 같이 두지 않아요")
    return errs


EMPHASIS_LEVELS = {"class", "total"}


def _band_problems(g: Grid, gw: str) -> list[str]:
    errs = []
    names = {c.name for c in g.columns}
    if g.emphasis and g.emphasis not in names:
        errs.append(f"{gw}: 강조 기준 열 {g.emphasis}가 이 그리드에 없어요")
    if not g.bands:
        return errs
    if g.view != "grid":
        errs.append(f"{gw}: 묶음 머리(bands)는 표 보기에만 써요")
    if any(not isinstance(b, dict) or set(b) != {"label", "span"} or not isinstance(b["span"], int) or b["span"] < 1
           for b in g.bands):
        return errs + [f"{gw}: 묶음 머리는 [{{label, span}}]이고 span은 1 이상 정수예요"]
    inside = {n for x in g.columns for n in (x.code, x.shape, x.of, x.sub) if n}
    visible = sum(1 for c in g.columns if not c.hidden and c.name not in inside)
    if sum(b["span"] for b in g.bands) != visible:
        errs.append(f"{gw}: 묶음 머리의 span 합({sum(b['span'] for b in g.bands)})이 보이는 열 수({visible})와 달라요")
    return errs


def lookup_problems(lookups: dict[str, Lookup], catalog: dict) -> list[str]:
    """찾기 팝업 definitions against the schema catalog and the read transactions."""
    errs = []
    for lk in lookups.values():
        where = f"찾기 {lk.name}"
        if lk.tx not in TRANSACTIONS:
            errs.append(f"{where}: 없는 트랜잭션 {lk.tx}")
        names = {c.name for c in lk.columns}
        if lk.value not in names:
            errs.append(f"{where}: 고르는 값 {lk.value}가 열에 없어요")
        if lk.shows and lk.shows not in names:
            errs.append(f"{where}: 함께 보여 줄 열 {lk.shows}가 열에 없어요")
        if (lk.split_free or lk.sum_to or lk.split_fill) and not lk.split:
            errs.append(f"{where}: split_free·sum_to·split_fill은 나눠 담기(split)에만 써요")
        if lk.split_free and lk.split_total is not None:
            errs.append(f"{where}: 합계가 정해지지 않은 나눠 담기(split_free)에는 split_total을 쓰지 않아요")
        if lk.split_fill and lk.split_fill not in names:
            errs.append(f"{where}: 채울 값 열 {lk.split_fill}가 열에 없어요")
        for c in lk.columns:
            errs += _column_problems(c, where, catalog)
            if c.display:
                errs.append(f"{where}.{c.name}: 찾기 팝업 열에는 표시 유형을 쓰지 않아요")
    return errs


def _lookup_use_problems(name: str | None, params: dict, where: str, lookups: dict[str, Lookup]) -> list[str]:
    if name is None:
        return [f"{where}: 찾기 없이 lookup_params만 있어요"] if params else []
    lk = lookups.get(name)
    if lk is None:
        return [f"{where}: 없는 찾기 팝업 {name}"]
    tx = TRANSACTIONS.get(lk.tx)
    return [f"{where}: 찾기 {name}의 {lk.tx}에 없는 조건 {p}" for p in list(params) + list(lk.from_form)
            if tx and p not in tx.params]


def _edit_problems(g: Grid, s: Screen, gw: str, lookups: dict[str, Lookup]) -> list[str]:
    if not g.edit:
        return []
    e = g.edit
    if not EDIT_NEEDS <= set(e) <= EDIT_KEYS:
        return [f"{gw}: 입력 그리드는 edit에 column(고쳐 쓰는 열), base(되돌아갈 값 열), param(값을 받는 조건)을 적어요"
                " (add 행 추가 찾기는 있으면. 버튼은 공통 버튼 추가·삭제·초기화)"]
    errs = []
    cols = {c.name: c for c in g.columns}
    for role in ("column", "base"):
        c = cols.get(e[role])
        if c is None:
            errs.append(f"{gw}: 입력 그리드의 {role} 열 {e[role]}가 이 그리드에 없어요")
        elif c.format not in ("number", "rate", "money"):
            errs.append(f"{gw}: 입력 그리드의 {role} 열 {e[role]}는 숫자 형식이어야 해요")
    if e["column"] == e["base"]:
        errs.append(f"{gw}: 고쳐 쓰는 열과 되돌아갈 값 열은 달라야 해요")
    takers = [x for x in s.grids if x is not g and x.load == "input" and x.tx in TRANSACTIONS
              and e["param"] in TRANSACTIONS[x.tx].params]
    if not takers:
        errs.append(f"{gw}: 입력 값을 받을 그리드가 없어요 ({e['param']}를 조건으로 받는 load: input 그리드)")
    if e["param"] in {c.name for c in s.conditions}:
        errs.append(f"{gw}: {e['param']}는 조회조건이 아니라 입력 그리드가 채우는 값이에요")
    if g.view != "grid" or g.live or g.load == "master" or g.actions:
        errs.append(f"{gw}: 입력 그리드는 표 보기, 실시간 아님, 마스터 아님, 처리 버튼 없음이어야 해요")
    if e.get("add"):
        errs += _lookup_use_problems(e["add"], {}, f"{gw} 행 추가", lookups)
    return errs


def _button_problems(g: Grid, s: Screen, gw: str, catalog: dict, lookups: dict[str, Lookup]) -> list[str]:
    errs, seen = [], set()
    cols = {c.name for c in g.columns}
    reach = cols | set(g.link)   # what a field can start from: the selected row, or what the grid was opened with
    ranks = []
    for b in g.actions:
        bw = f"{gw} 버튼 {b.id}"
        rank = button_rank(b.label)
        if rank is None:
            errs.append(f"{bw}: 버튼 이름 '{b.label}'은 공통 버튼(추가·수정·삭제, 여럿이면 '항목 추가|수정|삭제')이나"
                        f" 업무 버튼({', '.join(sorted(BUSINESS_BUTTONS))}) 가운데 하나여야 해요")
        elif ranks and rank < ranks[-1]:
            errs.append(f"{bw}: 버튼 순서는 추가 → 수정 → 삭제 → 업무 버튼이에요 ('{b.label}'이 앞으로)")
        if rank is not None:
            ranks.append(rank)
        if b.id in seen:
            errs.append(f"{bw}: 버튼 ID 중복")
        seen.add(b.id)
        action = ACTIONS.get(b.tx)
        if action is None:
            errs.append(f"{bw}: 없는 처리 트랜잭션 {b.tx}")
            continue
        if not b.tx.startswith(s.id.replace("-", "")):
            errs.append(f"{bw}: 처리 트랜잭션 {b.tx}는 다른 화면 것")
        for col in [*b.shows, *b.when]:
            if col not in cols:
                errs.append(f"{bw}: 고른 행의 열 {col}이 그리드에 없어요")
        if (b.shows or b.when) and not b.needs_row:
            errs.append(f"{bw}: shows·when은 행을 고르는 버튼(needs_row)에만 써요")
        if b.direct:   # 바로 실행: 창 없이 보내니 행의 값이 아닌 칸은 서버가 비워도 받아야 해요
            typed = [f.name for f in b.fields if not (f.readonly and f.column)]
            if not b.needs_row:
                errs.append(f"{bw}: 바로 실행(direct)은 행을 고르는 버튼(needs_row)에만 써요")
            for name in typed:
                if action.required(name):
                    errs.append(f"{bw}: 바로 실행(direct) 버튼의 칸 {name}은 비워도 되는 칸이어야 해요")
        for f in b.fields:
            if f.at and f.at not in cols:
                errs.append(f"{bw}: 입력 항목 {f.name}의 칸 at={f.at}이 그리드에 없어요")
        names = [f.name for f in b.fields]
        given = grid_params(g) & set(action.params)    # 체크한 행, 화면에서 쓴 줄: 그리드가 채워요
        for name in given & set(names):
            errs.append(f"{bw}: {name}는 그리드가 채우는 값이라 입력 항목으로 두지 않아요")
        # 조건 칸과 다른 그리드에서 고친 값(바스켓 배분 비율)도 같은 이름이면 버튼에 함께 가요 (그룹 공동 매수)
        screen_given = {c.name for c in s.conditions if not c.tab or c.tab == g.tab} | edit_params(s)
        for missing in [p for p in action.params if action.required(p) and p not in names and p not in given
                        and p not in screen_given]:
            errs.append(f"{bw}: {b.tx}의 필수 입력 {missing}에 해당하는 항목이 없어요")
        for f in b.fields:
            fw = f"{bw}.{f.name}"
            if f.auto or f.auto_from:
                errs += _auto_problems(f, names, action, fw)
                continue
            if f.name not in action.params:
                errs.append(f"{fw}: {b.tx}에 없는 입력 항목")
            elif f.type not in FIELD_KINDS[action.params[f.name]]:
                errs.append(f"{fw}: {b.tx}는 {action.params[f.name]} 값을 받는데 입력 형식이 {f.type}")
            if names.count(f.name) > 1:
                errs.append(f"{fw}: 입력 항목 중복")
            if f.type not in FIELD_TYPES:
                errs.append(f"{fw}: 없는 입력 형식 {f.type}")
            if f.optional:
                errs.append(f"{fw}: optional은 화면에서 쓰는 줄의 항목에만 써요 (처리 버튼은 트랜잭션이 정해요)")
            if f.type == "select" and not f.options:
                errs.append(f"{fw}: select는 options가 필요해요")
            if f.source and column_comment(catalog, f.source) is None:
                errs.append(f"{fw}: DB에 없는 컬럼 {f.source}")
            if not (f.source or f.label):
                errs.append(f"{fw}: source나 label이 필요해요")
            if f.column:
                if f.column not in reach:
                    errs.append(f"{fw}: 채울 값 {f.column}이 그리드 열에도 연결 값에도 없어요")
                elif f.column in cols - set(g.link) and not b.needs_row:
                    errs.append(f"{fw}: 행의 값({f.column})을 쓰려면 needs_row가 필요해요")
            elif f.readonly and f.default is None:
                errs.append(f"{fw}: 읽기 전용 항목은 채울 값(column이나 default)이 필요해요")
            errs += _lookup_use_problems(f.lookup, f.lookup_params, fw, lookups)
        if b.lock and not isinstance(b.lock, str):
            errs.append(f"{bw}: lock은 잠금 이유를 주는 상태값(meta)의 이름이에요")
        if b.clears and not (g.draft and g.pick):
            errs.append(f"{bw}: clears(체크한 줄 지우기)는 체크박스가 있는 화면에서 쓰는 줄 그리드에만 써요")
    return errs


def _auto_problems(f: Field, names: list[str], action, fw: str) -> list[str]:
    """자동 채번 칸: 보내지 않는 값이라 처리 트랜잭션에 없어야 하고, 영어 코드는 한글 이름 항목이 있어야 해요."""
    from ..terms import CODES, SEQ
    errs = []
    if f.auto not in (*SEQ, *CODES):
        errs.append(f"{fw}: auto는 {', '.join((*SEQ, *CODES))} 가운데 하나예요")
    if f.name in action.params:
        errs.append(f"{fw}: 자동 채번 칸은 보내지 않아요. {action.tx_id}에서 {f.name}을 빼고 서버가 정하게 해요")
    if f.auto in CODES:
        if not f.auto_from or f.auto_from not in names or f.auto_from not in action.params:
            errs.append(f"{fw}: 영어 코드는 auto_from에 한글 이름 항목(같은 버튼, {action.tx_id}의 입력)이 필요해요")
        if f.auto == "code" and "group_id" not in names:
            errs.append(f"{fw}: 그룹의 코드는 같은 버튼에 group_id 항목이 필요해요")
    elif f.auto_from:
        errs.append(f"{fw}: 순번 키는 이름에서 만들지 않아요 (auto_from 없음)")
    if f.lookup or f.column or f.default:
        errs.append(f"{fw}: 자동 채번 칸에는 lookup·column·default를 두지 않아요")
    if not (f.source or f.label):
        errs.append(f"{fw}: source나 label이 필요해요")
    return errs


def transfer_actions(s: Screen, g: Grid) -> list[str]:
    """The 처리 transactions an arrow sends this grid's checked rows to: → from the grid on its left, ← its own."""
    out = [x.transfer.get("add") for x in s.grids if isinstance(x.transfer, dict) and x.transfer.get("from") == g.id]
    if isinstance(g.transfer, dict):
        out.append(g.transfer.get("remove"))
    return [tx for tx in out if tx]


def _transfer_problems(g: Grid, s: Screen, gw: str) -> list[str]:
    t = g.transfer
    if t is None:
        return []
    if not isinstance(t, dict) or set(t) != TRANSFER_KEYS:
        return [f"{gw}: 화살표는 transfer에 from(바로 왼쪽 그리드), add(→ 처리), remove(← 처리)를 적어요"]
    tab = next((x for x in s.tabs if x.get("id") == g.tab), None)
    if not tab or tab.get("layout") != "row":
        return [f"{gw}: 화살표는 가로 칸 탭(layout: row)의 그리드 사이에만 둬요"]
    row = next(grids for x, grids in tab_groups(s) if x is tab)
    at = row.index(g)
    src = row[at - 1] if at > 0 else None
    if src is None or src.id != t["from"]:
        return [f"{gw}: 화살표의 from은 바로 왼쪽 그리드여야 해요" + (f" ({src.id})" if src else " (이 그리드가 맨 왼쪽이에요)")]
    errs = []
    if not g.pick or not src.pick:
        errs.append(f"{gw}: 화살표로 옮길 행은 체크박스로 골라요. {src.id}와 {g.id} 둘 다 pick이 있어야 해요")
    for role, grid in (("add", src), ("remove", g)):
        tx = t[role]
        action = ACTIONS.get(tx)
        if action is None:
            errs.append(f"{gw}: 화살표 {role}의 처리 트랜잭션 {tx}가 없어요")
            continue
        if not tx.startswith(s.id.replace("-", "")):
            errs.append(f"{gw}: 화살표 {role}의 처리 트랜잭션 {tx}는 다른 화면 것")
        pick = (grid.pick or {}).get("param")
        if pick and pick not in action.params:
            errs.append(f"{gw}: 화살표 {role}의 {tx}가 {grid.id}에서 체크한 행({pick})을 받지 않아요")
        given = {pick} | set(src.link) | set(g.link)
        for missing in [p for p in action.params if action.required(p) and p not in given]:
            errs.append(f"{gw}: 화살표 {role}의 {tx} 필수 입력 {missing}은 체크한 행이나 그리드가 열린 값이어야 해요 (입력 창이 없어요)")
    return errs


def _pick_problems(g: Grid, s: Screen, gw: str) -> list[str]:
    if not g.pick:
        return []
    if "param" not in g.pick or not set(g.pick) <= PICK_KEYS:
        return [f"{gw}: 체크박스는 pick에 param(체크한 행을 받는 값)을 적어요 (when 체크할 수 있는 행 열, group 함께 체크할 열은 있으면)"]
    errs = []
    cols = {c.name for c in g.columns}
    for role in ("when", "group"):
        if g.pick.get(role) and g.pick[role] not in cols:
            errs.append(f"{gw}: 체크박스의 {role} 열 {g.pick[role]}가 이 그리드에 없어요")
    if g.pick["param"] in {c.name for c in s.conditions}:
        errs.append(f"{gw}: {g.pick['param']}는 조회조건이 아니라 체크박스가 채우는 값이에요")
    users = [x for x in s.grids if x.tx in TRANSACTIONS and g.pick["param"] in TRANSACTIONS[x.tx].params]
    users += [b for b in g.actions if b.tx in ACTIONS and g.pick["param"] in ACTIONS[b.tx].params]
    users += [tx for tx in transfer_actions(s, g) if tx in ACTIONS and g.pick["param"] in ACTIONS[tx].params]
    if not users:
        errs.append(f"{gw}: 체크한 행({g.pick['param']})을 받는 트랜잭션이나 처리 버튼이 없어요")
    if g.view != "grid":
        errs.append(f"{gw}: 체크박스는 표 보기에만 써요")
    return errs


def _draft_problems(g: Grid, s: Screen, gw: str, catalog: dict, lookups: dict[str, Lookup]) -> list[str]:
    if not g.draft:
        return []
    d = g.draft
    if not DRAFT_NEEDS <= set(d) <= DRAFT_KEYS:
        return [f"{gw}: 화면에서 쓰는 줄은 draft에 param, fields(입력 항목)만 적어요 (버튼은 공통 버튼 추가·삭제·초기화)"]
    errs = []
    if g.tx in TRANSACTIONS and d["param"] not in TRANSACTIONS[g.tx].params:
        errs.append(f"{gw}: 이 그리드의 트랜잭션 {g.tx}가 줄({d['param']})을 받지 않아요")
    if g.load != "input":
        errs.append(f"{gw}: 화면에서 쓰는 줄 그리드는 load: input이어야 해요 (줄이 바뀌면 다시 계산)")
    if g.refresh and g.load != "input":
        errs.append(f"{gw}: 다시 읽기(refresh)는 load: input 그리드에만 붙어요")
    if not g.pick:
        errs.append(f"{gw}: 화면에서 쓰는 줄의 삭제는 체크한 줄을 빼요. 체크박스(pick)가 필요해요")
    if not d["fields"]:
        errs.append(f"{gw}: 화면에서 쓰는 줄의 입력 항목이 없어요")
    for f in d["fields"]:
        fw = f"{gw} 줄 항목 {f.name}"
        if f.type not in FIELD_TYPES - {"bool"}:
            errs.append(f"{fw}: 줄 항목은 글자·숫자·날짜·선택만 돼요")
        if f.type == "select" and not f.options:
            errs.append(f"{fw}: select는 options가 필요해요")
        if f.source and column_comment(catalog, f.source) is None:
            errs.append(f"{fw}: DB에 없는 컬럼 {f.source}")
        if not (f.source or f.label):
            errs.append(f"{fw}: source나 label이 필요해요")
        if f.column or f.readonly:
            errs.append(f"{fw}: 줄 항목은 행의 값에서 시작하지 않아요 (column·readonly 없음)")
        if f.type == "select" and f.optional:
            errs.append(f"{fw}: 선택 항목은 비워 둘 수 없어요")
        if f.integer and f.type != "number":
            errs.append(f"{fw}: integer는 숫자 칸(number)에만 써요")
        if f.presets and (f.type != "number" or not f.manual or f.manual not in f.presets
                          or (f.blank and f.blank not in f.presets)):
            errs.append(f"{fw}: presets는 숫자 칸에 쓰고, manual(직접 쓰는 항목)과 blank는 presets 안에 있어야 해요")
        if (f.manual or f.blank) and not f.presets:
            errs.append(f"{fw}: manual·blank는 presets와 함께 써요")
        errs += _lookup_use_problems(f.lookup, f.lookup_params, fw, lookups)
    return errs


def _compose_problems(g: Grid, gw: str) -> list[str]:
    c = g.compose
    if c is None:
        return []
    cw = f"{gw} compose"
    if not isinstance(c, dict) or not COMPOSE_NEEDS <= set(c) or not set(c) <= COMPOSE_KEYS:
        return [f"{cw}: 형식은 {{{', '.join(sorted(COMPOSE_NEEDS))}[, {', '.join(sorted(COMPOSE_KEYS - COMPOSE_NEEDS))}]}}"]
    errs = []
    b = next((x for x in g.actions if x.id == c["button"]), None)
    if b is None:
        return [f"{cw}: 그리드에 없는 버튼 {c['button']}"]
    if b.needs_row:
        errs.append(f"{cw}: 행을 고르는 버튼({b.id})은 상자로 열 수 없어요 (새로 맡기는 일만)")
    text = next((f for f in b.fields if f.name == c["text"]), None)
    if text is None:
        errs.append(f"{cw}: 버튼 {b.id}에 없는 항목 {c['text']}")
    elif text.type != "textarea":
        errs.append(f"{cw}: 줄글 항목 {c['text']}은 type: textarea")
    if "rows" in c and not (isinstance(c["rows"], int) and 3 <= c["rows"] <= 20):
        errs.append(f"{cw}: rows는 3~20 사이 정수")
    if "max" in c and not (isinstance(c["max"], int) and c["max"] > 0):
        errs.append(f"{cw}: max는 양의 정수")
    if "ai" in c and not isinstance(c["ai"], bool):
        errs.append(f"{cw}: ai는 true 또는 false")
    ex = c.get("examples", [])
    if not isinstance(ex, list) or not all(isinstance(x, str) and x.strip() for x in ex) or len(ex) > 5:
        errs.append(f"{cw}: examples는 글 5개까지")
    return errs


def _handoff_problems(g: Grid, screens: dict[str, Screen], gw: str) -> list[str]:
    if not g.handoff:
        return []
    h = g.handoff
    if set(h) != HANDOFF_KEYS:
        return [f"{gw}: 넘기기는 handoff에 label, screen, column, param을 적어요"]
    errs = []
    if h["column"] not in {c.name for c in g.columns}:
        errs.append(f"{gw}: 넘길 열 {h['column']}이 이 그리드에 없어요")
    target = screens.get(h["screen"])
    if target is None:
        errs.append(f"{gw}: 없는 화면으로 넘기기 {h['screen']}")
    elif not any(x.draft and x.draft.get("param") == h["param"] for x in target.grids):
        errs.append(f"{gw}: {h['screen']}에 {h['param']}를 받는 화면에서 쓰는 줄 그리드가 없어요")
    return errs


def validate(screens: dict[str, Screen], catalog: dict, lookups: dict[str, Lookup] | None = None) -> list[str]:
    """Static checks against the schema catalog (erd.read_catalog). Returns problems, empty if fine.

    `lookups` are the shared 찾기 팝업 (default: the shipped lookups.yaml); their own
    definitions are checked by `lookup_problems`.
    """
    errs = []
    if lookups is None:
        lookups = load_lookups()
    for s in screens.values():
        where = f"{s.id} ({s.file})"
        if not SCREEN_ID.match(s.id):
            errs.append(f"{where}: 화면번호 형식은 STP-4자리")
        ids = set()
        search_params: set[str] = set()
        errs += _tab_problems(s, where)
        errs += _asset_problems(s, where)
        errs += _layout_problems(s, where)
        errs += _guide_problems(s, where)
        errs += _feature_problems(s, where)
        if s.added and not re.fullmatch(r"20\d\d-[01]\d-[0-3]\d", s.added):
            errs.append(f"{where}: added(처음 연 날)는 YYYY-MM-DD ({s.added})")
        for g in s.grids:
            gw = f"{where} 그리드 {g.id}"
            tx = TRANSACTIONS.get(g.tx)
            if tx is None:
                errs.append(f"{gw}: 없는 트랜잭션 {g.tx}")
                continue
            if not g.tx.startswith(s.id.replace("-", "")):
                errs.append(f"{gw}: 트랜잭션 {g.tx}는 다른 화면 것")
            if g.load not in LOADS:
                errs.append(f"{gw}: load는 {sorted(LOADS)} 중 하나")
            for param in g.fixed:
                if param not in tx.params:
                    errs.append(f"{gw}: 고정 조건 {param}은 {g.tx}에 없는 조회조건")
            if g.load == "master":
                if g.master not in ids:
                    errs.append(f"{gw}: 마스터 그리드 {g.master}가 앞에 없어요")
                for param in g.link:
                    if param not in tx.params:
                        errs.append(f"{gw}: {g.tx}에 없는 조회조건 {param}")
                master_cols = {c.name for x in s.grids if x.id == g.master for c in x.columns}
                for col in list(g.link.values()) + g.about:
                    if master_cols and col not in master_cols:
                        errs.append(f"{gw}: 마스터 그리드 {g.master}에 없는 열 {col}")
            else:  # search and open grids both take the screen conditions
                search_params |= set(tx.params)
            ids.add(g.id)
            for c in g.columns:
                errs += _column_problems(c, gw, catalog)
                if c.display and g.view in VIEW_NAMES and not (c.display in LINKISH and g.view == "cards"):   # 카드의 링크는 링크
                    errs.append(f"{gw}.{c.name}: {VIEW_NAMES[g.view]} 보기에는 표시 유형을 쓰지 않아요")
                for inside in (c.code, c.shape):
                    if inside and (inside == c.name or inside not in {x.name for x in g.columns}):
                        errs.append(f"{gw}.{c.name}: 배지 안에 넣을 열 {inside}가 이 그리드의 다른 열이 아니에요")
                if c.sub and (c.sub == c.name or c.sub not in {x.name for x in g.columns if not x.display}):
                    errs.append(f"{gw}.{c.name}: 아래에 적을 열 {c.sub}가 이 그리드의 표시 유형 없는 다른 열이 아니에요")
                if c.sub and c.display:
                    errs.append(f"{gw}.{c.name}: 아래에 적는 열(sub)은 표시 유형이 없는 칸에만 써요")
                if c.of and c.of not in {x.name for x in g.columns if x.format == "number" and x.name != c.name}:
                    errs.append(f"{gw}.{c.name}: 전체가 되는 열 {c.of}가 이 그리드의 다른 수량(number) 열이 아니에요")
                if c.goal and any(x not in {y.name for y in g.columns if y.format == "rate" and y.name != c.name}
                                  for x in c.goal):
                    errs.append(f"{gw}.{c.name}: 목표 막대의 goal 열이 이 그리드의 다른 비율(rate) 열이 아니에요")
                if (c.display == "pop") != bool(c.pop):
                    errs.append(f"{gw}.{c.name}: 작은 창(display: pop)과 그 내용 열(pop)은 함께 써요")
                if c.pop and c.pop not in {x.name for x in g.columns if x.hidden and x.format == "json"}:
                    errs.append(f"{gw}.{c.name}: 작은 창 내용 열 {c.pop}가 이 그리드의 숨긴 json 열이 아니에요")
                if c.working and (c.display != "pill" or not all(isinstance(x, str) and x for x in c.working)):
                    errs.append(f"{gw}.{c.name}: AI가 일하는 중인 값(working)은 상태 표시(display: pill) 열에 글로 적어요")
                if c.hidden and g.view != "grid":
                    errs.append(f"{gw}.{c.name}: 숨긴 열은 표 보기에만 써요")
            if all(c.hidden or any(c.name in (x.code, x.shape, x.of, x.sub) for x in g.columns) for c in g.columns):
                errs.append(f"{gw}: 보이는 열이 하나도 없어요")
            if g.view not in VIEWS:
                errs.append(f"{gw}: view는 {sorted(VIEWS)} 중 하나")
            errs += _calendar_problems(g, gw)
            errs += _taccount_problems(g, s, gw)
            errs += _doc_problems(g, s, gw)
            errs += _map_problems(g, gw)
            errs += _band_problems(g, gw)
            errs += _button_problems(g, s, gw, catalog, lookups)
            errs += _edit_problems(g, s, gw, lookups)
            errs += _pick_problems(g, s, gw)
            errs += _transfer_problems(g, s, gw)
            errs += _draft_problems(g, s, gw, catalog, lookups)
            errs += _handoff_problems(g, screens, gw)
            errs += _compose_problems(g, gw)
            if not isinstance(g.weight, int) or not 1 <= g.weight <= 5:
                errs.append(f"{gw}: weight(높이 비중)는 1~5 사이 정수")
            if g.key and g.key not in {c.name for c in g.columns}:
                errs.append(f"{gw}: 행 식별 열 {g.key}가 열에 없어요")
            if g.live and g.load == "master":
                errs.append(f"{gw}: 마스터-디테일 그리드는 실시간 갱신 대상이 아니에요 (마스터를 live로)")
            for t in g.totals:
                if t not in {c.name for c in g.columns}:
                    errs.append(f"{gw}: 합계 대상 {t}가 열에 없어요")
            if g.drill and "grid" in g.drill:
                errs += _grid_drill_problems(g, s, gw)
            elif g.drill:
                # one screen for every row (screen), or the screen a column of the row names (by, one of screens)
                by, names = g.drill.get("by"), {c.name for c in g.columns}
                wanted = list(g.drill.get("screens") or []) if by else [g.drill.get("screen")]
                if by and by not in names:
                    errs.append(f"{gw}: 이동할 화면을 정하는 열 {by}가 열에 없어요")
                if by and not wanted:
                    errs.append(f"{gw}: 행마다 다른 화면으로 이동하려면 갈 수 있는 화면(screens)을 적어요")
                if by and "screen" in g.drill:
                    errs.append(f"{gw}: 화면 이동은 screen(한 화면)이나 by(행이 정하는 화면) 가운데 하나만 적어요")
                for name in wanted:
                    if name not in screens:
                        errs.append(f"{gw}: 없는 화면으로 이동 {name}")
                targets = [screens[name] for name in wanted if name in screens]
                if targets:
                    conds = {c.name for t in targets for c in t.conditions}   # a row sends what its target takes
                    for cond, col in g.drill.get("params", {}).items():
                        if cond not in conds:
                            errs.append(f"{gw}: {'·'.join(t.id for t in targets)}에 없는 조회조건 {cond}로 이동")
                        if col not in names:
                            errs.append(f"{gw}: 이동 값 {col}이 열에 없어요")
                if g.drill.get("account") and g.drill["account"] not in {c.name for c in g.columns}:
                    errs.append(f"{gw}: 이동할 계좌 열 {g.drill['account']}이 열에 없어요")
            if g.chart and g.chart.get("kind") == "pie":      # 원형 그래프 (R-152): label 이름 열, value 금액·수량 열
                cols = {c.name: c for c in g.columns}
                if not {"kind", "label", "value"} <= set(g.chart) <= {"kind", "label", "value", "target"}:
                    errs.append(f"{gw}: 원형 그래프는 chart에 kind: pie, label(이름 열), value(값 열)를 적어요 (target 목표 열은 있으면)")
                for role in ("label", "value", "target"):
                    name = g.chart.get(role)
                    if name is not None and name not in cols:
                        errs.append(f"{gw}: 원형 그래프의 {role} 열 {name}가 이 그리드에 없어요")
                    elif name is not None and role != "label" and cols[name].format not in ("number", "money", "rate"):
                        errs.append(f"{gw}: 원형 그래프의 {role} 열 {name}는 숫자 형식(number·money·rate)이어야 해요")
            elif g.chart and (set(g.chart) != {"x", "y"} or not {g.chart.get("x"), g.chart.get("y")} <= {c.name for c in g.columns}):
                errs.append(f"{gw}: 차트 열 {g.chart}이 열에 없어요")
        search_params -= edit_params(s)   # filled by an 입력 그리드, not by a condition
        for i, c in enumerate(s.conditions):
            if c.type not in CONDITION_TYPES:
                errs.append(f"{where} 조회조건 {c.name}: 없는 형식 {c.type}")
            if c.type == "account":
                # 맨 앞에 하나. 앞에 날짜 조건만 올 수 있어요(12/6 사용자: 주문일을 왼쪽 위에, 조건을 한 줄로)
                lead = all(x.type == "date" for x in s.conditions[:i])
                if not lead or c.name != "account" or c.lookup or c.feature \
                        or sum(x.type == "account" for x in s.conditions) > 1:
                    errs.append(f"{where} 조회조건 {c.name}: 계좌 조건은 이름 account로 맨 앞(날짜 조건 뒤)에 하나, 찾기·기능 없이")
                if c.accounts and c.accounts.lstrip("!") not in FEATURES:
                    errs.append(f"{where} 조회조건 {c.name}: accounts는 기능 이름이나 '!기능' ({', '.join(FEATURES)})")
                if bool(c.accounts) != bool(c.other) or (c.other and (c.other not in screens or c.other == s.id)):
                    errs.append(f"{where} 조회조건 {c.name}: accounts를 쓰면 맞지 않는 계좌가 갈 다른 화면 other가 있어야 해요")
                from ..approval import RIGHTS
                if c.right and c.right not in RIGHTS:
                    errs.append(f"{where} 조회조건 {c.name}: right는 권한 코드 ({', '.join(RIGHTS)})")
                continue
            if c.accounts or c.other or c.right:
                errs.append(f"{where} 조회조건 {c.name}: accounts·other·right는 계좌 조건에만")
            if c.name not in search_params:
                errs.append(f"{where} 조회조건 {c.name}: 이 화면 트랜잭션 어디에도 없는 조건")
            if c.source and column_comment(catalog, c.source) is None:
                errs.append(f"{where} 조회조건 {c.name}: DB에 없는 컬럼 {c.source}")
            if not (c.source or c.label):
                errs.append(f"{where} 조회조건 {c.name}: source나 label이 필요해요")
            errs += _lookup_use_problems(c.lookup, c.lookup_params, f"{where} 조회조건 {c.name}", lookups)
            lk = lookups.get(c.lookup) if c.lookup else None
            if lk and lk.sum_to and lk.sum_to not in {x.name for x in s.conditions if x.type == "number"}:
                errs.append(f"{where} 조회조건 {c.name}: 합계를 넣을 조건 {lk.sum_to}가 이 화면의 숫자 조건이 아니에요")
            if lk and lk.from_form and set(lk.from_form.values()) - {x.name for x in s.conditions}:
                errs.append(f"{where} 조회조건 {c.name}: 찾기 {c.lookup}가 읽을 조건이 이 화면에 없어요")
    return errs


def _used_lookups(screen: Screen) -> set[str]:
    fields = [f for g in screen.grids for b in g.actions for f in b.fields]
    fields += [f for g in screen.grids if g.draft for f in g.draft["fields"]]
    adds = {g.edit["add"] for g in screen.grids if g.edit and g.edit.get("add")}
    return {x.lookup for x in [*screen.conditions, *fields] if x.lookup} | adds


def resolve(screen: Screen, catalog: dict, lookups: dict[str, Lookup] | None = None) -> dict:
    """The definition as the runtime gets it: labels filled from the DB comments."""
    def label(x) -> str:
        return x.label or short(column_comment(catalog, x.source))

    out = asdict(screen)
    out["assets"] = asset_tabs(screen)
    for g, gd in zip(screen.grids, out["grids"]):
        gd["tx_params"] = list(TRANSACTIONS[g.tx].params)
        for c, cd in zip(g.columns, gd["columns"]):
            cd["label"] = label(c)
            cd["align"] = c.align
            cd["codes"] = code_group(c)
            cd["comment"] = column_comment(catalog, c.source) if c.source else None
            cd["inside"] = next((x.name for x in g.columns if c.name in (x.code, x.shape, x.of, x.sub)), None)
            cd["link"] = cell_link(c, g, screen.id)
        for b, bd in zip(g.actions, gd["actions"]):
            bd["title"] = ACTIONS[b.tx].title
            bd["params"] = list(ACTIONS[b.tx].params)
            for f, fd in zip(b.fields, bd["fields"]):
                fd["label"] = label(f)
                fd["required"] = not f.auto and ACTIONS[b.tx].required(f.name)
                if f.auto:
                    fd["readonly"] = True      # 보이기만 하는 칸: 입력 차례에서도 빠져요
        if g.transfer:
            for role in ("add", "remove"):
                gd["transfer"][role + "_title"] = ACTIONS[g.transfer[role]].title
        if g.draft:
            for f, fd in zip(g.draft["fields"], gd["draft"]["fields"]):
                fd["label"] = label(f)
                fd["required"] = not f.optional
    for c, cd in zip(screen.conditions, out["conditions"]):
        cd["label"] = label(c)
        cd["codes"] = code_group(c)
    used = _used_lookups(screen)
    if used and lookups is None:
        lookups = load_lookups()
    out["lookups"] = {}
    for name in sorted(used):
        lk = lookups[name]
        out["lookups"][name] = {**asdict(lk), "columns": [{**asdict(c), "label": label(c), "align": c.align, "codes": code_group(c)}
                                                          for c in lk.columns]}
    return out


def jump_targets(screens: dict[str, Screen], catalog: dict, lookups: dict[str, Lookup] | None = None) -> list[dict]:
    """바로 가기 창이 화면 말고도 찾아 주는 것: 조회조건에 찾기 팝업이 붙은 코드(종목 등)와, 그 코드로 열 수 있는 화면.

    Nothing is declared for it. A screen whose condition takes a code through a 찾기 팝업 can be
    opened for that code, so the list follows the screen definitions by itself."""
    lookups = load_lookups() if lookups is None else lookups
    into: dict[str, list[dict]] = {}
    for s in screens.values():
        for c in s.conditions:
            # a list that needs a fixed parameter is not one list; a list marked jump: false is a choice, not a code to open
            # a condition of one tab is left out: the screen may open on another tab, where it is not shown
            if c.lookup in lookups and not c.lookup_params and lookups[c.lookup].jump and not c.tab:
                into.setdefault(c.lookup, []).append({"id": s.id, "title": s.title, "param": c.name})
    out = []
    for name, targets in into.items():
        lk = lookups[name]
        out.append({**asdict(lk), "into": targets,
                    "columns": [{**asdict(c), "label": c.label or short(column_comment(catalog, c.source)),
                                 "align": c.align} for c in lk.columns]})
    return out


def usages(screens: dict[str, Screen]) -> dict[str, list[str]]:
    """DB column -> screens and grids that show it (영향도 분석: what a schema change touches)."""
    out: dict[str, list[str]] = {}
    for s in screens.values():
        for g in s.grids:
            for c in g.columns:
                if c.source:
                    out.setdefault(c.source, []).append(f"{s.id} {g.id}")
            for b in g.actions:
                for f in b.fields:
                    if f.source:
                        out.setdefault(f.source, []).append(f"{s.id} {g.id} 버튼 {b.id}")
        for c in s.conditions:
            if c.source:
                out.setdefault(c.source, []).append(f"{s.id} 조회조건")
    return dict(sorted(out.items()))


# ---------- 화면 권한 (R-155): 트랜잭션이 어느 화면 것인지 ----------
# 화면 서버는 조회·처리 트랜잭션마다 그 트랜잭션을 쓰는 화면을 보고 화면 권한을 검사해요. 찾기 팝업과 자동 채번 미리 보기는
# 여러 화면이 함께 쓰는 것이라(어느 화면의 입력 칸에서든 열려요) 화면을 하나라도 쓸 수 있는 사용자면 돼요.
SHARED_TX = frozenset({"STP4610R03",    # 자동 채번 미리 보기 (stpui.js AUTO_TX)
                       "STP9100R05"})   # 간편 AI의 답 (R-165): 모든 화면 옆 패널이 읽어요. 맡긴 사람만 봐요
# 그리드는 없지만 한 화면의 것으로 보는 조회: 바로 가기 창(Ctrl+K)의 주문·체결 찾기는 블로터를 볼 수 있는 사람만
SCREEN_TX = {"STP1200R05": "STP-1200"}
SHARED_WRITE_TX = frozenset({"STP9100U05"})   # 간편 AI에 묻기 (R-165): 모든 화면 옆 패널. 계좌 권한은 ai_ops.submit이 봐요


@dataclass(frozen=True)
class TxScreens:
    reads: dict[str, frozenset[str]]    # 조회 트랜잭션 -> 그 그리드가 있는 화면들
    writes: dict[str, frozenset[str]]   # 처리 트랜잭션 -> 그 버튼(화살표 포함)이 있는 화면들
    shared: frozenset[str]              # 찾기 팝업·자동 채번: 화면을 하나라도 쓸 수 있으면


def tx_screens(screens: dict[str, "Screen"], lookups: dict[str, "Lookup"]) -> TxScreens:
    reads: dict[str, set[str]] = {}
    writes: dict[str, set[str]] = {}
    for s in screens.values():
        for g in s.grids:
            reads.setdefault(g.tx, set()).add(s.id)
            for b in g.actions:
                writes.setdefault(b.tx, set()).add(s.id)
            if g.transfer:
                for k in ("add", "remove"):
                    writes.setdefault(g.transfer[k], set()).add(s.id)
    for tx, sid in SCREEN_TX.items():
        if sid in screens:
            reads.setdefault(tx, set()).add(sid)
    return TxScreens({k: frozenset(v) for k, v in reads.items()}, {k: frozenset(v) for k, v in writes.items()},
                     frozenset({lk.tx for lk in lookups.values()}) | SHARED_TX)


def representative_screens(menu: list["MenuArea"], screens: dict[str, "Screen"]) -> list[dict]:
    """권한 그룹에 화면 권한을 주는 단위: 대표 화면을 메뉴 순서대로 (대분류, 중분류, 화면, 딸린 화면 수)."""
    return [{"area": a["name"], "group": g["name"], "id": s["id"], "title": s["title"], "subs": len(s["subs"])}
            for a in menu_tree(menu, screens) for g in a["groups"] for s in g["screens"]]
