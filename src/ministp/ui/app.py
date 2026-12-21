"""STP-UI server: screens, the transaction API and generated screen specs.

Every screen reads on a session opened with `default_transaction_read_only=on`.
Nothing is written unless the server was started for it (`write_dsn`), and then
only by a 처리 button: one named 처리 transaction (ui/actions.py) that calls the
same command function as the CLI, on its own short connection that takes the
single-writer lock. Such a request must come from a page this server sent (a
token made at start, same origin, JSON), so no other web page can press a button.
The server answers only on 127.0.0.1/localhost (Host header check against DNS
rebinding) and never shows keys or account numbers.
Who is using it (R-155, R-156): once anyone has a password the server asks to log in (sessions live in this
process: a restart logs everyone out); before that the user is the PC login name of whoever started it.
At start it checks every screen definition against the live schema and refuses
to start if one does not match, so a screen can never drift from the DB.
"""
import asyncio
import datetime as dt
import html
import json
import secrets
import time
from decimal import Decimal
from importlib.resources import files
from urllib.parse import parse_qs, quote, urlsplit
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..calendar import BusinessCalendar, CalendarNotLoadedError
from ..fees import FeeSchedule
from ..ops import OpsError, acquire_writer, require_current_schema
from ..accounts import ACCOUNT_ID_RE
from ..store import DEFAULT_ACCOUNT, erd
from .. import audit, institutions, market_hours
from .. import login as lg
from .. import screen_rights as sr
from . import brand, notices
from .actions import ACTIONS, ActionContext, ActionError, run_action
from .definitions import (SHARED_WRITE_TX, DefinitionError, jump_targets, load_lookups, load_menu, load_screens,
                          cell_link_problems, lookup_problems, menu_path, menu_problems, menu_tree, parent_id, resolve,
                          tx_screens, validate)
from .spec import screen_markdown
from .transactions import TxContext, TxError, run_tx

READ_ONLY = "-c default_transaction_read_only=on"
# 실전 테두리: what the screens are looking at. sample: the practice DB · paper: 모의투자 · live: 실전.
# A live page says so before any script runs: the frame is drawn from an attribute the server writes.
ENVS = {"sample": "샘플", "paper": "모의", "live": "실전"}
LOCAL_HOSTS = ["127.0.0.1", "localhost"]
SESSION_COOKIE = "stpui_session"   # 로그인 (R-156): 이 화면 서버 프로세스만 아는 세션 번호
SESSION_IDLE = 8 * 3600            # 이만큼 아무것도 안 하면 다시 로그인해요(초)
PUBLIC_PATHS = ("/login", "/static/")   # 로그인 없이 열리는 곳


def connect_read_only(dsn: str, connect=psycopg.connect) -> psycopg.Connection:
    return connect(dsn, autocommit=True, options=READ_ONLY)


def to_json(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (dict, list)):
        return v
    return v


# Cheap markers that move whenever the single writer records anything a screen shows.
HEAD_SQL = """select (select coalesce(max(seq), 0) from ledger_events),
                     (select count(*) from oms_orders),
                     (select count(*) from oms_order_acks),
                     (select coalesce(max(snapshot_id), 0) from broker_snapshots),
                     (select coalesce(max(id), 0) from recon_results),
                     (select count(*) || ':' || coalesce(max(updated_at)::text, '') from common_codes),
                     (select count(*) from account_status_history) + (select count(*) from companies)
                     + (select count(*) from company_erp_codes) + (select count(*) from company_profiles)
                     + (select count(*) from guide_limits) + (select count(*) from account_guides)
                     + (select count(*) from investment_guides)
                         + (select count(*) from code_groups),
                     (select count(*) from ai_jobs) || ':' || (select coalesce(max(id), 0) from ai_job_events)
                         || ':' || (select count(*) from ai_job_reviews)
                         || ':' || (select coalesce(max(id), 0) from dev_request_events)"""
# ai: AI 작업이 맡겨지고·집히고·끝나고·검토되면 움직여요 (작업자는 화면과 따로 돌아서, 답이 오면 STP-9100이 저절로 다시 읽어요).
# 개발 요청의 단계가 넘어가도 움직여요 (IT가 접수하면 현업의 STP-9500이, AI 해석서가 오면 STP-9510이 저절로 다시 읽어요)
HEAD_NAMES = ("ledger_seq", "orders", "acks", "snapshot", "recon", "codes", "registry", "ai")


def read_head(conn: psycopg.Connection) -> dict:
    return dict(zip(HEAD_NAMES, conn.execute(HEAD_SQL).fetchone()))


async def live_events(read, *, interval: float = 1.0, keepalive: float = 15.0, disconnected=None,
                      sleep=asyncio.sleep, limit: int | None = None, notices=None):
    """Server-sent events: one `change` when the DB head moves (and one at start), comments as keep-alive.

    No trigger or schema change is needed (the gate period forbids one): the
    stream polls a few max()/count() markers. `read` is a blocking call, run off
    the event loop. 알림: `notices`, a blocking call too, is asked after every move
    of the head (not the first) and what it gives goes out as one `notice` event.
    """
    last, quiet, sent = None, 0.0, 0
    while limit is None or sent < limit:
        if disconnected and await disconnected():
            return
        head = await asyncio.to_thread(read)
        if head != last:
            last, quiet = head, 0.0
            sent += 1
            yield f"event: change\ndata: {json.dumps(head)}\n\n"
            if notices and sent > 1:
                found = await asyncio.to_thread(notices)
                if found:
                    yield f"event: notice\ndata: {json.dumps(found, ensure_ascii=False)}\n\n"
        elif quiet >= keepalive:
            quiet = 0.0
            yield ": keep-alive\n\n"
        await sleep(interval)
        quiet += interval


def _page(title: str, body: str, head: str = "", env: str = "paper", status_code: int = 200) -> HTMLResponse:
    title = brand.NAME if title == brand.NAME else f"{title} · {brand.NAME}"
    if env == "live":
        title = f"[실전] {title}"       # the browser tab says it too
    return HTMLResponse(f"""<!doctype html>
<html lang="ko" data-look="calm"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><link rel="icon" type="image/svg+xml" href="{brand.MARK}">
<link rel="stylesheet" href="/static/stpui.css"><link rel="stylesheet" href="/static/stpui-calm.css">
<script src="/static/stpui-look.js"></script>{head}</head>
<body data-env="{env}">{body}</body></html>""", status_code=status_code)


def same_origin(request: Request) -> bool:
    """A browser names the page a POST came from; it has to be this server's own page."""
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
        return False
    return request.headers.get("sec-fetch-site", "same-origin") == "same-origin"


EVENING = dt.time(18, 0)   # 지난날에 사는 화면(샘플 DB)의 '지금': 그날 장 마감 뒤


def create_app(dsn: str, *, calendar: BusinessCalendar, fees: FeeSchedule, today=None,
               connect=psycopg.connect, allowed_hosts=LOCAL_HOSTS, label: str = "",
               write_dsn: str | None = None, env: str = "paper", logo_dir=None, master_dir=None,
               dart_key: str = "", dart_dir=None, dart_download=None, user: str | None = None, broker=None,
               now=None, login: bool | None = False, auth_dsn: str | None = None) -> FastAPI:
    """`today`: a date, or a callable giving one (the sample DB passes its last business day).
    `write_dsn`: where 처리 buttons write. Without it the server is read only and the buttons are off.
    `env`: sample, paper or live (ENVS). Every page of a live server wears the 실전 frame.
    `logo_dir`: the PC's folder of institution logos (`inst logo`); without it every name keeps its letter badge.
    `master_dir`: where `master fetch` keeps the market master (R-115: symbols the books do not know yet).
    `dart_key`, `dart_dir`: STP-7200 asks DART with this key (R-118). Without it that screen says why and the rest works.
    `broker`: (Books, day) -> the account's broker, for STP-2400 '일 마감 실행' (v1.110). `ui --write --broker` gives the KIS
    clients of the accounts it was opened with, the sample DB a practice broker mirroring its books. Without it that button
    says why and writes nothing.
    `now`: () -> the time the daily rules see (15:40, a day still to come). By default the real time; when `today` is given
    (the sample DB lives in the past) the evening of that day.
    `user`: 로그인하지 않을 때 화면의 사용자 (R-155). 없으면 이 화면 서버를 띄운 PC 로그인 이름.
    `login` (R-156): True면 늘, None이면 비밀번호가 한 사람이라도 있을 때 로그인을 요구해요(ui 명령은 None). 로그인하면
    그 사람이 화면의 사용자예요: 처리 버튼과 감사 로그는 그 사람으로 기록되고, 화면 권한도 그 사람 것으로 봐요.
    `auth_dsn`: 로그인 기록과 비밀번호 변경을 쓰는 곳(없으면 write_dsn, 그것도 없으면 dsn). 조회 전용 서버도 로그인은 남겨요."""
    if env not in ENVS:
        raise ValueError(f"env는 {sorted(ENVS)} 중 하나")
    screens = load_screens()
    lookups = load_lookups()
    token = secrets.token_urlsafe(24)   # only pages this process served know it
    with connect_read_only(dsn, connect) as conn:
        catalog = erd.read_catalog(conn, "public")
        db_name = conn.info.dbname
    classes = load_menu()               # 화면 분류: 화면번호의 첫 자리 대분류, 둘째 자리까지 중분류
    problems = (validate(screens, catalog, lookups) + lookup_problems(lookups, catalog) + menu_problems(classes, screens)
                + cell_link_problems(screens))
    if problems:
        raise DefinitionError("화면 정의가 DB 스키마와 맞지 않아요:\n  " + "\n  ".join(problems))
    resolved = {sid: resolve(s, catalog, lookups) for sid, s in screens.items()}
    menu = [{"id": s.id, "title": s.title} for s in screens.values()]
    tree = menu_tree(classes, screens)  # 왼쪽 메뉴트리와 첫 화면이 그리는 것
    jump = jump_targets(screens, catalog, lookups)   # 바로 가기 창: 화면 말고 찾을 수 있는 코드와 그 코드로 열 화면
    owners = tx_screens(screens, lookups)            # 화면 권한 (R-155): 트랜잭션마다 그것을 쓰는 화면
    auth = auth_dsn or write_dsn or dsn              # 로그인 기록을 쓰는 연결
    sessions: dict[str, dict] = {}                   # 세션 번호 -> 사용자, 변경 필요, 마지막 요청 시각
    login_state = {"on": None, "at": 0.0}            # 로그인을 요구하는지 (2초 동안 기억)
    business_day = today if callable(today) else (lambda: today or dt.date.today())
    if now is None:
        now = dt.datetime.now if today is None else (lambda: dt.datetime.combine(business_day(), EVENING))
    from ..ops import BooksCache
    books_cache = BooksCache()
    server = {"env": env, "write": bool(write_dsn), "broker": broker is not None,   # STP-0700 시스템 상태
              "user": audit.os_user()}   # 조회는 계좌의 이벤트가 그대로인 동안 원장을 다시 계산하지 않아요 (처리 버튼은 매번 다시 읽어요)

    app = FastAPI(title="STP-UI", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    def login_on() -> bool:
        if login is not None:
            return bool(login)
        if time.monotonic() - login_state["at"] > 2.0:
            with connect_read_only(dsn, connect) as conn:
                login_state["on"] = lg.enabled(conn)
            login_state["at"] = time.monotonic()
        return bool(login_state["on"])

    def session_of(request: Request) -> dict | None:
        sid = request.cookies.get(SESSION_COOKIE, "")
        s = sessions.get(sid) if sid else None
        if s is None:
            return None
        if time.monotonic() - s["seen"] > SESSION_IDLE:
            sessions.pop(sid, None)
            return None
        s["seen"] = time.monotonic()
        return s

    @app.middleware("http")
    async def gate(request: Request, call_next):
        """로그인 (R-156): 로그인을 요구하는 서버면 세션이 있어야 해요. 화면은 로그인 화면으로 보내고 API는 401.
        관리자가 정해 준 비밀번호로 들어온 사람은 바꾸기 전까지 비밀번호 변경 화면만 열려요."""
        path = request.url.path
        request.state.uid = None
        if path.startswith(PUBLIC_PATHS) or not login_on():
            return await call_next(request)
        s = session_of(request)
        api = path.startswith("/api/") or request.method != "GET"
        if s is None:
            if api:
                return JSONResponse({"error": "로그인이 필요해요. 화면을 새로 고쳐 다시 로그인해 주세요.", "login": True},
                                    status_code=401)
            nxt = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login" + ("" if nxt == "/" else "?next=" + quote(nxt)), status_code=303)
        request.state.uid = s["uid"]
        if s["must_change"] and path not in ("/password", "/logout"):
            if api:
                return JSONResponse({"error": "비밀번호를 먼저 바꿔 주세요", "login": True}, status_code=403)
            return RedirectResponse("/password", status_code=303)
        return await call_next(request)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; img-src 'self' data:"
        return resp

    app.mount("/static", StaticFiles(directory=str(files("ministp.ui").joinpath("static"))), name="static")

    def accounts(uid: str) -> list[dict]:
        """For the account picker in the top bar: id, alias, company, status and environment (PAPER/LIVE, for
        the 실전 테두리). Never a number or a key."""
        with connect_read_only(dsn, connect) as conn:
            rows = [dict(zip(("account_id", "alias", "company_id", "status", "env", "company"), r)) for r in conn.execute(
                "select s.account_id, s.alias, s.company_id, s.status, t.env, c.alias from account_status_v s"
                " join trading_accounts t using (account_id) left join companies c on c.company_id = s.company_id"
                " order by s.account_id")]
            # 계좌가 쓰는 기능 (definitions.FEATURES): 배분 장부는 계좌 마스터의 배분 여부가 Y일 때
            using = {a for (a,) in conn.execute("select account_id from account_allocation_v where uses_books")} \
                if conn.execute("select to_regclass('account_allocation_v')").fetchone()[0] else set()
            # 이 화면 서버를 띄운 사람(PC 로그인 이름)이 계좌마다 가진 결재 권한 (12/6: 주문 계좌 콤보는 권한 있는 계좌만)
            from .. import approval
            day = business_day()
            return [r | {"features": {"allocation": r["account_id"] in using},
                         "rights": sorted(approval.rights_of(conn, uid, r["account_id"], day))} for r in rows]

    def code_names() -> dict[str, dict[str, str]]:
        """공통코드 as the page shows it: group -> code -> name, read when the page is made so a renamed code
        shows its new name on the next open. A code switched off keeps its name: old rows still carry it."""
        out: dict[str, dict[str, str]] = {}
        with connect_read_only(dsn, connect) as conn:
            for group_id, code, name in conn.execute(
                    "select group_id, code, name from common_codes order by group_id, sort_order, code"):
                out.setdefault(group_id, {})[code] = name
        return out

    def logos() -> dict:
        """법인 로고: which institutions have a picture in the folder, and which instrument codes show one."""
        if logo_dir is None:
            return {"inst": [], "symbol": {}}
        with connect_read_only(dsn, connect) as conn:
            return institutions.logo_map(conn, Path(logo_dir), business_day())

    def user_of(request: Request | None) -> str:
        """이 요청의 사용자: 로그인한 사람(R-156), 로그인을 요구하지 않는 서버면 서버를 띄운 사람."""
        uid = getattr(request.state, "uid", None) if request is not None else None
        return uid or user or audit.os_user()

    def access(uid: str) -> sr.Access:
        with connect_read_only(dsn, connect) as conn:
            return sr.access_of(conn, uid, business_day())

    def who(uid: str, acc: sr.Access) -> dict:
        """화면 사용자 (R-99, R-155, R-156): 결재와 처리 버튼은 이 사람으로 기록돼요. 로그인했으면 로그아웃·비밀번호 변경도."""
        p = acc.profile
        out = {"id": uid, "name": p.name if p else None, "dept": p.dept if p else None,
               "status": sr.USER_STATUSES[p.status] if p else None, "roles": [f"{r} {n}" for r, n in acc.roles],
               "admin": acc.admin, "enforced": acc.enforced, "blocked": acc.blocked, "login": login_on()}
        return out

    def tx_allowed(acc: sr.Access, tx_id: str, write: bool) -> str:
        """화면 권한으로 이 트랜잭션을 불러도 되는지: 안 되면 까닭, 되면 빈 글자."""
        if acc.blocked:
            return acc.blocked
        if not acc.enforced:
            return ""
        on = (owners.writes if write else owners.reads).get(tx_id)
        if not write and tx_id in owners.shared and any(acc.can_read(s) for s in screens):
            return ""
        if write and tx_id in SHARED_WRITE_TX and any(acc.can_read(s) for s in screens):
            return ""           # 간편 AI: 화면 하나라도 볼 수 있으면 (계좌 권한은 그 처리가 따로 봐요)
        if on is None:          # 어느 화면에도 없는 트랜잭션: 권한 관리자만
            return "" if acc.admin else f"{acc.user_id}에게 이 트랜잭션({tx_id})을 쓸 화면 권한이 없어요"
        if any(acc.can_write(s) if write else acc.can_read(s) for s in on):
            return ""
        names = ", ".join(sorted(on))
        return f"{acc.user_id}에게 {names}의 {'처리' if write else '조회'} 권한이 없어요 (사용자·권한 STP-5200)"

    def parent_of(screen_id: str | None) -> dict | None:
        pid = parent_id(screen_id) if screen_id else None
        return {"id": pid, "title": screens[pid].title} if pid in screens else None

    def visible_tree(acc: sr.Access) -> list[dict]:
        """메뉴트리에서 볼 수 없는 화면을 빼요(빈 분류도). 딸린 화면은 대표 화면을 따라요."""
        out = []
        for a in tree:
            groups = [{**g, "screens": [s for s in g["screens"] if acc.can_read(s["id"])]} for g in a["groups"]]
            groups = [g for g in groups if g["screens"]]
            if groups:
                out.append({**a, "groups": groups})
        return out

    def shell_data(screen_id: str | None, uid: str, acc: sr.Access) -> str:
        from .. import approval
        day = business_day()   # 주문일 기본값(12/6): 장 마감 전이면 오늘, 뒤면 다음 영업일
        can_write = write_dsn is not None and (screen_id is None or acc.can_write(screen_id))
        # 화면 권한 (R-155): 볼 수 없는 화면은 메뉴·바로 가기에 없어요. 조회 권한만 있으면 처리 버튼이 까닭과 함께 잠겨요
        seen = [m for m in menu if acc.can_read(m["id"])]
        jumps = [{**j, "into": [t for t in j["into"] if acc.can_read(t["id"])]} for j in jump]
        data = {"menu": seen, "jump": [j for j in jumps if j["into"]], "today": day.isoformat(), "db": db_name,
                "label": label,
                "order_day": approval.order_day(calendar, dt.datetime.combine(day, dt.datetime.now().time())).isoformat(),
                "accounts": accounts(uid), "default_account": DEFAULT_ACCOUNT, "codes": code_names(),
                "user": who(uid, acc), "logos": logos(),
                "tree": visible_tree(acc), "path": menu_path(classes, screen_id) if screen_id else [],   # 화면 분류
                "writable": can_write, "token": token if write_dsn else "",
                "can_ask": write_dsn is not None,   # 간편 AI(R-165): 조회만 되는 화면 옆에서도 물을 수 있어요
                "ro_why": "" if can_write else (
                    "조회 전용으로 열려 있어요. 처리하려면 ui --write 로 다시 열어 주세요." if write_dsn is None
                    else f"{uid}에게 이 화면의 처리 권한이 없어요(조회만). 사용자·권한(STP-5200)에서 권한 그룹을 확인해 주세요."),
                "screen": resolved.get(screen_id) if screen_id else None,
                "parent": parent_of(screen_id)}                # 딸린 화면: the screen it is opened from
        data |= {"env": env, "env_name": ENVS[env]}        # 실전 테두리: the page says which environment it shows
        # Embedded as JSON in a non-executed script tag; '<' escaped so no value can close the tag.
        return json.dumps(data, ensure_ascii=False, default=str).replace("<", "\\u003c")

    def shell(title: str, screen_id: str | None, request: Request | None = None) -> HTMLResponse:
        uid = user_of(request)
        acc = access(uid)
        if screen_id is not None and not acc.can_read(screen_id):
            why = acc.blocked or f"{uid}에게 {screen_id} 화면 권한이 없어요. 권한 관리자에게 권한 그룹을 요청해 주세요."
            return _page(f"{screen_id} 권한 없음", '<main class="denied"><h1>화면을 열 수 없어요</h1>'
                         f'<p>{html.escape(why)}</p><p><a href="/">첫 화면으로</a></p></main>', env=env)
        return _page(title, f'<div id="app"></div><script id="stpui-data" type="application/json">'
                            f'{shell_data(screen_id, uid, acc)}</script><script src="/static/stpui.js"></script>', env=env)

    @app.get("/logo/{inst_id}")
    def logo(inst_id: str):
        f = institutions.any_logo_file(Path(logo_dir), inst_id) if logo_dir is not None else None
        if f is None:
            return PlainTextResponse("로고가 없어요", status_code=404)
        return FileResponse(f, media_type=institutions.LOGO_TYPES[f.suffix.lower()])

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return shell(brand.NAME, None, request)

    @app.get("/screen/{screen_id}", response_class=HTMLResponse)
    def screen(screen_id: str, request: Request):
        if screen_id not in resolved:
            raise HTTPException(404, f"없는 화면: {screen_id}")
        return shell(f"{screen_id} {screens[screen_id].title}", screen_id, request)

    @app.get("/api/screen/{screen_id}")
    def screen_def(screen_id: str, request: Request):
        if screen_id not in resolved:
            raise HTTPException(404, f"없는 화면: {screen_id}")
        if not access(user_of(request)).can_read(screen_id):
            raise HTTPException(403, f"화면 권한이 없어요: {screen_id}")
        return resolved[screen_id]

    # ---------- 로그인 (R-156) ----------

    async def form_of(request: Request) -> dict[str, str]:
        raw = (await request.body())[:8192].decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def safe_next(nxt: str | None) -> str:
        """로그인 뒤에 갈 곳: 이 서버의 화면만(다른 사이트로 보내지 않아요)."""
        if not nxt or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or nxt.startswith("/login"):
            return "/"
        return nxt[:300]

    def quick_users() -> list[dict]:
        """샘플 DB의 로그인 화면: 비밀번호가 있는 사용 중 사용자와 권한 그룹 (권한별로 시험해 보기)."""
        if env != "sample":
            return []
        with connect_read_only(dsn, connect) as conn:
            day = business_day()
            can = {u for u, st in lg.statuses(conn).items() if st.has_password and not st.locked}
            out = []
            for u in sr.users(conn, day):
                if u.active and u.user_id in can:
                    roles = ", ".join(n for _, n in sr.access_of(conn, u.user_id, day).roles)
                    out.append({"id": u.user_id, "name": u.name, "dept": u.dept, "roles": roles})
            return out

    def login_view(nxt: str, error: str | None = None, user_id: str = "", status: int = 200) -> HTMLResponse:
        from ..sample import SAMPLE_PASSWORD
        body = brand.login_page(token=token, nxt=nxt, env_name=env_label(),
                                error=error, user_id=user_id, quick=quick_users(),
                                quick_password=SAMPLE_PASSWORD if env == "sample" else None)
        return _page("로그인", body, head='<link rel="stylesheet" href="/static/stpui-brand.css">', env=env,
                     status_code=status)

    def form_ok(request: Request, form: dict) -> bool:
        return same_origin(request) and secrets.compare_digest(form.get("token", "").encode(), token.encode())

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        if not login_on():
            return RedirectResponse("/", status_code=303)
        if session_of(request) is not None:
            return RedirectResponse(safe_next(next), status_code=303)
        return login_view(safe_next(next))

    @app.post("/login")
    async def login_post(request: Request):
        form = await form_of(request)
        nxt = safe_next(form.get("next"))
        if not login_on():
            return RedirectResponse("/", status_code=303)
        if not form_ok(request, form):
            return login_view(nxt, "이 화면에서 보낸 요청이 아니에요. 화면을 새로 고친 뒤 다시 해 주세요.", status=403)
        uid = form.get("user_id", "").strip()
        try:
            with connect(auth, autocommit=True) as conn:
                signed = lg.sign_in(conn, uid, form.get("password", ""), business_day())
        except lg.LoginError as e:
            return login_view(nxt, str(e), user_id=uid[:64], status=401)
        except psycopg.Error as e:
            return login_view(nxt, f"로그인 기록을 남기지 못했어요: {e.diag.message_primary or type(e).__name__}",
                              user_id=uid[:64], status=500)
        sid = secrets.token_urlsafe(32)
        sessions[sid] = {"uid": signed.user_id, "must_change": signed.must_change, "seen": time.monotonic()}
        resp = RedirectResponse("/password" if signed.must_change else nxt, status_code=303)
        resp.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="strict", path="/")
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        """위쪽 띠 메뉴(JSON, 토큰 헤더)나 첫 비밀번호 변경 카드의 '다른 아이디로 들어가기'(폼, 토큰 칸)."""
        as_form = request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded")
        if as_form:
            ok = form_ok(request, await form_of(request))
        else:
            sent = request.headers.get("x-stpui-token", "")
            ok = same_origin(request) and secrets.compare_digest(sent.encode(), token.encode())
        if not ok:
            return JSONResponse({"error": "이 화면에서 보낸 요청이 아니에요"}, status_code=403)
        sid = request.cookies.get(SESSION_COOKIE, "")
        s = sessions.pop(sid, None) if sid else None
        if s is not None:
            try:
                with connect(auth, autocommit=True) as conn:
                    lg.sign_out(conn, s["uid"])
            except psycopg.Error:
                pass                        # 로그아웃은 기록을 못 남겨도 돼요: 세션은 이미 지웠어요
        resp = RedirectResponse("/login", status_code=303) if as_form else JSONResponse({"ok": True, "to": "/login"})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    def env_label() -> str:
        """로그인·비밀번호 화면 로고 옆 꼬리표: 어느 환경의 어느 DB인지."""
        return "샘플 DB" if env == "sample" else f"{ENVS[env]} · {db_name}"

    def password_view(s: dict, error: str | None = None, status: int = 200) -> HTMLResponse:
        with connect_read_only(dsn, connect) as conn:
            p = sr.profile(conn, s["uid"], business_day())
        body = brand.password_page(token=token, user_id=s["uid"], name=p.name if p else None,
                                   must_change=s["must_change"], env_name=env_label(), error=error)
        return _page("비밀번호 변경", body, head='<link rel="stylesheet" href="/static/stpui-brand.css">', env=env,
                     status_code=status)

    @app.get("/password", response_class=HTMLResponse)
    def password_form(request: Request):
        s = session_of(request) if login_on() else None
        if s is None:
            return RedirectResponse("/login" if login_on() else "/", status_code=303)
        return password_view(s)

    @app.post("/password")
    async def password_post(request: Request):
        s = session_of(request) if login_on() else None
        if s is None:
            return RedirectResponse("/login" if login_on() else "/", status_code=303)
        form = await form_of(request)
        if not form_ok(request, form):
            return password_view(s, "이 화면에서 보낸 요청이 아니에요. 화면을 새로 고친 뒤 다시 해 주세요.", status=403)
        if form.get("new", "") != form.get("confirm", ""):
            return password_view(s, "새 비밀번호 두 칸이 서로 달라요", status=400)
        try:
            with connect(auth, autocommit=True) as conn, audit.acting_as("UI", s["uid"]):
                lg.change_own(conn, s["uid"], form.get("current", ""), form.get("new", ""), business_day())
        except (lg.LoginError, OpsError) as e:
            return password_view(s, str(e), status=400)
        except psycopg.Error as e:
            return password_view(s, f"DB 오류: {e.diag.message_primary or type(e).__name__}", status=500)
        s["must_change"] = False
        return RedirectResponse("/", status_code=303)

    @app.get("/spec/{screen_id}", response_class=PlainTextResponse)
    def spec(screen_id: str):
        if screen_id not in screens:
            raise HTTPException(404, f"없는 화면: {screen_id}")
        return PlainTextResponse(screen_markdown(screens[screen_id], catalog),
                                 media_type="text/markdown; charset=utf-8")

    @app.post("/api/tx/{tx_id}")
    async def tx(tx_id: str, request: Request):
        uid = user_of(request)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        params = body.get("params", {}) if isinstance(body, dict) else {}
        account = (body.get("account") if isinstance(body, dict) else None) or DEFAULT_ACCOUNT
        if not isinstance(account, str) or not ACCOUNT_ID_RE.match(account):
            return JSONResponse({"error": "계좌 ID 형식이 올바르지 않아요"}, status_code=400)
        started = time.perf_counter()
        try:
            # 결재 화면의 잠금 이유(R-99)는 누가 보는지에 달려 있어요: 처리 버튼과 같은 사람(PC 로그인 이름)으로 읽어요
            with connect_read_only(dsn, connect) as conn, audit.acting_as("UI", uid, tx=tx_id):
                denied = tx_allowed(sr.access_of(conn, uid, business_day()), tx_id, write=False)
                if denied:
                    return JSONResponse({"error": denied}, status_code=403)
                if conn.execute("select 1 from trading_accounts where account_id = %s", (account,)).fetchone() is None:
                    raise TxError(f"등록되지 않은 계좌예요: {account}")
                market_hours.attach(conn, calendar)     # R-160: 날짜별 거래시간은 요청마다 새로
                result = run_tx(tx_id, TxContext(conn, calendar, fees, business_day(), account, master_dir,
                                                     dart_key, dart_dir, dart_download, books_cache, server), params)
        except (TxError, OpsError, CalendarNotLoadedError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except psycopg.Error as e:
            return JSONResponse({"error": f"DB 오류: {e.diag.message_primary or type(e).__name__}"},
                                status_code=500)
        return {"tx": tx_id, "account": account, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "meta": {k: to_json(v) for k, v in result.meta.items()},
                "datasets": {name: {"columns": list(ds.columns),
                                    "rows": [[to_json(v) for v in r] for r in ds.rows]}
                             for name, ds in result.datasets.items()}}

    @app.post("/api/action/{tx_id}")
    async def action(tx_id: str, request: Request):
        """A 처리 button. Refused unless the server was started to write and the request is this page's own."""
        if write_dsn is None:
            return JSONResponse({"error": "조회 전용으로 열려 있어요. 처리하려면 ui --write 로 다시 열어 주세요."},
                                status_code=403)
        sent = request.headers.get("x-stpui-token", "")
        if not same_origin(request) or not secrets.compare_digest(sent.encode(), token.encode()):
            return JSONResponse({"error": "이 화면에서 보낸 요청이 아니에요. 화면을 새로 고친 뒤 다시 해 주세요."},
                                status_code=403)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse({"error": "JSON 요청만 받아요"}, status_code=415)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("params", {}), dict):
            return JSONResponse({"error": "요청 형식이 올바르지 않아요"}, status_code=400)
        account = body.get("account") or DEFAULT_ACCOUNT
        if not isinstance(account, str) or not ACCOUNT_ID_RE.match(account):
            return JSONResponse({"error": "계좌 ID 형식이 올바르지 않아요"}, status_code=400)
        started = time.perf_counter()
        known = ACTIONS.get(tx_id)
        uid = user_of(request)
        try:
            # R-86: the audit rows of this request say it came from a screen, and through which 처리 transaction.
            # One that is refused or fails changes nothing else, so its row is written here, after the rollback.
            with connect(write_dsn, autocommit=True) as conn, audit.acting_as("UI", uid, tx=tx_id), audit.refusals(
                    conn, lambda: known.named(body.get("params", {})) if known else None,
                    refused=(ActionError, TxError, OpsError), failed=(CalendarNotLoadedError, psycopg.Error)):
                # 화면 권한 (R-155): 그 버튼이 있는 화면에 조회·처리 권한이 있어야 해요. 거부도 감사 로그에 남아요
                denied = tx_allowed(sr.access_of(conn, uid, business_day()), tx_id, write=True)
                if denied:
                    raise ActionError(denied)
                if known is None or known.writer:
                    acquire_writer(conn)      # one writer at a time: waits its turn behind run, daily, ...
                require_current_schema(conn)  # like every CLI command: never write a ledger of another shape
                market_hours.attach(conn, calendar)     # R-160: 주문일·일 마감 시각이 그날 거래시간을 봐요
                with conn.transaction():      # all of it or none of it
                    message = run_action(tx_id, ActionContext(conn, calendar, fees, business_day(), account,
                                                              master_dir, broker, now),
                                         body.get("params", {}))
        except (ActionError, TxError, OpsError, CalendarNotLoadedError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except psycopg.Error as e:
            return JSONResponse({"error": f"DB 오류: {e.diag.message_primary or type(e).__name__}"},
                                status_code=500)
        return {"tx": tx_id, "message": message, "ask": list(getattr(message, "ask", ())),
                "data": getattr(message, "data", None),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

    @app.get("/api/live")
    async def live(request: Request):
        conn = connect_read_only(dsn, connect)
        cursor = notices.head_cursor(conn)      # this page hears what happens from now on

        def news():
            nonlocal cursor
            found, cursor = notices.since(conn, cursor)
            return found

        async def stream():
            try:
                async for chunk in live_events(lambda: read_head(conn), disconnected=request.is_disconnected,
                                               notices=news):
                    yield chunk
            finally:
                conn.close()
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    @app.get("/api/notices")
    def notice_list(limit: int = 60):
        """알림 내역: the latest notices, rebuilt from the records (nothing is stored for them)."""
        with connect_read_only(dsn, connect) as conn:
            return {"notices": notices.recent(conn, max(1, min(limit, 200)))}

    return app


def sample_today(dsn: str, connect=psycopg.connect):
    """The sample DB lives in the past: 'today' is its last booked business day."""
    def day() -> dt.date:
        with connect_read_only(dsn, connect) as conn:
            row = conn.execute("select max((payload->>'date')::date) from ledger_events"
                               " where event_type = 'NavEvent'").fetchone()
        return row[0] or dt.date.today()
    return day
