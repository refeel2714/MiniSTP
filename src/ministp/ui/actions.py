"""처리 트랜잭션: the few things a button on a screen may change, by id.

A button never writes by itself. It names one of these, and each one calls the
same command function the CLI calls, so a screen and the console can never
disagree about a rule. The server runs it on a short read-write connection that
holds the single-writer lock for the length of the call (so it waits its turn
behind `run`), inside one DB transaction. Every other screen request stays on
the read-only session.

IDs follow the read transactions: `STP<screen>U<nn>` (R = 조회, U = 처리).
"""
import datetime as dt
from dataclasses import dataclass

import psycopg

from .. import accounts, approval, codes, institutions, limits, terms
from ..calendar import BusinessCalendar
from ..fees import FeeSchedule
from ..ops import OpsError, load_books, resolve_break
from ..queries import CHART_GROUP
from ..recon import Cause, Status
from ..store import DEFAULT_ACCOUNT
from .transactions import COERCE, order_date_lock, parse_lines, picked_keys, priced_lines


class ActionError(ValueError):
    pass


@dataclass
class ActionContext:
    conn: psycopg.Connection      # read-write, holding the writer lock
    calendar: BusinessCalendar
    fees: FeeSchedule
    today: dt.date
    account_id: str = DEFAULT_ACCOUNT   # the account the screen is looking at (계좌 선택)
    master_dir: object = None           # R-115: 종목 마스터 폴더. 원장에 없는 종목을 주문하면 여기서 읽어 등록해요
    # v1.110 화면의 '일 마감 실행': (Books) -> 그 계좌의 증권사. 화면을 `ui --write --broker`로 열었을 때만 있어요(샘플 DB는
    # 장부를 비추는 연습용 증권사). 없으면 그 버튼은 까닭을 말하고 아무것도 쓰지 않아요.
    broker: object = None
    now: object = None                  # () -> 지금 시각. 일 마감의 15:40·미래 날짜 규칙이 봐요


@dataclass(frozen=True)
class Action:
    tx_id: str
    title: str
    params: dict[str, str]        # name -> date | text | int | bool
    run: object                   # (ActionContext, params) -> the sentence shown when it is done
    optional: tuple[str, ...] = ()  # parameters that may be left empty; the rest are required
    audit: str = ""               # the action code of its audit row (audit.ACTIONS)
    target: tuple[str, ...] = ()  # the parameters that name what it acts on, joined with a dot
    account: str | None = None    # the parameter that is an account id, when the action is about one account
    # 원장에 쓰는 처리는 단일 작성자 잠금을 잡고 `run` 뒤에서 차례를 기다려요. 결재는 원장에 쓰지 않고 계좌별 DB 잠금으로
    # 차례를 지켜서, 장중 `run`이 떠 있어도 바로 돼요 (CLI의 request·user·right 명령과 같아요).
    writer: bool = True

    def named(self, raw: dict):
        """This request as the audit log names it, from what the screen sent: (action, account, target, detail).
        For the row of a request that was refused; one that goes through is recorded by the command function."""
        said = {k: ("(가림)" if self.params[k] == "secret" else str(v)[:200])   # 비밀번호는 감사 로그에 남기지 않아요
                for k, v in raw.items() if k in self.params and v not in (None, "")}
        target = ".".join(said[k] for k in self.target if k in said) or None
        return self.audit, said.get(self.account) if self.account else None, target, said

    def required(self, name: str) -> bool:
        return name not in self.optional


class Reply(str):
    """처리 결과 문장에, 바로 실행 버튼(direct)이 사람에게 더 물을 칸(`ask`)을 붙인 것. 화면은 그 칸이 있는 창을 띄워요.
    `data`는 화면이 이어서 쓸 값이에요(간편 AI: 맡긴 작업의 LLM 요청번호)."""
    ask: tuple[str, ...] = ()
    data: dict | None = None

    @classmethod
    def asking(cls, text: str, *fields: str) -> "Reply":
        r = cls(text)
        r.ask = fields
        return r


def _daily(c: ActionContext, p) -> str:
    """v1.110 STP-2400 '일 마감 실행': 명령 창의 `daily --date 영업일 [--close 종목=종가]`와 같은 규칙, 같은 함수예요."""
    from .. import closeboard as cb
    from .. import queries as q
    from ..broker.kis import KisError
    from ..ops import daily_close, daily_refusal, days_text, missed_days, parse_closes
    day = p["day"]
    now = c.now() if c.now else dt.datetime.now()
    refusal = daily_refusal(c.calendar, day, now)
    if refusal:
        raise ActionError(refusal)
    if not p.get("skip_missed"):        # R-161: 앞에 빠진 날이 있으면 이 날을 마감하기 전에 사람이 정해요
        missed = missed_days(load_books(c.conn, c.calendar, c.fees, c.account_id), day)
        if missed:
            return Reply.asking(f"{day} 앞에 일 마감을 하지 않은 영업일이 {len(missed)}일 있어요: {days_text(missed)}. "
                                f"이대로 마감하면 장부가 {day}까지 닫혀 그 날들은 다시 채울 수 없어요. 먼저 채우려면 목록에서 "
                                f"{missed[0]}부터 날짜 순서대로 일 마감을 실행하고, 채우지 않고 넘어가려면 '앞의 빠진 날 건너뛰기'를 "
                                "고르고 다시 실행해 주세요. 아무것도 기록하지 않았어요.", "skip_missed")
    if c.broker is None:
        raise ActionError("이 화면은 증권사 연결 없이 열려 있어요. 일 마감은 증권사 체결·잔고를 받아야 해서, 화면을 "
                          "`ui --write --broker`로 다시 열거나 명령 창에서 "
                          f"`daily --date {day}`" + (f" --account {c.account_id}" if c.account_id != DEFAULT_ACCOUNT
                                                     else "") + "를 실행해 주세요. 아무것도 기록하지 않았어요.")
    # 빈칸으로 나눠요. 쉼표는 천 단위(12,345)일 수 있어서 한 덩이에 '='가 둘 이상일 때만 나눠요 (069500=80540,005930=71000)
    closes = parse_closes(x for part in (p.get("closes") or "").split()
                          for x in (part.split(",") if part.count("=") > 1 else [part]) if x)
    books = load_books(c.conn, c.calendar, c.fees, c.account_id)
    try:
        report = daily_close(books, c.broker(books, day), day, now=now, closes=closes)
    except KisError as e:
        raise ActionError(f"증권사 조회가 실패했어요: {e}. 잠시 뒤 다시 눌러 주세요. 이번 실행은 아무것도 남기지 않았어요.") from e
    breaks = sum(r.status is not Status.MATCH for r in report.results)
    said = [f"{day} 일 마감: 결제 {len(report.settled)}건, 새 체결 {len(report.booked)}건"]
    if report.nav:
        said.append(f"순자산 {report.nav.net_assets:,}원, 기준가 {report.nav.nav_per_1000}")
    said.append(f"대사 {len(report.results)}건 중 불일치 {breaks}건" if breaks else f"대사 {len(report.results)}건 모두 일치")
    said.append(f"장부를 {day}까지 마감했어요" if report.closed else "")
    said += report.notes
    try:      # 명령 창과 같이 마감 점검 이력(R-105)을 남겨요. 남기지 못해도 일 마감은 그대로예요
        cb.record(c.conn, c.account_id, day, q.close_day_steps(c.conn, c.calendar, c.fees, c.today, day,
                                                               c.account_id), "daily")
    except KeyError:
        pass
    text = ". ".join(x.rstrip(".") for x in said if x) + "."
    bonds = set(books.ledger.bond_positions())
    stocks = [s for s in report.needs_closes if s not in bonds]
    if stocks:   # 그날 종가를 증권사에서 받지 못한 종목: 그 종목만 넣으면 돼요 (나머지는 이미 했어요)
        return Reply.asking(f"{', '.join(stocks)}의 {day} 종가를 증권사에서 받지 못해 기준가와 마감을 하지 않았어요. "
                            f"그 종목의 그날 종가를 넣고 다시 실행해 주세요 (예: {stocks[0]}=80540).", "closes")
    if report.needs_closes:   # R-151: 채권은 종가 칸이 아니라 평가가격 원장의 그날 채택 가격으로만 평가해요
        return (text.rstrip(".") + f". 화면에서는 평가가격(STP-2310)에서 {day} 가격을 넣거나 판정하거나 "
                "전일 가격을 이월한 뒤 다시 눌러 주세요.")
    return text


def _close(c: ActionContext, p) -> str:
    """v1.110 STP-2400 '장부 마감': 명령 창의 `close --date 영업일`. 불일치를 모두 판단한 날을 닫아요(증권사는 안 불러요)."""
    from .. import closeboard as cb
    from .. import queries as q
    from ..ops import close_books
    day = p["day"]
    now = c.now() if c.now else dt.datetime.now()
    if day > now.date():
        raise ActionError(f"{day}은 아직 오지 않은 날짜예요. 아무것도 기록하지 않았어요.")
    nav = close_books(load_books(c.conn, c.calendar, c.fees, c.account_id), day)
    try:
        cb.record(c.conn, c.account_id, day, q.close_day_steps(c.conn, c.calendar, c.fees, c.today, day,
                                                               c.account_id), "close")
    except KeyError:
        pass
    return (f"{day} 장부 마감: 순자산 {nav.net_assets:,}원, 기준가 {nav.nav_per_1000}. "
            "이 날짜까지는 더 기록되지 않아요.")


def _resolve(c: ActionContext, p) -> str:
    try:
        cause = Cause(p["cause"])
    except ValueError:
        raise ActionError(f"없는 원인 코드예요: {p['cause']}") from None
    rid = resolve_break(c.conn, p["result_id"], cause, p["note"])
    return f"불일치 {p['result_id']}번에 판단을 기록했어요 (새 행 {rid}). 원래 행은 그대로예요."


# ---------- 계좌 관리 (STP-4400), 법인 (STP-1400): the `company` and `account` commands ----------

def _account_add(c: ActionContext, p) -> str:
    a = accounts.add_account(c.conn, None, p["company_id"], p["alias"],
                             credential_ref=p["credential_ref"], opened_on=c.today)
    return (f"계좌를 등록했어요: {a.account_id} {a.alias} (법인 {a.company_id}, 모의투자, 개설일 {a.opened_on}). "
            f"키는 이 PC의 환경변수 {a.env_prefix}_*에서 읽어요.")


def _account_status(c: ActionContext, p) -> str:
    a = accounts.set_status(c.conn, p["account_id"], p["status"], p.get("effective_from") or c.today, p["reason"])
    return f"계좌 상태를 바꿨어요: {a.account_id} → {a.status} ({a.status_from}부터). 이전 상태는 이력에 남아 있어요."


YN = {"Y": True, "N": False}


def _account_allocation(c: ActionContext, p) -> str:
    from .. import allocation
    on = YN.get((p["uses_books"] or "").upper())
    if on is None:
        raise ActionError("배분 여부는 Y나 N이에요.")
    books = load_books(c.conn, c.calendar, c.fees, p["account_id"])
    allocation.set_uses_books(c.conn, p["account_id"], on, p["reason"], ledger=books.ledger)
    return (f"계좌 {p['account_id']}의 배분 여부를 {'Y' if on else 'N'}로 바꿨어요. "
            + ("장부는 장부 관리(STP-4410)에서 더하고, 주문은 장부 배분 주문(STP-1230)으로 해요." if on else
               "주문은 주식 주문(STP-1210)으로 하고, 매수는 기본 장부 몫이에요."))


def _company_add(c: ActionContext, p) -> str:
    company_id = accounts.add_company(c.conn, None, p["alias"], erp_code=p.get("erp_code") or None,
                                      effective_from=c.today)
    code = f" (ERP 회사코드 {p['erp_code']}, {c.today}부터)" if p.get("erp_code") else ""
    return f"법인을 등록했어요: {company_id} {p['alias']}{code}. 법인 ID는 순번으로 정했어요."


def _book_add(c: ActionContext, p) -> str:
    from .. import allocation
    b = allocation.add_book(c.conn, c.account_id, p["purpose"], p["name"], opened_on=c.today,
                            fund_source=p.get("fund_source") or allocation.DEFAULT_SOURCE)
    return (f"장부를 만들었어요: {b.book_id} {b.name} ({b.purpose}, 자금 출처 {b.fund_source}). "
            "보유 목적은 바꾸지 못해요. 주문 작성(STP-1210)의 장부 배분 칸에 이 장부 ID를 적어요.")


def _book_guide(c: ActionContext, p) -> str:
    from .. import allocation
    b = allocation.get_book(c.conn, p["book_id"])
    if b.account_id != c.account_id:
        raise allocation.AllocationError(f"계좌 {c.account_id}의 장부가 아니에요: {p['book_id']}")
    since = p.get("effective_from") or c.today
    allocation.assign_book_guide(c.conn, p["book_id"], p.get("guide_id"), since, p["reason"], c.today)
    gid, _ = allocation.book_guide_on(c.conn, p["book_id"], since)
    return (f"장부 {b.book_id} {b.name}의 지침을 {gid}로 매핑했어요 ({since}부터). 결재 요청 때 이 장부 몫의 투자 합계·하루 매수를 "
            "그 지침 한도로 검사해요. 이전 행은 이력에 그대로 있어요.")


def _ratio_add(c: ActionContext, p) -> str:
    from .. import allocation
    r = allocation.add_ratio(c.conn, c.account_id, p["name"], allocation.parse_ratio(p["books"]),
                             make_default=bool(p.get("make_default")))
    names = {b.book_id: b.name for b in allocation.books(c.conn, account_id=c.account_id)}
    return (f"배분 비율표를 만들었어요: {r.ratio_id} {r.name} ({r.text(names)})"
            + (". 계좌 기본이라 장부를 정하지 않은 매수 줄이 이 비율로 나뉘어요." if r.is_default
               else ". 계좌 기본으로 쓰려면 이 비율표를 고르고 기본으로를 눌러요."))


def _ratio_default(c: ActionContext, p) -> str:
    from .. import allocation
    r = allocation.set_default(c.conn, c.account_id, p["ratio_id"])
    return f"계좌 기본 비율표를 {r.ratio_id} {r.name}(으)로 정했어요. 이미 요청한 줄은 그대로예요."


def _ratio_no_default(c: ActionContext, p) -> str:
    from .. import allocation
    allocation.set_default(c.conn, c.account_id, None)
    return "계좌 기본 비율표를 없앴어요. 장부를 정하지 않은 매수 줄은 계좌 기본 장부 몫이에요."


def _ratio_stop(c: ActionContext, p) -> str:
    from .. import allocation
    r = allocation.stop_ratio(c.conn, c.account_id, p["ratio_id"])
    return f"비율표 {r.ratio_id} {r.name}을(를) 사용 중지했어요. 이미 나눈 요청 줄의 근거로는 남아요."


def _company_erp_code(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    accounts.set_erp_code(c.conn, p["company_id"], p["erp_code"], day, p["reason"])
    return f"법인 {p['company_id']}의 ERP 회사코드를 {p['erp_code']}로 정했어요 ({day}부터). 이전 코드는 이력에 남아 있어요."


def _company_profile(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    new = accounts.set_profile(c.conn, p["company_id"], day, p["reason"], legal_name=p.get("legal_name") or None,
                               biz_reg_no=p.get("biz_reg_no") or None, fiscal_end_month=p.get("fiscal_end_month"))
    return (f"법인 {p['company_id']}의 정보를 바꿨어요: {new.legal_name}, 결산 {new.fiscal_end_month}월 ({day}부터)."
            " 이전 정보는 이력에 남아 있어요.")


# ---------- 매핑 관리 (STP-4420, R-125): 법인 | 전체 계좌 | 매핑 계좌, 계좌 | 전체 장부 | 매핑 장부 ----------

def _moved(param: str, p, kind: str) -> list[str]:
    """화살표로 옮길 행: 체크한 행의 키 (쉼표로 이음)."""
    keys = picked_keys(p.get(param))
    if not keys:
        raise ActionError(f"옮길 {kind}를 체크하세요.")
    return keys


def _each(keys: list[str], do) -> list:
    """Every checked row in the one transaction of the request: one refused leaves all of them as they were."""
    done = []
    for k in keys:
        try:
            done.append(do(k))
        except (OpsError, ActionError) as e:
            said = str(e) if k in str(e) else f"{k}: {e}"      # 어느 행에서 막혔는지
            raise ActionError(said + (" 아무것도 바꾸지 않았어요." if len(keys) > 1 else "")) from None
    return done


def _accounts_map(c: ActionContext, p) -> str:
    """→ 전체 계좌에서 체크한 계좌를 고른 법인에 매핑 (R-125). 다른 법인에 있던 계좌는 그 법인의 장부가 빠져요."""
    from .. import allocation
    done = _each(_moved("map_accounts", p, "계좌"),
                 lambda a: accounts.set_company(c.conn, a, p["company_id"], today=c.today))
    company = done[0].company_id
    if len(done) == 1:
        d = allocation.default_book(c.conn, done[0].account_id)
        return (f"계좌 {done[0].account_id} {done[0].alias}를 법인 {company}에 매핑했어요"
                + (f" (기본 장부 {d.book_id})" if d else "") + ". 거래가 생기면 법인은 그대로예요.")
    return (f"계좌 {len(done)}개({', '.join(a.account_id for a in done)})를 법인 {company}에 매핑했어요."
            " 계좌마다 기본 장부도 매핑했고, 거래가 생기면 법인은 그대로예요.")


def _accounts_unmap(c: ActionContext, p) -> str:
    """← 매핑 계좌에서 체크한 계좌를 법인에서 빼요. 그 법인의 장부도 계좌에서 빠지고, 다시 매핑하기 전까지 주문을 받지 않아요."""
    def out(acct: str):
        a = accounts.get_account(c.conn, acct)
        if a.company_id != p["company_id"]:
            raise ActionError(f"계좌 {acct}는 법인 {p['company_id']}에 매핑돼 있지 않아요.")
        return accounts.set_company(c.conn, acct, None, today=c.today)
    done = _each(_moved("unmap_accounts", p, "계좌"), out)
    names = (f"계좌 {done[0].account_id} {done[0].alias}" if len(done) == 1
             else f"계좌 {len(done)}개({', '.join(a.account_id for a in done)})")
    return (f"{names}를 법인 {p['company_id']}에서 뺐어요. 그 법인의 장부도 계좌에서 빠졌고,"
            " 다른 법인에 매핑하기 전까지 주문을 받지 않아요.")


def _mapping_book_add(c: ActionContext, p) -> str:
    from .. import allocation
    a = accounts.get_account(c.conn, p["account_id"])
    if a.company_id is None:
        raise ActionError(f"계좌 {a.account_id}는 법인이 없어요. 법인·계좌 탭에서 먼저 법인에 매핑해요.")
    b = allocation.create_book(c.conn, a.company_id, p["purpose"], p["name"], opened_on=c.today,
                               fund_source=p.get("fund_source") or allocation.DEFAULT_SOURCE)
    return (f"법인 {a.company_id} 아래 장부를 만들었어요: {b.book_id} {b.name} ({b.purpose}). 아직 어느 계좌에도 매핑되지 않았어요."
            " 전체 장부에서 체크하고 → 로 계좌에 매핑해요.")


def _books_map(c: ActionContext, p) -> str:
    """→ 전체 장부에서 체크한 장부를 고른 계좌에 매핑 (같은 법인, 배분 여부 Y 계좌, 한 번에 계좌 하나)."""
    from .. import allocation
    done = _each(_moved("map_books", p, "장부"), lambda b: allocation.map_book(c.conn, p["account_id"], b))
    names = (f"장부 {done[0].book_id} {done[0].name}" if len(done) == 1
             else f"장부 {len(done)}개({', '.join(b.book_id for b in done)})")
    return f"{names}를 계좌 {p['account_id']}에 매핑했어요. 이 계좌 주문의 장부 배분에 쓸 수 있어요."


def _books_unmap(c: ActionContext, p) -> str:
    """← 매핑 장부에서 체크한 장부를 계좌에서 빼요. 장부는 법인 아래 그대로 있어요."""
    from .. import allocation
    done = _each(_moved("unmap_books", p, "장부"), lambda b: allocation.unmap_book(c.conn, p["account_id"], b))
    names = (f"장부 {done[0].book_id} {done[0].name}" if len(done) == 1
             else f"장부 {len(done)}개({', '.join(b.book_id for b in done)})")
    return f"{names}를 계좌 {p['account_id']}에서 뺐어요. 장부는 법인 {done[0].company_id} 아래 그대로 있어요."


# ---------- 기관 정보 (STP-4700), 기관 외부 적재 (STP-4701): the `inst` command ----------

def _inst_add(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    new = institutions.add(c.conn, p["inst_type"], p["inst_class"], p["name"], p["role"], day)
    return (f"기관을 등록했어요: {new} {p['name']} ({institutions.CLASSES[p['inst_class'].strip().upper()]}, "
            f"{institutions.ROLES[p['role'].strip().upper()]}, {day}부터).")


def _inst_industry(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    institutions.set_industry(c.conn, p["inst_id"], p["ksic_code"], p["industry_name"], day, p["reason"],
                              business_type=p.get("business_type"))
    return f"기관 {p['inst_id']} 업종: {p['ksic_code'].strip().upper()} {p['industry_name']} ({day}부터)."


def _inst_listing(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    if (p.get("state") or "on") == "off":
        institutions.set_listing(c.conn, p["inst_id"], None, None, day, p["reason"])
        return f"기관 {p['inst_id']}을 상장 폐지로 기록했어요 ({day}부터)."
    event = institutions.set_listing(c.conn, p["inst_id"], p.get("market"), p.get("stock_code"), day, p["reason"])
    return (f"기관 {p['inst_id']} {institutions.LISTING_EVENTS[event]}: {institutions.MARKETS[p['market'].strip().upper()]} "
            f"{p['stock_code'].strip().upper()} ({day}부터).")


def _inst_rename(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    institutions.set_name(c.conn, p["inst_id"], p["name"], day, p["reason"])
    return f"기관 {p['inst_id']}의 이름을 {p['name']}(으)로 바꿨어요 ({day}부터). 이전 이름은 이력에 남아 있어요."


def _inst_role(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    on = str(p["state"]).strip().lower() in ("on", "켬", "true", "1")
    institutions.set_role(c.conn, p["inst_id"], p["role"], on, day, p["reason"])
    return f"기관 {p['inst_id']}의 {institutions.ROLES[p['role'].strip().upper()]} 역할을 {'켰어요' if on else '껐어요'} ({day}부터)."


def _inst_id(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    institutions.add_id(c.conn, p["inst_id"], p["scheme"], p["value"], day, p["reason"])
    return f"기관 {p['inst_id']}에 {institutions.SCHEMES[p['scheme'].strip().upper()][0]}을 넣었어요 ({day}부터)."


def _inst_issuer(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    institutions.link_issuer(c.conn, p["symbol"], p["inst_id"], day, p["reason"])
    return f"{p['symbol']}을 기관 {p['inst_id']}에 연결했어요 ({day}부터)."


def _inst_apply(c: ActionContext, p) -> str:
    done = institutions.apply(c.conn, p["load_id"], c.today)
    return (f"적재 {p['load_id']}번을 넣었어요: 신규 기관 {done['new']}, 변경 {done['change']} ({c.today}부터)."
            " 못 맞춘 줄은 기관 정보(STP-4700)에서 연결해요.")


def _inst_discard(c: ActionContext, p) -> str:
    institutions.discard(c.conn, p["load_id"], p["reason"])
    return f"적재 {p['load_id']}번을 버렸어요. 바뀐 것은 없어요."


# ---------- 투자 지침 (STP-5300): the `guide` command ----------

def _guide_add(c: ActionContext, p) -> str:
    guide_id = limits.add_guide(c.conn, None, p["name"], c.today, p.get("description"))
    return (f"지침 {guide_id} {p['name']}을 만들었어요. 한도는 오늘 한도의 '수정'으로 종류마다 넣고,"
            " 계좌는 계좌별 지침의 '수정'으로 이 지침에 붙여요.")


def _guide_limit(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    row = limits.set_limit(c.conn, p["guide_id"], p["kind"], p.get("limit_value"), day, p["reason"], c.today)
    n = len(limits.accounts_of(c.conn, p["guide_id"], max(day, c.today)))
    gap = f" 위반 기준까지 {limits.fmt_gap(row.measure, row.gap)} 남아요." if row.gap is not None else ""
    return (f"{p['guide_id']}의 {row.name} 한도를 {limits.fmt(row.measure, row.value)}로 정했어요 ({day}부터,"
            f" 매핑된 계좌 {n}개에 걸려요).{gap} 이전 한도는 이력에 남아 있어요.")


def _kind_add(c: ActionContext, p) -> str:
    k = limits.add_kind(c.conn, terms.code_for(c.conn, p["name"], "limit_kind"), p["name"], p["measure"], c.today, p.get("breach_value"),
                        p.get("breach_basis"), p.get("description"), p.get("sort_order"))
    breach = f", 위반 기준 {limits.fmt(k.measure, k.breach)}" if k.breach is not None else ""
    return (f"한도 종류 {k.code} {k.name}을 만들었어요 (계산 방식 {k.measure}{breach})."
            " 지침마다 오늘 한도의 '수정'으로 값을 넣어요.")


def _kind_set(c: ActionContext, p) -> str:
    if p.get("in_use") not in (None, "", *IN_USE):
        raise ActionError(f"사용 여부는 {' 또는 '.join(IN_USE)}예요.")
    k = limits.set_kind(c.conn, p["kind_code"], c.today, name=p.get("name") or None,
                        breach=p.get("breach_value"), breach_basis=p.get("breach_basis") or "",
                        in_use=IN_USE[p["in_use"]] if p.get("in_use") else None, sort_order=p.get("sort_order"),
                        description=p.get("description") or "")
    off = "" if k.in_use else " 사용 안 함이라 지침에 넣은 값도 검증에서 빠져요."
    return f"한도 종류 {k.code} {k.name}을 바꿨어요. 바꾸기 전 값은 감사 로그에 남아요.{off}"


def _guide_assign(c: ActionContext, p) -> str:
    day = p.get("effective_from") or c.today
    limits.assign(c.conn, p["account_id"], p.get("guide_id"), day, p["reason"], c.today)
    gid = limits.assigned_on(c.conn, p["account_id"], max(day, c.today))[0]
    what = f"{gid} 지침 없음" if gid == limits.NONE_GUIDE else f"지침 {gid}"
    return f"{p['account_id']}를 {day}부터 {what}으로 매핑했어요. 이전 매핑은 이력에 남아 있어요."


# ---------- 코드 관리 (STP-4600): the `code` command ----------

def _common(group_id: str) -> str:
    if group_id == CHART_GROUP:
        raise OpsError("계정과목은 원장 분개가 직접 참조하는 전용 테이블이라 화면에서 바꾸지 않아요.")
    return group_id


def _group_add(c: ActionContext, p) -> str:
    group_id = terms.code_for(c.conn, p["name"], "group")
    codes.add_group(c.conn, group_id, p["name"], p.get("description", ""))
    return (f"코드 그룹을 만들었어요: {group_id} {p['name']}. 이 그룹은 아직 어느 화면·계산에도 이어져 있지 않아요."
            " 코드를 더해 목록을 정한 뒤, 쓸 곳(저장할 컬럼, 고를 화면, 값마다 다른 처리)은 개발로 이어요.")


def _code_add(c: ActionContext, p) -> str:
    group_id = _common(p["group_id"])
    if group_id == terms.TERM_GROUP:
        raise ActionError("용어 사전의 단어는 용어 사전(STP-4610)에서 더해요. 한글 단어와 영문 약어를 따로 넣어요.")
    codes.require_open(c.conn, group_id)
    code = terms.code_for(c.conn, p["name"], "code", group_id)
    codes.add_code(c.conn, group_id, code, p["name"], p.get("description", ""))
    return f"코드를 추가했어요: {group_id} {code} {p['name']}. {codes.effect(c.conn, group_id)}"


def _code_rename(c: ActionContext, p) -> str:
    old = codes.rename(c.conn, _common(p["group_id"]), p["code"], p["name"], p.get("description"))
    return f"코드명을 바꿨어요: {p['group_id']} {p['code']} '{old}' → '{p['name']}'. 코드와 저장된 값은 그대로예요."


IN_USE = {"사용": True, "사용 안 함": False}


def _code_use(c: ActionContext, p) -> str:
    if p["in_use"] not in IN_USE:
        raise ActionError(f"사용 여부는 {', '.join(IN_USE)} 중 하나예요.")
    codes.set_in_use(c.conn, _common(p["group_id"]), p["code"], IN_USE[p["in_use"]])
    return f"사용 여부를 바꿨어요: {p['group_id']} {p['code']} → {p['in_use']}. 코드는 지우지 않아요."


# ---------- 용어 사전 (STP-4610): 영어 코드를 만드는 단어 ----------

def _word_set(c: ActionContext, p) -> str:
    return terms.set_word(c.conn, p["word"], p["abbr"], p.get("english") or "")


def _word_use(c: ActionContext, p) -> str:
    if p["in_use"] not in IN_USE:
        raise ActionError(f"사용 여부는 {', '.join(IN_USE)} 중 하나예요.")
    return terms.set_word_in_use(c.conn, p["word"], IN_USE[p["in_use"]])


# ---------- 주문 결재 (STP-1210, STP-5100, STP-5200): the `request`, `user` and `right` commands ----------
# 누가 하는지는 감사 로그와 같은 값(화면 서버를 띄운 PC 로그인 이름)이에요. 권한은 버튼이 잠겨 있어도 여기서 다시 봐요.

def _books(c: ActionContext):
    """주문 쪽 처리는 종목 마스터를 함께 읽어요(R-115): 종목 찾기에서 고른 원장 밖 종목을 결재 요청하면 그때 등록해요."""
    from ..master import MasterError, listing_for
    try:
        listing = listing_for(c.conn, c.master_dir, c.today)
    except (MasterError, OSError, ValueError):
        listing = None
    return load_books(c.conn, c.calendar, c.fees, c.account_id, listing=listing)


def _fill_assign(c: ActionContext, p) -> str:
    from .. import allocation
    done = allocation.assign_execution(c.conn, _books(c).ledger, c.account_id, p["exec_id"], p["reason"], c.today)
    return ("규칙대로 장부를 확정했어요: " + ", ".join(f"{b} {q:,}주" for b, q in done.items())
            + ". 확정은 바꾸지 못하고, 확정한 사람과 사유가 체결 배분에 남아요.")


def _fix_request(c: ActionContext, p) -> str:
    from .. import allocation
    f = allocation.request_fix(c.conn, _books(c).ledger, c.account_id, p["exec_id"], p["from_book"], p["to_book"],
                               p["qty"], p["reason"], c.today)
    return (f"배분 정정 {f.label}을 요청했어요: {f.from_book} → {f.to_book} {f.qty:,}주. 요청한 사람이 아닌 승인 권한자가 "
            "승인해야 장부에 반영되고, 결정 전에는 그날 마감이 막혀요.")


def _fix_decide(approve: bool):
    def run(c: ActionContext, p) -> str:
        from .. import allocation
        f = allocation.decide_fix(c.conn, _books(c).ledger, c.account_id, p["fix_date"], p["fix_no"], approve,
                                  p.get("reason"), c.today)
        if approve:
            return f"배분 정정 {f.label}을 승인했어요. {f.from_book} → {f.to_book} {f.qty:,}주가 장부별 원장에 반영됐어요."
        return f"배분 정정 {f.label}을 반려했어요. 장부는 그대로예요."
    return run


def _book_move_request(c: ActionContext, p) -> str:
    from .. import cash
    r = cash.request_book_move(_books(c), c.today, p["from_book"], p["to_book"], p["amount"], p["memo"], c.today)
    return (f"장부 간 대체 {r.label}을 요청했어요: {r.from_book} → {r.to_book} {r.amount:,}원. 요청한 사람이 아닌 승인 "
            "권한자가 승인해야 장부에 반영되고, 결정 전에는 오늘 마감이 막혀요.")


def _book_move_decide(approve: bool):
    def run(c: ActionContext, p) -> str:
        from .. import cash
        r = cash.decide_book_move(_books(c), p["move_date"], p["move_no"], approve, p.get("reason"), c.today)
        if approve:
            return (f"장부 간 대체 {r.label}을 승인했어요. {r.from_book} → {r.to_book} {r.amount:,}원이 원장에 "
                    f"BM-{r.move_id}로 기록됐어요. 계좌 예수금·기준가는 그대로예요.")
        return f"장부 간 대체 {r.label}을 반려했어요. 장부는 그대로예요."
    return run


def _picked_lines(c: ActionContext, p) -> tuple[list, bool]:
    from .transactions import TxError
    try:
        drafts = {d.key: d for d in priced_lines(_books(c), approval.account_state(_books(c), c.today), parse_lines(p["lines"]))}
    except TxError as e:
        raise ActionError(str(e)) from None
    keys = picked_keys(p["picked"])
    missing = [k for k in keys if k not in drafts]
    if missing:
        raise ActionError(f"화면에 없는 줄이에요: {', '.join(missing)}. 화면을 새로 고친 뒤 다시 해 주세요")
    chosen = [drafts[k] for k in keys]
    if not chosen:
        raise ActionError("결재 요청할 줄을 체크하세요")
    groups = {d.group for d in chosen}
    if len(groups) > 1:
        raise ActionError("바스켓에서 온 줄(BK)은 바스켓 줄끼리 요청해요")
    return [d.line for d in chosen], groups == {"BK"}, [d.alloc for d in chosen]


def _numbers(keys) -> str:
    """사람에게는 요청 번호만 보여요. 주문일이 둘 이상 섞이면 날짜도 붙여요."""
    days = {k.trade_date for k in keys}
    return ", ".join(str(k.request_no) if len(days) == 1 else str(k) for k in keys)


def _request(c: ActionContext, p, self_approve: bool) -> str:
    now = dt.datetime.combine(c.today, dt.datetime.now().time())
    day = approval.order_day(c.calendar, now)
    if lock := order_date_lock(p.get("order_date"), day):
        raise ActionError(lock)
    lines, basket, allocs = _picked_lines(c, p)
    keys, result = approval.submit(_books(c), c.today, day, lines, basket=basket, self_approve=self_approve,
                                   now=now, allocations=allocs if any(allocs) else None, ratio=p.get("ratio"))
    warned = list(dict.fromkeys(w for ln in result.lines for w in ln.warnings))
    tail = f" 경고: {approval.issue_text(warned)}." if warned else ""
    if basket:
        head = f"바스켓 1건({len(lines)}종목)을 결재 요청했어요 ({day} 주문): 요청 {_numbers(keys)}"
    else:
        head = f"단건 {len(keys)}건을 결재 요청했어요 ({day} 주문): 요청 {_numbers(keys)}"
    if self_approve:
        return head + ". 셀프 승인까지 했어요. 장중이면 run이 다시 검증하고 바로 보내요." + tail
    return head + ". 승인자가 STP-5100에서 승인하면 run이 보내요." + tail


def _request_send(c: ActionContext, p) -> str:
    return _request(c, p, True)


def _request_only(c: ActionContext, p) -> str:
    return _request(c, p, False)


def _group_request(c: ActionContext, p) -> str:
    """STP-1320 그룹 공동 매수 결재 요청 (R-127): 계좌마다 바스켓 요청 한 건을 남기고 그룹 주문으로 묶어요.
    화면의 주문안을 믿지 않고 같은 계산을 다시 해요. 하나라도 걸리면 아무 요청도 남기지 않아요."""
    from .. import group_orders
    from ..basket import BasketError, PriceBasis
    from ..ledger import Side
    from .transactions import BASKET_BASES, BASKET_SIDES, TxError, parse_basket
    side = (p.get("side") or "BUY").upper()
    basis = BASKET_BASES.get(p.get("basis") or "현재가 지정가")
    if side not in BASKET_SIDES or basis is None:
        raise ActionError("매매구분이나 주문가 기준이 이상해요. 조건을 다시 골라 주세요")
    try:
        targets = parse_basket(p["basket"])
        amounts = group_orders.parse_amounts(p["accounts"])
    except (TxError, group_orders.GroupOrderError) as e:
        raise ActionError(str(e)) from e
    if not [t for t in targets if t.weight > 0]:
        raise ActionError("배분 비율이 있는 종목이 없어요")
    now = dt.datetime.combine(c.today, dt.datetime.now().time())
    day = approval.order_day(c.calendar, now)
    try:
        g = group_orders.submit(c.conn, c.calendar, c.fees, c.today, day, amounts, targets, Side(side),
                                PriceBasis(basis), now)
    except (group_orders.GroupOrderError, BasketError) as e:
        raise ActionError(str(e)) from e
    reqs = ", ".join(f"{m.account_id} 요청 {m.request_no}" for m in g.members)
    return (f"그룹 주문 {g.label}을 만들었어요 ({day} 주문, {len(g.members)}개 계좌 {g.total_amount:,}원): {reqs}. "
            "계좌마다 승인 권한자가 STP-5100에서 승인하고, 모두 승인되면 run이 함께 보내요.")


def _picked_requests(c: ActionContext, p) -> list:
    keys = approval.parse_keys(picked_keys(p["picked"]), c.today)
    if not keys:
        raise ActionError("요청을 체크하세요")
    return keys


def _approve(c: ActionContext, p) -> str:
    keys = _picked_requests(c, p)
    approval.approve(_books(c), c.today, keys)
    return f"{len(keys)}건을 승인했어요: 요청 {_numbers(keys)}. 장중이면 run이 보내기 직전에 한 번 더 검증하고 보내요."


def _reject(c: ActionContext, p) -> str:
    keys = _picked_requests(c, p)
    approval.reject(c.conn, c.account_id, c.today, keys, p["reason"])
    return f"{len(keys)}건을 반려했어요: 요청 {_numbers(keys)}"


def _cancel_requests(c: ActionContext, p) -> str:
    keys = _picked_requests(c, p)
    approval.cancel(c.conn, c.account_id, keys, p.get("reason"), today=c.today)
    return f"{len(keys)}건의 요청을 거뒀어요: 요청 {_numbers(keys)}"


# ---------- 평가가격 원장 (STP-2310, R-149~R-151) ----------

def _price_line(p) -> str:
    from .. import valuation_prices as vp
    return f"{p.symbol} {p.base_date} {p.price.normalize():f} ({vp.PRICE_TYPES[p.price_type]}, {vp.SOURCES[p.source]})"


def _price_add(c: ActionContext, p) -> str:
    from .. import valuation_prices as vp
    try:
        got = vp.record(c.conn, p["symbol"], p.get("base_date") or c.today, p["price"],
                        price_type=(p.get("price_type") or "CLOSE").upper(), note=p.get("note") or None)
    except vp.PriceError as e:
        raise ActionError(str(e)) from e
    if got.status == "HOLD":
        return (f"평가가격을 받았어요: {_price_line(got)}. 직전 채택 가격에서 {vp.HOLD_MOVE_PCT}%보다 많이 움직여 승인 대기예요. "
                "맞는 값이면 채택, 아니면 버림을 눌러 주세요.")
    return f"평가가격을 받아 채택했어요: {_price_line(got)}."


def _price_decide(accept: bool):
    def run(c: ActionContext, p) -> str:
        from .. import valuation_prices as vp
        try:
            got = vp.decide(c.conn, p["price_id"], accept, p["reason"])
        except vp.PriceError as e:
            raise ActionError(str(e)) from e
        return f"평가가격을 {'채택했어요' if accept else '버렸어요'}: {_price_line(got)}."
    return run


def _price_carry(c: ActionContext, p) -> str:
    from .. import valuation_prices as vp
    try:
        got = vp.carry(c.conn, p["symbol"], p.get("base_date") or c.today, p["reason"])
    except vp.PriceError as e:
        raise ActionError(str(e)) from e
    return f"전일 가격을 이월했어요: {_price_line(got)}."


# ---------- 채권 주문 결재 (STP-1240, R-147): 주식 결재와 같은 권한, 요청 한 건 = 채권 주문 한 건 ----------

def _bond_request(c: ActionContext, p, self_approve: bool) -> str:
    from .. import bond_approval
    from ..bond_orders import BondOrderError
    from ..ledger import Side
    side = (p["side"] or "").upper()
    if side not in ("BUY", "SELL"):
        raise ActionError(f"매매구분은 BUY 또는 SELL이에요: {p['side']}")
    now = dt.datetime.combine(c.today, dt.datetime.now().time())
    day = approval.order_day(c.calendar, now)
    try:
        key = bond_approval.submit(_books(c), c.today, day, p["symbol"].strip().upper(), Side(side), p["face"],
                                   p["limit_price"], p.get("book_id") or None, self_approve=self_approve)
    except BondOrderError as e:
        raise ActionError(f"주문 전 확인에 걸려 요청하지 않았어요: {e}") from e
    head = f"채권 주문을 결재 요청했어요 ({day} 주문): 채권 요청 {key.request_no}"
    if self_approve:
        return head + ". 셀프 승인까지 했어요. 장중이면 run이 다시 확인하고 바로 보내요."
    return head + ". 승인자가 이 화면에서 승인하면 run이 보내요."


def _bond_request_only(c: ActionContext, p) -> str:
    return _bond_request(c, p, False)


def _bond_request_send(c: ActionContext, p) -> str:
    return _bond_request(c, p, True)


def _bond_key(c: ActionContext, p):
    return approval.parse_keys([p["request_key"]], c.today)


def _bond_approve(c: ActionContext, p) -> str:
    from .. import bond_approval
    keys = _bond_key(c, p)
    bond_approval.approve(_books(c), c.today, keys)
    return f"채권 요청 {_numbers(keys)}을 승인했어요. 장중이면 run이 보내기 직전에 한 번 더 확인하고 보내요."


def _bond_reject(c: ActionContext, p) -> str:
    from .. import bond_approval
    keys = _bond_key(c, p)
    bond_approval.reject(c.conn, c.account_id, c.today, keys, p["reason"])
    return f"채권 요청 {_numbers(keys)}을 반려했어요."


def _bond_cancel(c: ActionContext, p) -> str:
    from .. import bond_approval
    keys = _bond_key(c, p)
    bond_approval.cancel(c.conn, c.account_id, keys, p.get("reason"), today=c.today)
    return f"채권 요청 {_numbers(keys)}을 거뒀어요."


# ---------- 저장 바스켓 (STP-1310, R-159): 바스켓 그리드의 종목·배분 비율을 이름 붙여 저장 ----------

def _basket_targets(p):
    from .transactions import TxError, parse_basket
    try:
        return parse_basket(p.get("basket") or "")
    except TxError as e:
        raise ActionError(str(e)) from e


def _saved_basket_add(c: ActionContext, p) -> str:
    from .. import saved_baskets as sb
    try:
        bid = sb.add(c.conn, c.account_id, c.today, p["name"], _basket_targets(p), p.get("note"))
    except sb.SavedBasketError as e:
        raise ActionError(str(e)) from e
    b = sb.get(c.conn, bid)
    return (f"바스켓 {b.label}을 저장했어요({b.line_count}종목). 다음에는 조회조건 '저장한 바스켓'에서 골라 "
            "그대로 불러와요.")


def _saved_basket_edit(c: ActionContext, p) -> str:
    from .. import saved_baskets as sb
    if not p.get("saved"):
        raise ActionError("고칠 바스켓을 조회조건 '저장한 바스켓'에서 먼저 골라 불러와 주세요")
    try:
        v = sb.edit(c.conn, c.account_id, c.today, p["saved"], _basket_targets(p), name=p.get("name"),
                    note=p.get("note"))
    except sb.SavedBasketError as e:
        raise ActionError(str(e)) from e
    b = sb.get(c.conn, p["saved"])
    return f"바스켓 {b.label}을 지금 비율로 고쳤어요({v}판, {b.line_count}종목). 지난 판은 그대로 남아요."


def _saved_basket_remove(c: ActionContext, p) -> str:
    from .. import saved_baskets as sb
    if not p.get("saved"):
        raise ActionError("지울 바스켓을 조회조건 '저장한 바스켓'에서 먼저 골라 주세요")
    try:
        b = sb.get(c.conn, p["saved"])
        sb.remove(c.conn, c.account_id, c.today, p["saved"], p.get("reason"))
    except sb.SavedBasketError as e:
        raise ActionError(str(e)) from e
    return f"바스켓 {b.label}을 지웠어요. 목록에서 빠지고 지난 판은 기록으로 남아요."


def _bond_order_cancel(c: ActionContext, p) -> str:
    """STP-1240 '주문 취소': 이미 나간 채권 주문의 미체결 잔량을 취소해요 (`bond_orders.cancel`, R-141).
    증권사에 취소를 보내야 해서 화면을 `ui --write --broker`로 열었을 때만 돼요."""
    from .. import bond_approval, bond_orders
    from ..broker.base import trades_bonds
    key = p["request_key"]
    client_id = key
    if "-" in key and not key.startswith("B"):          # 요청 키(주문일-번호)면 그 요청으로 나간 주문
        found = bond_approval.requests(c.conn, account_id=c.account_id, keys=_bond_key(c, p))
        client_id = found[0].client_id if found else None
    if not client_id:
        raise ActionError("아직 증권사로 나가지 않은 요청이에요. 나가기 전이면 '요청 취소'로 거둬요")
    if approval.has_users(c.conn):
        approval.require(c.conn, approval.actor(), "ORDER_WRITE", c.account_id, c.today)
    if c.broker is None:
        raise ActionError("이 화면은 증권사 연결 없이 열려 있어요. 주문 취소는 증권사에 보내야 해서 화면을 "
                          "`ui --write --broker`로 다시 열어 주세요. 아무것도 기록하지 않았어요.")
    books = load_books(c.conn, c.calendar, c.fees, c.account_id)
    day = c.conn.execute("select trade_date from bond_orders where client_id = %s", (client_id,)).fetchone()
    if day is None:
        raise ActionError(f"채권 주문을 찾지 못했어요: {client_id}")
    broker = c.broker(books, day[0])
    if not trades_bonds(broker):
        raise ActionError("연결된 증권사가 아직 채권 주문을 받지 않아요(KIS 장내채권 연결 전). 아무것도 기록하지 않았어요.")
    try:
        face = bond_orders.cancel(books, broker, day[0], client_id)
    except bond_orders.BondOrderError as e:
        raise ActionError(str(e)) from e
    return f"채권 주문 {client_id}의 미체결 액면 {face:,}원을 취소했어요. 이미 체결된 몫은 그대로예요."


def _user_add(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    sr.add_user(c.conn, p["user_id"], p["name"], c.today, dept=p.get("dept"))
    return (f"사용자를 등록했어요: {p['user_id']} {p['name']}. 화면 권한은 그룹 사용자 탭에서 권한 그룹에 넣고,"
            " 결재 권한은 오른쪽 결재 권한 이력에서 줘요.")


# ---------- 사용자·권한 (STP-5200, R-155): 사용자 마스터, 권한 그룹, 화면 권한, 그룹 배정 ----------

def _user_profile(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    u = sr.set_profile(c.conn, p["user_id"], c.today, name=p.get("name"), dept=p.get("dept"),
                       status=p.get("status") or None, effective_from=p.get("effective_from"), reason=p.get("reason"))
    return (f"사용자 정보를 바꿨어요: {u.user_id} {u.name} ({u.dept or '부서 없음'}, {sr.USER_STATUSES[u.status]},"
            f" {u.status_from}부터). 이전 행은 이력에 그대로 있어요.")


def _user_retire(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    u = sr.set_profile(c.conn, p["user_id"], c.today, status="RETIRED", effective_from=p.get("effective_from"),
                       reason=p.get("reason"))
    return (f"{u.user_id} {u.name}을(를) 퇴사로 바꿨어요 ({u.status_from}부터). 화면과 결재 권한을 쓰지 못하고,"
            " 지난 기록의 이름은 그대로예요.")


def _role_add(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    r = sr.add_role(c.conn, p["name"], c.today, description=p.get("description"))
    return f"권한 그룹을 만들었어요: {r.role_id} {r.name}. 오른쪽에서 화면을 체크하고 수정으로 권한을 줘요."


def _role_edit(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    flag = (p.get("in_use") or "").strip().upper()
    if flag and flag not in YN:
        raise ActionError("사용 여부는 Y나 N이에요.")
    r = sr.set_role(c.conn, p["role_id"], c.today, name=p.get("name"), description=p.get("description"),
                    in_use=YN[flag] if flag else None, reason=p.get("reason"))
    return f"권한 그룹을 바꿨어요: {r.role_id} {r.name} (사용 {'Y' if r.in_use else 'N'}). 이전 행은 이력에 그대로 있어요."


def _role_stop(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    r = sr.set_role(c.conn, p["role_id"], c.today, in_use=False, reason=p.get("reason"))
    return f"권한 그룹 {r.role_id} {r.name}을(를) 사용 안 함으로 바꿨어요. 배정된 사용자는 이 그룹의 화면 권한을 잃어요."


def _role_screens(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    from .transactions import _screen_list
    keys = picked_keys(p.get("screens"))
    if not keys:
        raise ActionError("바꿀 화면을 체크하세요.")
    done = sr.set_screens(c.conn, p["role_id"], keys, p["access"], c.today, reason=p.get("reason"),
                          known={s["id"] for s in _screen_list()})
    skipped = len(keys) - len(done)
    return (f"{p['role_id']}의 화면 {len(done)}개를 '{sr.ACCESS[p['access']]}'(으)로 바꿨어요"
            + (f" (이미 그 권한인 {skipped}개는 그대로)" if skipped else "") + ". 그룹 사용자에게 바로 적용돼요.")


def _role_assign(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    first = not sr.enforced(c.conn)
    done = sr.assign(c.conn, p["role_id"], _moved("add_users", p, "사용자"), c.today)
    return (f"{p['role_id']}에 {len(done)}명({', '.join(done)})을 넣었어요."
            + (" 첫 배정이라 지금부터 화면 권한을 검사해요. 그룹에 없는 사용자는 화면을 열지 못해요." if first else ""))


def _role_unassign(c: ActionContext, p) -> str:
    from .. import screen_rights as sr
    done = sr.assign(c.conn, p["role_id"], _moved("remove_users", p, "사용자"), c.today, revoke=True)
    return f"{p['role_id']}에서 {len(done)}명({', '.join(done)})을 뺐어요. 그 그룹으로 받던 화면 권한이 바로 없어져요."


def _user_password(c: ActionContext, p) -> str:
    """비밀번호 수정 (R-156): 남의 것은 권한 관리자, 첫 로그인 때 본인이 바꿔요. 첫 비밀번호는 본인 것부터."""
    from .. import login
    first = login.set_password(c.conn, p["user_id"], p["password"], c.today, reason=p.get("reason"))
    me = p["user_id"] == approval.actor()
    return (f"{p['user_id']}의 비밀번호를 정했어요" + ("" if me else ". 첫 로그인 때 본인이 바꿔요")
            + (". 이제 화면이 로그인을 요구해요(다음 요청부터 로그인 화면이 떠요)" if first else ""))


def _user_unlock(c: ActionContext, p) -> str:
    from .. import login
    login.unlock(c.conn, p["user_id"], c.today, reason=p.get("reason"))
    return f"{p['user_id']}의 잠금을 풀었어요. 틀린 횟수를 처음부터 다시 세요."


def _grant(c: ActionContext, p) -> str:
    right = p["right_code"]
    approval.grant(c.conn, p["user_id"], right, c.today, account_id=p.get("account_id"),
                   max_order_value=p.get("max_order_value"), self_approve=p.get("self_approve") or False,
                   effective_from=p.get("effective_from"), reason=p.get("reason"))
    return (f"권한을 줬어요: {p['user_id']} {approval.RIGHTS.get(right, right)} ({p.get('account_id') or '모든 계좌'},"
            f" {p.get('effective_from') or c.today}부터). 이전 행은 이력에 그대로 있어요.")


def _revoke(c: ActionContext, p) -> str:
    right = p["right_code"]
    approval.grant(c.conn, p["user_id"], right, c.today, account_id=p.get("account_id"),
                   effective_from=p.get("effective_from"), reason=p.get("reason"), revoke=True)
    return (f"권한을 거뒀어요: {p['user_id']} {approval.RIGHTS.get(right, right)} ({p.get('account_id') or '모든 계좌'},"
            f" {p.get('effective_from') or c.today}부터)")



# ---------- 목표 자산배분 (R-122) ----------

def _class_set(c: ActionContext, p) -> str:
    from .. import asset_allocation as aa
    r = aa.set_class(c.conn, p["symbol"], p["class_code"], p.get("subclass_code"), p.get("effective_from") or c.today,
                     p["reason"], c.today)
    nm = aa.names(c.conn)
    return (f"{r.symbol}의 자산군을 {nm.get(r.class_code, r.class_code)}"
            + (f" › {nm.get(r.subclass_code, r.subclass_code)}" if r.subclass_code else "")
            + f"(으)로 정했어요 ({r.effective_from}부터). 이전 값은 이력에 남아요.")


def _class_hint(c: ActionContext, p) -> str:
    from .. import asset_allocation as aa
    info = aa.known_symbol(c.conn, (p["symbol"] or "").upper())
    if info is None:
        raise ActionError(f"원장에도 종목 마스터에도 없는 종목이에요: {p['symbol']}")
    hint = aa.suggest(*info)
    if hint is None:
        raise ActionError("이름으로 추정할 수 없어요. '수정'으로 직접 골라 주세요.")
    return _class_set(c, {**p, "class_code": hint[0], "subclass_code": hint[1],
                          "reason": p.get("reason") or "이름으로 추정한 추천을 확인"})


def _targets_set(c: ActionContext, p) -> str:
    from .. import asset_allocation as aa
    from .. import limits
    day = p.get("effective_from") or c.today
    t = aa.set_targets(c.conn, p["guide_id"], aa.parse_targets(p["spec"]), day, p["reason"], c.today)
    nm = aa.names(c.conn)
    n = len(limits.accounts_of(c.conn, t.guide_id, max(day, c.today)))
    return (f"{t.guide_id} 목표 자산배분을 정했어요 ({day}부터, 매핑된 계좌 {n}개): "
            + ", ".join(f"{nm.get(x.class_code, x.class_code)} {x.target}%" for x in t.targets)
            + ". 이전 목표는 이력에 남아요.")


def _rebalance_request(c: ActionContext, p) -> str:
    """STP-1120 리밸런싱 주문안 → 결재 요청 (R-122). R-152부터 수동 실행으로 리밸런싱 실행 이력에도 남아요."""
    from .. import rebalance as rb
    from ..basket import load_portfolio
    now = dt.datetime.combine(c.today, dt.datetime.now().time())
    books = _books(c)
    pf = load_portfolio(books, c.conn, c.today, now)
    sched = rb.schedule_on(c.conn, books.account_id, c.today)
    r = rb.run(books, pf, c.calendar, now, c.today, kind="MANUAL", scope="ALL" if p.get("scope") == "전부" else "OUT_OF_RANGE",
               sched=sched if sched and sched.on else None)
    if r.status == "FAILED":
        raise ActionError(f"결재 요청하지 않았어요: {r.note} (리밸런싱 실행 {r.run_id}에 남겼어요)")
    if r.status != "REQUESTED":
        raise ActionError(f"낼 주문 줄이 없어요: {rb.STATUSES[r.status]}" + (f" ({r.note})" if r.note else "")
                          + f". 리밸런싱 실행 {r.run_id}에 남겼어요.")
    return (f"리밸런싱 주문안 {r.lines}줄을 바스켓 1건으로 결재 요청했어요 ({r.trade_date} 주문): 요청 {r.request_label}."
            " 다른 승인자가 주문 승인(STP-5100)에서 승인하면 장중 run이 보내요. 정기 리밸런싱 탭의 실행 이력에 남았어요.")


def _symbol_targets_set(c: ActionContext, p) -> str:
    """STP-1120 종목별: 고른 줄 자산군의 종목 목표 (R-152). 계좌에 매핑된 지침의 목표를 새 한 벌로 쌓아요."""
    from .. import asset_allocation as aa
    from .. import limits
    gid, _ = limits.assigned_on(c.conn, c.account_id, c.today)
    if gid == limits.NONE_GUIDE:
        raise ActionError(f"계좌 {c.account_id}에 지침이 없어요(G00). 투자 지침(STP-5300)에서 지침을 매핑하고 목표를 정해 주세요.")
    day = p.get("effective_from") or c.today
    t = aa.set_symbol_targets(c.conn, gid, p["class_code"], aa.parse_weights(p.get("weights") or ""), day, p["reason"],
                              c.today)
    nm = aa.names(c.conn)
    pairs = t.symbols_of(p["class_code"].upper())
    n = len(limits.accounts_of(c.conn, gid, max(day, c.today)))
    return (f"{gid} {nm.get(p['class_code'].upper(), p['class_code'])} 종목 목표를 "
            + (", ".join(f"{s} {w}%" for s, w in pairs) if pairs else "없앴어요(대표 종목으로)")
            + f"{'로 정했어요' if pairs else ''} ({day}부터, 매핑된 계좌 {n}개). 이전 목표는 이력에 남아요.")


def _schedule_set(c: ActionContext, p) -> str:
    """STP-1120 정기 리밸런싱: 계좌의 일정 (R-152)."""
    from .. import rebalance as rb
    freq, mday = rb.parse_frequency(p["frequency"] if p["frequency"] != "매월 지정일"
                                    else f"MONTH_DAY:{p.get('month_day') or ''}")
    s = rb.set_schedule(c.conn, c.account_id, freq, mday, rb.parse_scope(p.get("scope")), p.get("effective_from") or c.today,
                        p["reason"], c.today)
    nxt = rb.next_base_date(c.calendar, s, max(c.today, s.effective_from))
    return (f"계좌 {s.account_id} 정기 리밸런싱을 {s.text} · {rb.SCOPES[s.scope]}로 정했어요 ({s.effective_from}부터)."
            + (f" 다음 기준일 {nxt}, 그날 일 마감 뒤 종가로 계산해 다음 영업일 시가 바스켓으로 결재 요청해요." if nxt else ""))


def _schedule_off(c: ActionContext, p) -> str:
    from .. import rebalance as rb
    s = rb.set_schedule(c.conn, c.account_id, "OFF", None, "OUT_OF_RANGE", p.get("effective_from") or c.today, p["reason"],
                        c.today)
    return f"계좌 {s.account_id} 정기 리밸런싱을 껐어요 ({s.effective_from}부터). 수동 결재 요청은 그대로 돼요."


# ---------- 분개 모형·계정과목 (STP-4500, R-153) ----------
# 원장은 기본 계정과 코드의 모형으로 분개하고, 여기서 정한 모형·세목은 분개 조회와 ERP 전표에 쓰여요.

def _jm_call(fn, *a, **kw):
    from .. import journal_master as jm
    try:
        return fn(*a, **kw)
    except jm.MasterError as e:
        raise ActionError(str(e)) from None


def _template_add(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    from ..journal_templates import is_user_code
    base = (p["base_code"] or "").strip().upper()
    if is_user_code(base):              # 사용자 모형을 고르고 눌렀으면 그 바탕 모형으로
        row = c.conn.execute("select base_code from journal_templates where code = %s", (base,)).fetchone()
        base = row[0] if row else base
    t = _jm_call(jm.add_template, c.conn, base, p["name"], c.today, asset=p.get("asset_type"), market=p.get("market"),
                 note=p.get("note") or "", effective_from=p.get("effective_from"), reason=p.get("reason"))
    gaps = jm.Book(c.conn).conflicts(t.effective_from)
    warn = f" 확인 필요: {gaps[0]}." if gaps else ""
    return (f"사용자 모형 {t.code} {t.name}을 만들었어요 ({base} + {jm._cond_text(t.asset, t.market)}, "
            f"{t.effective_from}부터). 줄의 계정은 오른쪽 분개 모형의 '수정'으로 세목에 보내요.{warn}")


def _template_set(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    kw = {}
    if p.get("asset_type") is not None:
        kw["asset"] = p["asset_type"]
    if p.get("market") is not None:
        kw["market"] = p["market"]
    t = _jm_call(jm.set_template, c.conn, p["code"], c.today, reason=p.get("reason"),
                 effective_from=p.get("effective_from"), name=p.get("name") or None,
                 note=p.get("note") if p.get("note") is not None else None, **kw)
    return f"분개 모형 {t.code}을 바꿨어요: {t.name} ({t.effective_from}부터). 지난 날은 그때 버전 그대로예요."


def _template_delete(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    t = _jm_call(jm.set_template, c.conn, p["code"], c.today, reason=p.get("reason"),
                 effective_from=p.get("effective_from"), in_use=False)
    return f"사용자 모형 {t.code} {t.name}을 {t.effective_from}부터 쓰지 않아요. 그날부터 바탕 모형({t.base_code})의 계정으로 나가요."


SIDE_WORDS = {"차변": "D", "대변": "C"}


def _template_line(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    side = SIDE_WORDS.get(p.get("side") or "")
    if side is None:
        raise ActionError("차변·대변 가운데 하나를 골라요.")
    seq = p.get("d_seq") if side == "D" else p.get("c_seq")
    if not seq:
        raise ActionError(f"이 순번에는 {p['side']} 줄이 없어요.")
    t = _jm_call(jm.set_line, c.conn, p["code"], int(seq), p["account_code"], c.today, reason=p.get("reason"),
                 effective_from=p.get("effective_from"))
    ln = next(ln for ln in t.lines if ln.seq == int(seq))
    return (f"{t.code}의 {p['side']} {ln.base} 줄을 {ln.account}로 보여 줘요 ({t.effective_from}부터). "
            "원장은 그대로 분개하고 분개 조회·ERP 전표에 이 계정이 나가요.")


def _chart_add(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    a = _jm_call(jm.add_account, c.conn, p["parent_code"], p["name"], c.today, p.get("reason"))
    return (f"세목 계정 {a.code} {a.name}을 만들었어요 (상위 {a.parent}, 정상잔액 {'차변' if a.normal_side == 'D' else '대변'})."
            " 분개 모형의 '수정'으로 이 계정에 보내야 전표에 나와요.")


def _chart_set(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    a = _jm_call(jm.set_account, c.conn, p["code"], c.today, reason=p.get("reason"), name=p.get("name") or None)
    return f"계정 {a.code}의 이름을 {a.name}로 바꿨어요. 지난 전표에도 이 이름으로 보여요(코드의 뜻은 그대로)."


def _chart_delete(c: ActionContext, p) -> str:
    from .. import journal_master as jm
    a = _jm_call(jm.set_account, c.conn, p["code"], c.today, reason=p.get("reason"), in_use=False)
    return f"세목 계정 {a.code} {a.name}을 사용 안 함으로 바꿨어요. 이력은 남아요."
# ---------- 공지 캘린더 (STP-0200, R-157) ----------
_SCOPE = {"공통": "COMMON", "계좌": "ACCOUNT"}
_METHOD = {"특정일": "DATE", "조건": "RULE"}
_REPEAT = {"반복 없음": "NONE", "매월": "MONTHLY", "매년": "YEARLY"}
_LEVEL = {"안내": "INFO", "주의": "WARN", "중요": "IMPORTANT"}
_SIDE = {"매수": "BUY", "매도": "SELL"}


def _pick(table: dict, value, what: str):
    if value in (None, ""):
        return None
    if value in table.values():
        return value
    if value not in table:
        raise ActionError(f"{what}은 {', '.join(table)} 가운데 하나예요")
    return table[value]


def _announce_values(c: ActionContext, p) -> dict:
    from .. import announcements as an
    sources = {v[0]: k for k, v in an.SOURCES.items()}
    method = _pick(_METHOD, p.get("method") or "특정일", "방식")
    scope = _pick(_SCOPE, p.get("scope") or "공통", "대상")
    filters = {"symbol": p.get("symbol"), "side": _pick(_SIDE, p.get("side"), "매매구분"),
               "min_amount": p.get("min_amount"), "held": p.get("held"), "quarter": p.get("quarter")}
    try:
        shift = int(p.get("shift_days") or 0)
    except ValueError:
        raise ActionError("앞당김·미룸은 영업일 수(정수)예요") from None
    return dict(title=p.get("title"), body=p.get("body"), scope=scope,
                account_id=c.account_id if scope == "ACCOUNT" else None, method=method,
                on_date=p.get("on_date") if method == "DATE" else None,
                until_date=p.get("until_date") if method == "DATE" else None,
                repeat=_pick(_REPEAT, p.get("repeat") or "반복 없음", "반복") if method == "DATE" else "NONE",
                source=_pick(sources, p.get("source"), "원천") if method == "RULE" else None,
                filters=filters if method == "RULE" else {}, shift_days=shift if method == "RULE" else 0,
                level=_pick(_LEVEL, p.get("level") or "안내", "중요도"))


def _by() -> str:
    from .. import audit
    return audit.origin()[1] or audit.os_user()


def _announce_add(c: ActionContext, p) -> str:
    from .. import announcements as an
    rid = an.add(c.conn, _by(), **_announce_values(c, p))
    return f"공지 {rid} '{p.get('title')}'을 등록했어요. 달력에 바로 보여요."


def _announce_edit(c: ActionContext, p) -> str:
    from .. import announcements as an
    v = an.edit(c.conn, _by(), p["rule_id"], **_announce_values(c, p))
    return f"공지 {p['rule_id']}를 고쳤어요 (판 {v}). 지난 판은 이력에 남아요."


def _announce_remove(c: ActionContext, p) -> str:
    from .. import announcements as an
    v = an.remove(c.conn, _by(), p["rule_id"])
    return f"공지 {p['rule_id']}를 삭제했어요 (사용 안 함 판 {v}). 달력에서 빠져요."


def _hours_set(c: ActionContext, p) -> str:
    from .. import market_hours as mh
    r = mh.set_hours(c.conn, c.calendar, p["trade_date"], p["open_time"], p["close_time"], p["note"], _by(), c.today)
    return (f"{r.trade_date} 거래시간을 {mh.describe(r.hours)}으로 적었어요 (판 {r.version}). "
            "그날 주문 마감·장중 run·일 마감이 이 시각을 따르고, 공지 캘린더에 보여요.")


def _hours_clear(c: ActionContext, p) -> str:
    from .. import market_hours as mh
    r = mh.clear(c.conn, c.calendar, p["trade_date"], _by(), c.today)
    return f"{r.trade_date} 거래시간 등록을 지웠어요 (사용 안 함 판 {r.version}). 그날은 평소 시간이에요."


ANNOUNCE_PARAMS = {"title": "text", "body": "text", "scope": "text", "method": "text", "on_date": "date",
                   "until_date": "date", "repeat": "text", "source": "text", "symbol": "text", "side": "text",
                   "min_amount": "text", "held": "bool", "quarter": "bool", "shift_days": "text", "level": "text"}
ANNOUNCE_OPTIONAL = ("body", "on_date", "until_date", "repeat", "source", "symbol", "side", "min_amount", "held",
                     "quarter", "shift_days")


# ---------- 공시 보고 일정 (STP-5400, R-123) ----------
def _disclose_file(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    e = ds.file(c.conn, ds.parse_event_no(p["event_no"]), p["filed_on"], p["dart_no"], c.today, p.get("note") or "")
    late = " 기한이 지나서 제출했어요." if e.due_date and e.filed_on > e.due_date else ""
    return f"{e.no} {e.title}: 보고함으로 닫았어요 (DART {e.dart_no}, 제출일 {e.filed_on}).{late}"


def _disclose_skip(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    e = ds.skip(c.conn, ds.parse_event_no(p["event_no"]), p["note"], c.today)
    return f"{e.no} {e.title}: 보고 불필요로 닫았어요. 까닭은 처리 이력에 남아요."


def _disclose_scan(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    start = p.get("date_from") or c.today
    found = ds.scan_range(c.conn, c.calendar, start, p.get("date_to") or start, by="화면")
    lines = ds.summary(found.found) + found.notes
    return (f"{len(found.found)}건을 찾았어요. " + " / ".join(lines)) if found.found else (
        "새로 찾은 사건이 없어요." + (" " + " / ".join(found.notes) if found.notes else ""))


def _disclose_rule_add(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    r = ds.add_rule(c.conn, terms.code_for(c.conn, p["name"], "rule"), p["method"], p["name"], p["threshold_pct"], c.today,
                    step=p.get("step_pct"), basis=p["basis"], due_kind=p["due_kind"], due_n=p["due_n"],
                    effective_from=p.get("effective_from"), reason=p.get("reason"))
    return (f"공시 기준선 {r.code} {r.name} {ds.fmt_pct(r.threshold)}%를 만들었어요 ({r.effective_from}부터)."
            " 보유 목적별 기한은 보유 목적별 보고 기한의 '수정'으로 더해요.")


def _disclose_rule_set(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    if p.get("in_use") not in (None, "", *IN_USE):
        raise ActionError(f"사용 여부는 {' 또는 '.join(IN_USE)}예요.")
    r = ds.set_rule(c.conn, p["rule_code"], c.today, reason=p["reason"], effective_from=p.get("effective_from"),
                    name=p.get("name") or None, threshold=p.get("threshold_pct"),
                    **({"step": p["step_pct"]} if p.get("step_pct") else {}), basis=p.get("basis") or None,
                    in_use=IN_USE[p["in_use"]] if p.get("in_use") else None)
    return (f"공시 기준선 {r.code}를 바꿨어요: {r.name} {ds.fmt_pct(r.threshold)}% ({r.effective_from}부터)."
            " 지난 사건은 그때 행으로 남아요.")


def _disclose_due(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    d = ds.set_due(c.conn, p["rule_code"], p["purpose"], p["due_kind"], p["due_n"], c.today, reason=p["reason"],
                   effective_from=p.get("effective_from"))
    return f"{d.rule_code} {ds.PURPOSE_TEXT[d.purpose]} 기한을 {d.text}로 정했어요 ({d.effective_from}부터)."


def _hold_purpose(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    ds.set_purpose(c.conn, p["company_id"], p["purpose"], c.today, reason=p["reason"], symbol=p.get("symbol"),
                   effective_from=p.get("effective_from"))
    return (f"{p['company_id']}{' ' + p['symbol'] if p.get('symbol') else ''} 보유 목적을 "
            f"{ds.PURPOSE_TEXT[p['purpose'].strip().upper()]}으로 정했어요 ({p.get('effective_from') or c.today}부터).")


def _related_holding(c: ActionContext, p) -> str:
    from .. import disclosures as ds
    ds.set_related(c.conn, p["company_id"], p["symbol"], p["holder"], p["qty"], c.today, reason=p["reason"],
                   effective_from=p.get("effective_from"))
    return (f"{p['company_id']} {p['symbol']} 특별관계자 {p['holder']} {int(p['qty']):,}주를 넣었어요"
            f" ({p.get('effective_from') or c.today}부터). 지난 날이면 보고 사건의 '다시 찾기'로 그날을 다시 찾아요.")


# ---------- 전략 운용 (STP-8100, STP-8300, R-128): the `strategy` command ----------
SIDE_FIELD = {"사고팖": "BOTH", "사기만": "BUY", "팔기만": "SELL"}


def _strategy_add(c: ActionContext, p) -> str:
    from .. import strategy_ops as so
    sid = so.add(c.conn, c.account_id, p["name"], c.today)
    return f"전략 {sid} {p['name'].strip()}을 만들었어요. '버전 추가'로 원문과 명세를 넣어요."


def _strategy_version(c: ActionContext, p) -> str:
    from .. import strategy_ops as so
    spec = so.from_fields(p["kind"], p["symbols"], p.get("cap"), p.get("buffer_pp"), p.get("band_pp"),
                          SIDE_FIELD.get(p.get("side") or "사고팖", p.get("side")), p.get("lookback_days"),
                          p.get("threshold_pct"))
    v = so.save_version(c.conn, p["strategy_id"], p["source_text"], spec, c.today, p.get("note") or "")
    return (f"{v.strategy_id} v{v.version}을 저장했어요 ({so.KINDS[v.kind]}, 명세 해시 {v.short_hash}). 작성 중이에요."
            " 확인했으면 '승인 요청'을 눌러요.")


def _strategy_event(action: str):
    def run(c: ActionContext, p) -> str:
        from .. import strategy_ops as so
        sid, ver, reason = p["strategy_id"], p.get("version"), p.get("reason") or ""
        if action in ("REJECT", "STOP"):
            v = {"REJECT": so.reject, "STOP": so.stop}[action](c.conn, sid, c.today, reason, version=ver)
        else:
            v = {"REQUEST": so.request, "APPROVE": so.approve}[action](c.conn, sid, c.today, version=ver, reason=reason)
        tail = {"REQUESTED": " 그 버전을 쓴 사람이 아닌 승인권자가 승인해요.",
                "ACTIVE": " 이제 이 버전만 오늘의 신호(STP-8300)에서 계산해요.",
                "STOPPED": " 신호를 계산하지 않아요. 다시 쓰려면 승인 요청해요."}.get(v.status, "")
        return f"{v.strategy_id} v{v.version}: {so.STATUSES[v.status]}.{tail}"
    return run


def _strategy_signal_request(c: ActionContext, p) -> str:
    from .. import strategy_ops as so
    from ..basket import load_portfolio
    now = dt.datetime.combine(c.today, dt.datetime.now().time())
    books = _books(c)
    pf = load_portfolio(books, c.conn, c.today, now)
    try:
        keys, sig = so.request_signal(books, pf, p["strategy_id"], c.today, c.calendar, now)
    except so.StrategyError as e:
        raise ActionError(str(e)) from None
    return (f"{sig.strategy.strategy_id} v{sig.version.version} 신호 {len(sig.orders)}줄을 바스켓 1건으로 결재 요청했어요"
            f" ({keys[0].trade_date} 시가, 시장가): 요청 {_numbers(keys)}. 다른 승인자가 주문 승인(STP-5100)에서 승인하면"
            " 그날 run이 보내요.")


# ---------- AI 지원 (R-129~R-132): the `ai`, `block`, `mandate` and `strategy lab` commands ----------

def _job_text(j) -> str:
    return f"{j.job_date:%Y%m%d}-{j.label}"


def _ai_submit(kind: str | None, screen: str):
    """AI에게 일을 맡겨요. 처리는 따로 떠 있는 작업자(`ai worker`)가 해요. 화면은 기다리지 않아요."""
    def run(c: ActionContext, p) -> str:
        from .. import ai_ops
        from .transactions import coded
        k = kind or coded(ai_ops.KINDS, p.get("kind")) or ""
        prompt = p.get("prompt") or p.get("source_text") or ""
        j = ai_ops.submit(c.conn, k, prompt, c.today, account_id=c.account_id, strategy_id=p.get("strategy_id"),
                          screen_id=screen)
        tail = {"TRANSLATE": " 번역되면 '작성 중' 버전이 생기고, 모르는 말이 있으면 질문이 돌아와요(AI 작업함 STP-9100에서 답해요).",
                "CHECK": " 운용 중인 전략 원문을 이 모델로 다시 번역해 명세가 같은지 봐요.",
                "ASK": " 답은 주문을 만들지 않아요. 읽고 채택·보류·기각을 남겨요.",
                "ACTION": " AI는 주문안만 내요. 주문안 표에서 수량·묶음 검증을 보고 '주문 줄로 보내기'로 STP-1210에서 결재 요청해요."
                }.get(j.kind, "")
        return f"{ai_ops.KINDS[j.kind]}을 {_job_text(j)}로 맡겼어요. AI 작업자가 차례로 처리해요.{tail}"
    return run


def _quick_ask(c: ActionContext, p) -> str:
    """간편 AI (R-165): 짧은 질문은 간편 질문으로, 무거운 질문은 AI 작업함(STP-9100)에 질문으로 맡겨요. 읽기만 해요."""
    from .. import quick_ai
    asked = quick_ai.ask(c.conn, p["question"], c.today, account_id=c.account_id, screen_id=p.get("screen") or "",
                         context=p.get("context") or "", short=bool(p.get("short")))
    j = asked.job
    if asked.heavy:
        text = (f"{asked.heavy}이라 AI 작업함에 질문으로 맡겼어요: {_job_text(j)}. 끝나면 알림이 오고, "
                "답·표·엑셀은 AI 작업함(STP-9100)에서 봐요.")
    else:
        text = f"간편 질문 {_job_text(j)}을 맡겼어요. 답이 오면 여기에 보여요."
    r = Reply(text)
    r.data = {"job_date": j.job_date.isoformat(), "job_no": j.job_no, "label": _job_text(j), "kind": j.kind,
              "heavy": asked.heavy}
    return r


def _ai_answer(c: ActionContext, p) -> str:
    from .. import ai_ops
    j = ai_ops.answer(c.conn, p["job_date"], p["job_no"], p["text"], c.today)
    return f"답을 달아 {_job_text(j)}로 이어서 맡겼어요 ({j.parent_label}의 질문에 대한 답)."


def _ai_cancel(c: ActionContext, p) -> str:
    from .. import ai_ops
    j = ai_ops.cancel(c.conn, p["job_date"], p["job_no"], c.today)
    return f"{_job_text(j)}을 거뒀어요 (취소)."


def _ai_review(c: ActionContext, p) -> str:
    from .. import ai_ops
    from .transactions import coded
    j = ai_ops.review(c.conn, p["job_date"], p["job_no"], coded(ai_ops.REVIEWS, p["verdict"]) or "",
                      p.get("note") or "", c.today)
    return (f"{_job_text(j)}: {ai_ops.REVIEWS[j.verdict]}로 남겼어요."
            + (" 주문은 사람이 따로 써요." if j.verdict == "ADOPT" else ""))


def _block_status(c: ActionContext, p) -> str:
    from .. import blocks
    from .transactions import coded
    r = blocks.set_status(c.conn, p["request_id"], coded(blocks.STATUSES, p["status"]) or "", p.get("note") or "",
                          c.today)
    return f"{r.request_id} {r.block_code}: {blocks.STATUSES[r.status]}로 남겼어요."


SWITCHES = ("ai_enabled", "external_llm", "mask_accounts", "mask_names", "attach_files", "mandates_allowed")


def _ai_setting(c: ActionContext, p) -> str:
    from .. import ai_ops
    s = ai_ops.set_company(c.conn, p["company_id"], c.today, reason=p["reason"],
                           **{k: bool(p.get(k, False)) for k in SWITCHES})
    return (f"{s.company_id} AI 설정을 바꿨어요: AI 사용 {'Y' if s.ai_enabled else 'N'}, 외부 반출 "
            f"{'Y' if s.external_llm else 'N'}, 위임 허용 {'Y' if s.mandates_allowed else 'N'}.")


def _ai_kill(active: bool):
    def run(c: ActionContext, p) -> str:
        from .. import ai_ops
        ai_ops.set_kill(c.conn, active, p["reason"], c.today)
        return ("킬 스위치를 켰어요. 모든 AI 호출과 위임 자동 실행이 멈춰요 (사람 업무는 그대로)." if active
                else "킬 스위치를 껐어요. AI 호출과 위임이 다시 돌아요 (정지된 위임은 상태가 다시 계산돼요).")
    return run


def _ai_source(allowed: bool):
    def run(c: ActionContext, p) -> str:
        from .. import ai_ops
        ai_ops.set_source_export(c.conn, allowed, p["reason"], c.today)
        return ("소스 반출을 켰어요. 개발 해석이 소스·스펙(.env·키·거래 원장 빼고)을 외부 LLM에 보내요." if allowed
                else "소스 반출을 껐어요. 개발 해석은 외부 LLM으로 보내지 않고 '해석 실패'로 남아요.")
    return run


def _mandate_request(c: ActionContext, p) -> str:
    from .. import mandates
    m = mandates.request(c.conn, p["strategy_id"], c.today, daily_value=p["daily_value"],
                         daily_orders=p["daily_orders"], valid_from=p.get("valid_from") or c.today,
                         valid_to=p["valid_to"], note=p.get("note") or "")
    return (f"{m.mandate_id}: {m.strategy_id} v{m.version} 위임을 요청했어요 ({m.period}). 요청자·버전 작성자가 아닌"
            " 승인권자가 승인해요.")


def _mandate_act(action: str):
    def run(c: ActionContext, p) -> str:
        from .. import mandates
        fn = {"APPROVE": mandates.approve, "REJECT": mandates.reject, "REVOKE": mandates.revoke}[action]
        m = fn(c.conn, p["mandate_id"], c.today, p.get("reason") or "") if action == "APPROVE" \
            else fn(c.conn, p["mandate_id"], p.get("reason") or "", c.today)
        tail = {"APPROVE": " 운용 중인 이 버전의 신호가 장 마감 뒤 당신 이름으로 결재까지 가요(한도 안). 다음 영업일에 사후 확인해요.",
                "REVOKE": " 이제 신호는 사람이 결재 요청해요."}.get(action, "")
        return f"{m.mandate_id}: {mandates.STATUSES[m.status]}.{tail}"
    return run


def _mandate_confirm(c: ActionContext, p) -> str:
    from .. import mandates
    from ..numbering import request_number
    mandates.confirm(c.conn, p["trade_date"], p["request_no"], p.get("note") or "", c.today)
    return f"{p['trade_date']:%Y%m%d} {request_number(p['request_no'])} 위임 주문을 사후 확인했어요."


def _ai_model(c: ActionContext, p) -> str:
    from .. import ai_ops
    from .transactions import coded
    m = ai_ops.set_model(c.conn, coded(ai_ops.KINDS, p["kind"]) or "", p["model"],
                         coded(ai_ops.EFFORTS, p["effort"]) or "", p["max_tokens"], p["reason"], c.today)
    return f"{ai_ops.KINDS[m.kind]}: {m.model} · {ai_ops.EFFORTS[m.effort]} · 출력 {m.max_tokens:,} 토큰으로 바꿨어요."


def _ai_limit(clear: bool):
    def run(c: ActionContext, p) -> str:
        from .. import ai_ops
        from .transactions import coded
        scope = coded(ai_ops.LIMIT_SCOPES, p["scope"]) or ""
        calls, won = (None, None) if clear else (p.get("daily_calls"), p.get("daily_cost_won"))
        if not clear and calls is None and won is None:
            raise ActionError("하루 호출 수나 비용(원) 한도를 넣어 주세요 (풀려면 '삭제')")
        ai_ops.set_limit(c.conn, scope, p.get("scope_key") or "", calls, won, p["reason"], c.today)
        name = ai_ops.LIMIT_SCOPES[scope] + (f" {p['scope_key']}" if p.get("scope_key") else "")
        return f"{name} 한도를 풀었어요." if clear else f"{name} 하루 한도를 정했어요 (호출 {calls or '-'}, 비용 {won or '-'}원)."
    return run


def _lab_run(c: ActionContext, p) -> str:
    from decimal import Decimal, InvalidOperation

    from .. import strategy_lab as lab
    try:
        bps = Decimal(str(p.get("cost_bps") or "10"))
    except InvalidOperation:
        raise ActionError(f"거래 비용(bp)은 숫자예요: {p.get('cost_bps')}") from None
    rid = lab.run(c.conn, p["strategy_id"], c.today, date_from=p["date_from"], date_to=p["date_to"],
                  capital=p["capital"], version=p.get("version"), cost_bps=bps)
    r = lab.get(c.conn, rid)[7]
    return (f"실험 {rid}: {r['days']}일, 수익률 {r['return_pct']}%, 최대 낙폭 {r['max_drawdown_pct']}%, 체결 {r['trades']}건"
            f" ({r['fill']}). 원장 종가로 돌린 것이라 실제 주문과 다를 수 있어요.")


# ---------- 개발 요청 (R-158): STP-9500 현업 · STP-9510 IT. 명령 `dev`와 같은 함수예요 ----------

def _dev_add(c: ActionContext, p) -> str:
    from .. import dev
    from .transactions import coded
    r = dev.add(c.conn, p["title"], coded(dev.CATEGORIES, p["category"]) or "", p["body"], c.today,
                related=p.get("related") or "", due_date=p.get("due_date"))
    return (f"{r.label}로 요청했어요. IT가 확인해 접수하면 요청서는 잠기고, AI 해석·설계·개발·테스트·배포가 진행·증적에"
            " 차례로 쌓여요.")


def _dev_edit(c: ActionContext, p) -> str:
    from .. import dev
    from .transactions import coded
    was = dev.get(c.conn, p["request_no"]).status
    r = dev.edit(c.conn, p["request_no"], p["title"], coded(dev.CATEGORIES, p["category"]) or "", p["body"], c.today,
                 related=p.get("related") or "", due_date=p.get("due_date"))
    return f"{r.label} 요청서를 {r.version}판으로 고쳤어요." + (" 보완한 판으로 다시 요청했어요." if was == "RETURNED" else "")


def _dev_step(fn_name: str, done: str):
    """사유·의견 하나를 받는 단계 (보완 요청·반려·취소·해석 생략·배포 승인·종료)."""
    def run(c: ActionContext, p) -> str:
        from .. import dev
        fn = getattr(dev, fn_name)
        text = p.get("reason") or p.get("message") or ""
        if fn_name in ("ret", "reject", "skip_ai", "cancel"):
            r = fn(c.conn, p["request_no"], text, c.today)
        else:
            r = fn(c.conn, p["request_no"], c.today, message=text)
        return f"{r.label}: {done}"
    return run


def _dev_accept(c: ActionContext, p) -> str:
    from .. import dev
    r = dev.accept(c.conn, p["request_no"], c.today, assignee=p.get("assignee"), message=p.get("message") or "")
    return f"{r.label}을 접수했어요 (담당 {r.assignee}). 요청서는 잠겨요. 다음은 'AI 해석'이나 '해석 생략'이에요."


def _dev_ai(c: ActionContext, p) -> str:
    from .. import ai_ops, dev
    r = dev.request_ai(c.conn, p["request_no"], c.today, note=p.get("note") or "")
    return (f"{r.label} 해석을 {r.job_date:%Y%m%d}-{ai_ops.job_label(r.job_no)}로 맡겼어요. AI 작업자가 소스·스펙을 읽고"
            " 해석서를 쓰면 ✦ AI 해석 탭에 나와요 (코드는 고치지 않아요).")


def _dev_design(c: ActionContext, p) -> str:
    from .. import dev
    r = dev.design(c.conn, p["request_no"], p["body"], c.today, interpretation=p.get("interpretation"),
                   option=p.get("option_no"))
    return f"{r.label} 설계를 확정했어요. 다음은 '개발 시작'이에요."


def _dev_develop(c: ActionContext, p) -> str:
    from .. import dev
    r = dev.develop(c.conn, p["request_no"], c.today, pr_no=p.get("pr_no"), branch=p.get("branch") or "",
                    message=p.get("message") or "")
    return f"{r.label} 개발을 시작했어요. 끝나면 '테스트 요청'으로 검수자에게 맡겨요."


def _dev_test_request(c: ActionContext, p) -> str:
    from .. import dev
    r = dev.request_test(c.conn, p["request_no"], c.today, tester=p.get("tester"), message=p.get("message") or "")
    return f"{r.label} 테스트를 {r.tester}에게 요청했어요. 통과·반려는 검수자가 개발 요청(STP-9500)에서 해요."


def _dev_test(passed: bool):
    def run(c: ActionContext, p) -> str:
        from .. import dev
        r = dev.test_result(c.conn, p["request_no"], passed, p.get("message") or "", c.today)
        return (f"{r.label} 테스트를 통과시켰어요. 배포 승인권자가 승인하면 운영에 배포해요." if passed
                else f"{r.label} 테스트를 반려했어요. IT가 고쳐서 다시 테스트를 요청해요.")
    return run


def _dev_evidence(c: ActionContext, p) -> str:
    from .. import dev
    from .transactions import coded
    kind = coded(dev.EVIDENCE, p["kind"]) or ""
    if kind == "FILE":
        raise ActionError("첨부 파일은 명령으로 남겨요: dev evidence DR-0000 FILE --file 경로 (sha256으로 묶여요)")
    dev.add_evidence(c.conn, p["request_no"], kind, c.today, title=p.get("title") or "", body=p.get("body") or "",
                     url=p.get("url") or "")
    return f"{dev.label(p['request_no'])}에 {dev.EVIDENCE[kind]}을 남겼어요 (고치거나 지울 수 없어요)."


# ---------- 단기금융 (STP-1280, R-164·R-167): 명령 창의 `term` 명령과 같은 함수예요 ----------
# 가입·이율·기준가·상환·환매는 원장 이벤트(전표)가 되고, 상품 추가와 자산현황 맞춰 보기는 원장 밖 표에 남아요.

def _term_right(c: ActionContext) -> None:
    if approval.has_users(c.conn):
        approval.require(c.conn, approval.actor(), "ORDER_WRITE", c.account_id, c.today)


def _term_do(c: ActionContext, do):
    from ..ledger import BehindBooksError, CashError, ClosedDayError, TermError
    _term_right(c)
    try:
        return do(load_books(c.conn, c.calendar, c.fees, c.account_id))
    except (TermError, CashError, ClosedDayError, BehindBooksError) as e:
        raise ActionError(f"기록하지 않았어요: {e}") from e


def _term_product_add(c: ActionContext, p) -> str:
    from .. import term_products as tp
    from ..ledger import TermError
    _term_right(c)
    try:
        got = tp.register(c.conn, p["kind"], p["name"], approval.actor())
    except TermError as e:
        raise ActionError(str(e)) from e
    return f"단기금융 상품 {got.product_id} {got.name}({got.kind_name})을 등록했어요. 계약 탭에서 이 상품으로 가입을 추가해요."


def _term_place(c: ActionContext, p) -> str:
    from .. import term_products as tp
    day = p.get("date") or c.today
    h = _term_do(c, lambda books: tp.place(books, c.conn, day, p["product_id"], p["amount"], p.get("rate"),
                                           p.get("maturity"), p.get("maturity_amount"), None, p.get("units")))
    tail = f", {h.units:,}좌" if h.is_fund else (f", 만기 {h.maturity}" if h.maturity else ", 수시")
    return f"{day} 가입 {h.holding_id}: {h.principal:,}원{tail}. 증권예치금에서 나갔고 전표가 만들어졌어요."


def _term_rate(c: ActionContext, p) -> str:
    from .. import term_products as tp
    day = p.get("date") or c.today
    h = _term_do(c, lambda books: tp.set_rate(books, day, p["holding_id"], p["rate"]))
    return f"{h.holding_id} 약정 이율 {h.rate}%: {day}부터의 이자에 써요. 전표는 없어요."


def _term_price(c: ActionContext, p) -> str:
    from .. import term_products as tp
    day = p.get("date") or c.today
    h, amount = _term_do(c, lambda books: tp.price(books, day, p["holding_id"], p["price"]))
    if not amount:
        return f"{h.holding_id} 기준가 {h.price}: 평가금액 {h.value:,}원이 그대로라 전표 없이 기준가만 남겼어요."
    return f"{h.holding_id} 기준가 {h.price}: 평가금액 {h.value:,}원, 평가손익 {amount:+,}원을 전표로 잡았어요."


def _term_redeem(c: ActionContext, p) -> str:
    from .. import term_products as tp
    day = p.get("date") or c.today
    h, gross, tax = _term_do(c, lambda books: tp.redeem(books, day, p["holding_id"], p.get("principal"),
                                                         p.get("interest"), p.get("tax")))
    tail = "계약이 끝났어요" if h.closed_on else f"남은 원금 {h.principal:,}원"
    return f"{h.holding_id} 상환: 이자 {gross:,}원(원천징수 {tax:,}원)을 받았어요. {tail}."


def _term_fund_redeem(c: ActionContext, p) -> str:
    from .. import term_products as tp
    day = p.get("date") or c.today
    h, gain, tax = _term_do(c, lambda books: tp.redeem_fund(books, day, p["holding_id"], p.get("units"),
                                                             p["proceeds"], p.get("tax")))
    tail = "계약이 끝났어요" if h.closed_on else f"남은 {h.units:,}좌"
    return f"{h.holding_id} 환매: 손익 {gain:+,}원(원천징수 {tax:,}원). {tail}."


RECON_FIELDS = {"rp_note": "RP_NOTE", "bill": "BILL", "fund": "FUND", "els": "ELS", "other": "OTHER"}


def _asset_recon_typed(c: ActionContext, p) -> str:
    from .. import asset_recon as ar
    _term_right(c)
    day = p.get("base_date") or c.today
    typed = {g: p[k] for k, g in RECON_FIELDS.items() if p.get(k) is not None}
    if not typed:
        raise ActionError("증권사 화면의 금액을 하나 이상 넣어 주세요. 없는 자산은 0이에요")
    books = load_books(c.conn, c.calendar, c.fees, c.account_id)
    try:
        no = ar.record(c.conn, c.account_id, day, "MANUAL", ar.parse_typed(typed), books.ledger, approval.actor())
    except ar.AssetReconError as e:
        raise ActionError(str(e)) from e
    return ar.describe(ar.latest(c.conn, c.account_id, day))


def _asset_recon_broker(c: ActionContext, p) -> str:
    """'증권사에서 받기': KIS 투자계좌자산현황(CTRP6548R)을 받아 한 회차를 남겨요. 실전 계좌만 돼요."""
    from .. import asset_recon as ar
    from ..broker.kis import KisError
    _term_right(c)
    if c.broker is None:
        raise ActionError("이 화면은 증권사 연결 없이 열려 있어요. 증권사 화면(HTS 0891 계좌 자산비중)의 숫자를 '추가'로 "
                          "넣어 주세요. 아무것도 기록하지 않았어요.")
    books = load_books(c.conn, c.calendar, c.fees, c.account_id)
    client = c.broker(books, c.today)
    if not getattr(client, "asset_summary_supported", False):
        raise ActionError("연결된 증권사가 자산현황 조회를 주지 않아요(한국투자증권은 실전 계좌만). 증권사 화면(HTS 0891 "
                          "계좌 자산비중)의 숫자를 '추가'로 넣어 주세요. 아무것도 기록하지 않았어요.")
    try:
        amounts = ar.from_kis(client.get_asset_summary())
        ar.record(c.conn, c.account_id, c.today, "BROKER", amounts, books.ledger, approval.actor())
    except KisError as e:
        raise ActionError(f"증권사 조회가 실패했어요: {e}. 잠시 뒤 다시 눌러 주세요. 아무것도 기록하지 않았어요.") from e
    except ar.AssetReconError as e:
        raise ActionError(str(e)) from e
    return ar.describe(ar.latest(c.conn, c.account_id, c.today))


ACTIONS: dict[str, Action] = {a.tx_id: a for a in [
    Action("STP2400U01", "일 마감 실행", {"day": "date", "closes": "text", "skip_missed": "bool"}, _daily,
           optional=("closes", "skip_missed"),
           audit="DAILY", target=("day",)),
    Action("STP2400U02", "장부 마감", {"day": "date"}, _close, audit="CLOSE", target=("day",)),
    Action("STP2100U01", "불일치 원인 판단", {"result_id": "int", "cause": "text", "note": "text"}, _resolve,
           audit="RESOLVE", target=("result_id",)),
    Action("STP4400U01", "계좌 등록", {"company_id": "text", "alias": "text", "credential_ref": "text"}, _account_add,
           audit="ACCOUNT_ADD", target=("alias",)),
    Action("STP4400U03", "계좌 배분 여부 변경", {"account_id": "text", "uses_books": "text", "reason": "text"},
           _account_allocation, audit="ACCOUNT_ALLOCATION", target=("account_id",), account="account_id"),
    Action("STP4400U02", "계좌 상태 변경", {"account_id": "text", "status": "text", "effective_from": "date",
                                       "reason": "text"}, _account_status, optional=("effective_from",),
           audit="ACCOUNT_STATUS", target=("account_id",), account="account_id"),
    Action("STP4410U01", "장부 추가", {"purpose": "text", "name": "text", "fund_source": "text"}, _book_add,
           optional=("fund_source",), audit="BOOK_ADD", target=("name",), writer=False),
    Action("STP4410U02", "배분 비율표 추가", {"name": "text", "books": "text", "make_default": "bool"}, _ratio_add,
           optional=("make_default",), audit="RATIO_ADD", target=("name",), writer=False),
    Action("STP4410U03", "기본 비율표로", {"ratio_id": "text"}, _ratio_default,
           audit="RATIO_DEFAULT", target=("ratio_id",), writer=False),
    Action("STP4410U04", "기본 비율표 없앰", {}, _ratio_no_default, audit="RATIO_DEFAULT", writer=False),
    Action("STP1220U01", "미배분 체결 규칙 확정", {"exec_id": "text", "reason": "text"}, _fill_assign,
           audit="FILL_ASSIGN", target=("exec_id",), writer=False),
    Action("STP1220U02", "배분 정정 요청", {"exec_id": "text", "from_book": "text", "to_book": "text", "qty": "int",
                                       "reason": "text"}, _fix_request,
           audit="FIX_REQUEST", target=("exec_id",), writer=False),
    Action("STP1220U03", "배분 정정 승인", {"fix_date": "date", "fix_no": "int", "reason": "text"}, _fix_decide(True),
           optional=("reason",), audit="FIX_APPROVE", target=("fix_date", "fix_no"), writer=False),
    Action("STP1220U04", "배분 정정 반려", {"fix_date": "date", "fix_no": "int", "reason": "text"}, _fix_decide(False),
           audit="FIX_REJECT", target=("fix_date", "fix_no"), writer=False),
    Action("STP3400U01", "장부 간 대체 요청", {"from_book": "text", "to_book": "text", "amount": "int", "memo": "text"},
           _book_move_request, audit="BOOK_CASH_MOVE_REQUEST", target=("from_book", "to_book"), writer=False),
    Action("STP3400U02", "장부 간 대체 승인", {"move_date": "date", "move_no": "int", "reason": "text"},
           _book_move_decide(True), optional=("reason",), audit="BOOK_CASH_MOVE", target=("move_date", "move_no")),
    Action("STP3400U03", "장부 간 대체 반려", {"move_date": "date", "move_no": "int", "reason": "text"},
           _book_move_decide(False), audit="BOOK_CASH_MOVE_REJECT", target=("move_date", "move_no"), writer=False),
    Action("STP5300U06", "장부 지침 매핑", {"book_id": "text", "guide_id": "text", "effective_from": "date",
                                       "reason": "text"}, _book_guide, optional=("guide_id", "effective_from"),
           audit="BOOK_GUIDE", target=("book_id",), writer=False),
    Action("STP4410U05", "비율표 사용 중지", {"ratio_id": "text"}, _ratio_stop,
           audit="RATIO_STOP", target=("ratio_id",), writer=False),
    Action("STP4420U01", "법인 등록", {"alias": "text", "erp_code": "text"}, _company_add,
           optional=("erp_code",), audit="COMPANY_ADD", target=("alias",)),
    Action("STP4420U02", "ERP 회사코드 지정", {"company_id": "text", "erp_code": "text", "effective_from": "date",
                                          "reason": "text"}, _company_erp_code, optional=("effective_from",),
           audit="COMPANY_ERP_CODE", target=("company_id",)),
    Action("STP4420U03", "법인 정보 변경", {"company_id": "text", "legal_name": "text", "biz_reg_no": "text",
                                       "fiscal_end_month": "int", "effective_from": "date", "reason": "text"},
           _company_profile, optional=("legal_name", "biz_reg_no", "fiscal_end_month", "effective_from"),
           audit="COMPANY_PROFILE", target=("company_id",)),
    Action("STP4420U04", "계좌 법인 매핑", {"company_id": "text", "map_accounts": "text"}, _accounts_map,
           audit="ACCOUNT_COMPANY", target=("map_accounts",)),
    Action("STP4420U05", "계좌 법인 매핑 삭제", {"company_id": "text", "unmap_accounts": "text"}, _accounts_unmap,
           audit="ACCOUNT_COMPANY", target=("unmap_accounts",)),
    Action("STP4420U06", "법인 장부 추가", {"account_id": "text", "purpose": "text", "name": "text", "fund_source": "text"},
           _mapping_book_add, optional=("fund_source",), audit="BOOK_ADD", target=("name",), writer=False),
    Action("STP4420U07", "장부 계좌 매핑", {"account_id": "text", "map_books": "text"}, _books_map,
           audit="BOOK_MAP", target=("map_books",), account="account_id", writer=False),
    Action("STP4420U08", "장부 계좌 매핑 삭제", {"account_id": "text", "unmap_books": "text"}, _books_unmap,
           audit="BOOK_MAP", target=("unmap_books",), account="account_id", writer=False),
    Action("STP4700U01", "기관 등록", {"inst_type": "text", "inst_class": "text", "name": "text", "role": "text",
                                   "effective_from": "date"},
           _inst_add, optional=("effective_from",), audit="INST_ADD", target=("name",), writer=False),
    Action("STP4700U02", "기관 정보 변경", {"inst_id": "text", "name": "text", "effective_from": "date",
                                       "reason": "text"}, _inst_rename, optional=("effective_from",),
           audit="INST_PROFILE", target=("inst_id",), writer=False),
    Action("STP4700U03", "역할 지정", {"inst_id": "text", "role": "text", "state": "text", "effective_from": "date",
                                   "reason": "text"}, _inst_role, optional=("effective_from",),
           audit="INST_ROLE", target=("inst_id",), writer=False),
    Action("STP4700U04", "식별자 추가", {"inst_id": "text", "scheme": "text", "value": "text", "effective_from": "date",
                                    "reason": "text"}, _inst_id, optional=("effective_from",),
           audit="INST_ID", target=("inst_id",), writer=False),
    Action("STP4700U05", "종목 연결", {"inst_id": "text", "symbol": "text", "effective_from": "date", "reason": "text"},
           _inst_issuer, optional=("effective_from",), audit="INST_LINK", target=("inst_id",), writer=False),
    Action("STP4700U06", "상장 정보", {"inst_id": "text", "state": "text", "market": "text", "stock_code": "text",
                                   "effective_from": "date", "reason": "text"}, _inst_listing,
           optional=("effective_from", "market", "stock_code"), audit="INST_LISTING", target=("inst_id",),
           writer=False),
    Action("STP4700U07", "업종", {"inst_id": "text", "ksic_code": "text", "industry_name": "text",
                              "business_type": "text", "effective_from": "date", "reason": "text"}, _inst_industry,
           optional=("effective_from", "business_type"), audit="INST_INDUSTRY", target=("inst_id",), writer=False),
    Action("STP4701U01", "적용", {"load_id": "int"}, _inst_apply, audit="INST_LOAD_APPLY", target=("load_id",),
           writer=False),
    Action("STP4701U02", "버리기", {"load_id": "int", "reason": "text"}, _inst_discard,
           audit="INST_LOAD_DISCARD", target=("load_id",), writer=False),
    Action("STP4600U01", "코드 그룹 추가", {"name": "text", "description": "text"}, _group_add,
           optional=("description",), audit="CODE_GROUP_ADD", target=("name",)),
    Action("STP4600U02", "코드 추가", {"group_id": "text", "name": "text", "description": "text"},
           _code_add, optional=("description",), audit="CODE_ADD", target=("group_id", "name")),
    Action("STP4600U03", "코드명 변경", {"group_id": "text", "code": "text", "name": "text", "description": "text"},
           _code_rename, optional=("description",), audit="CODE_RENAME", target=("group_id", "code")),
    Action("STP4600U04", "코드 사용 여부 변경", {"group_id": "text", "code": "text", "in_use": "text"}, _code_use,
           audit="CODE_USE", target=("group_id", "code")),
    Action("STP4610U01", "용어 사전 단어 저장", {"word": "text", "abbr": "text", "english": "text"}, _word_set,
           optional=("english",), audit="CODE_ADD", target=("word",)),
    Action("STP4610U02", "용어 사전 단어 사용 여부", {"word": "text", "in_use": "text"}, _word_use,
           audit="CODE_USE", target=("word",)),
    Action("STP1320U01", "그룹 결재 요청", {"side": "text", "basis": "text", "basket": "text", "accounts": "text"},
           _group_request, optional=("basis",), audit="GROUP_ORDER", target=("accounts",), writer=False),
    Action("STP1210U01", "결재 요청", {"order_date": "date", "lines": "text", "picked": "text"}, _request_only,
           optional=("order_date",), audit="ORDER_REQUEST", target=("picked",), writer=False),
    Action("STP1210U02", "결재 요청하고 셀프 승인", {"order_date": "date", "lines": "text", "picked": "text"}, _request_send,
           optional=("order_date",), audit="ORDER_REQUEST", target=("picked",), writer=False),
    Action("STP1230U01", "결재 요청 (장부 배분)", {"order_date": "date", "lines": "text", "picked": "text", "ratio": "text"}, _request_only,
           optional=("ratio", "order_date"), audit="ORDER_REQUEST", target=("picked",), writer=False),
    Action("STP1230U02", "결재 요청하고 셀프 승인 (장부 배분)", {"order_date": "date", "lines": "text", "picked": "text", "ratio": "text"},
           _request_send, optional=("ratio", "order_date"), audit="ORDER_REQUEST", target=("picked",), writer=False),
    Action("STP5100U01", "승인", {"picked": "text"}, _approve, audit="ORDER_APPROVE", target=("picked",), writer=False),
    Action("STP5100U02", "반려", {"picked": "text", "reason": "text"}, _reject,
           audit="ORDER_REJECT", target=("picked",), writer=False),
    Action("STP5100U03", "요청 취소", {"picked": "text", "reason": "text"}, _cancel_requests, optional=("reason",),
           audit="ORDER_REQUEST_CANCEL", target=("picked",), writer=False),
    Action("STP2310U01", "평가가격 입력", {"symbol": "text", "base_date": "date", "price": "text", "price_type": "text",
                                     "note": "text"}, _price_add, optional=("base_date", "price_type", "note"),
           audit="PRICE_ADD", target=("symbol",), writer=False),
    Action("STP2310U02", "평가가격 채택", {"price_id": "int", "reason": "text"}, _price_decide(True),
           audit="PRICE_DECIDE", target=("price_id",), writer=False),
    Action("STP2310U03", "평가가격 버림", {"price_id": "int", "reason": "text"}, _price_decide(False),
           audit="PRICE_DECIDE", target=("price_id",), writer=False),
    Action("STP2310U04", "전일 가격 이월", {"symbol": "text", "base_date": "date", "reason": "text"}, _price_carry,
           optional=("base_date",), audit="PRICE_ADD", target=("symbol",), writer=False),
    Action("STP1240U01", "채권 결재 요청", {"symbol": "text", "side": "text", "face": "int", "limit_price": "text",
                                       "book_id": "text"}, _bond_request_only, optional=("book_id",),
           audit="ORDER_REQUEST", target=("symbol",), writer=False),
    Action("STP1240U02", "채권 결재 요청하고 셀프 승인", {"symbol": "text", "side": "text", "face": "int",
                                                "limit_price": "text", "book_id": "text"}, _bond_request_send,
           optional=("book_id",), audit="ORDER_REQUEST", target=("symbol",), writer=False),
    Action("STP1240U03", "채권 요청 승인", {"request_key": "text"}, _bond_approve,
           audit="ORDER_APPROVE", target=("request_key",), writer=False),
    Action("STP1240U04", "채권 요청 반려", {"request_key": "text", "reason": "text"}, _bond_reject,
           audit="ORDER_REJECT", target=("request_key",), writer=False),
    Action("STP1240U05", "채권 요청 취소", {"request_key": "text", "reason": "text"}, _bond_cancel, optional=("reason",),
           audit="ORDER_REQUEST_CANCEL", target=("request_key",), writer=False),
    Action("STP1310U01", "바스켓 추가", {"name": "text", "note": "text", "basket": "text"}, _saved_basket_add,
           optional=("note",), audit="BASKET_SAVE", target=("name",), writer=False),
    Action("STP1310U02", "바스켓 수정", {"saved": "text", "name": "text", "note": "text", "basket": "text"},
           _saved_basket_edit, optional=("saved", "name", "note"), audit="BASKET_SAVE", target=("saved",), writer=False),
    Action("STP1310U03", "바스켓 삭제", {"saved": "text", "reason": "text"}, _saved_basket_remove,
           optional=("saved", "reason"), audit="BASKET_SAVE", target=("saved",), writer=False),
    Action("STP1240U06", "채권 주문 취소", {"request_key": "text"}, _bond_order_cancel,
           audit="ORDER_CANCEL", target=("request_key",)),
    Action("STP1280U01", "단기금융 가입", {"product_id": "text", "date": "date", "amount": "int", "rate": "text",
                                     "maturity": "date", "maturity_amount": "int", "units": "int"}, _term_place,
           optional=("date", "rate", "maturity", "maturity_amount", "units"), audit="TERM_RECORD",
           target=("product_id",)),
    Action("STP1280U02", "단기금융 이율 수정", {"holding_id": "text", "rate": "text", "date": "date"}, _term_rate,
           optional=("date",), audit="TERM_RECORD", target=("holding_id",)),
    Action("STP1280U03", "MMF 기준가 반영", {"holding_id": "text", "price": "text", "date": "date"}, _term_price,
           optional=("date",), audit="TERM_RECORD", target=("holding_id",)),
    Action("STP1280U04", "단기금융 상환", {"holding_id": "text", "date": "date", "principal": "int", "interest": "int",
                                     "tax": "int"}, _term_redeem, optional=("date", "principal", "interest", "tax"),
           audit="TERM_RECORD", target=("holding_id",)),
    Action("STP1280U05", "MMF 환매", {"holding_id": "text", "date": "date", "units": "int", "proceeds": "int",
                                   "tax": "int"}, _term_fund_redeem, optional=("date", "units", "tax"),
           audit="TERM_RECORD", target=("holding_id",)),
    Action("STP1280U06", "단기금융 상품 추가", {"kind": "text", "name": "text"}, _term_product_add,
           audit="TERM_PRODUCT", target=("name",), writer=False),
    Action("STP1280U07", "자산현황 숫자 추가", {"base_date": "date", **dict.fromkeys(RECON_FIELDS, "int")},
           _asset_recon_typed, optional=("base_date", *RECON_FIELDS), audit="ASSET_RECON", writer=False),
    Action("STP1280U08", "증권사에서 자산현황 받기", {}, _asset_recon_broker, audit="ASSET_RECON", writer=False),
    Action("STP5100U04", "채권 요청 승인", {"request_key": "text"}, _bond_approve,
           audit="ORDER_APPROVE", target=("request_key",), writer=False),
    Action("STP5100U05", "채권 요청 반려", {"request_key": "text", "reason": "text"}, _bond_reject,
           audit="ORDER_REJECT", target=("request_key",), writer=False),
    Action("STP5200U01", "사용자 등록", {"user_id": "text", "name": "text", "dept": "text"}, _user_add,
           optional=("dept",), audit="USER_ADD", target=("user_id",), writer=False),
    Action("STP5200U02", "권한 부여", {"user_id": "text", "right_code": "text", "account_id": "text",
                                    "max_order_value": "int", "self_approve": "bool", "effective_from": "date",
                                    "reason": "text"}, _grant,
           optional=("account_id", "max_order_value", "self_approve", "effective_from"),
           audit="RIGHT_GRANT", target=("user_id",), account="account_id", writer=False),
    Action("STP5200U03", "권한 회수", {"user_id": "text", "right_code": "text", "account_id": "text",
                                    "effective_from": "date", "reason": "text"}, _revoke,
           optional=("account_id", "effective_from"),
           audit="RIGHT_REVOKE", target=("user_id",), account="account_id", writer=False),
    Action("STP5200U04", "사용자 정보 변경", {"user_id": "text", "name": "text", "dept": "text", "status": "text",
                                       "effective_from": "date", "reason": "text"}, _user_profile,
           optional=("name", "dept", "status", "effective_from", "reason"), audit="USER_SET", target=("user_id",),
           writer=False),
    Action("STP5200U05", "사용자 퇴사", {"user_id": "text", "effective_from": "date", "reason": "text"}, _user_retire,
           optional=("effective_from",), audit="USER_SET", target=("user_id",), writer=False),
    Action("STP5200U06", "권한 그룹 추가", {"name": "text", "description": "text"}, _role_add,
           optional=("description",), audit="ROLE_ADD", target=("name",), writer=False),
    Action("STP5200U07", "권한 그룹 변경", {"role_id": "text", "name": "text", "description": "text", "in_use": "text",
                                       "reason": "text"}, _role_edit,
           optional=("name", "description", "in_use", "reason"), audit="ROLE_SET", target=("role_id",), writer=False),
    Action("STP5200U08", "권한 그룹 사용 안 함", {"role_id": "text", "reason": "text"}, _role_stop,
           audit="ROLE_SET", target=("role_id",), writer=False),
    Action("STP5200U09", "화면 권한 변경", {"role_id": "text", "screens": "text", "access": "text", "reason": "text"},
           _role_screens, optional=("reason",), audit="ROLE_SCREEN", target=("role_id",), writer=False),
    Action("STP5200U10", "권한 그룹 배정", {"role_id": "text", "add_users": "text"}, _role_assign,
           audit="ROLE_ASSIGN", target=("role_id",), writer=False),
    Action("STP5200U11", "권한 그룹 배정 해제", {"role_id": "text", "remove_users": "text"}, _role_unassign,
           audit="ROLE_UNASSIGN", target=("role_id",), writer=False),
    Action("STP5200U12", "비밀번호 수정", {"user_id": "text", "password": "secret", "reason": "text"}, _user_password,
           optional=("reason",), audit="USER_PASSWORD", target=("user_id",), writer=False),
    Action("STP5200U13", "잠금 해제", {"user_id": "text", "reason": "text"}, _user_unlock,
           optional=("reason",), audit="USER_UNLOCK", target=("user_id",), writer=False),
    Action("STP5300U01", "지침 추가", {"name": "text", "description": "text"}, _guide_add,
           optional=("description",), audit="GUIDE_ADD", target=("name",), writer=False),
    Action("STP5300U02", "한도 변경", {"guide_id": "text", "kind": "text", "limit_value": "text",
                                    "effective_from": "date", "reason": "text"}, _guide_limit,
           optional=("limit_value", "effective_from"), audit="LIMIT_SET", target=("guide_id", "kind"), writer=False),
    Action("STP5300U04", "한도 종류 추가", {"name": "text", "measure": "text",
                                       "breach_value": "text", "breach_basis": "text", "sort_order": "int",
                                       "description": "text"}, _kind_add,
           optional=("breach_value", "breach_basis", "sort_order", "description"), audit="LIMIT_KIND_ADD",
           target=("name",), writer=False),
    Action("STP5300U05", "한도 종류 변경", {"kind_code": "text", "name": "text", "breach_value": "text",
                                       "breach_basis": "text", "in_use": "text", "sort_order": "int",
                                       "description": "text"}, _kind_set,
           optional=("name", "breach_value", "breach_basis", "in_use", "sort_order", "description"),
           audit="LIMIT_KIND_SET", target=("kind_code",), writer=False),
    Action("STP4500U01", "분개 모형 추가", {"base_code": "text", "name": "text", "asset_type": "text", "market": "text",
                                       "note": "text", "effective_from": "date", "reason": "text"}, _template_add,
           optional=("asset_type", "market", "note", "effective_from", "reason"), audit="TEMPLATE_ADD",
           target=("base_code",), writer=False),
    Action("STP4500U02", "분개 모형 수정", {"code": "text", "name": "text", "asset_type": "text", "market": "text",
                                       "note": "text", "effective_from": "date", "reason": "text"}, _template_set,
           optional=("name", "asset_type", "market", "note", "effective_from"), audit="TEMPLATE_SET",
           target=("code",), writer=False),
    Action("STP4500U03", "분개 모형 삭제", {"code": "text", "effective_from": "date", "reason": "text"}, _template_delete,
           optional=("effective_from",), audit="TEMPLATE_SET", target=("code",), writer=False),
    Action("STP4500U04", "분개 모형 줄 계정 수정", {"code": "text", "side": "text", "d_seq": "int", "c_seq": "int",
                                         "account_code": "text", "effective_from": "date", "reason": "text"},
           _template_line, optional=("d_seq", "c_seq", "effective_from"), audit="TEMPLATE_SET", target=("code",),
           writer=False),
    Action("STP4500U05", "세목 계정 추가", {"parent_code": "text", "name": "text", "reason": "text"}, _chart_add,
           optional=("reason",), audit="CHART_ACCOUNT_ADD", target=("parent_code",), writer=False),
    Action("STP4500U06", "계정 수정", {"code": "text", "name": "text", "reason": "text"}, _chart_set,
           audit="CHART_ACCOUNT_SET", target=("code",), writer=False),
    Action("STP4500U07", "계정 삭제", {"code": "text", "reason": "text"}, _chart_delete,
           audit="CHART_ACCOUNT_SET", target=("code",), writer=False),
    Action("STP5400U01", "보고함 기록", {"event_no": "text", "filed_on": "date", "dart_no": "text", "note": "text"},
           _disclose_file, optional=("note",), audit="DISCLOSE_FILE", target=("event_no",), writer=False),
    Action("STP5400U02", "보고 불필요 기록", {"event_no": "text", "note": "text"}, _disclose_skip,
           audit="DISCLOSE_SKIP", target=("event_no",), writer=False),
    Action("STP5400U03", "지금 다시 찾기", {"date_from": "date", "date_to": "date"}, _disclose_scan,
           optional=("date_from", "date_to"), audit="DISCLOSE_SCAN", writer=False),
    Action("STP5400U04", "기준선 추가", {"method": "text", "name": "text", "threshold_pct": "text",
                                     "step_pct": "text", "basis": "text", "due_kind": "text", "due_n": "int",
                                     "effective_from": "date", "reason": "text"}, _disclose_rule_add,
           optional=("step_pct", "effective_from", "reason"), audit="DISCLOSE_RULE_ADD", target=("name",),
           writer=False),
    Action("STP5400U05", "기준선 변경", {"rule_code": "text", "name": "text", "threshold_pct": "text",
                                     "step_pct": "text", "basis": "text", "in_use": "text", "effective_from": "date",
                                     "reason": "text"}, _disclose_rule_set,
           optional=("name", "threshold_pct", "step_pct", "basis", "in_use", "effective_from"),
           audit="DISCLOSE_RULE_SET", target=("rule_code",), writer=False),
    Action("STP5400U06", "기한 변경", {"rule_code": "text", "purpose": "text", "due_kind": "text", "due_n": "int",
                                   "effective_from": "date", "reason": "text"}, _disclose_due,
           optional=("effective_from",), audit="DISCLOSE_DUE_SET", target=("rule_code", "purpose"), writer=False),
    Action("STP5400U07", "보유 목적 변경", {"company_id": "text", "symbol": "text", "purpose": "text",
                                      "effective_from": "date", "reason": "text"}, _hold_purpose,
           optional=("symbol", "effective_from"), audit="HOLD_PURPOSE_SET", target=("company_id", "symbol"),
           writer=False),
    Action("STP5400U08", "특별관계자 보유 입력", {"company_id": "text", "symbol": "text", "holder": "text", "qty": "int",
                                         "effective_from": "date", "reason": "text"}, _related_holding,
           optional=("effective_from",), audit="RELATED_HOLDING_SET", target=("company_id", "symbol"), writer=False),
    Action("STP5300U03", "계좌 매핑", {"account_id": "text", "guide_id": "text", "effective_from": "date",
                                    "reason": "text"}, _guide_assign,
           optional=("guide_id", "effective_from"), audit="GUIDE_ASSIGN", target=("account_id",),
           account="account_id", writer=False),
    Action("STP4310U01", "자산군 정하기", {"symbol": "text", "class_code": "text", "subclass_code": "text",
                                     "effective_from": "date", "reason": "text"}, _class_set,
           optional=("subclass_code", "effective_from"), audit="ASSET_CLASS_SET", target=("symbol",), writer=False),
    Action("STP4310U02", "추천대로 정하기", {"symbol": "text", "effective_from": "date", "reason": "text"}, _class_hint,
           optional=("effective_from", "reason"), audit="ASSET_CLASS_SET", target=("symbol",), writer=False),
    Action("STP5300U07", "목표 자산배분 변경", {"guide_id": "text", "spec": "text", "effective_from": "date",
                                         "reason": "text"}, _targets_set,
           optional=("effective_from",), audit="TARGET_SET", target=("guide_id",), writer=False),
    Action("STP1120U01", "리밸런싱 결재 요청", {"scope": "text"}, _rebalance_request,
           optional=("scope",), audit="REBALANCE_RUN", writer=False),
    Action("STP1120U02", "종목 목표 변경", {"class_code": "text", "weights": "text", "effective_from": "date",
                                       "reason": "text"}, _symbol_targets_set,
           optional=("weights", "effective_from"), audit="TARGET_SET", target=("class_code",), writer=False),
    Action("STP1120U03", "리밸런싱 일정 변경", {"frequency": "text", "month_day": "text", "scope": "text",
                                          "effective_from": "date", "reason": "text"}, _schedule_set,
           optional=("month_day", "scope", "effective_from"), audit="REBALANCE_SCHEDULE", writer=False),
    Action("STP1120U04", "리밸런싱 일정 끄기", {"effective_from": "date", "reason": "text"}, _schedule_off,
           optional=("effective_from",), audit="REBALANCE_SCHEDULE", writer=False),
    Action("STP0200U01", "공지 추가", ANNOUNCE_PARAMS, _announce_add, optional=ANNOUNCE_OPTIONAL,
           audit="ANNOUNCE_RULE", target=("title",), writer=False),
    Action("STP0200U02", "공지 수정", {"rule_id": "text", **ANNOUNCE_PARAMS}, _announce_edit,
           optional=ANNOUNCE_OPTIONAL, audit="ANNOUNCE_RULE", target=("rule_id",), writer=False),
    Action("STP0200U03", "공지 삭제", {"rule_id": "text"}, _announce_remove, audit="ANNOUNCE_RULE",
           target=("rule_id",), writer=False),
    Action("STP0200U04", "거래시간 등록", {"trade_date": "date", "open_time": "text", "close_time": "text", "note": "text"},
           _hours_set, audit="MARKET_HOURS", target=("trade_date",), writer=False),
    Action("STP0200U05", "거래시간 지우기", {"trade_date": "date"}, _hours_clear, audit="MARKET_HOURS",
           target=("trade_date",), writer=False),
    Action("STP8100U01", "전략 추가", {"name": "text"}, _strategy_add, audit="STRATEGY_ADD", target=("name",),
           writer=False),
    Action("STP8100U02", "버전 추가", {"strategy_id": "text", "source_text": "text", "kind": "text", "symbols": "text",
                                   "cap": "text", "buffer_pp": "text", "band_pp": "text", "side": "text", "note": "text",
                                   "lookback_days": "text", "threshold_pct": "text"},
           _strategy_version, optional=("cap", "buffer_pp", "band_pp", "side", "note", "lookback_days", "threshold_pct"),
           audit="STRATEGY_VERSION",
           target=("strategy_id",), writer=False),
    Action("STP8100U03", "전략 승인 요청", {"strategy_id": "text", "version": "int"}, _strategy_event("REQUEST"),
           optional=("version",), audit="STRATEGY_REQUEST", target=("strategy_id", "version"), writer=False),
    Action("STP8100U04", "전략 승인", {"strategy_id": "text", "version": "int", "reason": "text"},
           _strategy_event("APPROVE"), optional=("version", "reason"), audit="STRATEGY_APPROVE",
           target=("strategy_id", "version"), writer=False),
    Action("STP8100U05", "전략 반려", {"strategy_id": "text", "version": "int", "reason": "text"},
           _strategy_event("REJECT"), optional=("version",), audit="STRATEGY_REJECT",
           target=("strategy_id", "version"), writer=False),
    Action("STP8100U06", "전략 중지", {"strategy_id": "text", "version": "int", "reason": "text"},
           _strategy_event("STOP"), optional=("version",), audit="STRATEGY_STOP",
           target=("strategy_id", "version"), writer=False),
    Action("STP8300U01", "전략 신호 결재 요청", {"strategy_id": "text"}, _strategy_signal_request,
           audit="STRATEGY_ORDER", target=("strategy_id",), writer=False),
    Action("STP8100U07", "AI 번역 맡기기", {"strategy_id": "text", "source_text": "text"},
           _ai_submit("TRANSLATE", "STP-8100"), audit="AI_REQUEST", target=("strategy_id",), writer=False),
    Action("STP8200U01", "전략 실험", {"strategy_id": "text", "version": "int", "date_from": "date", "date_to": "date",
                                   "capital": "int", "cost_bps": "text"}, _lab_run,
           optional=("version", "cost_bps"), audit="STRATEGY_BACKTEST", target=("strategy_id",), writer=False),
    Action("STP9100U01", "AI에게 맡기기", {"kind": "text", "prompt": "text", "strategy_id": "text"},
           _ai_submit(None, "STP-9100"), optional=("strategy_id",), audit="AI_REQUEST", writer=False),
    Action("STP9100U05", "간편 AI에 묻기", {"question": "text", "screen": "text", "context": "text", "short": "bool"},
           _quick_ask, optional=("screen", "context", "short"), audit="AI_REQUEST", writer=False),
    Action("STP9100U02", "AI 질문에 답 달기", {"job_date": "date", "job_no": "int", "text": "text"}, _ai_answer,
           audit="AI_REQUEST", target=("job_date", "job_no"), writer=False),
    Action("STP9100U03", "AI 작업 취소", {"job_date": "date", "job_no": "int"}, _ai_cancel,
           audit="AI_CANCEL", target=("job_date", "job_no"), writer=False),
    Action("STP9100U04", "AI 결과 검토", {"job_date": "date", "job_no": "int", "verdict": "text", "note": "text"},
           _ai_review, optional=("note",), audit="AI_REVIEW", target=("job_date", "job_no"), writer=False),
    Action("STP9200U01", "블록 요청 처리", {"request_id": "text", "status": "text", "note": "text"}, _block_status,
           optional=("note",), audit="BLOCK_STATUS", target=("request_id",), writer=False),
    Action("STP9300U01", "법인 AI 설정", {"company_id": "text", **{k: "bool" for k in SWITCHES}, "reason": "text"},
           _ai_setting, optional=SWITCHES, audit="AI_SETTING", target=("company_id",), writer=False),
    Action("STP9300U02", "킬 스위치 켜기", {"reason": "text"}, _ai_kill(True), audit="AI_KILL", writer=False),
    Action("STP9300U03", "킬 스위치 끄기", {"reason": "text"}, _ai_kill(False), audit="AI_KILL", writer=False),
    Action("STP9300U04", "위임 요청", {"strategy_id": "text", "daily_value": "int", "daily_orders": "int",
                                   "valid_from": "date", "valid_to": "date", "note": "text"}, _mandate_request,
           optional=("valid_from", "note"), audit="MANDATE_REQUEST", target=("strategy_id",), writer=False),
    Action("STP9300U05", "위임 승인", {"mandate_id": "text", "reason": "text"}, _mandate_act("APPROVE"),
           optional=("reason",), audit="MANDATE_APPROVE", target=("mandate_id",), writer=False),
    Action("STP9300U06", "위임 반려", {"mandate_id": "text", "reason": "text"}, _mandate_act("REJECT"),
           audit="MANDATE_REJECT", target=("mandate_id",), writer=False),
    Action("STP9300U07", "위임 해제", {"mandate_id": "text", "reason": "text"}, _mandate_act("REVOKE"),
           audit="MANDATE_REVOKE", target=("mandate_id",), writer=False),
    Action("STP9300U08", "위임 주문 사후 확인", {"trade_date": "date", "request_no": "int", "note": "text"},
           _mandate_confirm, optional=("note",), audit="MANDATE_CONFIRM", target=("trade_date", "request_no"),
           writer=False),
    Action("STP9500U01", "개발 요청", {"title": "text", "category": "text", "body": "text", "related": "text",
                                    "due_date": "date"}, _dev_add, optional=("related", "due_date"),
           audit="DEV_REQUEST", target=("title",), writer=False),
    Action("STP9500U02", "요청서 수정", {"request_no": "int", "title": "text", "category": "text", "body": "text",
                                     "related": "text", "due_date": "date"}, _dev_edit,
           optional=("related", "due_date"), audit="DEV_EDIT", target=("request_no",), writer=False),
    Action("STP9500U03", "요청 삭제", {"request_no": "int", "reason": "text"}, _dev_step("cancel", "요청을 거뒀어요 (취소)."),
           audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9500U04", "테스트 통과", {"request_no": "int", "message": "text"}, _dev_test(True),
           optional=("message",), audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9500U05", "테스트 반려", {"request_no": "int", "message": "text"}, _dev_test(False),
           audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9500U06", "종료", {"request_no": "int", "message": "text"}, _dev_step("close", "끝냈어요 (종료)."),
           optional=("message",), audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9500U07", "증적 추가", {"request_no": "int", "kind": "text", "title": "text", "body": "text",
                                   "url": "text"}, _dev_evidence, optional=("title", "body", "url"),
           audit="DEV_EVIDENCE", target=("request_no",), writer=False),
    Action("STP9510U01", "접수", {"request_no": "int", "assignee": "text", "message": "text"}, _dev_accept,
           optional=("assignee", "message"), audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9510U02", "보완 요청", {"request_no": "int", "reason": "text"},
           _dev_step("ret", "요청자에게 보완을 요청했어요. 요청자가 고치면 다시 요청돼요."), audit="DEV_STEP",
           target=("request_no",), writer=False),
    Action("STP9510U03", "반려", {"request_no": "int", "reason": "text"}, _dev_step("reject", "반려했어요."),
           audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9510U04", "요청 취소", {"request_no": "int", "reason": "text"}, _dev_step("cancel", "취소했어요."),
           audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9510U05", "AI 해석 맡기기", {"request_no": "int", "note": "text"}, _dev_ai, optional=("note",),
           audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9510U06", "해석 생략", {"request_no": "int", "reason": "text"},
           _dev_step("skip_ai", "AI 해석을 건너뛰었어요. 다음은 '설계 확정'이에요."), audit="DEV_STEP",
           target=("request_no",), writer=False),
    Action("STP9510U07", "설계 확정", {"request_no": "int", "interpretation": "int", "option_no": "int", "body": "text"},
           _dev_design, optional=("interpretation", "option_no"), audit="DEV_STEP", target=("request_no",),
           writer=False),
    Action("STP9510U08", "증적 추가", {"request_no": "int", "kind": "text", "title": "text", "body": "text",
                                   "url": "text"}, _dev_evidence, optional=("title", "body", "url"),
           audit="DEV_EVIDENCE", target=("request_no",), writer=False),
    Action("STP9510U09", "개발 시작", {"request_no": "int", "pr_no": "int", "branch": "text", "message": "text"},
           _dev_develop, optional=("pr_no", "branch", "message"), audit="DEV_STEP", target=("request_no",),
           writer=False),
    Action("STP9510U10", "테스트 요청", {"request_no": "int", "tester": "text", "message": "text"}, _dev_test_request,
           optional=("tester", "message"), audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9510U11", "배포 승인", {"request_no": "int", "message": "text"},
           _dev_step("approve_release", "배포를 승인했어요. 운영 폴더에서 dev deploy로 배포를 남겨요."),
           optional=("message",), audit="DEV_STEP", target=("request_no",), writer=False),
    Action("STP9300U09", "소스 반출 켜기", {"reason": "text"}, _ai_source(True), audit="AI_SOURCE", writer=False),
    Action("STP9300U10", "소스 반출 끄기", {"reason": "text"}, _ai_source(False), audit="AI_SOURCE", writer=False),
    Action("STP9400U01", "모델 변경", {"kind": "text", "model": "text", "effort": "text", "max_tokens": "int",
                                   "reason": "text"}, _ai_model, audit="AI_MODEL", target=("kind",), writer=False),
    Action("STP9400U02", "회귀 시험 맡기기", {"prompt": "text"}, _ai_submit("CHECK", "STP-9400"),
           audit="AI_REQUEST", target=("prompt",), writer=False),
    Action("STP9400U03", "AI 한도 추가", {"scope": "text", "scope_key": "text", "daily_calls": "int",
                                      "daily_cost_won": "int", "reason": "text"}, _ai_limit(False),
           optional=("scope_key", "daily_calls", "daily_cost_won"), audit="AI_LIMIT", target=("scope", "scope_key"),
           writer=False),
    Action("STP9400U04", "AI 한도 수정", {"scope": "text", "scope_key": "text", "daily_calls": "int",
                                      "daily_cost_won": "int", "reason": "text"}, _ai_limit(False),
           optional=("scope_key", "daily_calls", "daily_cost_won"), audit="AI_LIMIT", target=("scope", "scope_key"),
           writer=False),
    Action("STP9400U05", "AI 한도 풀기", {"scope": "text", "scope_key": "text", "reason": "text"}, _ai_limit(True),
           optional=("scope_key",), audit="AI_LIMIT", target=("scope", "scope_key"), writer=False),
]}


def run_action(tx_id: str, ctx: ActionContext, raw: dict) -> str:
    action = ACTIONS.get(tx_id)
    if action is None:
        raise ActionError(f"없는 처리 트랜잭션: {tx_id}")
    unknown = set(raw) - set(action.params)
    if unknown:
        raise ActionError(f"{tx_id}에 없는 입력 항목: {', '.join(sorted(unknown))}")
    params = {}
    for name, kind in action.params.items():
        v = raw.get(name)
        if isinstance(v, str):
            v = v.strip()
        if v in (None, ""):
            if action.required(name):
                raise ActionError(f"{name} 값을 넣어 주세요")
            continue
        try:
            params[name] = COERCE[kind](v)
        except (TypeError, ValueError) as e:
            raise ActionError(f"{name} 값이 올바르지 않아요: {v}") from e
    return action.run(ctx, params)
