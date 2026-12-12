"""STP-UI server: screens, the transaction API and generated screen specs.

Every screen reads on a session opened with `default_transaction_read_only=on`.
Nothing is written unless the server was started for it (`write_dsn`), and then
only by a 처리 button: one named 처리 transaction (ui/actions.py) that calls the
same command function as the CLI, on its own short connection that takes the
single-writer lock. Such a request must come from a page this server sent (a
token made at start, same origin, JSON), so no other web page can press a button.
The server answers only on 127.0.0.1/localhost (Host header check against DNS
rebinding) and never shows keys or account numbers.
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
from urllib.parse import urlsplit
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..calendar import BusinessCalendar, CalendarNotLoadedError
from ..fees import FeeSchedule
from ..ops import OpsError, acquire_writer, require_current_schema
from ..accounts import ACCOUNT_ID_RE
from ..store import DEFAULT_ACCOUNT, erd
from .. import audit, institutions
from .. import screen_rights as sr
from . import notices
from .actions import ACTIONS, ActionContext, ActionError, run_action
from .definitions import (DefinitionError, jump_targets, load_lookups, load_menu, load_screens,
                          cell_link_problems, lookup_problems, menu_path, menu_problems, menu_tree, parent_id, resolve,
                          tx_screens, validate)
from .spec import screen_markdown
from .transactions import TxContext, TxError, run_tx

READ_ONLY = "-c default_transaction_read_only=on"
# 실전 테두리: what the screens are looking at. sample: the practice DB · paper: 모의투자 · live: 실전.
# A live page says so before any script runs: the frame is drawn from an attribute the server writes.
ENVS = {"sample": "샘플", "paper": "모의", "live": "실전"}
LOCAL_HOSTS = ["127.0.0.1", "localhost"]
USER_COOKIE = "stpui_user"   # 연습용 사용자 바꾸기 (샘플 DB에서만, R-133): 이 화면 서버가 읽는 사용자 ID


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
                         || ':' || (select count(*) from ai_job_reviews)"""
# ai: AI 작업이 맡겨지고·집히고·끝나고·검토되면 움직여요 (작업자는 화면과 따로 돌아서, 답이 오면 STP-9100이 저절로 다시 읽어요)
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


def _page(title: str, body: str, head: str = "", env: str = "paper") -> HTMLResponse:
    if env == "live":
        title = f"[실전] {title}"       # the browser tab says it too
    return HTMLResponse(f"""<!doctype html>
<html lang="ko" data-look="calm"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><link rel="stylesheet" href="/static/stpui.css"><link rel="stylesheet" href="/static/stpui-calm.css">
<script src="/static/stpui-look.js"></script>{head}</head>
<body data-env="{env}">{body}</body></html>""")


def same_origin(request: Request) -> bool:
    """A browser names the page a POST came from; it has to be this server's own page."""
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
        return False
    return request.headers.get("sec-fetch-site", "same-origin") == "same-origin"


def create_app(dsn: str, *, calendar: BusinessCalendar, fees: FeeSchedule, today=None,
               connect=psycopg.connect, allowed_hosts=LOCAL_HOSTS, label: str = "",
               write_dsn: str | None = None, env: str = "paper", logo_dir=None, master_dir=None,
               dart_key: str = "", dart_dir=None, dart_download=None, user: str | None = None) -> FastAPI:
    """`today`: a date, or a callable giving one (the sample DB passes its last business day).
    `write_dsn`: where 처리 buttons write. Without it the server is read only and the buttons are off.
    `env`: sample, paper or live (ENVS). Every page of a live server wears the 실전 frame.
    `logo_dir`: the PC's folder of institution logos (`inst logo`); without it every name keeps its letter badge.
    `master_dir`: where `master fetch` keeps the market master (R-115: symbols the books do not know yet).
    `dart_key`, `dart_dir`: STP-7200 asks DART with this key (R-118). Without it that screen says why and the rest works.
    `user`: 화면의 사용자 (R-133). 없으면 이 화면 서버를 띄운 PC 로그인 이름. 샘플 DB에서는 화면 위에서 등록된 다른 사용자로
    바꿔 볼 수 있어요(연습용, 쿠키). 처리 버튼과 감사 로그는 그 사람으로 기록되고, 화면 권한도 그 사람 것으로 봐요."""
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
    owners = tx_screens(screens, lookups)            # 화면 권한 (R-133): 트랜잭션마다 그것을 쓰는 화면
    switchable = env == "sample"                     # 연습용 사용자 바꾸기는 샘플 DB에서만
    business_day = today if callable(today) else (lambda: today or dt.date.today())
    from ..ops import BooksCache
    books_cache = BooksCache()   # 조회는 계좌의 이벤트가 그대로인 동안 원장을 다시 계산하지 않아요 (처리 버튼은 매번 다시 읽어요)

    app = FastAPI(title="STP-UI", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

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
        """이 요청의 사용자: 샘플 DB에서 바꿔 본 사용자(등록된 사람만), 아니면 서버를 띄운 사람."""
        if switchable and request is not None:
            picked = request.cookies.get(USER_COOKIE, "")
            if picked and len(picked) <= 64 and not any(ch.isspace() for ch in picked):
                return picked
        return user or audit.os_user()

    def access(uid: str) -> sr.Access:
        with connect_read_only(dsn, connect) as conn:
            return sr.access_of(conn, uid, business_day())

    def who(uid: str, acc: sr.Access) -> dict:
        """화면 사용자 (R-99, R-133): 결재와 처리 버튼은 이 사람으로 기록돼요. 샘플 DB면 바꿔 볼 수 있는 사용자 목록도."""
        p = acc.profile
        out = {"id": uid, "name": p.name if p else None, "dept": p.dept if p else None,
               "status": sr.USER_STATUSES[p.status] if p else None, "roles": [f"{r} {n}" for r, n in acc.roles],
               "admin": acc.admin, "enforced": acc.enforced, "blocked": acc.blocked, "switchable": switchable}
        if switchable:
            with connect_read_only(dsn, connect) as conn:
                out["users"] = [{"id": u.user_id, "name": u.name, "dept": u.dept}
                                for u in sr.users(conn, business_day()) if u.active]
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
        # 화면 권한 (R-133): 볼 수 없는 화면은 메뉴·바로 가기에 없어요. 조회 권한만 있으면 처리 버튼이 까닭과 함께 잠겨요
        seen = [m for m in menu if acc.can_read(m["id"])]
        jumps = [{**j, "into": [t for t in j["into"] if acc.can_read(t["id"])]} for j in jump]
        data = {"menu": seen, "jump": [j for j in jumps if j["into"]], "today": day.isoformat(), "db": db_name,
                "label": label,
                "order_day": approval.order_day(calendar, dt.datetime.combine(day, dt.datetime.now().time())).isoformat(),
                "accounts": accounts(uid), "default_account": DEFAULT_ACCOUNT, "codes": code_names(),
                "user": who(uid, acc), "logos": logos(),
                "tree": visible_tree(acc), "path": menu_path(classes, screen_id) if screen_id else [],   # 화면 분류
                "writable": can_write, "token": token if write_dsn else "",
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
        return shell("STP-UI", None, request)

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

    @app.post("/api/user")
    async def switch_user(request: Request):
        """연습용 사용자 바꾸기 (R-133): 샘플 DB에서만, 등록된 사용 중 사용자로. 로그인이 아니라 권한을 시험해 보는 장치예요."""
        if not switchable:
            return JSONResponse({"error": "사용자 바꾸기는 샘플 DB(ui --sample)에서만 돼요"}, status_code=403)
        sent = request.headers.get("x-stpui-token", "")
        if not same_origin(request) or not write_dsn or not secrets.compare_digest(sent.encode(), token.encode()):
            return JSONResponse({"error": "이 화면에서 보낸 요청이 아니에요. 화면을 새로 고친 뒤 다시 해 주세요."},
                                status_code=403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        uid = body.get("user") if isinstance(body, dict) else None
        if not isinstance(uid, str) or not uid:
            return JSONResponse({"error": "사용자 ID가 필요해요"}, status_code=400)
        with connect_read_only(dsn, connect) as conn:
            p = sr.profile(conn, uid, business_day())
        if p is None or not p.active:
            return JSONResponse({"error": f"사용 중인 등록 사용자가 아니에요: {uid}"}, status_code=400)
        resp = JSONResponse({"user": uid, "name": p.name})
        resp.set_cookie(USER_COOKIE, uid, httponly=True, samesite="strict", path="/")
        return resp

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
                result = run_tx(tx_id, TxContext(conn, calendar, fees, business_day(), account, master_dir,
                                                     dart_key, dart_dir, dart_download, books_cache), params)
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
                # 화면 권한 (R-133): 그 버튼이 있는 화면에 조회·처리 권한이 있어야 해요. 거부도 감사 로그에 남아요
                denied = tx_allowed(sr.access_of(conn, uid, business_day()), tx_id, write=True)
                if denied:
                    raise ActionError(denied)
                if known is None or known.writer:
                    acquire_writer(conn)      # one writer at a time: waits its turn behind run, daily, ...
                require_current_schema(conn)  # like every CLI command: never write a ledger of another shape
                with conn.transaction():      # all of it or none of it
                    message = run_action(tx_id, ActionContext(conn, calendar, fees, business_day(), account,
                                                              master_dir),
                                         body.get("params", {}))
        except (ActionError, TxError, OpsError, CalendarNotLoadedError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except psycopg.Error as e:
            return JSONResponse({"error": f"DB 오류: {e.diag.message_primary or type(e).__name__}"},
                                status_code=500)
        return {"tx": tx_id, "message": message, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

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
