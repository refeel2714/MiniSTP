"""Tradger AI 정체성 (12/12 사용자 결정: 공식 이름 'Tradger AI' = Trader + Ledger, AI는 뒤에 붙는 기능 이름).

로그인·비밀번호 변경 화면(R-155)의 HTML. 둘은 한 화면이에요(12/12 사용자 "굳이 이분화할 필요 없어"). 화면 서버의 CSP(script 없음, 인라인 스타일 없음)를 지켜서 폼만으로 동작해요.
그림(체결 → 전표 → AI 한 줄)은 컨셉 "체결이 곧 전표다"를 보여 주는 예시이고 DB를 읽지 않아요.
"""
import html

NAME = "Tradger AI"
WORD, SUFFIX = "Tradger", "AI"
TAGLINE = "체결이 곧 전표다"
PITCH = "법인 자금·투자 부서를 위한 AI 장부. 체결 순간 분개까지 만들고, 매일 증권사와 맞춰 봐요."
MARK = "/static/brand/tradger-mark.svg"

_e = html.escape


def wordmark(cls: str = "wordmark") -> str:
    return (f'<span class="{cls}"><img class="mark" src="{MARK}" alt="" width="28" height="28">'
            f'<span class="word">{WORD}</span><span class="ai">{SUFFIX}</span></span>')


def _flow() -> str:
    """정체성 한 줄: 체결 한 건이 그 자리에서 전표가 되고, AI가 그 뜻을 말로 풀어요 (예시, DB를 읽지 않아요)."""
    steps = [("fill", "체결", "삼성전자 10주 매수"),
             ("post", "전표", "차) 금융자산 / 대) 예치금"),
             ("ask", "AI", "증권사 잔고와 맞아요")]
    return ('<ol class="flow" aria-label="체결이 전표가 되고 AI가 설명하는 예시">'
            + "".join(f'<li class="{k}"><b>{t}</b><span>{_e(x)}</span></li>' for k, t, x in steps) + "</ol>")


def _page(env_name: str, card: str, below: str = "") -> str:
    """로그인과 비밀번호 변경은 같은 한 화면이에요: 위는 정체성(로고·한 줄·흐름), 가운데 카드만 단계에 따라 바뀌어요."""
    return (f'<main class="login"><div class="stage">'
            f'<header class="brandhead">{wordmark("wordmark big")}<span class="envtag">{_e(env_name)}</span></header>'
            f'<h1 class="tagline">{TAGLINE}</h1><p class="pitch">{_e(PITCH)}</p>{_flow()}'
            f'{card}{below}'
            '<ul class="pillars"><li><b>원장</b>append-only 원장과 장부 배분</li>'
            '<li><b>대사</b>매일 증권사·월말 ERP</li><li><b>AI</b>묻고 답하고 화면으로 이동</li></ul>'
            '</div></main>')


def _steps(now: int) -> str:
    """첫 로그인: 같은 카드에서 ① 로그인 → ② 새 비밀번호."""
    names = ("로그인", "새 비밀번호")
    return ('<ol class="steps">' + "".join(
        f'<li class="{"done" if i < now else "now" if i == now else ""}"><i>{"✓" if i < now else i + 1}</i>{n}</li>'
        for i, n in enumerate(names)) + "</ol>")


def login_page(*, token: str, nxt: str, env_name: str, error: str | None = None, user_id: str = "",
               quick: list[dict] | None = None, quick_password: str | None = None) -> str:
    """로그인. `quick`: 샘플 DB에서만 보이는 '샘플 사용자로 바로 들어가기' (id, name, dept, roles)."""
    err = f'<p class="err" role="alert">{_e(error)}</p>' if error else ""
    quick_html = ""
    if quick and quick_password:
        items = "".join(
            f'<li><form method="post" action="/login"><input type="hidden" name="token" value="{_e(token)}">'
            f'<input type="hidden" name="next" value="{_e(nxt)}"><input type="hidden" name="user_id" value="{_e(u["id"])}">'
            f'<input type="hidden" name="password" value="{_e(quick_password)}">'
            f'<button type="submit" title="{_e(u["id"])}{" · " + _e(u["dept"]) if u.get("dept") else ""}">'
            f'<b>{_e(u["name"])}</b><em>{_e(u.get("roles") or "권한 그룹 없음")}</em></button></form></li>' for u in quick)
        quick_html = (f'<section class="quick" aria-label="샘플 사용자로 바로 들어가기"><h2>샘플 사용자로 바로 들어가기'
                      f'<span>비밀번호는 모두 <code>{_e(quick_password)}</code></span></h2><ul>{items}</ul></section>')
    card = (f'<form class="card" method="post" action="/login" autocomplete="on">'
            f'<h2>로그인</h2>{err}'
            f'<input type="hidden" name="token" value="{_e(token)}"><input type="hidden" name="next" value="{_e(nxt)}">'
            f'<label>아이디<input name="user_id" value="{_e(user_id)}" autocomplete="username" required maxlength="64"'
            f' autofocus spellcheck="false"></label>'
            f'<label>비밀번호<input name="password" type="password" autocomplete="current-password" required maxlength="128">'
            f'</label><button class="go" type="submit">로그인</button>'
            f'<p class="note">5번 틀리면 잠겨요. 비밀번호를 잊었으면 권한 관리자에게 새 비밀번호를 요청하세요.</p></form>')
    return _page(env_name, card, quick_html)


def password_page(*, token: str, user_id: str, name: str | None, must_change: bool, env_name: str,
                  error: str | None = None) -> str:
    """비밀번호 변경. 첫 로그인이면 로그인 카드가 그 자리에서 둘째 단계로 넘어간 모양이에요."""
    err = f'<p class="err" role="alert">{_e(error)}</p>' if error else ""
    who = f'<p class="who"><b>{_e(name or user_id)}</b> {_e(user_id)}</p>'
    if must_change:
        head = (f'{_steps(1)}<h2>새 비밀번호 정하기</h2>{who}'
                '<p class="sub">관리자가 정해 준 비밀번호로 들어왔어요. 본인만 아는 비밀번호로 바꾸면 바로 시작해요.</p>')
        foot = (f'<button class="link" type="submit" form="leave">다른 아이디로 들어가기</button>')
    else:
        head = f'<h2>비밀번호 변경</h2>{who}'
        foot = '<a class="link" href="/">바꾸지 않고 돌아가기</a>'
    card = (f'<form class="card" method="post" action="/password">{head}{err}'
            f'<input type="hidden" name="token" value="{_e(token)}">'
            f'<input type="hidden" name="user_id" value="{_e(user_id)}" autocomplete="username">'
            f'<label>{"받은 비밀번호" if must_change else "지금 비밀번호"}<input name="current" type="password"'
            f' autocomplete="current-password" required maxlength="128" autofocus></label>'
            f'<label>새 비밀번호<input name="new" type="password" autocomplete="new-password" required maxlength="128"></label>'
            f'<label>새 비밀번호 확인<input name="confirm" type="password" autocomplete="new-password" required'
            f' maxlength="128"></label><button class="go" type="submit">{"바꾸고 시작하기" if must_change else "바꾸기"}</button>'
            f'<p class="note">8자 이상, 영문과 숫자를 함께, 아이디는 넣지 않아요.</p>{foot}</form>'
            + (f'<form id="leave" method="post" action="/logout" hidden><input type="hidden" name="token" value="{_e(token)}">'
               '</form>' if must_change else ""))
    return _page(env_name, card)
