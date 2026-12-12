"""Tradger AI 정체성 (12/12 사용자 결정: 공식 이름 'Tradger AI' = Trader + Ledger, AI는 뒤에 붙는 기능 이름).

로그인·비밀번호 변경 화면(R-154)의 HTML. 화면 서버의 CSP(script 없음, 인라인 스타일 없음)를 지켜서 폼만으로 동작해요.
그림(체결 → 전표 → AI 한 줄)은 컨셉 "체결이 곧 전표다"를 보여 주는 예시이고 DB를 읽지 않아요.
"""
import html

NAME = "Tradger AI"
WORD, SUFFIX = "Tradger", "AI"
TAGLINE = "체결이 곧 전표다"
PITCH = ("법인 자금·투자 부서를 위한 AI 장부예요. 체결 순간 분개까지 만들고, 매일 증권사와 맞춰 보고, "
         "궁금한 건 말로 물어요. 결재는 언제나 사람이 해요.")
MARK = "/static/brand/tradger-mark.svg"

_e = html.escape


def wordmark(cls: str = "wordmark") -> str:
    return (f'<span class="{cls}"><img class="mark" src="{MARK}" alt="" width="28" height="28">'
            f'<span class="word">{WORD}</span><span class="ai">{SUFFIX}</span></span>')


def _story() -> str:
    """왼쪽 그림: 체결 한 줄이 전표가 되고, AI가 그 뜻을 말로 풀어 주는 흐름."""
    rows = [
        ("fill", "체결", "09:12:04", "삼성전자 매수 10주 @ 71,200", "E0001-01"),
        ("post", "전표", "09:12:04", "차) FVPL 금융자산 712,000 / 대) 증권예치금 712,000", "FVPL 장부"),
        ("ask", "AI", "09:12:05", "이 체결은 보유 목적 FVPL 장부로 배분됐고, 오늘 증권사 잔고와 맞아요.", "간편 AI"),
    ]
    out = []
    for kind, tag, at, text, side in rows:
        out.append(f'<li class="{kind}"><b class="tag">{tag}</b><time>{at}</time>'
                   f'<span class="text">{_e(text)}</span><span class="side">{_e(side)}</span></li>')
    return '<ol class="story" aria-label="체결이 전표가 되고 AI가 설명하는 예시">' + "".join(out) + "</ol>"


def _brand_panel(env_name: str) -> str:
    return (f'<section class="brandside">{wordmark("wordmark big")}'
            f'<p class="envtag">{_e(env_name)}</p>'
            f'<h1 class="tagline">{TAGLINE}</h1><p class="pitch">{_e(PITCH)}</p>{_story()}'
            '<ul class="pillars"><li><b>원장</b>append-only 원장과 장부 배분</li>'
            '<li><b>대사</b>매일 증권사·월말 ERP</li><li><b>AI</b>묻고 답하고 화면으로 이동</li></ul></section>')


def login_page(*, token: str, nxt: str, env_name: str, error: str | None = None, user_id: str = "",
               quick: list[dict] | None = None, quick_password: str | None = None) -> str:
    """로그인 화면. `quick`: 샘플 DB에서만 보이는 '샘플 사용자로 바로 들어가기' (id, name, dept, roles)."""
    err = f'<p class="err" role="alert">{_e(error)}</p>' if error else ""
    quick_html = ""
    if quick and quick_password:
        items = "".join(
            f'<li><form method="post" action="/login"><input type="hidden" name="token" value="{_e(token)}">'
            f'<input type="hidden" name="next" value="{_e(nxt)}"><input type="hidden" name="user_id" value="{_e(u["id"])}">'
            f'<input type="hidden" name="password" value="{_e(quick_password)}">'
            f'<button type="submit"><b>{_e(u["name"])}</b><span>{_e(u["id"])}{" · " + _e(u["dept"]) if u.get("dept") else ""}'
            f'</span><em>{_e(u.get("roles") or "권한 그룹 없음")}</em></button></form></li>' for u in quick)
        quick_html = (f'<div class="quick"><h2>샘플 사용자로 바로 들어가기</h2><p>샘플 DB 비밀번호는 모두 '
                      f'<code>{_e(quick_password)}</code>예요. 사용자마다 권한 그룹이 달라 보이는 화면과 버튼이 달라요.</p>'
                      f'<ul>{items}</ul></div>')
    return (f'<main class="login">{_brand_panel(env_name)}<section class="formside">'
            f'<form class="card" method="post" action="/login" autocomplete="on">'
            f'<h2>로그인</h2><p class="sub">{NAME}에 오신 걸 환영해요.</p>{err}'
            f'<input type="hidden" name="token" value="{_e(token)}"><input type="hidden" name="next" value="{_e(nxt)}">'
            f'<label>아이디<input name="user_id" value="{_e(user_id)}" autocomplete="username" required maxlength="64"'
            f' autofocus spellcheck="false"></label>'
            f'<label>비밀번호<input name="password" type="password" autocomplete="current-password" required maxlength="128">'
            f'</label><button class="go" type="submit">로그인</button>'
            f'<p class="note">5번 틀리면 잠겨요. 비밀번호를 잊었으면 권한 관리자에게 새 비밀번호를 요청하세요.</p></form>'
            f'{quick_html}</section></main>')


def password_page(*, token: str, user_id: str, name: str | None, must_change: bool, env_name: str,
                  error: str | None = None) -> str:
    err = f'<p class="err" role="alert">{_e(error)}</p>' if error else ""
    why = ("관리자가 정해 준 비밀번호예요. 계속하려면 본인만 아는 비밀번호로 바꿔 주세요." if must_change
           else "지금 비밀번호를 확인한 뒤 새 비밀번호로 바꿔요.")
    back = "" if must_change else '<a class="back" href="/">바꾸지 않고 돌아가기</a>'
    return (f'<main class="login">{_brand_panel(env_name)}<section class="formside">'
            f'<form class="card" method="post" action="/password">'
            f'<h2>비밀번호 변경</h2><p class="sub">{_e(name or user_id)} ({_e(user_id)}) · {why}</p>{err}'
            f'<input type="hidden" name="token" value="{_e(token)}">'
            f'<input type="hidden" name="user_id" value="{_e(user_id)}" autocomplete="username">'
            f'<label>지금 비밀번호<input name="current" type="password" autocomplete="current-password" required'
            f' maxlength="128" autofocus></label>'
            f'<label>새 비밀번호<input name="new" type="password" autocomplete="new-password" required maxlength="128"></label>'
            f'<label>새 비밀번호 확인<input name="confirm" type="password" autocomplete="new-password" required'
            f' maxlength="128"></label><button class="go" type="submit">바꾸기</button>'
            f'<p class="note">8자 이상, 영문과 숫자를 함께, 아이디는 넣지 않아요.</p>{back}</form></section></main>')
