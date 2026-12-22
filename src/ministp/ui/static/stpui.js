/* STP-UI runtime: turns a resolved screen definition into a working screen.
 *
 * The runtime knows nothing about any one screen. Everything it draws comes from
 * the definition (conditions, grids, columns with labels from DB comments) and
 * everything it shows comes from read transactions (POST /api/tx/{id}).
 * A grid's 처리 buttons (top right of the grid) open an input window and call a
 * 처리 transaction (POST /api/action/{id}); an input that takes a code opens a
 * 찾기 팝업 to pick it from a list.
 * Keys: Enter in a condition = 조회, ↑/↓ moves the row (in a calendar ←/→ a day, ↑/↓ a week), Enter or double-click on
 * a row = move to the linked screen, Ctrl+Enter anywhere = 조회, F2 in an input
 * with a 찾기 button = open the list, Ctrl+K anywhere = 바로 가기 창 (a screen, or a code and the screen to open for it).
 * The left 메뉴트리 is the screen classification (대분류 > 중분류 > 화면) the server read from menu.yaml.
 * 알림: cards in the bottom right when something finishes (GET /api/live `notice`), and their list under the
 * 알림 button at the right end of the top bar (GET /api/notices). A card's link opens its screen at its row (?row=).
 */
(function () {
  "use strict";
  const DATA = JSON.parse(document.getElementById("stpui-data").textContent);
  // 날짜 기본값: today = 영업일, order_day = 지금 낼 수 있는 주문일(장 마감 전이면 오늘, 뒤면 다음 영업일, 12/6)
  const dayDefault = v => v === "today" ? DATA.today : v === "order_day" ? (DATA.order_day || DATA.today) : v;
  const app = document.getElementById("app");
  const WANT = { row: new URLSearchParams(location.search).get("row") };   // the row an 알림 opened this screen for
  const NUMERIC = new Set(["number", "money", "rate"]);
  const LEVELS = new Set(["class", "sub", "total"]);   // emphasis: rows drawn as 분류 합계(소계), 중간 소계 and 총합계 — never added into the 합계 line
  const nf = new Intl.NumberFormat("ko-KR");
  const rf = new Intl.NumberFormat("ko-KR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const pf = new Intl.NumberFormat("ko-KR", { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const dtf = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
  // 규칙 번호는 세 자리로 보여요 (12/12 사용자: R-37 → R-037, 스펙 문서의 번호와 같은 규칙)
  const ruleCode = t => String(t).replace(/R-0*(\d+)/g, (_, n) => "R-" + n.padStart(3, "0")).replace(/~0*(\d+)/g, (_, n) => "~" + n.padStart(3, "0"));
  const STATUS = {
    MATCH: "ok", ACCEPTED: "ok", FILLED: "ok", true: "ok",
    BREAK: "bad", REJECTED: "bad", false: "bad",
    RESOLVED: "warn", UNKNOWN: "warn", CANCELED: "warn", PENDING: "warn", "적용 중": "ok", "예정": "warn",
    OPEN: "ok", SUSPENDED: "warn", CLOSED: "bad",
    "일치": "ok", "불일치(판단함)": "warn", "불일치": "bad", "대사 없음": "miss",   // miss: something owed is not there
    "결제 완료": "ok", "결제 대기": "info", "체결 대기": "info", "부분 체결": "warn",   // info: on its way, nothing to do
    "접수 거부": "bad", "결제 지연": "bad", "접수 기록 없음": "miss",
    "높음": "bad", "보통": "warn", "낮음": "info", "철회": "warn",   // 공시 우선순위 (R-117)
    "받는 중": "ok", "갱신 멈춤": "warn", "직전 거래일": "info", "못 받음": "bad",   // 지수 (R-119)
    "정상": "ok", "주의": "warn", "확인 필요": "bad", "평가 전": "info",
    "보고 대기": "info", "기한 임박": "warn", "기한 지남": "bad", "보고함": "ok", "보고 불필요": "ok",   // 공시 (R-123)
    "완료": "ok", "대기": "info", "누락": "miss", "필수 완료": "ok", "모두 끝남": "ok", "진행 중": "info", "새 화면": "info", "중요": "bad", "안내": "info",
    RENAMED: "warn", DIFFERENT: "bad", DELISTED: "bad", MISSING: "miss",   // 종목 마스터 대조 (R-95)
    "등록": "info", "신규": "info", "변경": "warn", "빠짐": "miss", "상장폐지": "miss",
    "거래정지": "bad", "정리매매": "bad", "관리종목": "warn", "투자주의": "warn", "투자경고": "warn", "투자위험": "bad",
    "작성 중": "info", APPROVED: "info", SENT: "ok", SEND_FAILED: "bad", EXPIRED: "miss",   // 주문 결재 (R-100)
    "여유": "ok", "한도 근접": "warn", "초과": "bad", "한도 없음": "info", "주문마다": "info",   // 투자 지침 (R-107)
    "지침 없음": "miss", "개설 전": "miss", "내부": "info", "외부": "warn",
    "범위 안": "ok", "상한 초과": "bad", "하한 미달": "warn", "목표 없음": "info", "미분류": "miss",   // 목표 자산배분 (R-122)
    "지정": "ok", "자동(주권)": "info", "지난 목표": "miss",
    "결재 요청": "info", "낼 줄 없음": "warn", "못 함": "bad", "지난 일정": "miss",   // 정기 리밸런싱 (R-152)
    LOCKED: "warn", RETIRED: "miss", "잠김": "bad", "변경 필요": "warn", "미설정": "miss",   // 사용자 상태·로그인 (R-155·R-156)
    "종목 목표": "ok", "대표 종목": "info", "목표 밖": "miss", "정기": "info", "수동": "info",
    PREVIEW: "warn", APPLIED: "ok", DISCARDED: "miss", NEW: "info", CHANGE: "warn", UNMATCHED: "miss",   // 기관 외부 적재 (R-114)
    "운용 중": "ok", "승인 요청": "info", "반려": "bad", "중지": "warn", "끝남": "miss", "블록 대기": "warn",   // 전략 버전 (R-128, R-166)
    "신호 있음": "warn", "신호 없음": "ok", "요청함": "info", "계산 못 함": "bad",
    "결재 대기": "info", "승인": "info", "전송": "ok", "전송 실패": "bad", "만료": "miss", "취소": "warn",
    "결과 미확인": "bad",
    "처리 중": "info", "질문 있음": "warn", "실패": "bad", "채택": "ok", "보류": "warn", "기각": "miss",   // AI 작업 (R-129)
    "오류": "bad", "거절": "bad", "막음": "warn", "멈춤": "bad", "재개": "ok", "켜짐": "ok", "꺼짐": "miss",
    "운영": "ok", "있음": "ok", "없음": "miss", "설치됨": "ok", "같음": "ok", "다름": "bad", "건너뜀": "miss",
    "접수": "info", "검토 중": "info", "데이터 필요": "warn", "범위 밖": "miss", "개발 중": "info",   // 블록 요청서 (R-131)
    "승인 대기": "info", "시작 전": "info", "위임 중": "ok", "정지": "warn", "버전 바뀜": "miss", "해제": "miss",   // 위임 (R-132)
    "보완해 주세요": "warn", "테스트해 주세요": "warn", "확인해 주세요": "warn",   // 개발 요청 '지금' (R-158): 노란색은 내 차례
    "보유 중": "ok", "만기 지남": "warn", "차이": "bad", "참고": "info",   // 단기금융 계약·자산현황 맞춰 보기 (R-164, R-167)
    "IT 확인 대기": "info", "IT 검토 중": "info", "요청자 보완 중": "info", "테스트 중": "info", "배포 대기": "info", "배포됨": "ok",
  };
  // 검사 칸(check): 통과는 초록, 걸린 사유는 빨강, 아직 볼 것이 없는 칸은 색 없이
  const CHECK_QUIET = new Set(["", "선택 안 함", "보낸 요청", "없음"]);

  // ---------- account (다계좌) ----------
  // Every screen looks at one account, picked in the top bar and remembered in this browser.
  // The server gets it with every transaction; it never comes from a screen definition.
  const ACCOUNTS = DATA.accounts || [];
  // 코드명: a column that holds a 공통코드 is shown by the code's name; the code itself stays in the tooltip
  // and in the row (colour rules, links and buttons still read the code).
  const CODES = DATA.codes || {};
  function codeName(c, v) {
    const names = c && c.codes ? CODES[c.codes] : null;
    return names && v !== null && v !== undefined && Object.hasOwn(names, v) ? names[v] : null;
  }
  const ACCOUNT_KEY = "stpui.account";
  const ACCOUNT_STATUS = { SUSPENDED: "정지", CLOSED: "해지" };
  const knownAccount = id => ACCOUNTS.some(a => a.account_id === id);
  function rememberAccount(id) { try { localStorage.setItem(ACCOUNT_KEY, id); } catch (e) { /* private mode */ } }
  // 사람이 계좌 선택에서 고른 계좌: 그 계좌가 맞지 않는 화면이면 짝 화면으로 가요 (메뉴로 들어온 화면은 맞는 계좌로 바꿔 열어요)
  const PICKED_KEY = "stpui.account.picked";
  function pickAccount(id) {
    rememberAccount(id);
    try { sessionStorage.setItem(PICKED_KEY, "1"); } catch (e) { /* private mode */ }
    location.reload();
  }
  const ACCOUNT = (function () {
    const url = new URL(location.href), asked = url.searchParams.get("account");
    let saved = null;
    try { saved = localStorage.getItem(ACCOUNT_KEY); } catch (e) { /* private mode */ }
    if (asked !== null) {              // a link from the account list: take it, then keep the address clean
      url.searchParams.delete("account");
      history.replaceState(null, "", url.pathname + url.search);
      if (knownAccount(asked)) rememberAccount(asked);
    }
    return [asked, saved, DATA.default_account].find(knownAccount) || (ACCOUNTS[0] || {}).account_id || DATA.default_account;
  })();
  // 실전 테두리: the shell's environment or the picked account's (trading_accounts.env), whichever is live.
  // The server could only write the shell's into the page, because the account is picked in this browser.
  // A sample stays a sample whatever its accounts say.
  // 계좌가 쓰는 기능 (definitions.FEATURES): 화면에서 feature가 붙은 조건·그리드·열·입력 항목은 그 기능을 쓰는 계좌에서만 보여요.
  // 배분 장부를 쓰지 않는 계좌(기본 장부 하나)는 장부 칸·장부 배분 표·비율표 선택이 없는 단순한 화면이에요.
  const FEATURES = new Set(Object.entries((ACCOUNTS.find(a => a.account_id === ACCOUNT) || {}).features || {})
    .filter(([, on]) => on).map(([f]) => f));
  function featured(def) {
    const on = x => !x.feature || FEATURES.has(x.feature);
    const gone = [];
    const keep = (list, name) => list.filter(x => on(x) || (gone.push(name(x)), false));
    def.conditions = keep(def.conditions, c => "cond." + c.name);
    def.grids = keep(def.grids, g => "grid." + g.id);
    if (def.tabs) def.tabs = def.tabs.filter(t => def.grids.some(g => g.tab === t.id));   // 그리드가 모두 빠진 탭은 안 보여요
    for (const g of def.grids) {
      g.columns = keep(g.columns, c => `grid.${g.id}.col.${c.name}`);
      if (g.draft) g.draft.fields = g.draft.fields.filter(on);
      for (const b of g.actions || []) b.fields = b.fields.filter(on);
    }
    def.guide = (def.guide || []).filter(st => !gone.some(x => st.target === x || st.target.startsWith(x + ".")));
    return def;
  }
  const ACCOUNT_LIVE = DATA.env !== "sample" && (ACCOUNTS.find(a => a.account_id === ACCOUNT) || {}).env === "LIVE";
  if (ACCOUNT_LIVE && DATA.env !== "live") {
    DATA.env = "live";
    DATA.env_name = "실전";
    document.body.dataset.env = "live";
    document.title = "[실전] " + document.title;
  }
  // 계좌는 하나뿐이어도 늘 보여요: 주문·잔고·원장 화면이 모두 이 계좌 것이라서 (12/1 사용자)
  const accountLabel = a => `${a.account_id} ${a.alias}` + (a.company ? ` · ${a.company}` : "")
    + (ACCOUNT_STATUS[a.status] ? ` · ${ACCOUNT_STATUS[a.status]}` : "");
  function accountPicker() {
    if (!ACCOUNTS.length) return null;
    const label = accountLabel;
    const me = ACCOUNTS.find(a => a.account_id === ACCOUNT) || {};
    const title = `법인 ${me.company_id || ""} ${me.company || ""} · 주문·잔고·원장 모든 화면이 이 계좌를 보여줘요`;
    const cls = "acct" + (me.status && me.status !== "OPEN" ? " warn" : "");
    if (ACCOUNTS.length < 2) return h("span", { class: cls, title }, h("span", { text: "계좌" }), h("b", { id: "acct", text: label(me) }));
    const el = h("select", { id: "acct", "aria-label": "조회할 계좌" }, ACCOUNTS.map(a => h("option", {
      value: a.account_id, selected: a.account_id === ACCOUNT, text: label(a),
    })));
    el.addEventListener("change", () => pickAccount(el.value));
    return h("label", { class: cls, for: "acct", title }, h("span", { text: "계좌" }), el);
  }

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined) el.append(kid);
    return el;
  }
  const svg = (tag, attrs) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    return el;
  };

  // ---------- motion ----------
  // Motion only where it tells something (what changed, where a row went, which screen you came to).
  // Short (≤ 0.3 s), one easing curve, never in the way of the keyboard, off with "reduce motion".
  const REDUCED = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : { matches: true };
  const EASE = "cubic-bezier(.2, .8, .2, 1)";
  const still = () => REDUCED.matches;
  const anim = (el, frames, ms) => (still() || !el.animate) ? null : el.animate(frames, { duration: ms, easing: EASE });

  // Replace a box's content: its height glides to the new size and the new content fades up.
  function morph(box, render) {
    if (still() || !box.isConnected) return render();
    const h0 = box.offsetHeight;
    render();
    const h1 = box.offsetHeight;
    if (h0 && Math.abs(h0 - h1) > 2) {
      const prev = box.style.overflow;
      box.style.overflow = "hidden";
      const a = anim(box, [{ height: h0 + "px" }, { height: h1 + "px" }], 240);
      if (a) a.onfinish = a.oncancel = () => { box.style.overflow = prev; };
      else box.style.overflow = prev;
    }
    for (const k of box.children) {
      if (!k.classList.contains("selbar")) anim(k, [{ opacity: 0, transform: "translateY(4px)" }, { opacity: 1, transform: "none" }], 200);
    }
  }

  // FLIP: rows keep their identity (data-k) and slide from where they were to where they are.
  function flip(box, mutate) {
    if (still()) return mutate();
    const before = new Map([...box.querySelectorAll("tbody tr[data-k]")].map(tr => [tr.dataset.k, tr.getBoundingClientRect().top]));
    mutate();
    const rows = [...box.querySelectorAll("tbody tr[data-k]")];
    if (rows.length > 400) return;
    for (const tr of rows) {
      const t0 = before.get(tr.dataset.k);
      if (t0 === undefined) continue;
      const d = t0 - tr.getBoundingClientRect().top;
      if (Math.abs(d) <= 1) continue;
      if (Math.abs(d) > box.clientHeight) {   // from far off screen: arrive gently instead of streaking past
        anim(tr, [{ opacity: 0, transform: `translateY(${Math.sign(d) * 12}px)` }, { opacity: 1, transform: "none" }], 240);
      } else {
        anim(tr, [{ transform: `translateY(${d}px)` }, { transform: "none" }], 280);
      }
    }
  }

  // A number that changed counts to its new value instead of jumping.
  function roll(el, from, to, format) {
    if (still() || typeof from !== "number" || typeof to !== "number" || from === to) return;
    const t0 = performance.now(), dur = 450, final = el.textContent;
    const step = now => {
      const p = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - p, 3);
      const v = from + (to - from) * e;
      el.textContent = p < 1 ? fmt(format === "rate" ? v : Math.round(v), format) : final;
      if (p < 1) requestAnimationFrame(step);
    };
    el.textContent = fmt(from, format);
    requestAnimationFrame(step);
  }

  // ---------- server ----------
  async function post(url, payload, headers) {
    const r = await fetch(url, {
      method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, headers || {}),
      body: JSON.stringify(payload),
    });
    const body = await r.json().catch(() => ({ error: "응답을 읽지 못했어요 (HTTP " + r.status + ")" }));
    // 로그인 (R-156): 세션이 끝났으면 로그인 화면으로, 비밀번호를 바꿔야 하면 변경 화면으로
    if (body.login && r.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
    if (body.login && r.status === 403) location.href = "/password";
    if (!r.ok || body.error) throw new Error(body.error || "HTTP " + r.status);
    return body;
  }
  // 처리 버튼이 잠긴 까닭: 서버가 조회 전용으로 열렸거나, 이 사용자에게 이 화면의 처리 권한이 없어요 (R-155)
  const RO_WHY = DATA.ro_why || "조회 전용으로 열려 있어요. 처리하려면 ui --write 로 다시 열어 주세요.";
  const call = (tx, params) => post("/api/tx/" + tx, { params, account: ACCOUNT });   // 조회
  // 처리: only a page this server sent knows the token, so no other site can press a button.
  const act = (tx, params) => post("/api/action/" + tx, { params, account: ACCOUNT }, { "X-STPUI-Token": DATA.token });

  const TOAST_KEY = "stpui.toast";   // what a 처리 said, carried over a page reload
  function toast(text, bad = false) {
    let box = document.getElementById("toast");
    if (!box) { box = h("div", { id: "toast", role: "status", "aria-live": "polite" }); document.body.append(box); }
    const t = h("div", { class: "toast" + (bad ? " bad" : ""), text });
    box.append(t);
    setTimeout(() => t.remove(), bad ? 9000 : 5000);
  }

  // ---------- formatting ----------
  function fmt(v, format) {
    if (v === null || v === undefined || v === "") return "";
    if (typeof v === "boolean") return v ? "Y" : "N";   // 여부 칸은 Y/N (12/1 사용자 규칙)
    switch (format) {
      case "number": case "money": return nf.format(v);
      case "rate": return rf.format(v);
      case "date": return String(v).slice(0, 10);
      case "datetime": { const d = new Date(v); return isNaN(d) ? String(v) : dtf.format(d); }
      case "time": { const d = new Date(v); return isNaN(d) ? String(v) : dtf.format(d).slice(11); }
      case "json": return typeof v === "string" ? v : JSON.stringify(v);
      default: return String(v);
    }
  }
  // 바깥 링크: http(s) 주소만 새 창으로, 이 화면 정보를 넘기지 않게(noopener noreferrer). 다른 값은 글자로
  function outLink(v, text) {
    const s = v == null ? "" : String(v);
    if (!/^https?:\/\//i.test(s)) return document.createTextNode(s || "-");
    return h("a", { class: "olink", href: s, target: "_blank", rel: "noopener noreferrer", text: (text || s.replace(/^https?:\/\//i, "")) + " ↗",
      onclick: e => e.stopPropagation() });
  }
  // 화면코드 링크 (display: screen · tour, 화면 안내 STP-0100): 누르면 그 화면이 열려요. tour는 설명 단계를 바로 시작해요.
  // 이 사람이 볼 수 있는 화면은 DATA.menu에 있는 것뿐이라(화면 권한), 없으면 흐리게 두고 열지 않아요.
  function screenLink(v, tour) {
    const id = v == null ? "" : String(v);
    if (!/^STP-\d{4}$/.test(id)) return document.createTextNode(id || "");
    const m = DATA.menu.find(x => x.id === id);
    if (!m) return h("span", { class: "slink off", title: "이 화면을 볼 권한이 없어요", text: tour ? "권한 없음" : id });
    return h("a", { class: "slink" + (tour ? " tour" : ""), href: "/screen/" + id + (tour ? "?guide=1" : ""),
      title: tour ? `${id} ${m.title}을 열고 설명을 시작해요` : `${id} ${m.title} 열기`,
      text: tour ? "▶ 설명 보기" : id, onclick: e => e.stopPropagation(), ondblclick: e => e.stopPropagation() });
  }
  // 작은 창 칸 (display: pop): 칸에는 요약만, 누르면 그 행의 딸린 표({title, head, num, rows, foot})가 떠요.
  // 셀 하나는 글자이거나 [글자, 작은 글자]예요. 여러 값을 한 칸에 늘어놓지 않으려고 써요.
  function popCell(text, data) {
    if (!text || !data) return document.createTextNode(text || "");
    const b = h("button", { type: "button", class: "poplink", text, "aria-haspopup": "dialog",
      onclick: e => { e.stopPropagation(); const at = b.getBoundingClientRect(); popMenu(at.left, at.bottom + 4, [popTable(data)], { label: data.title, wide: true, above: at.height + 8 }); },
      ondblclick: e => e.stopPropagation() });
    return b;
  }
  function popTable(d) {
    const num = d.num || [];
    const cell = (v, i, tag) => h(tag, { class: num[i] ? "r" : null, scope: tag === "th" ? "col" : null },
      Array.isArray(v) ? [h("span", { text: v[0] }), h("span", { class: "csub", text: v[1] })] : (v ?? ""));
    return h("div", { class: "popt" }, h("div", { class: "psec", text: d.title || "" }),
      h("table", { class: "grid", "aria-label": d.title || "" },
        h("thead", {}, h("tr", {}, (d.head || []).map((v, i) => cell(v, i, "th")))),
        h("tbody", {}, (d.rows || []).map(r => h("tr", {}, r.map((v, i) => cell(v, i, "td"))))),
        d.foot ? h("tfoot", {}, h("tr", {}, d.foot.map((v, i) => cell(v, i, "td")))) : null));
  }
  function tone(v, rule, row) {
    if (rule === "verdict") return row && row.ok === true ? "st-ok" : row && row.ok === false ? "st-bad" : "";
    if (v === null || v === undefined) return "";
    if (rule === "sign") return v > 0 ? "up" : v < 0 ? "down" : "";
    if (rule === "side") return v === "BUY" ? "up" : v === "SELL" ? "down" : "";
    if (rule === "status") return STATUS[v] ? "st-" + STATUS[v] : "";
    if (rule === "check") return v === "통과" ? "st-ok" : CHECK_QUIET.has(String(v)) ? "" : "st-bad";
    return "";
  }

  // ---------- 셀 표시 유형 ----------
  // A column's `display` draws a small picture next to the value. The value is never replaced:
  // the number, the name and the code stay readable, the picture adds size, trend or state.
  const WEEK = ["월", "화", "수", "목", "금", "토", "일"];
  const HUES = 8;
  const ROUND = new Set(["STOCK", "ST"]);   // 주식(자산 유형 STOCK, 증권그룹 ST 주권)은 원, 그 밖(ETF, ETN ...)은 둥근 사각
  function hue(code) {
    let n = 0;
    for (const ch of String(code ?? "")) n = (n * 31 + ch.codePointAt(0)) % 9973;
    return n % HUES;   // the same code is the same colour on every screen
  }
  // 로고: the institutions with a picture in the PC's logo folder, and the instrument codes that show their issuer's.
  const LOGOS = DATA.logos || { inst: [], symbol: {} };
  const LOGO_INST = new Set(LOGOS.inst || []);
  function logoOf(code) {
    if (code === null || code === undefined) return null;
    const id = LOGO_INST.has(code) ? code : (LOGOS.symbol || {})[code];
    return id ? `/logo/${encodeURIComponent(id)}` : null;
  }
  function badge(r, c, cols) {
    const name = String(r[c.name] ?? "").trim();
    const code = c.code ? r[c.code] : null, kind = c.shape ? r[c.shape] : null;
    const kindName = codeName((cols || []).find(x => x.name === c.shape), kind) ?? kind;
    const mark = h("span", { class: `ib h${hue(code ?? name)} ${ROUND.has(kind) ? "round" : ""}`.trim(), "aria-hidden": "true",
      text: (Array.from(name)[0] || "?").toUpperCase() });
    const logo = logoOf(code);
    if (logo) {   // 법인 로고 (이 PC의 로고 폴더): the letter stays underneath if the picture does not load
      const img = h("img", { src: logo, alt: "", loading: "lazy" });
      img.addEventListener("error", () => img.remove());
      img.addEventListener("load", () => {   // 정사각에 가까운 아이콘은 배지를 꽉 채우고, 가로로 긴 로고는 여백을 두고 안에 맞춰요
        const r = img.naturalWidth / (img.naturalHeight || 1);
        mark.classList.add(r > 0.8 && r < 1.25 ? "fill" : "fit");
      });
      mark.classList.add("logo");
      mark.append(img);
    }
    const sub = [code, kindName].filter(v => v !== null && v !== undefined && v !== "").join(" · ");
    return h("div", { class: "ibox" }, mark,
      h("div", { class: "iname" }, h("b", { text: name || "-" }), sub ? h("span", { text: sub }) : null));
  }
  // A share of a whole: a rate as a percentage, or a quantity against the column that is its whole ("4 / 10").
  // A share of a whole (비중) is drawn against the largest share in the column (`top`), so 1~6% weights of a
  // hundred holdings still tell apart; the number stays the real share. A count against its own whole ("4 / 10") is not scaled.
  function meter(v, whole, top) {
    if (v === null || v === undefined) return h("span", { class: "none", text: "-" });
    const raw = whole === undefined ? Number(v) : (Number(whole) ? Number(v) / Number(whole) : 0);
    const share = whole === undefined && top ? raw / top : raw;
    const fill = h("i", { class: raw >= 1 ? "full" : null });
    fill.style.width = (Math.max(0, Math.min(1, share)) * 100).toFixed(1) + "%";
    return h("div", { class: "meter" }, h("span", { text: whole === undefined ? pf.format(v) : `${nf.format(v)} / ${nf.format(whole ?? 0)}` }),
      h("div", { class: "mtrack", "aria-hidden": "true" }, fill));
  }
  // 목표 막대 (R-122): 비중을 막대로, 목표는 검은 선, 하한~상한은 옅은 띠. 막대 끝은 이 목록의 가장 큰 값(비중·상한)이에요.
  function goalBar(v, goal, top) {
    if (v === null || v === undefined) return h("span", { class: "none", text: "-" });
    const [t, lo, up] = goal.map(x => (x === null || x === undefined ? null : Number(x)));
    const at = x => (Math.max(0, Math.min(1, top ? x / top : x)) * 100).toFixed(1) + "%";
    const fill = h("i", { class: t === null ? null : Number(v) > up ? "over" : Number(v) < lo ? "under" : "in" });
    fill.style.width = at(Number(v));
    const track = h("div", { class: "gtrack", "aria-hidden": "true" }, fill);
    if (t !== null) {
      const band = h("b", { class: "gband" });
      band.style.left = at(lo); band.style.width = `calc(${at(up)} - ${at(lo)})`;
      const mark = h("u", { class: "gmark" });
      mark.style.left = at(t);
      track.prepend(band); track.append(mark);
    }
    return h("div", { class: "goal", title: t === null ? "목표 없음" : `목표 ${pf.format(t)} · 범위 ${pf.format(lo)}~${pf.format(up)}` },
      h("span", { text: pf.format(v) + (t === null ? "" : ` / 목표 ${pf.format(t)}`) }), track);
  }
  // 진행 단계: a dot a step. done 끝 (filled) · now 진행 중 (ring) · stop 멈춤 (×) · wait 전 (hollow).
  const STEP_TEXT = { done: "끝", now: "진행 중", stop: "멈춤", wait: "전" };
  function steps(values, names) {
    const v = Array.isArray(values) ? values : [];
    if (!v.length) return h("span", { class: "none", text: "-" });
    const said = names.map((n, i) => `${n} ${STEP_TEXT[v[i]] || "?"}`);
    return h("div", { class: "steps", role: "img", "aria-label": said.join(", "), title: said.join(" → ") },
      v.map((st, i) => h("span", { class: `sd ${STEP_TEXT[st] ? st : "wait"}${i && v[i - 1] === "done" && (st === "done" || st === "now") ? " on" : ""}`,
        text: st === "stop" ? "×" : null })));
  }
  function spark(values) {
    const pts = (Array.isArray(values) ? values : []).map(Number).filter(Number.isFinite);
    if (pts.length < 2) return h("span", { class: "none", title: "종가가 이틀 치 이상 쌓이면 그려요", text: "-" });
    const W = 72, H = 20, P = 2.5, lo = Math.min(...pts), hi = Math.max(...pts), first = pts[0], last = pts[pts.length - 1];
    const x = i => P + i * (W - 2 * P) / (pts.length - 1);
    const y = v => hi === lo ? H / 2 : H - P - (v - lo) * (H - 2 * P) / (hi - lo);
    const s = svg("svg", { class: ("spark " + (last > first ? "up" : last < first ? "down" : "")).trim(), viewBox: `0 0 ${W} ${H}`,
      width: W, height: H, role: "img",
      "aria-label": `최근 ${pts.length}일 종가 ${nf.format(first)}에서 ${nf.format(last)}, 최저 ${nf.format(lo)} 최고 ${nf.format(hi)}` });
    const tip = svg("title", {}); tip.textContent = `최근 ${pts.length}일: ${nf.format(first)} → ${nf.format(last)} (최저 ${nf.format(lo)}, 최고 ${nf.format(hi)})`;
    s.append(tip, svg("polyline", { points: pts.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ") }),
      svg("circle", { cx: x(pts.length - 1).toFixed(1), cy: y(last).toFixed(1), r: 2 }));
    return s;
  }

  // ---------- 찾기 팝업 ----------
  // An input that takes a code gets a 찾기 button (F2): a list to pick from, narrowed as you type.
  // Typing the code directly still works; the list is help, not a gate.
  // 찾기 목록의 조건: 고정값에 같은 입력 창(또는 조회조건)의 다른 칸 값을 더해요 (from_form, 보유 명세의 법인 → 계좌 → 장부)
  function withForm(lk, fixed, form) {
    const params = Object.assign({}, fixed || {});
    Object.entries(lk.from_form || {}).forEach(([p, f]) => { if (form[f]) params[p] = form[f]; });
    return params;
  }
  function withLookup(input, lk, fixed, form, els, opts = {}) {
    const name = h("span", { class: "lkname" });
    if (lk.split_free) return freeSplit(input, lk, fixed, form, els);
    const put = (value, shown) => {
      input.value = value;
      name.textContent = shown;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.focus();
    };
    const open = () => lk.split
      ? openSplit(lk, fixed || {}, form ? form() : {}, input.value.trim(), put)
      : openLookup(lk, withForm(lk, fixed, form ? form() : {}), input.value.trim(),
          row => put(row[lk.value] ?? "", lk.shows ? (row[lk.shows] ?? "") : ""));
    input.addEventListener("keydown", e => {
      if (e.key === "F2" || (e.altKey && e.key === "ArrowDown")) { e.preventDefault(); open(); }
    });
    input.addEventListener("input", e => { if (e.isTrusted) { name.textContent = ""; name.classList.remove("miss"); } });   // typed over: that name is gone
    // 직접 친 코드도 찾기 목록에서 이름을 찾아 옆에 보여요. 목록에 없으면 그렇다고 말해요 (막지는 않아요: 서버가 다시 봐요).
    if (lk.shows && !lk.split && !Object.keys(lk.from_form || {}).length) input.addEventListener("change", () => {
      const v = input.value.trim();
      if (!v || name.textContent) return;
      findCode(lk, fixed || {}, v).then(row => {
        if (input.value.trim() !== v) return;
        name.textContent = row ? (row[lk.shows] ?? "") : "목록에 없어요";
        name.classList.toggle("miss", !row);
      }).catch(() => {});
    });
    const btn = findButton(lk.title + " (F2)", open);
    if (opts.quick) btn.tabIndex = -1;   // 그리드 새 행: Tab은 다음 칸으로, 찾기는 돋보기나 F2
    return h("span", { class: "lk" }, input, btn, name);
  }
  // 돋보기: 칸 안에서 찾기 팝업을 여는 단추 (칸에는 직접 쳐도 돼요)
  function findButton(title, open) {
    const b = h("button", { type: "button", class: "find icon", title, "aria-label": title, onclick: open });
    b.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="6.8" cy="6.8" r="4.6" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M10.3 10.3 14 14" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';
    return b;
  }
  // 찾기 목록은 한 화면에서 한 번만 읽어요 (같은 목록·같은 조건)
  const codeLists = new Map();
  function lookupRows(lk, fixed) {
    const k = lk.tx + JSON.stringify(fixed || {});
    if (!codeLists.has(k)) codeLists.set(k, call(lk.tx, fixed || {}).then(res => {
      const ds = res.datasets.main;
      return ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
    }).catch(e => { codeLists.delete(k); throw e; }));
    return codeLists.get(k);
  }
  async function findCode(lk, fixed, value) {
    const v = String(value).trim().toUpperCase();
    return (await lookupRows(lk, fixed)).find(r => String(r[lk.value] ?? "").toUpperCase() === v) || null;
  }

  // 합계가 정해지지 않은 나눠 담기 (장부 금액 R-120): 칸에는 'ID=금액/ID=금액' 대신 '장부 N개 · 합계' 요약만 보이고,
  // '설정'으로 창을 열어 행마다 적어요. sum_to 조건에는 합계를 넣고 잠가요(비우면 다시 풀어요).
  function splitText(text) {
    return (text || "").split(/[\/,\s]+/).filter(Boolean).map(x => x.split("=")).filter(([k, v]) => k && v)
      .map(([k, v]) => [k.toUpperCase(), Number(v)]);
  }
  function freeSplit(input, lk, fixed, form, els) {
    input.hidden = true;
    const unit = lk.split_unit || "";
    const shown = h("button", { type: "button", class: "lksum", title: lk.title + " (F2)" });
    const target = () => lk.sum_to && els ? els[lk.sum_to] : null;
    function show() {
      const got = splitText(input.value);
      const total = got.reduce((a, [, v]) => a + v, 0);
      shown.textContent = got.length ? `${lk.split_noun || "장부"} ${got.length}개 · ${nf.format(total)}${unit === "원" ? "" : unit}` : "정하지 않음";
      shown.classList.toggle("none", !got.length);
      const t = target();
      if (t) {
        if (got.length) t.value = String(total);
        t.readOnly = !!got.length;
        t.classList.toggle("summed", !!got.length);
        t.title = got.length ? `${lk.title} 합계예요. ${lk.title}을 비우면 다시 적을 수 있어요.` : "";
      }
    }
    const put = value => {
      input.value = value;
      show();
      (target() || input).dispatchEvent(new Event("input", { bubbles: true }));
      shown.focus();
    };
    const open = () => openSplit(lk, fixed || {}, form ? form() : {}, input.value.trim(), put);
    shown.addEventListener("click", open);
    shown.addEventListener("keydown", e => { if (e.key === "F2" || (e.altKey && e.key === "ArrowDown")) { e.preventDefault(); open(); } });
    show();
    return h("span", { class: "lk free" }, input, shown,
      h("button", { type: "button", class: "find", title: lk.title + " (F2)", onclick: open }, "설정"));
  }

  // 나눠 담기 팝업 (장부 배분 R-120): 행을 체크하고 행마다 수량을 적어요. 입력 창의 lk.split 항목(수량)을 나눈 값이
  // `ID=수량/ID=수량`으로 들어가요. 하나만 체크하면 수량을 비워도 전부, 아무것도 체크하지 않으면 비움(기본값).
  function openSplit(lk, fixed, form, typed, onPut) {
    if (lk.split_free) return openFreeSplit(lk, fixed, form, typed, onPut);
    const total = lk.split_total ?? Number(form[lk.split] || 0), unit = lk.split_unit || "주";
    const same = (a, b) => Math.round(a * 100) === Math.round(b * 100);   // 비율은 소수 둘째 자리까지
    const params = Object.assign({}, fixed);
    Object.entries(lk.from_form || {}).forEach(([p, f]) => { if (form[f]) params[p] = form[f]; });
    const had = Object.fromEntries(typed.split(/[\/,\s]+/).filter(Boolean).map(x => x.split("=")).map(([k, v]) => [k.toUpperCase(), Number(v)]));
    let rows = [];
    const checks = {}, qtys = {};
    const sum = h("span", { class: "count" });
    const err = h("div", { class: "ferr", role: "alert" });
    const box = h("div", { class: "lkbody" }, h("div", { class: "empty", text: "불러오는 중이에요" }));
    const ok = h("button", { type: "button", class: "primary", onclick: apply }, "적용");
    const dlg = h("dialog", { class: "dlg lookup", "aria-label": lk.title },
      h("div", { class: "dhead" }, h("h2", { text: lk.title + (total ? ` · ${nf.format(total)}${unit}` : "") }), sum,
        h("span", { class: "txid", title: "조회 트랜잭션", text: lk.tx })),
      box, err,
      h("div", { class: "dfoot" }, h("span", { class: "hint", text: lk.split_total ? `둘 이상 체크하고 합계 ${total}${unit}가 되게 적어요` : "하나만 체크하면 수량 전부 · 둘 이상이면 수량을 적어요 · 아무것도 체크하지 않으면 비워 둠" }),
        h("button", { type: "button", class: "ghost", onclick: () => dlg.close() }, "닫기"), ok));
    const picked = () => rows.filter(r => checks[r[lk.value]].checked);
    function amounts() {
      const on = picked();
      if (on.length === 1 && !qtys[on[0][lk.value]].value.trim()) return [[on[0], total]];
      return on.map(r => [r, Number(qtys[r[lk.value]].value || 0)]);
    }
    function recount() {
      const got = amounts().reduce((a, [, q]) => a + q, 0);
      const none = !picked().length;
      sum.textContent = none ? "체크 없음 (비워 둠)" : `합계 ${nf.format(got)}${unit} / ${nf.format(total)}${unit}`;
      const good = none || (same(got, total) && amounts().every(([, q]) => q > 0));
      sum.className = "count " + (good ? "st-ok" : "st-bad");
      ok.disabled = !good;
    }
    function apply() {
      const on = amounts();
      if (!on.length) { dlg.close(); return onPut("", ""); }
      const text = on.map(([r, q]) => `${r[lk.value]}=${q}`).join("/");
      dlg.close();
      onPut(text, on.length === 1 ? (on[0][0][lk.shows] ?? "") : `장부 ${on.length}개`);
    }
    dlg.addEventListener("close", () => dlg.remove());
    document.body.append(dlg);
    dlg.showModal();
    call(lk.tx, params).then(res => {
      const ds = res.datasets.main;
      rows = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      if (!rows.length) return box.replaceChildren(h("div", { class: "empty", text: "항목이 없어요" }));
      box.replaceChildren(h("table", { class: "grid", "aria-label": lk.title },
        h("thead", {}, h("tr", {}, h("th", { scope: "col", text: "" }),
          lk.columns.map(c => h("th", { scope: "col", class: c.align === "right" ? "r" : null, text: c.label })),
          h("th", { scope: "col", class: "r", text: lk.split_total ? `비율(${unit})` : "넣을 수량" }))),
        h("tbody", {}, rows.map(r => {
          const id = r[lk.value];
          checks[id] = h("input", { type: "checkbox", checked: id in had, "aria-label": id, onchange: recount });
          qtys[id] = h("input", { type: "number", min: lk.split_total ? "0.01" : "1", step: lk.split_total ? "0.01" : "1", class: "qty", value: id in had && Object.keys(had).length > 1 ? had[id] : "",
            oninput: () => { if (qtys[id].value) checks[id].checked = true; recount(); } });
          return h("tr", {}, h("td", {}, checks[id]),
            lk.columns.map(c => h("td", { class: c.align === "right" ? "r" : null, text: codeName(c, r[c.name]) ?? fmt(r[c.name], c.format) })),
            h("td", { class: "r" }, qtys[id]));
        }))));
      recount();
    }).catch(e => box.replaceChildren(h("div", { class: "err", role: "alert", text: e.message })));
  }

  // 합계가 정해지지 않은 나눠 담기 창: 행마다 값을 적고(비우면 빠짐), 적은 값의 합계가 곧 전체예요.
  function openFreeSplit(lk, fixed, form, typed, onPut) {
    const unit = lk.split_unit || "";
    const params = Object.assign({}, fixed);
    Object.entries(lk.from_form || {}).forEach(([p, f]) => { if (form[f]) params[p] = form[f]; });
    const had = Object.fromEntries(splitText(typed));
    let rows = [];
    const vals = {};
    const sum = h("span", { class: "count" });
    const foot = h("td", { class: "r" });
    const err = h("div", { class: "ferr", role: "alert" });
    const box = h("div", { class: "lkbody" }, h("div", { class: "empty", text: "불러오는 중이에요" }));
    const ok = h("button", { type: "button", class: "primary", onclick: apply }, "적용");
    const fill = lk.split_fill ? h("button", { type: "button", class: "ghost", disabled: true, onclick: () => {
      rows.forEach(r => { vals[r[lk.value]].value = r[lk.split_fill] ? nf.format(r[lk.split_fill]) : ""; }); recount();
    } }, "기본 비율표로 채우기") : null;
    const dlg = h("dialog", { class: "dlg lookup wide", "aria-label": lk.title },
      h("div", { class: "dhead" }, h("h2", { text: lk.title }), sum, h("span", { class: "txid", title: "조회 트랜잭션", text: lk.tx })),
      h("p", { class: "dnote", text: `행마다 이번에 쓸 ${lk.title}을 적어요. 비운 행은 빠지고, 적은 값의 합계가 전체예요. 모두 비우면 정하지 않은 채로 둬요.` }),
      box, err,
      h("div", { class: "dfoot" }, fill, h("span", { class: "hint", text: "" }),
        h("button", { type: "button", class: "ghost", onclick: () => dlg.close() }, "닫기"), ok));
    const entered = () => rows.map(r => [r, vals[r[lk.value]].value.replaceAll(",", "").trim()]).filter(([, v]) => v !== "");
    const comma = el => { const v = el.value.replaceAll(",", "").trim(); if (/^[0-9]+$/.test(v)) el.value = nf.format(Number(v)); };
    function recount() {
      const on = entered();
      const bad = on.filter(([, v]) => !/^[0-9]+$/.test(v) || Number(v) <= 0);
      const got = on.reduce((a, [, v]) => a + (Number(v) || 0), 0);
      sum.textContent = on.length ? `${on.length}개 · 합계 ${nf.format(got)}${unit}` : "정하지 않음";
      foot.textContent = nf.format(got);
      sum.className = "count " + (bad.length ? "st-bad" : "st-ok");
      err.textContent = bad.length ? `${unit || "값"}은 1 이상의 정수로 적어요: ${bad.map(([r]) => r[lk.shows] ?? r[lk.value]).join(", ")}` : "";
      ok.disabled = !!bad.length;
    }
    function apply() {
      const on = entered();
      dlg.close();
      onPut(on.map(([r, v]) => `${r[lk.value]}=${Number(v)}`).join("/"));
    }
    dlg.addEventListener("close", () => dlg.remove());
    document.body.append(dlg);
    dlg.showModal();
    call(lk.tx, params).then(res => {
      const ds = res.datasets.main;
      rows = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      if (!rows.length) return box.replaceChildren(h("div", { class: "empty", text: "항목이 없어요" }));
      if (fill) fill.disabled = !rows.some(r => r[lk.split_fill]);
      box.replaceChildren(h("table", { class: "grid", "aria-label": lk.title },
        h("thead", {}, h("tr", {}, lk.columns.map(c => h("th", { scope: "col", class: c.align === "right" ? "r" : null, text: c.label })),
          h("th", { scope: "col", class: "r", text: `${lk.title}${unit ? `(${unit})` : ""}` }))),
        h("tbody", {}, rows.map(r => {
          const id = r[lk.value];
          vals[id] = h("input", { type: "text", inputmode: "numeric", class: "qty amt", value: id in had ? nf.format(had[id]) : "",
            "aria-label": `${r[lk.shows] ?? id} ${lk.title}`, placeholder: "0", oninput: recount, onblur: e => comma(e.target) });
          return h("tr", {}, lk.columns.map(c => h("td", { class: c.align === "right" ? "r" : null, text: codeName(c, r[c.name]) ?? fmt(r[c.name], c.format) })),
            h("td", { class: "r" }, vals[id]));
        })),
        h("tfoot", {}, h("tr", {}, h("td", { colspan: lk.columns.length, text: "합계" }), foot))));
      recount();
    }).catch(e => box.replaceChildren(h("div", { class: "err", role: "alert", text: e.message })));
  }

  function openLookup(lk, fixed, typed, onPick) {
    let rows = [], view = [], sel = 0;
    const filter = h("input", { type: "search", class: "lkfilter", placeholder: "코드나 이름 일부를 넣으면 걸러져요",
      autocomplete: "off", spellcheck: "false", "aria-label": "걸러 보기" });
    const count = h("span", { class: "count" });
    const box = h("div", { class: "lkbody" }, h("div", { class: "empty", text: "불러오는 중이에요" }));
    const dlg = h("dialog", { class: "dlg lookup", "aria-label": lk.title },
      h("div", { class: "dhead" }, h("h2", { text: lk.title }), count,
        h("span", { class: "txid", title: "조회 트랜잭션", text: lk.tx })),
      filter, box,
      h("div", { class: "dfoot" }, h("span", { class: "hint", text: "↑↓ 이동 · Enter 선택 · Esc 닫기" }),
        h("button", { type: "button", class: "ghost", onclick: () => dlg.close() }, "닫기"),
        h("button", { type: "button", class: "primary", onclick: () => pick(sel) }, "선택")));
    function pick(i) {
      const r = view[i];
      if (!r) return;
      dlg.close();
      onPick(r);
    }
    function mark() {
      box.querySelectorAll("tbody tr").forEach((tr, i) => {
        tr.classList.toggle("sel", i === sel); tr.setAttribute("aria-selected", i === sel ? "true" : "false");
      });
      const tr = box.querySelectorAll("tbody tr")[sel];
      if (tr) tr.scrollIntoView({ block: "nearest" });
    }
    function render() {
      const q = filter.value.trim().toLowerCase();
      view = q ? rows.filter(r => lk.columns.some(c => String(r[c.name] ?? "").toLowerCase().includes(q))) : rows.slice();
      sel = Math.max(0, Math.min(sel, view.length - 1));
      count.textContent = `${nf.format(view.length)}건`;
      if (!view.length) return box.replaceChildren(h("div", { class: "empty", text: rows.length ? "맞는 항목이 없어요" : "항목이 없어요" }));
      box.replaceChildren(h("table", { class: "grid", role: "listbox", "aria-label": lk.title },
        h("thead", {}, h("tr", {}, lk.columns.map(c => h("th", { scope: "col", class: c.align === "right" ? "r" : null, text: c.label })))),
        h("tbody", {}, view.map((r, i) => h("tr", { role: "option", onclick: () => { sel = i; mark(); }, ondblclick: () => pick(i) },
          lk.columns.map(c => h("td", { class: c.align === "right" ? "r" : null, text: codeName(c, r[c.name]) ?? fmt(r[c.name], c.format) })))))));
      mark();
    }
    filter.addEventListener("input", () => { sel = 0; render(); });
    filter.addEventListener("keydown", e => {
      if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, view.length - 1); mark(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); mark(); }
      else if (e.key === "Enter") { e.preventDefault(); pick(sel); }
    });
    dlg.addEventListener("close", () => dlg.remove());
    document.body.append(dlg);
    dlg.showModal();
    filter.focus();
    call(lk.tx, fixed).then(res => {
      const ds = res.datasets.main;
      rows = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      // What was already typed narrows the list, unless nothing matches it.
      const q = typed.toLowerCase();
      if (q && rows.some(r => lk.columns.some(c => String(r[c.name] ?? "").toLowerCase().includes(q)))) filter.value = typed;
      const exact = rows.findIndex(r => String(r[lk.value]) === typed);
      render();
      if (exact >= 0) { sel = Math.max(0, view.indexOf(rows[exact])); mark(); }
    }).catch(e => box.replaceChildren(h("div", { class: "err", role: "alert", text: e.message })));
  }

  // ---------- 바로 가기 창 (Ctrl+K) ----------
  // One box that goes anywhere: a screen by its number or name, or a code a screen can be opened for
  // (종목 and the like: whatever a 조회조건 picks from a 찾기 팝업). A code that more than one screen
  // takes asks which screen next. Nothing here knows a screen: the list comes from the definitions.
  const jumpRows = {};                       // 찾기 목록 이름 -> rows, read once per page
  const squash = v => String(v ?? "").toLowerCase().replace(/\s+/g, "");
  function rank(q, ...texts) {               // lower is closer; -1 is no match
    let best = -1;
    texts.forEach((t, i) => {
      const at = squash(t).indexOf(q);
      if (at < 0) return;
      const score = (at === 0 ? 0 : 10) + i;
      if (best < 0 || score < best) best = score;
    });
    return best;
  }
  function openJump() {
    if (document.querySelector("dialog[open]")) return;
    const here = DATA.screen ? DATA.screen.id : null;
    let items = [], sel = 0, picked = null, typed = "";   // picked: the code whose screen is being chosen
    // 주문·체결 (Ctrl+K): 번호(S0003·E0003-01·R0001)·증권사 주문번호·종목으로 지금 계좌의 주문을 서버에서 찾아요.
    // 블로터(STP-1200)를 볼 수 있을 때만. 고르면 블로터의 그날, 그 주문 줄이 골라진 채로 열려요.
    const canFind = DATA.menu.some(m => m.id === "STP-1200");
    const found = {}, ORDERISH = /^([sre]\d|\d{3,})/;
    let findTimer = null, waiting = null;                    // waiting: 아직 묻지 않은 말 (빨리 치는 동안은 마지막 말만)
    function findOrders(q) {
      if (!canFind || !q || found[q] !== undefined || (q.length < 2 && !/[^\x00-\x7f]/.test(q))) return;
      if (waiting !== null) delete found[waiting];
      clearTimeout(findTimer);
      found[q] = null;                                        // 찾는 중
      waiting = q;
      findTimer = setTimeout(() => { waiting = null; call("STP1200R05", { q }).then(res => {
        const ds = res.datasets.main;
        found[q] = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      }).catch(() => { found[q] = []; }).finally(() => { if (dlg.open && !picked && squash(input.value) === q) render(true); }); }, 180);
    }
    const orderRow = r => {
      const side = r.side === "BUY" ? "매수" : r.side === "SELL" ? "매도" : r.side;
      const what = r.kind === "체결" ? `${side} ${nf.format(r.exec_qty)}주 체결 · ${nf.format(r.exec_price)}원`
        : `${side} ${nf.format(r.qty)}주`;
      return {
        el: [h("span", { class: "sid", text: r.kind === "체결" ? r.exec_no : r.order_seq }),
          h("span", { class: "jt", text: `${r.instrument_name} ${what}` }),
          h("span", { class: "jnote", text: [String(r.trade_date).slice(5), r.request_label, "STP-1200"].filter(Boolean).join(" · ") })],
        go: () => { location.href = "/screen/STP-1200?" + new URLSearchParams({ day: r.trade_date, row: r.client_id }); },
      };
    };
    const input = h("input", { type: "text", class: "lkfilter", autocomplete: "off", spellcheck: "false",   // text, not search: Esc closes at once
      role: "combobox", "aria-expanded": "true", "aria-controls": "jump-list", "aria-label": "바로 가기" });
    const crumb = h("div", { class: "jcrumb" });
    const box = h("div", { class: "jbody", id: "jump-list", role: "listbox", "aria-label": "바로 가기" });
    const hint = h("span", { class: "hint" });
    const dlg = h("dialog", { class: "dlg jump", "aria-label": "바로 가기" }, crumb, input, box, h("div", { class: "dfoot" }, hint));

    const screenRow = (m, note) => ({
      el: [h("span", { class: "sid", text: m.id }), h("span", { class: "jt", text: m.title }),
        note || m.id === here ? h("span", { class: "jnote", text: note || "지금 화면" }) : null],
      go: () => { location.href = "/screen/" + m.id; },
    });
    const mark = (lk, row) => badge(row, { name: lk.shows || lk.value, code: lk.value,
      shape: lk.columns.some(c => c.name === "asset_type") ? "asset_type" : null });
    const open = (lk, row, t) => { location.href = `/screen/${t.id}?${t.param}=${encodeURIComponent(row[lk.value])}`; };

    function build() {
      const q = squash(input.value);
      if (picked) {                                           // which screen to open for the code
        const { lk, row } = picked;
        crumb.replaceChildren(mark(lk, row), h("span", { text: "이 코드로 열 화면을 고르세요" }));
        input.placeholder = "화면번호나 화면명";
        hint.textContent = "↑↓ 이동 · Enter 열기 · Esc 뒤로";
        return [{ title: null, rows: lk.into.filter(t => !q || rank(q, t.id, t.id.slice(4), t.title) >= 0).map(t => ({
          el: [h("span", { class: "sid", text: t.id }), h("span", { class: "jt", text: t.title }),
            t.id === here ? h("span", { class: "jnote", text: "지금 화면" }) : null],
          go: () => open(lk, row, t), here: t.id === here })) }];
      }
      crumb.replaceChildren();
      input.placeholder = calm() ? "화면, 종목, 주문, 할 일을 찾아요"
        : canFind ? "화면번호, 화면명, 종목, 주문·체결 번호" : "화면번호, 화면명, 종목코드나 종목명";
      hint.textContent = "↑↓ 이동 · Enter 열기 · Esc 닫기 · Ctrl+K 어디서나";
      const groups = [];
      if (calm()) {                                           // 새 모양: 할 일(명령)도 찾아요. 비어 있으면 자주 쓰는 화면이 먼저
        const cmds = [
          ["오늘 할 일 보기", "첫 화면", () => { location.href = "/"; }],
          ["예전 모양으로 보기", "모양", () => setLook(false)],
          [document.body.dataset.nav === "off" ? "메뉴 펴기" : "메뉴 접기", "메뉴", () => { dlg.close(); document.querySelector(".navbtn")?.click(); }],
          here ? ["이 화면의 화면정의서 열기", "문서", () => { location.href = "/spec/" + here; }] : null,
        ].filter(Boolean).filter(c => q && rank(q, c[0], c[1]) >= 0);
        if (!q) {
          const quick = [...document.querySelectorAll(".tree .quick a[href^='/screen/']")].map(a => DATA.menu.find(m => "/screen/" + m.id === a.getAttribute("href"))).filter(Boolean);
          if (quick.length) groups.push({ title: "자주 쓰는 화면", rows: quick.map(m => screenRow(m)) });
        }
        if (cmds.length) groups.push({ title: "할 일", rows: cmds.map(c => ({ el: [h("span", { class: "jt", text: c[0] }), h("span", { class: "jnote", text: c[1] })], go: c[2] })) });
      }
      const screens = DATA.menu.map(m => [q ? rank(q, m.id, m.id.slice(4), m.title) : 0, m]).filter(x => x[0] >= 0);
      if (q) screens.sort((a, b) => a[0] - b[0]);
      if (screens.length) groups.push({ title: "화면", rows: screens.map(x => screenRow(x[1])) });
      for (const lk of DATA.jump) {
        const rows = jumpRows[lk.name];
        const what = lk.title.replace(/\s*찾기$/, "");
        if (!q) continue;
        if (!rows) { groups.push({ title: what, note: "불러오는 중이에요", rows: [] }); continue; }
        const hit = rows.map(r => [rank(q, r[lk.value], lk.shows ? r[lk.shows] : ""), r]).filter(x => x[0] >= 0)
          .sort((a, b) => a[0] - b[0]);
        if (!hit.length) continue;
        groups.push({ title: what, note: hit.length > 8 ? `${nf.format(hit.length)}건 중 8건` : null,
          rows: hit.slice(0, 8).map(x => ({
            el: [mark(lk, x[1]), h("span", { class: "jnote",
              text: lk.into.length === 1 ? `${lk.into[0].id} ${lk.into[0].title}` : `화면 ${lk.into.length}곳 ›` })],
            go: () => { if (lk.into.length === 1) open(lk, x[1], lk.into[0]); else pick(lk, x[1]); } })) });
      }
      if (q && canFind) {
        findOrders(q);
        const hit = found[q];
        if (hit === null && ORDERISH.test(q)) groups.push({ title: "주문·체결", note: "찾는 중이에요", rows: [] });
        else if (hit && hit.length) groups.push({ title: "주문·체결", note: hit.length >= 20 ? "최근 20건" : null, rows: hit.map(orderRow) });
      }
      return groups;
    }
    function render(keep) {
      const groups = build();
      items = groups.flatMap(g => g.rows);
      const at = items.findIndex(it => it.here);
      sel = keep ? Math.max(0, Math.min(sel, items.length - 1)) : (picked && at >= 0 ? at : 0);
      let i = 0;
      box.replaceChildren(...groups.flatMap(g => [
        g.title ? h("div", { class: "jgroup" }, g.title, g.note ? h("span", { text: g.note }) : null) : null,
        ...g.rows.map(it => { const n = i++; return h("div", { class: "jitem", role: "option", id: "jump-" + n,
          onclick: () => { sel = n; go(); } }, it.el); }),
      ]).filter(Boolean));
      if (!items.length) {
        box.append(h("div", { class: "jempty", text: squash(input.value) ? "맞는 화면이나 코드가 없어요" : "열 수 있는 화면이 없어요" }));
      } else if (!picked && !squash(input.value) && DATA.jump.length) {
        const also = DATA.jump.map(lk => lk.title.replace(/\s*찾기$/, "")).concat(canFind ? ["주문·체결(S0003, E0003-01, R0001, 증권사 주문번호)"] : []);
        box.append(h("div", { class: "jtip", text: `코드나 이름을 넣으면 ${also.join(", ")}도 찾아요` }));
      }
      show();
    }
    function show() {
      box.querySelectorAll(".jitem").forEach((el, i) => {
        el.classList.toggle("sel", i === sel); el.setAttribute("aria-selected", i === sel ? "true" : "false");
      });
      const el = box.querySelectorAll(".jitem")[sel];
      if (el) { el.scrollIntoView({ block: "nearest" }); input.setAttribute("aria-activedescendant", el.id); }
      else input.removeAttribute("aria-activedescendant");
    }
    function go() { const it = items[sel]; if (it) it.go(); }
    function pick(lk, row) { typed = input.value; picked = { lk, row }; input.value = ""; render(); input.focus(); }
    function back() { picked = null; input.value = typed; render(); input.focus(); }

    input.addEventListener("input", () => render());
    dlg.addEventListener("close", () => clearTimeout(findTimer));
    input.addEventListener("keydown", e => {
      if (e.isComposing) return;                              // 한글 조합 중의 Enter는 글자를 끝내는 키
      if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); show(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); show(); }
      else if (e.key === "Enter") { e.preventDefault(); go(); }
      else if (e.key === "Backspace" && picked && input.value === "") { e.preventDefault(); back(); }
    });
    dlg.addEventListener("cancel", e => { if (picked) { e.preventDefault(); back(); } });   // Esc: one step back first
    dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });               // outside the box
    dlg.addEventListener("close", () => dlg.remove());
    document.body.append(dlg);
    dlg.showModal();
    render();
    input.focus();
    for (const lk of DATA.jump) {
      if (jumpRows[lk.name]) continue;
      call(lk.tx, {}).then(res => {
        const ds = res.datasets.main;
        jumpRows[lk.name] = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      }).catch(() => { jumpRows[lk.name] = []; }).finally(() => { if (dlg.open && !picked) render(true); });
    }
  }
  document.addEventListener("keydown", e => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "k") { e.preventDefault(); openJump(); }
  });

  // ---------- 입력 칸 ----------
  // 처리 입력 창과 그리드의 새 행이 같은 칸을 써요: 선택값은 콤보, 여부는 체크, 나머지는 글자·날짜·숫자.
  function fieldStart(f, ctx) {
    return f.column ? (ctx || {})[f.column] : dayDefault(f.default);
  }
  function fieldInput(f, start, attrs = {}) {
    if (f.type === "select") {
      const none = attrs.class === "nin" ? (f.required ? "선택" : "-") : f.required ? "고르세요" : "선택 안 함";
      return h("select", { ...attrs, disabled: f.readonly }, h("option", { value: "", text: none }),
        f.options.map(o => h("option", { value: o, text: o, selected: String(start ?? "") === o })));
    }
    if (f.type === "bool") return h("input", { ...attrs, type: "checkbox", checked: start === true || start === "true", disabled: f.readonly });
    if (f.type === "date") return dateInput({ ...attrs, readonly: f.readonly }, start);
    if (f.type === "textarea") return h("textarea", { ...attrs, rows: attrs.rows || 5, readonly: f.readonly, spellcheck: "false", text: start ?? "" });
    // 비밀번호 칸 (R-156): 가려서 쓰고 브라우저가 기억하지 않게 해요
    if (f.type === "password") return h("input", { ...attrs, type: "password", value: "", autocomplete: "new-password", spellcheck: "false" });
    if (f.integer || (f.presets && f.presets.length)) return wholeInput(f, start, attrs);
    return h("input", { ...attrs, type: f.type === "number" ? "number" : "text",
      value: start ?? "", readonly: f.readonly, autocomplete: "off", spellcheck: "false" });
  }
  // 양의 정수 칸 (12/6 사용자 1210 피드백: 수량·지정가의 자유도가 너무 높음): 숫자 아닌 글자와 앞의 0은 칸에 들어가지 않아요.
  // presets가 있으면 칸 앞에 가격 조건 콤보를 두고, manual(수기 입력)을 고를 때만 칸에 직접 써요.
  function wholeInput(f, start, attrs) {
    const el = h("input", { ...attrs, type: "text", inputmode: "numeric", value: start ?? "", readonly: f.readonly,
      autocomplete: "off", spellcheck: "false" });
    el.classList.add("wholeinput");
    el.addEventListener("input", () => {
      const v = el.value.replace(/[^0-9]/g, "").replace(/^0+/, "");
      if (v !== el.value) el.value = v;
    });
    if (!(f.presets && f.presets.length)) return el;
    const sel = h("select", { class: (attrs.class || "") + " npreset", "aria-label": `${f.label} 가격 조건`, title: "가격 조건" },
      f.presets.map(o => h("option", { value: o, text: o })));
    const sync = () => {
      const manual = sel.value === f.manual;
      el.disabled = !manual;
      if (!manual) el.value = "";
      el.placeholder = manual ? f.label + " (원)" : "";
    };
    sel.addEventListener("change", () => { sync(); if (sel.value === f.manual) el.focus(); });
    sync();
    el.preset = sel;
    el.box = h("span", { class: "presetbox" }, sel, el);
    return el;
  }
  function fieldValue(f, el) {
    if (f.auto) return undefined;   // 자동 채번 칸은 보이기만 해요. 서버가 저장할 때 정해요
    if (el.preset && el.preset.value !== f.manual) return el.preset.value === f.blank ? undefined : el.preset.value;
    if (f.type === "bool") return el.checked;
    const v = f.type === "date" ? dateValue(el) : el.value.trim();
    return v === "" ? undefined : v;
  }

  // 날짜 칸 (12/4 사용자): 연·월·일을 칸마다 넣는 브라우저 날짜 칸 대신 글자 칸이에요. 20261204처럼 8자리를 그대로
  // 치면 칸을 나가거나 Enter를 칠 때 2026-12-04로 바뀌어요(2026-12-04, 2026.12.04, 2026/12/04도 받아요).
  // 칸에 들어가면 글자 전체가 골라져서 바로 덮어 쓸 수 있고, 옆 달력 단추로 골라도 돼요. 없는 날짜면 칸이 빨개져요.
  function normDate(v) {
    const s = String(v ?? "").trim();
    if (s === "") return "";
    const m = s.match(/^(\d{4})(\d{2})(\d{2})$/) || s.match(/^(\d{4})[-./ ](\d{1,2})[-./ ](\d{1,2})\.?$/);
    if (!m) return null;
    const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
    const t = new Date(Date.UTC(y, mo - 1, d));
    if (t.getUTCFullYear() !== y || t.getUTCMonth() !== mo - 1 || t.getUTCDate() !== d) return null;
    return `${m[1]}-${String(mo).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  }
  // 보낼 값: 맞는 날짜면 YYYY-MM-DD, 아니면 친 그대로(서버가 이유를 알려 줘요)
  function dateValue(el) { const n = normDate(el.value); return n === null ? el.value.trim() : n; }
  function dateInput(attrs, start) {
    const el = h("input", { placeholder: "YYYYMMDD", ...attrs, type: "text", inputmode: "numeric",
      value: normDate(start) || (start ?? ""), autocomplete: "off", spellcheck: "false" });
    el.classList.add("dateinput");
    const fix = () => {
      const n = normDate(el.value);
      el.classList.toggle("bad", n === null);
      el.title = n === null ? "날짜는 20261204처럼 8자리로 넣어요" : "";
      if (n !== null && n !== el.value) el.value = n;
    };
    el.addEventListener("change", fix);      // 다른 change 듣기보다 먼저 걸려서, 그쪽은 고친 값을 봐요
    el.addEventListener("blur", fix);
    el.addEventListener("keydown", e => { if (e.key === "Enter") fix(); });
    let fresh = false;      // 마우스로 들어와도 전체가 골라진 채로 있게: 들어온 뒤 첫 mouseup은 커서를 옮기지 않아요
    el.addEventListener("focus", () => { if (!el.readOnly) { el.select(); fresh = true; } });
    el.addEventListener("mouseup", e => { if (fresh) { e.preventDefault(); fresh = false; } });
    el.addEventListener("keydown", () => { fresh = false; });
    if (attrs.readonly) return el;
    const picker = h("input", { type: "date", tabindex: "-1", "aria-hidden": "true", class: "datepick" });
    picker.addEventListener("change", () => {
      if (!picker.value) return;
      el.value = picker.value;
      el.dispatchEvent(new Event("change"));
      el.focus();
    });
    const btn = h("button", { type: "button", class: "datebtn", tabindex: "-1", title: "달력에서 고르기", "aria-label": "달력에서 고르기" });
    btn.addEventListener("click", () => {
      picker.value = normDate(el.value) || "";
      try { picker.showPicker(); } catch { picker.click(); }
    });
    el.box = h("span", { class: "datebox" }, el, btn, picker);
    return el;
  }

  // 자동 채번 칸 (12/4 사용자): 키는 사용자가 넣지 않아요. 순번 키는 지금 저장하면 받을 번호를, 영어 코드는
  // 한글 이름(auto_from)을 칠 때마다 용어 사전으로 만든 코드를 보여 줘요. 사전에 없는 단어면 그 이유가 칸 아래에 나와요.
  const AUTO_TX = "STP4610R03";
  function autoBox(f, el, inputs) {
    el.classList.add("autokey");
    el.tabIndex = -1;
    el.placeholder = f.auto_from ? "이름을 쓰면 자동" : "자동";
    const hint = h("small", { class: "autohint" });
    let timer = null, seq = 0;
    async function run() {
      const my = ++seq;
      const src = f.auto_from && inputs[f.auto_from];
      const name = src ? src.value.trim() : "";
      if (f.auto_from && !name) { el.value = ""; hint.textContent = ""; el.classList.remove("bad"); return; }
      const group = inputs.group_id ? inputs.group_id.value.trim() : "";
      try {
        const r = await call(AUTO_TX, { kind: f.auto, name, group_id: group });
        if (my !== seq) return;
        const m = r.meta || {};
        el.value = m.problem && !m.code ? "" : (m.code || "");
        el.classList.toggle("bad", !!m.problem);
        el.title = m.problem || m.parts || "저장할 때 정해요";
        hint.textContent = m.problem || (f.auto_from ? m.parts : "저장할 때 정해요");
        hint.classList.toggle("bad", !!m.problem);
      } catch (ex) { if (my === seq) { hint.textContent = ex.message; hint.classList.add("bad"); } }
    }
    const later = () => { clearTimeout(timer); timer = setTimeout(run, 200); };
    setTimeout(() => {      // 입력 칸이 다 만들어진 뒤에 이어요
      const src = f.auto_from && inputs[f.auto_from];
      if (src) src.addEventListener("input", later);
      if (inputs.group_id && f.auto === "code") inputs.group_id.addEventListener("input", later);
      run();
    }, 0);
    return h("span", { class: "autobox" }, el, hint);
  }

  // ---------- 처리 입력 창 ----------
  // A 처리 button opens this: the row it works on at the top, the inputs, and one button that
  // calls the 처리 transaction. A refusal from the server is shown here and the window stays open.
  function openForm(def, g, b, ctx, onDone, opts = {}) {
    // opts.run: what 확인 does instead of the 처리 transaction (줄 추가) · opts.extra: values the grid gives (체크한 행, 쓴 줄)
    // · opts.about: one line on what it works on (체크한 3건)
    const inputs = {};
    const err = h("div", { class: "ferr", role: "alert" });
    const fields = b.fields.map(f => {
      const id = "f-" + f.name;
      const el = fieldInput(f, fieldStart(f, ctx), { id });
      inputs[f.name] = el;
      const lk = f.lookup && !f.readonly ? def.lookups[f.lookup] : null;
      return h("div", { class: "frow" },
        h("label", { class: "fl", for: id }, f.label, f.required ? h("b", { class: "req", title: "필수", text: " *" }) : null),
        f.auto ? autoBox(f, el, inputs) : lk ? withLookup(el, lk, f.lookup_params, () => values()) : el.box || el);
    });
    function values() {
      const out = {};
      for (const f of b.fields) {
        const v = fieldValue(f, inputs[f.name]);
        if (v !== undefined) out[f.name] = v;
      }
      return out;
    }
    const ok = h("button", { type: "submit", class: "primary" }, b.label);
    if (opts.lead) err.textContent = opts.lead;   // 바로 실행이 더 물어서 열린 창: 왜 묻는지
    async function submit(e) {
      e.preventDefault();
      const missing = b.fields.filter(f => f.required && f.type !== "bool" && inputs[f.name].value.trim() === "");
      if (missing.length) {
        err.textContent = "넣어 주세요: " + missing.map(f => f.label).join(", ");
        inputs[missing[0].name].focus();
        return;
      }
      ok.disabled = true; err.textContent = "";
      try {
        const res = opts.run ? await opts.run(values()) : await act(b.tx, Object.assign(values(), opts.extra || {}));
        dlg.close();
        onDone(res);
      } catch (ex) {
        err.textContent = ex.message; ok.disabled = false;
      }
    }
    const shows = b.shows.length ? h("dl", { class: "fctx" }, b.shows.flatMap(name => {
      const c = g.columns.find(c => c.name === name);
      return [h("dt", { text: c.label }), h("dd", { class: tone(ctx[name], c.color, ctx) || null, text: (codeName(c, ctx[name]) ?? fmt(ctx[name], c.format)) || "-" })];
    })) : null;
    const dlg = h("dialog", { class: "dlg" + (b.fields.some(f => f.type === "textarea") ? " wide" : ""), "aria-labelledby": "dlg-title" },
      h("form", { onsubmit: submit, novalidate: true, oninput: () => { err.textContent = ""; } },
        h("div", { class: "dhead" }, h("h2", { id: "dlg-title", text: b.label }),
          b.tx ? h("span", { class: "txid", title: "처리 트랜잭션: " + b.title, text: b.tx }) : null),
        DATA.env === "live" ? h("p", { class: "flive", role: "note", text: (ACCOUNT_LIVE ? "실전 계좌예요." : "실전 환경이에요.") + " 이 처리는 실전 원장에 기록돼요." }) : null,
        shows, opts.about ? h("p", { class: "fabout", text: opts.about }) : null,
        b.note ? h("p", { class: "fnote", text: b.note }) : null,
        h("div", { class: "fields" }, fields), err,
        h("div", { class: "dfoot" }, h("button", { type: "button", class: "ghost", onclick: () => dlg.close() }, "취소"), ok)));
    dlg.addEventListener("close", () => dlg.remove());
    document.body.append(dlg);
    dlg.showModal();
    const first = b.fields.find(f => !f.readonly);
    (first ? inputs[first.name] : ok).focus();
  }

  // ---------- shell ----------
  const ENV_TITLES = {
    sample: "샘플 DB: 연습용이라 증권사 계좌와 이어져 있지 않아요",
    paper: "모의투자 환경 (MINISTP_KIS_ENV=paper)",
    live: ACCOUNT_LIVE ? `실전 계좌 (${ACCOUNT}): 이 화면의 숫자와 처리는 실전 원장의 것이에요`
      : "실전 환경 (MINISTP_KIS_ENV=live): 이 화면의 숫자와 처리는 실전 원장의 것이에요",
  };
  // What a viewer set on this browser (menu shut, a 대분류 folded). A convenience only: the page works without it.
  const prefs = {
    get(k) { try { return window.localStorage.getItem("stpui." + k); } catch (e) { return null; } },
    set(k, v) { try { window.localStorage.setItem("stpui." + k, v); } catch (e) { /* private window: not kept */ } },
  };
  function topbar() {
    const shut = () => document.body.dataset.nav === "off";
    const toggle = h("button", { type: "button", class: "navbtn", "aria-controls": "nav-tree", title: "메뉴 접기·펴기",
      onclick: () => {
        document.body.dataset.nav = shut() ? "on" : "off";
        prefs.set("nav", document.body.dataset.nav);
        toggle.setAttribute("aria-expanded", String(!shut()));
        window.dispatchEvent(new Event("resize"));      // a split screen fits itself to the room it has
      } }, h("span", { class: "bars", "aria-hidden": "true" }), "메뉴");
    toggle.setAttribute("aria-expanded", String(!shut()));
    // 화면 사용자 (R-99, R-155, R-156): 처리 버튼과 감사 로그는 이 사람으로 기록돼요. 로그인했으면 누르면 작은 창에
    // 권한 그룹, 비밀번호 변경, 로그아웃이 있어요. 로그인 전 서버(비밀번호가 아직 없음)는 PC 로그인 이름이에요.
    function whoChip() {
      const u = DATA.user;
      const groups = (u.roles || []).length ? "권한 그룹: " + u.roles.join(", ")
        : u.enforced ? "권한 그룹 없음" : "화면 권한 검사 전 (그룹 배정 전이라 모든 화면이 열려 있어요)";
      const tip = (u.name ? `${u.id} ${u.name}${u.dept ? " · " + u.dept : ""} · ${u.status}` : `${u.id} (미등록)`)
        + "\n" + groups + (u.admin ? "\n권한 관리자" : "") + (u.blocked ? "\n" + u.blocked : "")
        + "\n처리 버튼과 감사 로그는 이 사용자로 기록돼요";
      const face = [h("span", { class: "avatar", "aria-hidden": "true", text: (u.name || u.id || "?").slice(0, 1) }),
        h("b", { text: u.name || u.id }), u.name ? h("span", { class: "uid", text: u.id }) : " (미등록)"];
      if (!u.login) return h("span", { class: "who", title: tip + "\n(로그인 전: 화면 서버를 띄운 PC 로그인 이름)" }, ...face);
      const out = () => post("/logout", {}, { "X-STPUI-Token": DATA.token })
        .then(b => { location.href = b.to || "/login"; }).catch(e => toast(String(e.message || e), "err"));
      return h("details", { class: "who menu" },
        h("summary", { title: tip }, ...face),
        h("div", { class: "whobox" },
          h("p", { class: "whohead" }, h("b", { text: u.name || u.id }), " ", h("span", { text: u.id }),
            u.dept ? h("span", { class: "dept", text: " · " + u.dept }) : null),
          h("p", { class: "whogroups", text: groups + (u.admin ? " · 권한 관리자" : "") }),
          h("a", { href: "/password", text: "비밀번호 변경" }),
          h("button", { type: "button", class: "ghost", onclick: out, text: "로그아웃" })));
    }
    return h("header", { class: "top" },
      toggle,
      // Tradger AI (12/12 사용자 결정): Trader + Ledger, AI는 뒤에 붙는 기능 이름
      h("a", { class: "brand", href: "/", title: "Tradger AI · 체결이 곧 전표다" },
        h("img", { class: "mark", src: "/static/brand/tradger-mark.svg", alt: "", width: 22, height: 22 }),
        h("span", { class: "word", text: "Tradger" }), h("span", { class: "ai", text: "AI" })),
      h("span", { class: "grow" }),
      h("button", { type: "button", class: "jumpbtn", title: "화면이나 종목으로 바로 가기 (Ctrl+K)", onclick: openJump },
        calm() ? "화면·종목·할 일 찾기" : "바로 가기", h("kbd", { text: "Ctrl K" })),
      QuickAI.button(),
      DATA.user ? whoChip() : null,
      accountPicker(),
      h("span", { class: "env", title: DATA.writable
        ? `DB ${DATA.db} · 조회는 읽기 전용 연결, 처리 버튼을 누를 때만 쓰기 연결`
        : `DB ${DATA.db} · 읽기 전용 연결 (처리 버튼은 ui --write 로 열었을 때만)` },
        h("span", { class: "dot", id: "live-dot" }),
        // 실전 테두리: which environment this is, said in a word next to the DB (the frame itself is CSS on body[data-env])
        h("b", { class: "envchip " + DATA.env, title: ENV_TITLES[DATA.env], text: DATA.env_name }),
        `${DATA.env === "sample" ? "" : DATA.db + " · "}기준일 ${DATA.today} · ${DATA.writable ? "처리 가능" : "조회 전용"}`),
      Notices.button());     // 알림: at the right end of the bar
  }

  // 셀 두 번 누르기 (definitions.CELL_LINKS): 열의 성격에 맞는 화면 (종목 → 종목정보, 계좌 ID → 계좌 관리 …)
  function screenTitle(id) {
    for (const a of DATA.tree) for (const g of a.groups) for (const m of g.screens) {
      if (m.id === id) return m.title;
      const sub = (m.subs || []).find(x => x.id === id);
      if (sub) return sub.title;
    }
    return id;
  }
  function linkUrl(link, r) {
    const v = link && r ? r[link.from] : null;
    if (v == null || v === "") return null;
    const q = new URLSearchParams();
    if (link.by === "account") q.set("account", v);
    else if (link.by === "row") { q.set("row", v); if (link.account && r[link.account]) q.set("account", r[link.account]); }
    else q.set(link.by, v);
    return "/screen/" + link.screen + "?" + q.toString();
  }
  const linkName = link => `${screenTitle(link.screen)}(${link.screen})`;

  // 메뉴트리: 대분류 > (중분류) > 화면. A 중분류 holding one screen is not drawn as a branch of its own when no
  // 중분류 of that 대분류 is (the screens sit right under the 대분류). Once one is a branch, every 중분류 there is,
  // so a lone screen is not read as the last of the branch above it (12/5 사용자: 1400이 주문·체결 밑으로 보임 → '명세').
  function leaf(m, screen) {
    const on = screen && (m.id === screen.id || (DATA.parent && m.id === DATA.parent.id));   // a 딸린 화면 lights its parent
    return h("li", {}, h("a", { href: "/screen/" + m.id, class: on ? "on" : null, "aria-current": on ? "page" : null, title: m.id + " " + m.title },
      h("span", { class: "sid", text: m.id.slice(4) }), h("span", { class: "lt", text: m.title })));
  }
  let treeLive = false;
  setTimeout(() => { treeLive = true; }, 300);
  function sidebar(screen) {
    // 새 모양: 처음에는 지금 있는 대분류만 펴요 (자주 쓰는 화면이 위에 있으니까). 한 번 접거나 펴면 그 뒤로는 기억한 대로.
    const kept = prefs.get("folded");
    const folded = new Set(kept == null && calm() ? DATA.tree.map(a => a.id) : (kept || "").split(",").filter(Boolean));
    const here = screen ? screen.id.slice(4, 5) : null;
    const areas = DATA.tree.map(a => {
      const branched = a.groups.some(g => g.screens.length > 1);
      // 소제목(자산별, menu.yaml sections)이 있는 중분류는 소제목 줄을 그 화면들 앞에
      const kids = a.groups.flatMap(g => branched
        ? [h("li", { class: "grp" }, h("span", { class: "gname", text: g.name }), h("ul", {}, sectioned(g.screens, screen)))]
        : g.screens.map(m => leaf(m, screen)));
      const d = h("details", { class: "area", open: a.id === here || !folded.has(a.id) },   // the branch you are in is never shut
        h("summary", { title: a.note }, h("span", { class: "an", text: a.id }), h("span", { class: "lt", text: a.name })),
        h("ul", {}, kids));
      d.addEventListener("toggle", () => {
        if (calm() && !treeLive) return;                 // 새 모양: 처음 그릴 때 펴진 것은 기억하지 않아요 (사람이 접고 편 것만)
        if (d.open) folded.delete(a.id); else folded.add(a.id);
        prefs.set("folded", [...folded].join(","));
      });
      return d;
    });
    return h("nav", { class: "tree", id: "nav-tree", "aria-label": "화면 메뉴" }, quickMenu(screen), areas, lookSwitch());
  }
  // 중분류 안의 소제목(menu.yaml sections, 예: 주문·체결 › 주식·채권·단기금융·전 자산): 소제목이 바뀌는 자리마다 작은 이름 줄
  function sectioned(screens, screen) {
    return screens.flatMap((m, i) => m.section && m.section !== (screens[i - 1] || {}).section
      ? [h("li", { class: "sec", role: "presentation", text: m.section }), leaf(m, screen)] : [leaf(m, screen)]);
  }
  // 자주 쓰는 화면 (새 모양): 이 브라우저에서 많이 연 화면 다섯 개가 메뉴 맨 위에. 아직 연 적이 없으면 하루 흐름의 대표 화면.
  const QUICK_START = ["STP-1210", "STP-1200", "STP-1400", "STP-3200", "STP-2400"];
  function quickMenu(screen) {
    let seen = {};
    try { seen = JSON.parse(prefs.get("visits") || "{}") || {}; } catch (e) { seen = {}; }
    if (screen && !DATA.parent) { seen[screen.id] = (seen[screen.id] || 0) + 1; prefs.set("visits", JSON.stringify(seen)); }
    const known = new Map(DATA.menu.map(m => [m.id, m]));
    const used = Object.keys(seen).filter(id => known.has(id)).sort((a, b) => seen[b] - seen[a] || a.localeCompare(b));
    const ids = [...new Set([...used, ...QUICK_START.filter(id => known.has(id))])].slice(0, 5);
    return h("div", { class: "quick" },
      h("ul", {}, h("li", {}, h("a", { href: "/", class: screen ? null : "on", "aria-current": screen ? null : "page" }, h("span", { class: "lt", text: "오늘" })))),
      ids.length ? h("span", { class: "qname", text: "자주 쓰는 화면" }) : null,
      h("ul", {}, ids.map(id => leaf(known.get(id), screen))));
  }
  // 모양 바꾸기: 새 모양(calm)과 예전 모양. 이 브라우저에만 기억해요.
  const calm = () => document.documentElement.dataset.look === "calm";
  function setLook(on) {
    prefs.set("look", on ? "calm" : "classic");
    location.reload();
  }
  function lookSwitch() {
    return h("p", { class: "look" }, h("button", { type: "button", onclick: () => setLook(!calm()) }, calm() ? "예전 모양으로 보기" : "새 모양으로 보기"));
  }
  // header on top, then the menu tree on the left and the page on the right (and 간편 AI on the far right when it is open)
  function frame(screen, main) {
    app.append(topbar(), h("div", { class: "frame" }, sidebar(screen), main, QuickAI.panel()));
    Notices.start();
  }

  // ---------- 간편 AI (R-165, 12/11 사용자 결정) ----------
  // 화면 옆에서 짧게 묻고, 답과 함께 온 '화면 열기' 버튼으로 그 화면에 가서 사람이 처리해요. 읽기만 해요.
  // 짧은 질문은 간편 질문으로 맡겨 여기서 답을 기다리고, 무거운 질문(엑셀·문서·긴 기간)은 서버가 AI 작업함(STP-9100)에
  // 질문으로 맡겨 LLM 요청번호를 알려 줘요. 이 창의 대화는 이 탭에서만(sessionStorage) 이어지고 저장하지 않아요.
  // 지금 화면의 맥락(화면, 자산 탭, 조회조건, 고른 행)은 화면이 quickContext로 알려 줘요.
  let quickContext = () => ({ screen: "", text: "첫 화면 '오늘'" });
  const QuickAI = (() => {
    const KEY = "stpui.qai", OPEN = "qai.open";
    const ASK_WHY = "조회 전용으로 열려 있어 물어볼 수 없어요. ui --write 로 다시 열어 주세요.";
    const DONE = new Set(["DONE", "FAILED", "QUESTION", "CANCELED"]);
    let box = null, list = null, input = null, sendBtn = null, busy = false;
    const load = () => { try { return JSON.parse(sessionStorage.getItem(KEY) || "[]"); } catch (e) { return []; } };
    const save = items => { try { sessionStorage.setItem(KEY, JSON.stringify(items.slice(-20))); } catch (e) { /* private */ } };
    let items = load();
    const isOpen = () => prefs.get(OPEN) === "1";
    function toggle(on = !isOpen()) {
      prefs.set(OPEN, on ? "1" : "0");
      if (box) box.hidden = !on;
      document.body.classList.toggle("qai-on", on);
      document.querySelectorAll(".qaibtn").forEach(b => b.setAttribute("aria-pressed", String(on)));
      window.dispatchEvent(new Event("resize"));
      if (on && input) input.focus();
    }
    const linkHref = l => "/screen/" + l.screen + (Object.keys(l.params || {}).length ? "?" + new URLSearchParams(l.params) : "");
    function bubble(it) {
      if (it.who === "me") return h("div", { class: "qmsg me" }, h("p", { text: it.text }));
      const kids = [];
      if (it.state === "wait") kids.push(h("p", { class: "qwait" }, h("span", { class: "qdots", "aria-hidden": "true" }), it.note || "생각 중이에요"));
      if (it.text) kids.push(h("div", { class: "qtext" }, mdBlocks(it.text)));
      if (it.heavy) kids.push(h("div", { class: "qcard" },
        h("b", { text: "AI 작업함에 맡겼어요" }), h("span", { class: "qno", text: it.label }),
        h("small", { text: `${it.heavy}이라 길게 답해야 해요. 끝나면 알림이 오고, 답·표·엑셀은 AI 작업함에서 봐요.` }),
        h("div", { class: "qlinks" },
          h("a", { class: "qgo", href: "/screen/STP-9100", text: "AI 작업함에서 보기 ›" }),
          it.question ? h("button", { type: "button", class: "qgo ghost", onclick: () => send(it.question, true), text: "여기서 짧게만 받기" }) : null)));
      if (it.links && it.links.length) kids.push(h("div", { class: "qlinks" },
        it.links.map(l => h("a", { class: "qgo", href: linkHref(l), title: `${l.screen} ${l.title}` }, l.label + " ›"))));
      if (it.error) kids.push(h("p", { class: "qerr", text: it.error }));
      if (it.label && !it.heavy && it.state !== "wait") kids.push(h("p", { class: "qmeta", text: `${it.label} · 읽기만 했어요 · 숫자는 화면 값 그대로` }));
      return h("div", { class: "qmsg ai" }, kids);
    }
    function draw() {
      if (!list) return;
      list.replaceChildren(...(items.length ? items.map(bubble) : [h("div", { class: "qhello" },
        h("p", { text: "지금 보는 화면에 대해 물어보세요. 답과 함께 처리할 화면을 열어 드려요." }),
        h("ul", {}, ["오늘 마감하려면 뭐가 남았어?", "결재 대기 중인 요청 중에 한도에 걸리는 게 있어?", "이 종목 왜 대사 차이가 났어?"]
          .map(q => h("li", {}, h("button", { type: "button", class: "qsuggest", onclick: () => { input.value = q; input.focus(); }, text: q })))))]));
      list.scrollTop = list.scrollHeight;
      save(items);
    }
    async function follow(it) {     // 답이 올 때까지: 처음에는 자주, 그다음은 천천히 (3분까지)
      const started = Date.now();
      while (Date.now() - started < 180000) {
        await new Promise(r => setTimeout(r, Date.now() - started < 20000 ? 1500 : 4000));
        let row;
        try {
          const res = await call("STP9100R05", { job_date: it.job_date, job_no: it.job_no });
          const ds = res.datasets.main;
          row = Object.fromEntries(ds.columns.map((c, i) => [c, ds.rows[0][i]]));
        } catch (e) { it.state = "done"; it.error = e.message; draw(); return; }
        if (DONE.has(row.status)) {
          it.state = "done";
          it.text = row.text || (row.status === "DONE" ? row.message : "");
          if (row.status !== "DONE") it.error = `${row.status_name}: ${row.message}`;
          try { it.links = JSON.parse(row.links || "[]"); } catch (e) { it.links = []; }
          draw();
          return;
        }
        it.note = row.status === "RUNNING" ? "답을 쓰고 있어요" : Date.now() - started > 15000
          ? "차례를 기다리고 있어요. AI 작업자가 떠 있지 않으면 답이 오지 않아요 (AI 운영 STP-9400)" : "생각 중이에요";
        draw();
      }
      it.state = "done";
      it.error = "3분 안에 답이 오지 않았어요. AI 작업함(STP-9100)에서 이어서 보세요";
      draw();
    }
    async function send(text, short = false) {
      const q = (text ?? input.value).trim();
      if (!q || busy) return;
      if (!DATA.can_ask) { toast(ASK_WHY, true); return; }
      busy = true; sendBtn.disabled = true;
      if (!short) input.value = "";
      const ctx = quickContext();
      items.push({ who: "me", text: short ? q + " (여기서 짧게만)" : q });
      const it = { who: "ai", state: "wait", note: "맡기는 중이에요" };
      items.push(it);
      draw();
      try {
        const res = await act("STP9100U05", { question: q, screen: ctx.screen, context: ctx.text, short });
        Object.assign(it, res.data || {});
        if (it.heavy) { it.state = "done"; it.question = q; draw(); }
        else { it.note = "생각 중이에요"; draw(); follow(it); }
      } catch (e) {
        it.state = "done"; it.error = e.message; draw();
      } finally { busy = false; sendBtn.disabled = false; }
    }
    function panel() {
      input = h("textarea", { rows: 2, placeholder: DATA.can_ask ? "이 화면에 대해 물어보세요" : ASK_WHY, "aria-label": "간편 AI에 묻기",
        disabled: !DATA.can_ask });
      input.addEventListener("keydown", e => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
      });
      sendBtn = h("button", { type: "button", class: "qsend", title: "보내기 (Enter)", "aria-label": "보내기", onclick: () => send(), disabled: !DATA.can_ask }, "↑");
      list = h("div", { class: "qlist", "aria-live": "polite" });
      box = h("aside", { class: "qai", "aria-label": "간편 AI", hidden: !isOpen() },
        h("div", { class: "qhead" }, h("b", {}, h("span", { class: "qspark", "aria-hidden": "true", text: "✦" }), " 간편 AI"),
          h("span", { class: "qhint", text: "읽기·이동만 · Ctrl J" }),
          items.length ? h("button", { type: "button", class: "qclear", title: "이 창의 대화 지우기", onclick: () => { items = []; draw(); } }, "지우기") : null,
          h("button", { type: "button", class: "qclose", title: "접기 (Ctrl+J)", "aria-label": "간편 AI 접기", onclick: () => toggle(false) }, "×")),
        list,
        h("div", { class: "qinput" }, input, sendBtn));
      document.body.classList.toggle("qai-on", isOpen());
      draw();
      items.filter(it => it.who === "ai" && it.state === "wait" && it.job_no).forEach(follow);   // 화면을 옮겨도 기다리던 답은 이어서
      return box;
    }
    function button() {
      return h("button", { type: "button", class: "qaibtn", title: "간편 AI (Ctrl+J): 이 화면에 대해 묻고 관련 화면으로 가요",
        "aria-pressed": String(isOpen()), onclick: () => toggle() }, h("span", { class: "qspark", "aria-hidden": "true", text: "✦" }), " 간편 AI");
    }
    document.addEventListener("keydown", e => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "j") { e.preventDefault(); toggle(); }
    });
    return { panel, button, toggle };
  })();
  // Keep the current screen's line in view when the tree is taller than the window.
  function revealLeaf() {
    const on = document.querySelector(".tree a.on");
    if (on && on.scrollIntoView) on.scrollIntoView({ block: "nearest" });
  }

  // 첫 화면 '오늘' (새 모양): 하루 작업 단계(마감 점검 STP2400R02)와 결재 대기(STP5100R01)를 그대로 읽어
  // 흐름 한 줄 + 지금 할 일 + 끝난 일로 보여요. 새 조회는 없고, 누르면 그 단계의 화면이 그날로 열려요.
  function todayHome() {
    const day = DATA.today;
    const names = (DATA.codes || {}).CLOSE_STEP_STATE || {};
    const codeOf = Object.fromEntries(Object.entries(names).map(([code, name]) => [name, code]));   // 조회는 상태를 이름(완료, 대기 …)으로 줘요
    const OPEN = { WAIT: "wait", WARN: "warn", BAD: "bad", MISSING: "bad" };
    const left = r => OPEN[codeOf[r.state] || r.state];        // 아직 남은 단계면 그 모양(wait, warn, bad), 끝났으면 undefined
    const longDay = new Intl.DateTimeFormat("ko-KR", { dateStyle: "full", timeZone: "UTC" }).format(new Date(day + "T00:00:00Z"));
    const flow = h("div", { class: "tflow", role: "list", "aria-label": "하루 작업 단계" }, h("div", { class: "empty", text: "불러오는 중이에요" }));
    const todo = h("div", { class: "tlist" }), done = h("div", { class: "tlist done" });
    const todoHead = h("h2", { class: "thead", text: "지금 할 일" }), doneHead = h("h2", { class: "thead", text: "끝난 일" });
    const objects = ds => ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
    const stepUrl = r => r.screen ? `/screen/${r.screen}?` + new URLSearchParams({ day, date_from: day, date_to: day }) : "/screen/STP-2400";
    const item = (cls, title, text, url, label) => h("div", { class: "titem " + cls }, h("i", { class: "tdot", "aria-hidden": "true" }),
      h("div", { class: "tmain" }, h("b", { text: title }), text ? h("small", { text }) : null),
      url ? h("a", { class: "tgo", href: url, text: label }) : null);
    // 오늘 공지 (공지 캘린더 STP-0200): 오른쪽 칸에 중요한 것부터. 화면이 붙은 공지는 그 화면으로 가요
    const notes = h("div", { class: "tnotes" }), notesHead = h("h2", { class: "thead", text: "오늘 공지" });
    const LEVEL_TONE = { "중요": "bad", "주의": "warn", "안내": "info" };
    function drawNotes(list) {
      notesHead.textContent = list && list.length ? `오늘 공지 ${list.length}` : "오늘 공지";
      if (!list) { notes.replaceChildren(h("div", { class: "tnone", text: "공지를 읽지 못했어요" })); return; }
      const rank = { "중요": 0, "주의": 1, "안내": 2 };
      const sorted = [...list].sort((a, b) => (rank[a.level] ?? 3) - (rank[b.level] ?? 3));
      notes.replaceChildren(...(sorted.length ? sorted.map(n => h("a", { class: "tnote " + (LEVEL_TONE[n.level] || "info"),
        href: n.screen ? "/screen/" + n.screen : "/screen/STP-0200", title: n.body || "" },
        h("span", { class: "tlevel", text: n.level }),
        h("span", { class: "tntext" }, h("b", { text: n.title }),
          h("small", { text: [n.time, n.instrument_name, n.body].filter(Boolean).join(" · ") }))))
        : [h("div", { class: "tnone", text: "오늘은 공지가 없어요" })]),
        h("a", { class: "tmore", href: "/screen/STP-0200", text: "공지 캘린더 열기 ›" }));
    }
    async function load() {
      const [stepRes, asks, todays, devs] = await Promise.all([
        call("STP2400R02", { date: day }).catch(() => null),
        call("STP5100R01", { status: "PENDING", trade_date: DATA.order_day || day }).then(res => objects(res.datasets.main)).catch(() => []),
        call("STP0200R02", { date: day }).then(res => objects(res.datasets.main)).catch(() => null),
        call("STP9500R01", { mine: true }).then(res => objects(res.datasets.main)).catch(() => []),
      ]);
      drawNotes(todays);
      const steps = stepRes && objects(stepRes.datasets.main);
      if (!steps) { flow.replaceChildren(h("div", { class: "empty", text: "오늘의 작업 단계를 읽지 못했어요. 마감 점검(STP-2400)에서 확인해요" })); return; }
      // R-161 빠진 영업일: 일 마감을 하지 않은 지난 영업일이 있으면 맨 위에 (오늘을 마감하기 전에 채울지 정해야 해요)
      const m = stepRes.meta || {};
      const missed = m.missed_count ? [item("bad", `일 마감을 하지 않은 영업일 ${nf.format(m.missed_count)}일`,
        `${m.missed}. 오늘을 마감하기 전에 지난 날부터 차례로 채우거나 건너뛸지 정해요`,
        "/screen/STP-2400?" + new URLSearchParams({ date_from: m.missed_first, date_to: m.missed_last }), "빠진 날 보기")] : [];
      // 개발 요청 가운데 내 차례 (보완·테스트·확인): 현업은 '지금' 한 줄 그대로
      const mineNow = devs.filter(r => (r.can_edit && r.status === "RETURNED") || r.can_test || r.can_close);
      const devItems = mineNow.map(r => item("ask", `개발 요청 ${r.request_text || r.request_no} · ${r.now}`, r.title,
        "/screen/STP-9500", "개발 요청 열기"));
      const open = steps.filter(left), rest = steps.filter(r => !left(r));
      flow.replaceChildren(...steps.map(r => h("a", { class: "tstep " + (left(r) || "ok"), role: "listitem", href: stepUrl(r), title: r.detail || "" },
        h("span", { class: "tname", text: r.step }), h("span", { class: "tstate", text: r.state }))));
      const waiting = asks.length ? [item("ask", `결재 대기 ${nf.format(asks.length)}건`, asks.slice(0, 3).map(a => a.request_label || a.request_key).join(", ") + (asks.length > 3 ? " …" : ""),
        "/screen/STP-5100", "주문 결재 열기")] : [];
      const jobs = [...missed, ...waiting, ...devItems, ...open.map(r => item(left(r), r.kind === "선택" ? `${r.step} (선택)` : r.step, r.detail, stepUrl(r), r.screen ? `${screenTitle(r.screen)} 열기` : "마감 점검 열기"))];
      todoHead.textContent = jobs.length ? `지금 할 일 ${jobs.length}` : "지금 할 일";
      todo.replaceChildren(...(jobs.length ? jobs : [h("div", { class: "tnone", text: "지금 할 일이 없어요. 필수 단계가 모두 끝났어요" })]));
      doneHead.hidden = !rest.length;
      done.replaceChildren(...rest.map(r => item("ok", r.step, r.detail, stepUrl(r), r.screen ? screenTitle(r.screen) + " ›" : null)));
    }
    frame(null, h("main", { class: "home today" },
      h("p", { class: "crumb", text: longDay + (DATA.user ? " · " + (DATA.user.name || DATA.user.id) : "") }),
      h("div", { class: "title" }, h("h1", { text: "오늘" })),
      h("p", { class: "purpose", text: "하루 일이 어디까지 왔는지예요. 칸이나 버튼을 누르면 그 화면이 오늘 날짜로 열려요." }),
      flow,
      h("div", { class: "tcols" }, h("div", { class: "tleft" }, todoHead, todo, doneHead, done),
        h("aside", { class: "tright", "aria-label": "오늘 공지" }, notesHead, notes)),
      h("details", { class: "tall" }, h("summary", { text: "모든 화면" }), DATA.tree.map(a => h("section", { class: "harea" },
        h("h2", {}, a.name, h("span", { class: "hnote", text: a.note })),
        h("div", { class: "tiles" }, a.groups.flatMap(g => g.screens.map(m => h("a", { class: "tile", href: "/screen/" + m.id },
          h("span", { class: "tt", text: m.title }), h("span", { class: "tg", text: [g.name, m.section, m.id.slice(4)].filter(Boolean).join(" · ") }))))))))));
    load();
    window.addEventListener("focus", load);
    setInterval(() => { if (!document.hidden) load(); }, 30000);
  }
  function home() {
    if (calm()) return todayHome();
    frame(null, h("main", { class: "home" },
      h("h1", { text: "업무 화면" }),
      h("p", { class: "lead", text: "화면은 거래가 흘러가는 순서로 나눠요. 화면번호의 첫 자리가 대분류, 둘째 자리까지가 중분류예요. 화면은 정의 파일(YAML)에서 만들어지고, 열 이름은 DB 주석에서 가져와요." }),
      DATA.tree.map(a => h("section", { class: "harea" },
        h("h2", {}, h("span", { class: "an", text: a.id }), " " + a.name, h("span", { class: "hnote", text: a.note })),
        h("div", { class: "tiles" }, a.groups.flatMap(g => g.screens.map(m => h("a", { class: "tile", href: "/screen/" + m.id },
          h("span", { class: "sid", text: m.id }), h("span", { class: "tt", text: m.title }),
          h("span", { class: "tg", text: m.section ? g.name + " · " + m.section : g.name })))))))));
  }

  // ---------- 실시간 연결 ----------
  // One stream a page: grids that reload and 알림 both listen to it.
  let liveES = null;
  function liveStream() {
    if (liveES || !window.EventSource) return liveES;
    liveES = new EventSource("/api/live");
    const dot = document.getElementById("live-dot");
    if (dot) {
      liveES.addEventListener("open", () => { dot.classList.remove("off"); dot.classList.add("on"); dot.title = "실시간 연결됨"; });
      liveES.addEventListener("error", () => { dot.classList.remove("on"); dot.classList.add("off"); dot.title = "실시간 연결 끊김 (자동 재연결)"; });
    }
    return liveES;
  }

  // ---------- 알림 ----------
  // What just finished (a fill, an order the broker answered, settlements, the day's NAV, a reconciliation run),
  // said once as a card in the bottom right corner, and kept in a list under the 알림 button at the right end of the top bar.
  // The server rebuilds notices from the records, so nothing is lost; what was read is kept in this browser only.
  // A card goes by itself after 6 s (the line under it is the time left; the mouse on it stops the clock); a warning
  // (a refused order, a reconciliation break) stays until closed. Fills of one order update one card.
  // Only a tab that is in view shows cards; with 창 밖 알림 on, a hidden page asks the system to say it (one per notice).
  const Notices = (() => {
    const KINDS = ["체결", "주문", "결재", "시세", "결제", "마감", "대사", "입출금"];
    const TABS = [["전체", null], ["체결", ["체결", "결제"]], ["주문·결재", ["주문", "결재"]], ["시세", ["시세"]], ["마감", ["마감", "입출금"]], ["대사·오류", null, true]];
    const GO = { "STP-1200": "블로터에서 보기", "STP-2100": "대사 결과 보기", "STP-2400": "마감 점검 보기", "STP-3400": "예수금 보기",
                 "STP-5100": "결재 화면 보기" };
    const MAX_CARDS = 4, LIFE_MS = 6000;
    const at = k => "notice." + DATA.db + "." + k;   // read marks are per DB: the sample and 모의 are not the same list
    const clock = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
    const dayOf = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
    let list = [];                                   // newest first
    let readTo = prefs.get(at("readTo"));            // everything up to this time is read
    const readIds = new Set((prefs.get(at("read")) || "").split(",").filter(Boolean));
    const off = new Set((prefs.get("notice.off") || "").split(",").filter(Boolean));   // kinds that get no card
    let osOn = prefs.get("notice.os") === "on";
    let btn = null, badge = null, drawer = null, tab = 0, started = false, dropped = 0;
    const stack = h("div", { class: "nstack", role: "region", "aria-label": "새 알림" });

    const unread = n => !(readTo && n.at <= readTo) && !readIds.has(n.id);
    const tone = n => n.level === "warn" ? "warn" : n.kind === "체결" ? (n.side === "SELL" ? "sell" : "buy")
      : n.kind === "마감" ? "close" : n.level === "ok" ? "ok" : "info";
    // a notice is one account's: with several accounts its link opens that account, and the card names it
    const href = n => {
      const q = new URLSearchParams(n.params || {});
      if (n.account && ACCOUNTS.length > 1) q.set("account", n.account);
      const s = q.toString();
      return "/screen/" + n.screen + (s ? "?" + s : "");
    };
    const acctOf = n => n.account && ACCOUNTS.length > 1 ? n.account : null;
    const time = iso => clock.format(new Date(iso));
    const inTab = (n, i) => { const t = TABS[i]; return t[2] ? n.level === "warn" || n.kind === "대사" : !t[1] || t[1].includes(n.kind); };

    function saveRead() {
      prefs.set(at("readTo"), readTo || "");
      prefs.set(at("read"), [...readIds].slice(-300).join(","));
    }
    function markRead(ids) { ids.forEach(id => readIds.add(id)); saveRead(); paint(); }
    function markAll() { if (list.length) readTo = list[0].at; readIds.clear(); saveRead(); paint(); }

    // fills of one order that come one after another are one line: the newest says where the order is now
    function merged(items) {
      const out = [];
      for (const n of items) {
        const last = out[out.length - 1];
        if (last && n.group && last.group === n.group) { last.ids.push(n.id); last.count++; last.unread ||= unread(n); continue; }
        out.push(Object.assign({}, n, { ids: [n.id], count: 1, unread: unread(n) }));
      }
      return out;
    }

    function paint() {
      if (!badge) return;
      const k = list.filter(unread).length;
      badge.textContent = k > 99 ? "99+" : String(k);
      badge.hidden = k === 0;
      btn.title = k ? `안 읽은 알림 ${k}건` : "알림 내역";
      if (drawer && drawer.open) renderDrawer();
    }

    // ---- 카드 ----
    function card(n) {
      const sticky = n.level === "warn";
      const go = () => { markRead([n.id]); location.href = href(n); };
      const close = h("button", { type: "button", class: "nx", "aria-label": "알림 닫기", title: "닫기",
        onclick: e => { e.stopPropagation(); remove(el); } }, "✕");
      const el = h("div", { class: "ncard t-" + tone(n) + (sticky ? " sticky" : ""), role: sticky ? "alert" : "status", tabindex: "0",
        "data-group": n.group || null, onclick: go, onkeydown: e => { if (e.key === "Enter") go(); if (e.key === "Escape") remove(el); } },
        h("div", { class: "nh" }, h("span", { class: "nk", text: n.kind }),
          acctOf(n) ? h("span", { class: "sid", text: acctOf(n) }) : null, h("span", { class: "ntm", text: time(n.at) }),
          h("span", { class: "sid", text: n.screen }), close),
        h("div", { class: "ntl", text: n.title }),
        h("div", { class: "nd", text: n.detail }),
        h("span", { class: "ngo", text: (GO[n.screen] || "화면 보기") + " →" }),
        sticky ? null : h("div", { class: "nbar" }));
      el.notice = n;
      if (!sticky) live(el);
      return el;
    }
    function live(el) {      // the line under a card runs out, then the card goes (paused while the mouse is on it)
      const bar = el.querySelector(".nbar");
      if (REDUCED.matches) { clearTimeout(el.timer); el.timer = setTimeout(() => { if (!el.matches(":hover")) remove(el); else live(el); }, LIFE_MS); return; }
      bar.style.animation = "none"; void bar.offsetWidth; bar.style.animation = "";
      bar.onanimationend = () => remove(el);
    }
    function remove(el) {
      if (!el.isConnected || el.classList.contains("going")) return;
      clearTimeout(el.timer);
      if (REDUCED.matches) { el.remove(); return tidy(); }
      el.classList.add("going");
      el.addEventListener("animationend", () => { el.remove(); tidy(); }, { once: true });
    }
    function tidy() {
      const more = stack.querySelector(".nmore");
      if (!stack.querySelector(".ncard")) { dropped = 0; if (more) more.remove(); }
      else if (more) more.firstChild.textContent = `알림 ${dropped}건 더`;
    }
    function show(n) {
      if (off.has(n.kind)) return;
      const same = n.group && [...stack.querySelectorAll(".ncard")].find(c => c.dataset.group === n.group && !c.classList.contains("going"));
      if (same) { same.replaceWith(card(n)); return; }       // the order's card now says 2/4 → 4/4
      stack.prepend(card(n));
      const cards = [...stack.querySelectorAll(".ncard:not(.going)")];
      if (cards.length > MAX_CARDS) {                      // the oldest that would go by itself goes first
        const out = cards.slice(MAX_CARDS).reverse().find(c => !c.classList.contains("sticky")) || cards[cards.length - 1];
        out.remove(); dropped++;
        let more = stack.querySelector(".nmore");
        if (!more) { more = h("button", { type: "button", class: "nmore", onclick: () => openDrawer() }, h("span"), h("b", { text: " · 내역 보기" })); stack.append(more); }
        more.firstChild.textContent = `알림 ${dropped}건 더`;
      }
    }
    function system(n) {       // 창 밖 알림: the tag makes several open tabs one notification
      if (!osOn || !("Notification" in window) || Notification.permission !== "granted" || off.has(n.kind)) return;
      try {
        const x = new Notification(`[${n.kind}] ${n.title}`, { body: n.detail, tag: "stpui-" + DATA.db + "-" + n.id });
        x.onclick = () => { window.focus(); markRead([n.id]); location.href = href(n); };
      } catch (e) { /* the browser said no */ }
    }

    function arrive(items) {
      const have = new Set(list.map(n => n.id));
      const fresh = items.filter(n => !have.has(n.id));
      if (!fresh.length) return;
      list = [...fresh.slice().reverse(), ...list].slice(0, 200);
      if (document.visibilityState === "visible") fresh.forEach(show);
      else fresh.forEach(system);
      paint();
    }

    // ---- 알림 내역 ----
    function renderDrawer() {
      const items = merged(list.filter(n => inTab(n, tab)));
      const unreadN = list.filter(unread).length;
      const rows = [];
      let day = null;
      const today = dayOf.format(new Date());
      for (const n of items) {
        const d = dayOf.format(new Date(n.at));
        if (d !== day) { day = d; rows.push(h("li", { class: "nday", text: (d === today ? "오늘 " : "") + d })); }
        rows.push(h("li", {}, h("a", { class: "nrow t-" + tone(n) + (n.unread ? "" : " read"), href: href(n),
          onclick: () => markRead(n.ids) },
          h("span", { class: "ndot", "aria-hidden": "true" }),
          h("span", { class: "nbody" },
            h("span", { class: "nk2", text: [n.kind, acctOf(n), n.screen].filter(Boolean).join(" · ") }),
            h("span", { class: "ntl", text: n.title }),
            h("span", { class: "nd", text: (n.count > 1 ? `${n.count}회 체결 · ` : "") + n.detail })),
          h("span", { class: "ntm", text: time(n.at).slice(0, 5) }))));
      }
      const settings = h("details", { class: "nset" }, h("summary", { text: "알림 설정" }),
        h("p", { class: "nhint", text: "카드를 띄울 종류 (끈 종류도 내역에는 남아요)" }),
        h("div", { class: "nkinds" }, KINDS.map(k => h("label", {},
          h("input", { type: "checkbox", checked: !off.has(k), onchange: e => {
            if (e.target.checked) off.delete(k); else off.add(k);
            prefs.set("notice.off", [...off].join(","));
          } }), " " + k))),
        h("label", { class: "nos" }, h("input", { type: "checkbox", checked: osOn, onchange: async e => {
          osOn = e.target.checked;
          if (osOn && "Notification" in window && Notification.permission === "default") osOn = (await Notification.requestPermission()) === "granted";
          e.target.checked = osOn;
          prefs.set("notice.os", osOn ? "on" : "off");
        } }), " 창 밖 알림 (이 화면이 안 보일 때 윈도우 알림으로)"));
      drawer.replaceChildren(
        h("div", { class: "ndh" }, h("h2", { text: "알림 내역" }), h("span", { class: "count", text: `안 읽음 ${unreadN}` }),
          h("button", { type: "button", class: "ghost", disabled: !unreadN, onclick: markAll }, "모두 읽음"),
          h("button", { type: "button", class: "nx", "aria-label": "닫기", onclick: closeDrawer }, "✕")),
        h("div", { class: "ntabs", role: "tablist" }, TABS.map((t, i) => h("button", { type: "button", role: "tab",
          class: i === tab ? "on" : null, "aria-selected": i === tab ? "true" : "false",
          onclick: () => { tab = i; renderDrawer(); } }, t[0]))),
        items.length ? h("ul", { class: "nlist" }, rows) : h("div", { class: "empty", text: "알림이 없어요" }),
        h("div", { class: "nfoot" }, settings,
          h("p", { class: "nhint", text: "알림은 원장·주문 응답·대사 기록에서 다시 만들어서 지워지지 않아요. 읽음 표시만 이 브라우저에 남아요." })));
    }
    function openDrawer() {
      if (!drawer) {
        drawer = h("aside", { class: "ndrawer", "aria-label": "알림 내역", tabindex: "-1" });
        drawer.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
        document.body.append(drawer);
        document.addEventListener("mousedown", e => {
          if (drawer.open && !drawer.contains(e.target) && !btn.contains(e.target) && !stack.contains(e.target)) closeDrawer();
        });
      }
      drawer.open = true; drawer.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      renderDrawer(); drawer.focus();
      fetchList();
    }
    function closeDrawer() {
      if (!drawer || !drawer.open) return;
      drawer.open = false; drawer.hidden = true;
      btn.setAttribute("aria-expanded", "false"); btn.focus();
    }

    async function fetchList() {
      try {
        const r = await fetch("/api/notices");
        if (!r.ok) return;
        const got = (await r.json()).notices;
        const have = new Set(got.map(n => n.id));
        list = [...got, ...list.filter(n => !have.has(n.id))].sort((a, b) => a.at < b.at ? 1 : a.at > b.at ? -1 : 0).slice(0, 200);
        if (readTo === null) { readTo = list.length ? list[0].at : new Date().toISOString(); saveRead(); }   // a first visit starts read
        paint();
      } catch (e) { /* the list comes next time */ }
    }

    function bellIcon() {
      const s = svg("svg", { viewBox: "0 0 24 24", class: "bell", "aria-hidden": "true" });
      s.append(svg("path", { d: "M6 8a6 6 0 1 1 12 0c0 7 3 8 3 8H3s3-1 3-8" }), svg("path", { d: "M10 20a2 2 0 0 0 4 0" }));
      return s;
    }

    return {
      button() {
        badge = h("span", { class: "nbadge", hidden: true });
        btn = h("button", { type: "button", class: "bellbtn", "aria-haspopup": "dialog", "aria-expanded": "false", title: "알림 내역",
          onclick: () => (drawer && drawer.open ? closeDrawer() : openDrawer()) },
          bellIcon(), "알림", badge);
        return btn;
      },
      start() {
        if (started) return;
        started = true;
        document.body.append(stack);
        fetchList();
        const es = liveStream();
        if (es) es.addEventListener("notice", e => { try { arrive(JSON.parse(e.data)); } catch (x) { /* not a list */ } });
      },
    };
  })();

  // ---------- screen ----------
  function Screen(def) {
    def = featured(def);
    const grids = {};
    const condEls = {};
    const status = h("div", { class: "status", role: "status", "aria-live": "polite" });
    const urlParams = new URLSearchParams(location.search);
    // 다른 화면에서 값을 받아 열면(셀 연결·drill) 받지 않은 조회기간은 비워요: 오늘~오늘이면 그날이 아닌 것을 못 찾아요
    const drilled = def.conditions.some(c => urlParams.has(c.name));
    const RANGE = new Set(["date_from", "date_to"]);

    function condValues() {
      const out = {};
      for (const c of def.conditions) {
        if (c.type === "account") continue;     // 계좌는 조건 값이 아니라 화면이 보는 계좌 (요청마다 따로 가요)
        const el = condEls[c.name];
        if (c.type === "bool") { if (el.checked) out[c.name] = true; }
        else if (el.value !== "") out[c.name] = c.type === "date" ? dateValue(el) : el.value;
      }
      return out;
    }

    function condField(c) {
      const id = "c-" + c.name;
      if (c.type === "account") {    // 계좌 조건: 맨 위 계좌 선택과 같은 값, 바꾸면 그 계좌로 화면을 다시 열어요
        const mine = ACCOUNTS.filter(a => allowed(c, a));     // 이 화면에서 주문하는 계좌 가운데 내 권한이 있는 계좌만 (12/6)
        const el = h("select", { id, disabled: mine.length < 2 }, mine.length ? mine.map(a => h("option", {
          value: a.account_id, selected: a.account_id === ACCOUNT, text: accountLabel(a) }))
          : h("option", { value: "", text: `${RIGHT_NAMES[c.right] || c.right} 권한이 있는 계좌가 없어요` }));
        el.addEventListener("change", () => pickAccount(el.value));
        condEls[c.name] = el;
        return h("label", { class: "cond account", for: id, "data-cond": c.name }, h("span", {}, c.label), el);   // 다른 조건과 한 줄 (12/6)
      }
      let def0 = urlParams.get(c.name) ?? (drilled && RANGE.has(c.name) && !c.required ? ""
        : dayDefault(c.default));
      let el;
      if (c.type === "select") {
        el = h("select", { id }, c.required ? null : h("option", { value: "", text: "전체" }),
          c.options.map(o => h("option", { value: o, text: codeName(c, o) ? `${codeName(c, o)} (${o})` : o, selected: o === def0 })));
      } else if (c.type === "bool") {
        el = h("input", { id, type: "checkbox", checked: def0 === "true" || def0 === true });
      } else if (c.type === "number") {
        el = h("input", { id, type: "number", min: "0", step: "1", inputmode: "numeric", value: def0 || "",
          autocomplete: "off" });
      } else {
        el = c.type === "date" ? dateInput({ id }, def0)
          : h("input", { id, type: "text", value: def0 || "", autocomplete: "off", spellcheck: "false", size: 10 });
      }
      el.addEventListener(c.type === "bool" || c.type === "select" || c.type === "date" ? "change" : "input", recalc);
      el.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); search(); } });
      condEls[c.name] = el;
      const lk = c.lookup ? def.lookups[c.lookup] : null;
      // 조회기간(12/6 사용자 '조회조건 한 줄'): 바로 이어지는 시작일·종료일은 "조회기간 [ ] ~ [ ]"로 붙여 그려요
      const at = def.conditions.indexOf(c), prev = def.conditions[at - 1], next = def.conditions[at + 1];
      const pairs = (a, b) => a && b && a.type === "date" && b.type === "date" && a.name.endsWith("_from") && b.name.endsWith("_to")
        && a.name.slice(0, -5) === b.name.slice(0, -3) && (a.tab || null) === (b.tab || null);
      const isTo = pairs(prev, c), isFrom = pairs(c, next);
      const text = isTo ? "~" : isFrom ? (c.label === "시작일" ? "조회기간" : c.label.replace(/\s*\(부터\)$/, "")) : c.label;
      return h("label", { class: "cond" + (c.type === "bool" ? " bool" : "") + (isTo ? " to" : ""), for: id, "data-cond": c.name, title: c.label },
        h("span", isTo ? { "aria-label": c.label } : {}, text, c.required && !isTo ? h("b", { class: "req", title: "필수", text: " *" }) : null),
        lk ? withLookup(el, lk, c.lookup_params, condValues, condEls) : el.box || el);
    }

    // Grids that share a transaction and parameters share one call.
    function missingRequired(g) {
      const vals = condValues();
      return def.conditions.filter(c => c.required && g.tx_params.includes(c.name) && !(c.name in vals));
    }

    async function load(list, paramsOf, opts = {}) {
      const calls = new Map();
      const ready = [];
      for (const g of list) {
        const missing = g.load === "master" ? [] : missingRequired(g);
        if (missing.length) grids[g.id].clear("필수 조회조건을 넣어 주세요: " + missing.map(c => c.label).join(", "));
        else ready.push(g);
      }
      list = ready;
      if (!list.length) return;
      for (const g of list) {
        const params = { ...paramsOf(g), ...(g.fixed || {}) };   // 고정 조회조건은 늘 같은 값
        delete params._asset;
        if (g.asset_col && asset) params._asset = `${asset}:${g.asset_col}`;   // 자산 탭: 고른 묶음의 줄만
        grids[g.id].params = params;
        const key = g.tx + JSON.stringify(params);
        if (!calls.has(key)) calls.set(key, { tx: g.tx, params, grids: [] });
        calls.get(key).grids.push(g);
      }
      if (!opts.live) list.forEach(g => grids[g.id].busy(true));
      const started = performance.now();
      const done = await Promise.all([...calls.values()].map(async c => {
        try {
          const res = await call(c.tx, c.params);
          c.grids.forEach(g => grids[g.id].fill(res.datasets[g.dataset], res.meta, opts.live));
          return `${c.tx} ${res.elapsed_ms}ms`;
        } catch (e) {
          c.grids.forEach(g => grids[g.id].fail(e.message));
          return `${c.tx} 오류`;
        }
      }));
      const when = new Date().toLocaleTimeString("sv-SE");
      status.textContent = `${opts.live ? "실시간 갱신 " + when + " · " : ""}${done.join(" · ")} · 화면 ${Math.round(performance.now() - started)}ms`;
      syncArrows();
    }

    function editValues() {
      const out = {};
      for (const e of def.grids.filter(x => x.edit)) {
        const v = grids[e.id] && grids[e.id].editValue();
        if (v !== undefined) out[e.edit.param] = v;
      }
      return out;
    }
    function searchParams(g) {
      const all = condValues();
      // 다른 탭의 조건은 이 탭 그리드에 보내지 않아요 (같은 트랜잭션을 탭마다 쓰는 화면: 종목정보 자산별 탭)
      const other = new Set(def.conditions.filter(c => c.tab && g.tab && c.tab !== g.tab).map(c => c.name));
      const out = Object.fromEntries(Object.entries(all).filter(([k]) => g.tx_params.includes(k) && !other.has(k)));
      // 입력 그리드: what is typed there goes along as one condition (`행키:값,…`); before it has rows, nothing
      for (const e of def.grids.filter(x => x.edit && g.tx_params.includes(x.edit.param))) {
        const v = grids[e.id] && grids[e.id].editValue();
        if (v !== undefined) out[e.edit.param] = v;
      }
      // 체크박스와 화면에서 쓰는 줄: 그 그리드가 가진 값이 같은 이름의 조건으로 가요 (비면 보내지 않아요)
      for (const x of def.grids) {
        if (!grids[x.id]) continue;
        for (const [param, v] of Object.entries(grids[x.id].given())) if (g.tx_params.includes(param) && v) out[param] = v;
      }
      return out;
    }

    let recalcTimer = null;
    function recalc() {
      const list = def.grids.filter(g => g.load === "input");
      if (!list.length) return;
      clearTimeout(recalcTimer);
      recalcTimer = setTimeout(() => load(list, searchParams), 120);
    }

    function search() {
      const list = def.grids.filter(g => g.load !== "master");
      def.grids.filter(g => g.load === "master").forEach(g => grids[g.id].clear("목록에서 행을 고르세요"));
      const typed = list.filter(g => g.edit);
      if (!typed.length) return load(list, searchParams);
      // 조회는 입력 그리드를 새로 채워요: 고친 값과 추가한 행을 버리고, 새 행이 온 뒤에 그 행으로 계산 그리드를 불러요
      typed.forEach(g => grids[g.id].forget());
      return load(list.filter(g => g.load !== "input"), searchParams)
        .then(() => load(list.filter(g => g.load === "input"), searchParams));
    }

    let lastPick = null;     // 간편 AI가 읽는 '고른 행'
    function onSelect(master, row) {
      lastPick = row ? { g: master, row } : null;
      syncArrows();
      const details = def.grids.filter(g => g.load === "master" && g.master === master.id);
      if (!details.length || !row) return;
      const linked = g => Object.fromEntries(Object.entries(g.link).map(([p, col]) => [p, row[col]]));
      // 화살표 짝 그리드: 다른 법인·계좌를 고르면 체크를 비워요 (앞에서 체크한 행이 엉뚱한 곳으로 가지 않게)
      details.filter(g => g.pick && JSON.stringify(grids[g.id].params || {}) !== JSON.stringify(linked(g))).forEach(g => grids[g.id].unpick());
      const said = col => codeName(master.columns.find(c => c.name === col), row[col]) ?? row[col];   // a code by its name
      const aboutCols = g => g.about && g.about.length ? g.about : Object.values(g.link);
      details.forEach(g => grids[g.id].about([...new Set(aboutCols(g).map(said).filter(v => v != null && v !== ""))]
        .map(v => typeof v === "number" ? nf.format(v) : v).join(" · ")));   // whose detail this is
      // 줄줄이 딸린 표(법인 → 계좌 → 장부): 그 아래 표는 새 행을 고를 때까지 비워요 (계좌가 없는 법인이면 비운 채)
      const below = id => def.grids.filter(x => x.load === "master" && x.master === id).flatMap(x => [x, ...below(x.id)]);
      details.flatMap(d => below(d.id)).forEach(x => grids[x.id].clear("목록에서 행을 고르세요"));
      load(details, linked);
    }

    function drill(g, row) {
      if (!g.drill || !row) return;
      // 같은 화면의 다른 그리드를 이 행의 값으로 다시 읽어요 (12/12: 모형 이력을 두 번 누르면 위 분개 모형이 그 버전으로).
      // 목록에서 행을 다시 고르면 그 그리드는 원래 값(그날 것)으로 돌아가요.
      if (g.drill.grid) {
        const target = def.grids.find(x => x.id === g.drill.grid);
        if (!target) return;
        const add = Object.fromEntries(Object.entries(g.drill.params || {}).map(([p, col]) => [p, row[col]]));
        load([target], () => Object.assign({}, grids[target.id].params || {}, add));
        return;
      }
      // one screen for every row, or the one the row itself names (only a screen the definition lists)
      const target = g.drill.by ? row[g.drill.by] : g.drill.screen;
      if (g.drill.by && !(g.drill.screens || []).includes(target)) return;
      if (target === def.id) {
        for (const [cond, col] of Object.entries(g.drill.params || {})) if (condEls[cond]) condEls[cond].value = row[col] ?? "";
        const first = def.conditions.find(c => c.required && condValues()[c.name] === undefined);
        if (first) condEls[first.name].focus();
        recalc();
        return;
      }
      const q = new URLSearchParams();
      for (const [cond, col] of Object.entries(g.drill.params || {})) if (row[col] != null) q.set(cond, row[col]);
      if (g.drill.account && row[g.drill.account]) q.set("account", row[g.drill.account]);   // open it for that account
      location.href = "/screen/" + target + "?" + q.toString();
    }

    // 처리 버튼: the input window starts from the selected row (and what the grid was opened with);
    // when it is done the grids are read again in place, so the changed cells light up.
    function onAction(g, b, row) {
      const ctx = Object.assign({}, grids[g.id].params || {}, row || {});
      const given = grids[g.id].given();
      // 이번 주문 배분처럼 조건 칸의 값도 받는 처리 (그리드가 주는 값이 먼저). 다른 그리드에서 고친 값(그룹 공동 매수의
      // 바스켓 배분 비율)도 그 이름의 값으로 받아요
      const cv = Object.assign(condValues(), editValues());
      const extra = Object.fromEntries((b.params || []).filter(p => p in given || p in cv).map(p => [p, p in given ? given[p] : cv[p]]));
      const n = g.pick && b.params.includes(g.pick.param) ? grids[g.id].pickedKeys().length : 0;
      const done = async res => {
        if (b.reload) {   // the top bar shows it too (계좌 선택): open the page again and say it there
          try { sessionStorage.setItem(TOAST_KEY, res.message); } catch (e) { /* private mode */ }
          return location.reload();
        }
        if (b.clears) grids[g.id].dropPicked();   // 요청으로 넘어간 줄은 화면에서 지워요
        toast(res.message);
        await refresh();
        status.textContent = `${b.tx} ${res.elapsed_ms}ms · ${res.message}`;
      };
      const form = lead => openForm(def, g, b, ctx, done,
        { extra, lead, about: n ? `체크한 ${n}건: ${grids[g.id].pickedKeys().join(", ")}` : null });
      if (!b.direct) return form();
      // 바로 실행(12/12 사용자): 창 없이 고른 행의 값으로 처리해요. 서버가 더 물을 때(ask)만 그 까닭과 함께 창을 띄우고,
      // 거부되면 까닭을 알림으로 보여요.
      const fromRow = Object.fromEntries(b.fields.filter(f => f.readonly && f.column && ctx[f.column] != null)
        .map(f => [f.name, ctx[f.column]]));
      status.textContent = `${b.tx} ${b.label} 처리 중…`;
      act(b.tx, Object.assign(fromRow, extra)).then(async res => {
        if (res.ask && res.ask.length) {
          await refresh();
          return form(res.message);
        }
        return done(res);
      }, ex => { toast(ex.message, true); status.textContent = `${b.tx} · ${ex.message}`; });
    }
    // 요청 상자: 보내고 나면 목록을 조회조건대로 다시 읽어 맨 위(방금 맡긴 일)를 골라요
    async function composed(g, b, values) {
      const res = await act(b.tx, values);
      toast(res.message);
      await search();
      status.textContent = `${b.tx} ${res.elapsed_ms}ms · ${res.message}`;
      return res;
    }
    async function refresh() {
      const shown = g => grids[g.id].params !== undefined;
      const again = g => g.load === "input" ? searchParams(g) : grids[g.id].params;   // 체크와 쓴 줄은 지금 값으로
      await load(def.grids.filter(g => g.load !== "master" && shown(g)), again, { live: true });
      await load(def.grids.filter(g => g.load === "master" && shown(g)), again, { live: true });
    }
    // 새 행 저장: 입력 창의 확인과 같은 처리 트랜잭션에, 그리드가 주는 값(체크·쓴 줄·조건)을 더해 보내요.
    function insertExtra(g, b) {
      const given = grids[g.id].given();
      const cv = condValues();
      const ctx = grids[g.id].params || {};
      const fromRow = Object.fromEntries(b.fields.filter(f => f.readonly && f.column && ctx[f.column] != null).map(f => [f.name, ctx[f.column]]));
      return Object.assign(fromRow, Object.fromEntries((b.params || []).filter(p => p in given || p in cv).map(p => [p, p in given ? given[p] : cv[p]])));
    }
    async function inserted(g, done) {
      const msg = done.length > 1 ? `${done.length}건 저장했어요` : done[0].res.message;
      if (done.some(d => d.b.reload)) {
        try { sessionStorage.setItem(TOAST_KEY, msg); } catch (e) { /* private mode */ }
        return location.reload();
      }
      toast(msg);
      await refresh();
      const last = done[done.length - 1];
      status.textContent = `${last.b.tx} ${last.res.elapsed_ms}ms · ${msg}`;
    }
    // 화면에서 쓰는 줄의 줄 추가: 입력 창은 처리 버튼과 같고, 확인은 서버에 가지 않고 줄 하나를 더해요.
    function onDraft(g, add) {
      const b = { label: "추가", fields: g.draft.fields, shows: [], tx: null,
        note: "저장하지 않아요. 줄을 체크하면 오른쪽에서 묶음으로 다시 계산돼요." };
      openForm(def, g, b, {}, res => toast(res.message), { run: async values => ({ message: add(values) }) });
    }

    // 공통 버튼 초기화(12/4): 조회조건을 기본값으로, 화면에서 쓴 줄·고친 값·체크를 비우고 화면을 처음 연 상태로 되돌려요.
    // 계좌는 맨 위 계좌 선택이 정하므로 그대로예요.
    function resetScreen() {
      for (const c of def.conditions) {
        const el = condEls[c.name];
        if (!el || c.type === "account") continue;
        const v = dayDefault(c.default);
        if (c.type === "bool") el.checked = v === "true" || v === true;
        else if (c.type === "select") el.value = v ?? (c.required && c.options.length ? c.options[0] : "");
        else el.value = v ?? "";
      }
      def.grids.forEach(g => grids[g.id].reset());
      if (urlParams.toString()) history.replaceState(null, "", location.pathname);
      opening();
      toast("화면을 처음 상태로 되돌렸어요");
    }
    // 자산 탭 (12/17 화면 원칙): 조회·종목·결재·대사는 한 화면에서 자산 묶음을 탭으로 골라요. asset_col이 있는 그리드는
    // 고른 묶음의 줄만 받고(서버가 거름), assets가 붙은 화면 탭은 그 묶음에서만 보여요. 주소의 ?asset=번호로 열 수 있어요.
    const ASSETS = def.assets || [];
    const knownAsset = n => ASSETS.some(a => a.no === n);
    const askedAsset = urlParams.has("asset") ? Number(urlParams.get("asset")) : NaN;
    const savedAsset = prefs.get("asset." + def.id) === null ? NaN : Number(prefs.get("asset." + def.id));
    let asset = knownAsset(askedAsset) ? askedAsset : knownAsset(savedAsset) ? savedAsset : ((ASSETS[0] || {}).no ?? 0);
    let assetPanes = null;   // tabbed()가 채워요: 고른 묶음에 맞는 화면 탭만 보이게
    function assetStrip() {
      if (ASSETS.length < 2) return null;
      const buttons = {};
      const pick = no => {
        if (no === asset) return;
        asset = no;
        prefs.set("asset." + def.id, String(no));
        const u = new URL(location.href);
        u.searchParams.set("asset", String(no));
        history.replaceState(null, "", u.pathname + u.search);
        mark();
        if (assetPanes) assetPanes();
        const shown = g => grids[g.id].params !== undefined || g.load === "open" || g.load === "input";
        const list = def.grids.filter(g => g.asset_col && g.load !== "master" && shown(g));
        def.grids.filter(g => g.asset_col && g.load === "master").forEach(g => grids[g.id].clear("목록에서 행을 고르세요"));
        if (list.length) load(list, g => (g.load === "input" ? searchParams(g) : grids[g.id].params || searchParams(g)));
      };
      const mark = () => ASSETS.forEach(a => {
        buttons[a.no].setAttribute("aria-checked", String(a.no === asset));
        buttons[a.no].tabIndex = a.no === asset ? 0 : -1;
      });
      const strip = h("div", { class: "atabs", role: "radiogroup", "aria-label": "자산" },
        h("span", { class: "alabel", text: "자산" }),
        ASSETS.map(a => buttons[a.no] = h("button", { type: "button", role: "radio", class: "atab", "data-asset": a.no,
          onclick: () => pick(a.no) }, a.name)));
      strip.addEventListener("keydown", e => {
        if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
        const i = ASSETS.findIndex(a => a.no === asset);
        const next = ASSETS[(i + (e.key === "ArrowRight" ? 1 : ASSETS.length - 1)) % ASSETS.length];
        pick(next.no);
        buttons[next.no].focus();
      });
      mark();
      return strip;
    }
    // 간편 AI의 맥락: 이 화면, 자산 탭, 조회조건, 고른 행(보이는 열만, 열두 칸까지)
    quickContext = () => {
      const vals = condValues(), lines = [`${def.id} ${def.title}`];
      const a = ASSETS.find(x => x.no === asset);
      if (a && ASSETS.length > 1) lines.push(`자산 탭: ${a.name}`);
      const cv = def.conditions.filter(c => vals[c.name] !== undefined && vals[c.name] !== "").map(c => `${c.label}=${vals[c.name]}`);
      if (cv.length) lines.push("조회조건: " + cv.join(", "));
      if (lastPick) {
        const cols = lastPick.g.columns.filter(c => !c.hidden && lastPick.row[c.name] != null && lastPick.row[c.name] !== "").slice(0, 12);
        lines.push(`고른 행(${lastPick.g.title || lastPick.g.id}): ` + cols.map(c => `${c.label}=${codeName(c, lastPick.row[c.name]) ?? lastPick.row[c.name]}`).join(", "));
      }
      return { screen: def.id, text: lines.join("\n") };
    };
    const conds = def.conditions.length ? h("form", { class: "conds", onsubmit: e => { e.preventDefault(); search(); } },
      h("div", { class: "condlist" }, def.conditions.flatMap(condField)),   // 조건이 넘치면 이 안에서만 두 줄, 버튼은 첫 줄 오른쪽
      h("div", { class: "condbtns" },
        h("button", { type: "button", class: "reset", title: "조회조건과 화면에서 쓴 값을 처음으로 되돌려요", onclick: resetScreen }, "초기화"),
        h("button", { type: "submit", class: "primary", title: "Ctrl+Enter" }, "조회"))) : null;

    const arrowSyncs = [];   // 화살표 버튼 상태 (rowView가 채워요)
    const countHooks = {};   // 오른쪽 탭(right: tabs)의 탭 머리 건수
    const panels = def.grids.map(g => {
      const grid = Grid(g, { onSelect: row => onSelect(g, row), onDrill: row => drill(g, row),
        onCount: n => countHooks[g.id] && countHooks[g.id](n),
        onAction: (b, row) => onAction(g, b, row), onEdit: () => { recalc(); syncArrows(); }, lookups: def.lookups,
        onDraft: add => onDraft(g, add),
        onInsert: (b, values) => act(b.tx, Object.assign(insertExtra(g, b), values)),
        onInserted: done => inserted(g, done),
        onCompose: (b, values) => composed(g, b, values),
        leads: def.grids.some(d => d.load === "master" && d.master === g.id) });
      grids[g.id] = grid;
      return [grid.pre, grid.el].filter(Boolean);
    }).flat();

    // 좌우 구성: the list that has details on the left, its details on the right, each scrolling
    // inside its own panel. Grids that follow no row stay below, full width.
    function splitView(list = def.grids) {
      const editParams = def.grids.flatMap(g => [g.edit, g.pick, g.draft].filter(Boolean).map(x => x.param));
      const leads = g => !!g.edit || !!g.draft || list.some(d => d.load === "master" && d.master === g.id);
      const follows = g => !leads(g) && g.load === "input" && g.tx_params.some(p => editParams.includes(p));   // worked out from what is typed or checked
      const detail = g => !leads(g) && (g.load === "master" || follows(g));
      const pick = test => list.filter(test).flatMap(g => [grids[g.id].pre, grids[g.id].el].filter(Boolean));
      list.filter(g => (leads(g) || detail(g)) && g.view !== "cards")
        .forEach(g => { grids[g.id].el.style.flexGrow = g.weight; });   // share of the height (cards take what they need)
      const tab = list[0] && list[0].tab ? list[0].tab : "";
      const dets = list.filter(detail);
      const sides = [h("div", { class: "side" }, pick(leads)),
        def.right === "tabs" && dets.length > 1 ? detailTabs(dets, tab) : h("div", { class: "side" }, pick(detail))];
      sides.forEach((side, i) => rowGutters(side, `${tab}.${i ? "right" : "left"}`));
      const split = h("div", { class: "split" });
      colGutters(split, sides, [def.left, 100 - def.left], tab + ".cols",
        fr => { split.style.setProperty("--left", fr[0] + "fr"); split.style.setProperty("--right", fr[1] + "fr"); });
      return [split, ...pick(g => !leads(g) && !detail(g))];
    }
    // 오른쪽 탭 (right: tabs, 12/10 사용자: 성격이 다른 표를 위아래로 쌓지 않기): 고른 행의 상세를 탭으로 하나씩,
    // 보이는 상세가 오른쪽 높이를 다 써요. 탭 머리에 건수(표만), 고른 탭은 이 브라우저에 기억해요.
    function detailTabs(dets, tab) {
      const key = "dtab." + def.id + (tab ? "." + tab : ""), panes = {}, buttons = {}, counts = {};
      const tid = g => `dtab-${tab || "main"}-${g.id}`;
      const show = id => {
        dets.forEach(g => {
          panes[g.id].hidden = g.id !== id;
          buttons[g.id].setAttribute("aria-selected", String(g.id === id));
          buttons[g.id].tabIndex = g.id === id ? 0 : -1;
        });
        prefs.set(key, id);
        window.dispatchEvent(new Event("resize"));
      };
      const strip = h("div", { class: "tabs dtabs", role: "tablist", "aria-label": "상세" },
        dets.map(g => buttons[g.id] = h("button", { type: "button", role: "tab", class: "tab", id: tid(g), onclick: () => show(g.id) },
          g.title, counts[g.id] = h("span", { class: "dcount" }))));
      strip.addEventListener("keydown", e => {   // ←/→ move between tabs
        const i = dets.findIndex(g => buttons[g.id] === document.activeElement);
        if (i < 0 || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
        const next = dets[(i + (e.key === "ArrowRight" ? 1 : dets.length - 1)) % dets.length];
        show(next.id);
        buttons[next.id].focus();
      });
      dets.forEach(g => {
        panes[g.id] = h("div", { class: "dpane", role: "tabpanel", "aria-labelledby": tid(g) },
          [grids[g.id].pre, grids[g.id].el].filter(Boolean));
        countHooks[g.id] = n => {
          const shown = n != null && (g.view === "grid" || g.view === "taccount");
          counts[g.id].textContent = shown ? nf.format(n) : "";
          buttons[g.id].classList.toggle("none", shown && n === 0);
        };
      });
      const saved = prefs.get(key);
      show(dets.some(g => g.id === saved) ? saved : dets[0].id);
      return h("div", { class: "side dtabbed" }, strip, dets.map(g => panes[g.id]));
    }
    // 그리드 크기 (12/5 사용자): 칸 사이 막대를 끌면 좌우 너비, 패널 사이 막대를 끌면 위아래 높이가 바뀌어요.
    // 두 번 누르면 처음 크기로. 화면마다 이 브라우저에 기억해요.
    const sizeKey = key => "size." + def.id + "." + key;
    const savedSizes = (key, n) => {
      const v = (prefs.get(sizeKey(key)) || "").split(",").map(Number);
      return v.length === n && v.every(x => x > 0) ? v : null;
    };
    function drag(e, axis, onMove, onEnd) {
      e.preventDefault();
      const at = axis === "x" ? e.clientX : e.clientY, bar = e.currentTarget;
      bar.setPointerCapture(e.pointerId);
      bar.classList.add("on"); document.body.classList.add(axis === "x" ? "sizing-x" : "sizing-y");
      const move = ev => onMove((axis === "x" ? ev.clientX : ev.clientY) - at);
      const up = () => {
        bar.removeEventListener("pointermove", move); bar.removeEventListener("pointerup", up); bar.removeEventListener("pointercancel", up);
        bar.classList.remove("on"); document.body.classList.remove("sizing-x", "sizing-y");
        onEnd();
      };
      bar.addEventListener("pointermove", move); bar.addEventListener("pointerup", up); bar.addEventListener("pointercancel", up);
    }
    // 좌우: sides를 막대로 이어 box에 넣고, 끌면 이웃한 두 칸의 너비를 주고받아요(합은 그대로)
    function colGutters(box, sides, start, key, apply, decorate) {
      let fr = savedSizes(key, sides.length) || start.slice();
      apply(fr);
      const MIN = 220;
      sides.forEach((side, i) => {
        box.append(side);
        if (i === sides.length - 1) return;
        box.append(h("div", { class: "gutter col", role: "separator", "aria-orientation": "vertical", title: "끌어서 너비 조정 · 두 번 누르면 처음 크기",
          onpointerdown: e => {
            const px = sides.map(x => x.getBoundingClientRect().width);
            if (!px[i] || !px[i + 1]) return;
            drag(e, "x", dx => {
              const d = Math.max(MIN - px[i], Math.min(px[i + 1] - MIN, dx));
              fr = px.map((w, k) => k === i ? w + d : k === i + 1 ? w - d : w);
              apply(fr);
            }, () => { const sum = fr.reduce((a, b) => a + b, 0); prefs.set(sizeKey(key), fr.map(x => (x / sum * 100).toFixed(1)).join(",")); });
          },
          ondblclick: () => { fr = start.slice(); apply(fr); prefs.set(sizeKey(key), ""); } }));
        if (decorate) decorate(i, box.lastChild);
      });
    }
    // 위아래: 한 칸에 쌓인 패널 사이에 막대를 두고, 끌면 이웃한 두 패널의 높이를 주고받아요(카드는 제 높이 그대로)
    function rowGutters(side, key) {
      const panels = [...side.children].filter(el => el.style.flexGrow);
      if (panels.length < 2) return;
      const start = panels.map(el => Number(el.style.flexGrow));
      const set = grow => panels.forEach((el, k) => { el.style.flexGrow = grow[k]; });
      let grow = savedSizes(key, panels.length) || start.slice();
      set(grow);
      panels.slice(0, -1).forEach((el, i) => el.after(h("div", { class: "gutter row", role: "separator", "aria-orientation": "horizontal",
        title: "끌어서 높이 조정 · 두 번 누르면 처음 크기",
        onpointerdown: e => {
          const px = panels.map(x => x.getBoundingClientRect().height);
          drag(e, "y", dy => {
            const d = Math.max(90 - px[i], Math.min(px[i + 1] - 90, dy));
            grow = px.map((v, k) => k === i ? v + d : k === i + 1 ? v - d : v);
            set(grow);
          }, () => prefs.set(sizeKey(key), grow.map(x => Math.round(x)).join(",")));
        },
        ondblclick: () => { grow = start.slice(); set(grow); prefs.set(sizeKey(key), ""); } })));
    }
    // 위아래 구성의 패널: 아래 모서리 막대를 끌면 그 목록의 높이가 바뀌어요(맨 아래 목록이 창 끝까지 늘던 것도 멈춰요)
    function bottomGrips(root) {
      root.querySelectorAll(".panel").forEach(panel => {
        if (panel.closest(".split") || panel.classList.contains("cards-panel")) return;
        const body = panel.querySelector(".gbody"), key = "g." + panel.dataset.g;
        if (!body) return;
        const put = px => { panel.dataset.sized = px ? "1" : "";
          body.style.height = px ? px + "px" : ""; body.style.maxHeight = px ? "none" : ""; body.style.minHeight = ""; };
        const was = savedSizes(key, 1);
        if (was) put(was[0]);
        panel.append(h("div", { class: "gutter grip", role: "separator", "aria-orientation": "horizontal", title: "끌어서 높이 조정 · 두 번 누르면 처음 크기",
          onpointerdown: e => {
            const top = body.getBoundingClientRect().height;
            let now = top;
            drag(e, "y", dy => { now = Math.max(Math.min(120, top), Math.round(top + dy)); put(now); }, () => prefs.set(sizeKey(key), String(now)));
          },
          ondblclick: () => { put(null); prefs.set(sizeKey(key), ""); fitLast(); } }));
      });
    }
    // 가로 칸 (탭 layout: row): the grids side by side, each as wide as its weight, filling the window's height
    // like a split (법인 | 계좌 | 장부, each following the one on its left)
    function rowView(list) {
      const row = h("div", { class: "split row" });
      const gaps = list.slice(1).map(g => g.transfer ? 48 : 12);   // 화살표가 있는 사이는 버튼이 들어갈 만큼 넓게
      colGutters(row, list.map(g => h("div", { class: "side" }, grids[g.id].el)), list.map(g => g.weight), (list[0].tab || "") + ".cols",
        fr => row.style.setProperty("--cols", fr.map((x, i) => `minmax(0, ${x}fr)` + (i < gaps.length ? ` ${gaps[i]}px` : "")).join(" ")),
        (i, bar) => { if (list[i + 1].transfer) { bar.classList.add("xgap"); bar.append(arrowBox(list[i], list[i + 1])); } });
      return [row];
    }
    // 화살표 (transfer, 12/5 사용자 STP-4420): 가로 칸의 두 그리드 사이 → ←. 체크한 행(없으면 고른 행 하나)을 입력 창 없이
    // 바로 넣고 빼요. 처리는 체크한 행과 두 그리드가 열린 값(고른 법인·계좌)만 받고, 여러 행은 한 트랜잭션이에요.
    function syncArrows() { arrowSyncs.forEach(f => f()); }
    function arrowBox(src, dst) {
      const t = dst.transfer;
      const icon = d => { const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", "0 0 16 16"); svg.setAttribute("aria-hidden", "true");
        const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", d === "right" ? "M3 8h9M8.5 4.5 12 8l-3.5 3.5" : "M13 8H4M7.5 4.5 4 8l3.5 3.5");
        svg.append(path); return svg; };
      let busyNow = false;
      async function go(from, tx, param, title) {
        const keys = grids[from.id].moving();
        if (!keys.length || busyNow) return;
        busyNow = true; sync();
        try {
          const params = Object.assign({}, grids[src.id].params || {}, grids[dst.id].params || {}, { [param]: keys.join(",") });
          const res = await act(tx, params);
          grids[src.id].unpick(); grids[dst.id].unpick();
          toast(res.message);
          await refresh();
          status.textContent = `${tx} ${res.elapsed_ms}ms · ${res.message}`;
        } catch (e) {
          toast(e.message);
          status.textContent = `${tx} · ${title}: ${e.message}`;
        } finally { busyNow = false; sync(); }
      }
      const stop = e => e.stopPropagation();   // 막대(너비 조정)로 가지 않게
      const btn = (dir, label) => h("button", { type: "button", class: "xbtn", "aria-label": label, onpointerdown: stop, ondblclick: stop },
        icon(dir), h("span", { class: "xn" }));
      const right = btn("right", `${t.add_title} (→)`), left = btn("left", `${t.remove_title} (←)`);
      right.onclick = () => go(src, t.add, src.pick.param, t.add_title);
      left.onclick = () => go(dst, t.remove, dst.pick.param, t.remove_title);
      function put(b, n, why, said) {
        b.disabled = !!why || busyNow;
        b.querySelector(".xn").textContent = n > 1 ? String(n) : "";
        b.title = why || said;
      }
      function sync() {
        const open = grids[dst.id].params !== undefined && grids[src.id].params !== undefined;
        const ro = !DATA.writable && RO_WHY;
        const a = grids[src.id].moving(), r = grids[dst.id].moving();
        put(right, a.length, ro || (!open ? "목록에서 행을 먼저 고르세요" : !a.length ? `${src.title}에서 넣을 행을 체크하세요` : ""),
          `${t.add_title}: ${src.title}에서 ${a.length}건을 ${dst.title}에 넣어요 (${a.join(", ")})`);
        put(left, r.length, ro || (!open ? "목록에서 행을 먼저 고르세요" : !r.length ? `${dst.title}에서 뺄 행을 체크하세요` : ""),
          `${t.remove_title}: ${dst.title}에서 ${r.length}건을 빼요 (${r.join(", ")})`);
      }
      arrowSyncs.push(sync);
      setTimeout(sync, 0);
      return h("div", { class: "xfer", role: "group", "aria-label": `${src.title} ↔ ${dst.title}` }, right, left);
    }
    // 탭: each tab is laid out on its own (split: its list left, its details right). Every grid stays loaded
    // while its tab is hidden, so switching shows the rows and the picked row as they were.
    function tabbed() {
      const key = "tab." + def.id, panes = {}, buttons = {};
      // 탭에 딸린 조건(tab)은 그 탭에서만 보여요. 값은 그대로 두고, 그 조건을 받는 트랜잭션만 읽어요.
      const condsFor = id => def.conditions.forEach(c => {
        const box = condEls[c.name] && condEls[c.name].closest("[data-cond]");
        if (box) box.style.display = c.tab && c.tab !== id ? "none" : "";
      });
      const show = id => {
        condsFor(id);
        def.tabs.forEach(t => {
          panes[t.id].hidden = t.id !== id;
          buttons[t.id].setAttribute("aria-selected", String(t.id === id));
          buttons[t.id].tabIndex = t.id === id ? 0 : -1;
        });
        prefs.set(key, id);
        if (ASSETS.length) prefs.set(key + "." + asset, id);
        window.dispatchEvent(new Event("resize"));   // the shown tab fits itself to the room it has
      };
      const strip = h("div", { class: "tabs", role: "tablist", "aria-label": def.title },
        def.tabs.map(t => buttons[t.id] = h("button", { type: "button", role: "tab", class: "tab", id: "tab-" + t.id,
          onclick: () => show(t.id) }, t.title)));
      strip.addEventListener("keydown", e => {   // ←/→ move between tabs
        const seen = def.tabs.filter(t => !buttons[t.id].hidden);
        const i = seen.findIndex(t => buttons[t.id] === document.activeElement);
        if (i < 0 || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
        const next = seen[(i + (e.key === "ArrowRight" ? 1 : seen.length - 1)) % seen.length];
        show(next.id);
        buttons[next.id].focus();
      });
      const list = t => def.grids.filter(g => g.tab === t.id);
      const out = def.tabs.map(t => panes[t.id] = h("div", { class: "tabpane", role: "tabpanel", "aria-labelledby": "tab-" + t.id },
        t.layout === "row" ? rowView(list(t))
          : def.layout === "split" && t.layout !== "stack" ? splitView(list(t)) : list(t).flatMap(g => [grids[g.id].pre, grids[g.id].el].filter(Boolean))));
      // 자산 탭: assets가 붙은 탭은 그 묶음에서만 보여요. 지금 탭이 숨으면 보이는 첫 탭으로, 하나만 남으면 탭 머리를 숨겨요
      const fits = t => !ASSETS.length || !t.assets || t.assets.includes(asset);
      const saved = prefs.get(key);
      const first = def.tabs.some(t => t.id === saved && fits(t)) ? saved : (def.tabs.find(fits) || def.tabs[0]).id;
      condsFor(first);
      def.tabs.forEach(t => { panes[t.id].hidden = t.id !== first; buttons[t.id].setAttribute("aria-selected", String(t.id === first));
        buttons[t.id].tabIndex = t.id === first ? 0 : -1; });
      assetPanes = () => {
        const seen = def.tabs.filter(fits);
        def.tabs.forEach(t => { buttons[t.id].hidden = !fits(t); });
        strip.hidden = seen.length < 2;
        const now = def.tabs.find(t => !panes[t.id].hidden);
        if (seen.length && (!now || !fits(now))) {
          const back = seen.find(t => t.id === prefs.get(key + "." + asset)) || seen[0];
          show(back.id);
        }
      };
      def.tabs.forEach(t => { buttons[t.id].hidden = !fits(t); });
      strip.hidden = def.tabs.filter(fits).length < 2;
      return [strip, ...out];
    }
    // The two sides fill what is left of the window, so a long list scrolls in place.
    function fitSplit() {
      app.querySelectorAll(".split").forEach(split => {
        if (!split.offsetParent) return;   // a hidden tab: fitted when it is shown
        const room = window.innerHeight - split.getBoundingClientRect().top - window.scrollY - 56;   // the status line and the page margin stay in view
        split.style.setProperty("--fit", Math.max(380, Math.round(room)) + "px");
      });
    }
    // 위아래 구성: the last list reaches down to the bottom of the window, so a long list shows as many rows as fit
    // and scrolls in place (the others keep their 360px). It is worked out again when something above it grows.
    // 탭이면 보이는 탭이 위아래 구성일 때(layout: stack) 그 탭의 마지막 목록이에요.
    const lists = parent => [...parent.querySelectorAll(":scope > .panel")].filter(p => !p.classList.contains("cards-panel"));
    const stacked = () => {
      if (def.tabs && def.tabs.length) {
        const pane = [...app.querySelectorAll(".tabpane")].find(p => !p.hidden);
        return pane && !pane.querySelector(".split") ? lists(pane).pop() : null;
      }
      const all = app.querySelector(".grids");
      return def.layout === "split" || !all ? null : lists(all).pop();
    };
    function fitLast() {
      const last = stacked(), body = last && last.querySelector(".gbody");
      if (last && last.dataset.sized) return;   // 사람이 막대로 높이를 정한 목록은 그대로
      if (!body || window.innerWidth <= 900) { if (body) body.style.maxHeight = body.style.minHeight = ""; return; }
      const below = last.getBoundingClientRect().bottom - body.getBoundingClientRect().bottom;   // a legend under the list
      const room = Math.max(360, Math.round(window.innerHeight - body.getBoundingClientRect().top - window.scrollY - below - 56));
      body.style.maxHeight = room + "px";
      // 맨 아래 목록이면 행이 적어도 창 끝까지 그리드 자리로 써요(좌우 구성과 같게). 아래에 다른 패널이 있으면 밀어내지 않아요.
      body.style.minHeight = last === last.parentElement.lastElementChild ? room + "px" : "";
    }

    // 설명 보기: 화면 정의의 guide 단계를 차례로, 화면의 한 곳을 밝히고 그 옆에 말풍선을 띄워요.
    // 설명은 화면 YAML 한 곳에만 있고(화면정의서도 같은 곳에서 생성), 가리키는 곳이 없으면 서버가 서지 않아요.
    function guideButton() {
      if (!def.guide || !def.guide.length) return null;
      const seen = prefs.get("guide." + def.id) === "1";
      return h("button", { type: "button", class: "guidebtn" + (seen ? "" : " fresh"), onclick: e => { e.currentTarget.classList.remove("fresh"); startTour(0); },
        title: seen ? "이 화면의 기능을 단계별로 보여 줘요" : "처음 여는 화면이에요. 단계별로 기능을 보여 줘요" },
        h("i", { "aria-hidden": "true", text: "?" }), "설명 보기", h("small", { text: def.guide.length + "단계" }));
    }
    function richText(text) {   // **굵게**와 `코드`만, 나머지는 글자 그대로
      return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/).filter(Boolean).map(t =>
        t.startsWith("**") ? h("b", { text: t.slice(2, -2) }) : t.startsWith("`") ? h("code", { text: t.slice(1, -1) }) : t);
    }
    function guideTarget(target) {
      const p = target.split("."), q = v => (window.CSS && CSS.escape ? CSS.escape(v) : v);
      if (p[0] === "conditions") return { els: [app.querySelector(".conds")] };
      if (p[0] === "cond") return { els: [app.querySelector(`.cond[data-cond="${q(p[1])}"]`)] };
      const panel = app.querySelector(`.panel[data-g="${q(p[1])}"]`);
      if (!panel || !p[2]) return { els: [panel] };
      if (p[2] === "tools") return { els: [panel.querySelector(".acts")], panel };
      if (p[2] === "compose") return { els: [app.querySelector(`.panel.compose[data-for="${q(p[1])}"]`)] };
      if (p[2] === "meta") return { els: [panel.querySelector(`[data-meta="${q(p[3])}"]`)], panel };
      const th = panel.querySelector(`th[data-c="${q(p[3])}"]`);
      if (!th) return { els: [], panel };
      return { els: [th], col: th, panel };
    }
    function guideRect(step) {
      let t = guideTarget(step.target);
      // 탭 화면·오른쪽 탭: 가리키는 곳이 있는 탭을 (바깥 탭부터) 먼저 열어요
      const hiddenPanes = [];
      for (let p = (t.panel || t.els[0])?.closest(".tabpane, .dpane"); p; p = p.parentElement?.closest(".tabpane, .dpane"))
        if (p.hidden) hiddenPanes.unshift(p);
      if (hiddenPanes.length) {
        hiddenPanes.forEach(p => document.getElementById(p.getAttribute("aria-labelledby"))?.click());
        t = guideTarget(step.target);
      }
      let els = t.els.filter(Boolean);
      if (!els.length) els = [t.panel || app.querySelector(".screen")];   // 아직 그려지지 않은 표시(상태 칩 등)는 그리드 전체로
      els[0].scrollIntoView({ block: "nearest" });
      const rs = els.map(e => e.getBoundingClientRect());
      let r = { l: Math.min(...rs.map(x => x.left)), t: Math.min(...rs.map(x => x.top)),
                r: Math.max(...rs.map(x => x.right)), b: Math.max(...rs.map(x => x.bottom)) };
      if (t.col) {   // 열: 머리부터 표 끝(보이는 데까지)
        const table = t.col.closest("table"), body = t.col.closest(".gbody");
        const end = Math.min(table.getBoundingClientRect().bottom, body ? body.getBoundingClientRect().bottom : Infinity);
        r.b = Math.max(r.b, end);
      }
      return r;
    }
    let tour = null;
    function closeTour() {
      if (!tour) return;
      tour.veil.remove(); tour.hole.remove(); tour.pop.remove();
      window.removeEventListener("resize", tour.place); window.removeEventListener("scroll", tour.place, true);
      document.removeEventListener("keydown", tour.keys, true);
      const back = tour.from; tour = null;
      prefs.set("guide." + def.id, "1");
      if (back && back.focus) back.focus();
    }
    function startTour(i) {
      const steps = def.guide;
      if (!tour) {
        const veil = h("div", { class: "tour-veil", "aria-hidden": "true" });
        const hole = h("div", { class: "tour-hole", "aria-hidden": "true" });
        const pop = h("div", { class: "tour-pop", role: "dialog", "aria-modal": "true", "aria-label": def.title + " 설명" });
        const keys = e => {
          if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeTour(); }
          else if (e.key === "ArrowRight") { e.preventDefault(); e.stopPropagation(); go(tour.i + 1); }
          else if (e.key === "ArrowLeft") { e.preventDefault(); e.stopPropagation(); go(tour.i - 1); }
        };
        tour = { veil, hole, pop, keys, i: 0, from: document.activeElement, place: () => place() };
        document.body.append(veil, hole, pop);
        window.addEventListener("resize", tour.place); window.addEventListener("scroll", tour.place, true);
        document.addEventListener("keydown", keys, true);
      }
      const go = n => { if (n >= steps.length) closeTour(); else if (n >= 0) startTour(n); };
      const place = () => {
        if (!tour) return;
        const st = steps[tour.i], pad = 6, r = guideRect(st), W = window.innerWidth, H = window.innerHeight;
        Object.assign(tour.hole.style, { left: r.l - pad + "px", top: r.t - pad + "px", width: r.r - r.l + pad * 2 + "px", height: r.b - r.t + pad * 2 + "px" });
        const pop = tour.pop, pw = pop.offsetWidth, ph = pop.offsetHeight, arrow = pop.querySelector(".arrow"), gap = pad + 14;
        let x, y, side;
        if (r.b + gap + ph < H - 8) { side = "below"; y = r.b + gap; }
        else if (r.t - gap - ph > 8) { side = "above"; y = r.t - gap - ph; }
        else if (r.l - gap - pw > 8) { side = "left"; x = r.l - gap - pw; }
        else { side = "right"; x = Math.min(r.r + gap, W - pw - 8); }
        if (side === "below" || side === "above") {
          x = Math.min(Math.max(r.l, 8), W - pw - 8);
          const mid = (Math.max(r.l, 8) + Math.min(r.r, W - 8)) / 2;
          arrow.style.left = Math.min(Math.max(mid - x - 7, 18), pw - 32) + "px"; arrow.style.top = "";
        } else {
          y = Math.min(Math.max(r.t, 8), H - ph - 8);
          arrow.style.top = Math.min(Math.max((r.t + r.b) / 2 - y - 7, 18), ph - 32) + "px"; arrow.style.left = "";
        }
        pop.dataset.side = side;
        Object.assign(pop.style, { left: x + "px", top: y + "px" });
      };
      tour.i = i;
      const st = steps[i], last = i === steps.length - 1;
      const next = h("button", { type: "button", class: "primary", onclick: () => go(i + 1) }, last ? "마치기" : "다음");
      tour.pop.replaceChildren(
        h("div", { class: "thd" }, h("span", { class: "tno", text: i + 1 }), h("b", { class: "ttl", text: st.title }),
          st.rule ? h("span", { class: "trule", title: "근거 요건", text: ruleCode(st.rule) }) : null),
        h("p", { class: "tbody" }, richText(st.text)),
        h("div", { class: "tft" },
          h("span", { class: "tdots", "aria-label": `${steps.length}단계 중 ${i + 1}단계` },
            steps.map((_, k) => h("button", { type: "button", class: k === i ? "on" : null, title: steps[k].title,
              "aria-label": `${k + 1}단계 ${steps[k].title}`, onclick: () => go(k) }))),
          h("button", { type: "button", class: "tskip", onclick: closeTour }, "닫기"),
          i ? h("button", { type: "button", onclick: () => go(i - 1) }, "이전") : null, next),
        h("p", { class: "tkeys", text: `← → 로 넘기고 Esc로 닫아요 · ${i + 1}/${steps.length}` }),
        h("span", { class: "arrow", "aria-hidden": "true" }));
      place();
      next.focus({ preventScroll: true });
    }

    // 화면 분류, and for a 딸린 화면 the screen it is opened from with a way back to it
    function crumbLine() {
      const p = DATA.parent;
      if (!DATA.path.length && !p) return null;
      if (!p) return h("p", { class: "crumb", "aria-label": "화면 분류", text: DATA.path.join(" › ") });
      const back = h("button", { type: "button", class: "back", title: "들어온 화면으로 돌아가요" }, "← 돌아가기");
      back.addEventListener("click", () => {
        const from = document.referrer && new URL(document.referrer).origin === location.origin;
        if (from && history.length > 1) history.back(); else location.href = "/screen/" + p.id;
      });
      return h("p", { class: "crumb", "aria-label": "화면 분류" }, back,
        h("span", { text: (DATA.path.length ? DATA.path.join(" › ") + " › " : "") }),
        h("a", { href: "/screen/" + p.id, text: p.id.slice(4) + " " + p.title }),
        h("span", { text: " › " + def.id.slice(4) + " 딸린 화면" }));
    }

    frame(def, h("main", { class: "screen" },
      crumbLine(),
      h("div", { class: "title" },
        h("h1", {}, h("span", { class: "sid", text: def.id }), " " + def.title),
        h("a", { class: "spec", href: "/spec/" + def.id, title: "정의 파일과 DB 주석에서 생성한 화면정의서" }, "화면정의서")),
      def.summary ? h("p", { class: "purpose oneline" }, h("span", { text: def.summary }), guideButton())
        : h("p", { class: "purpose", text: def.purpose }),
      assetStrip(),
      conds,
      (gridBox => (bottomGrips(gridBox), gridBox))(
        h("div", { class: "grids" }, def.tabs && def.tabs.length ? tabbed() : def.layout === "split" ? splitView() : panels)),
      status));
    fitSplit();
    window.addEventListener("resize", fitSplit);
    fitLast();
    window.addEventListener("resize", fitLast);
    if (stacked() && "ResizeObserver" in window) {   // cards above it fill in, a chart lands over the list, a condition wraps
      const moved = new ResizeObserver(() => fitLast());   // the same top gives the same height, so it settles at once
      app.querySelectorAll(".screen > .purpose, .screen > .conds, .grids > .panel").forEach(el => moved.observe(el));
    }

    document.addEventListener("keydown", e => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); search(); }
    });

    function opening() {
      const first = def.grids.filter(g => g.load === "open" || g.load === "input");
      first.forEach(g => grids[g.id].skeleton());
      def.grids.filter(g => g.load === "search").forEach(g => grids[g.id].clear("조회조건을 정하고 조회를 누르세요"));
      def.grids.filter(g => g.load === "master").forEach(g => grids[g.id].clear("목록에서 행을 고르세요"));
      if (first.length) load(first, searchParams);
    }
    if (drilled) search(); else opening();
    // 화면 안내(STP-0100)의 '설명 보기'로 열면(?guide=1) 목록이 그려질 틈을 두고 설명 단계를 바로 시작해요
    if (urlParams.get("guide") === "1" && def.guide && def.guide.length) {
      setTimeout(() => { document.querySelector(".guidebtn")?.classList.remove("fresh"); startTour(0); }, 700);
    }

    // 실시간: the server says when the DB head moves; live grids reload with their last conditions.
    const liveGrids = def.grids.filter(g => g.live);
    const es = liveStream();
    if (liveGrids.length && es) {
      let first = true, pending = false;
      es.addEventListener("change", () => {
        if (first) { first = false; return; }          // the opening head, nothing changed yet
        if (pending) return;
        pending = true;
        // a live list takes its open details along, so the right side never shows an older state than the left
        const follow = def.grids.filter(g => g.load === "master" && liveGrids.some(m => m.id === g.master));
        const list = [...liveGrids, ...follow].filter(g => grids[g.id].params);
        load(list, g => grids[g.id].params, { live: true }).finally(() => { pending = false; });
      });
    }
  }

  // ---------- grid ----------
  // ---------- 그리드 도구: 떠 있는 메뉴, 머무름 도움말, 엑셀 파일 ----------
  // 메뉴 하나만 떠 있어요. 바깥을 누르거나 Esc, 스크롤, 창 크기 바꿈에 닫혀요. 화살표 키로 항목 사이를 옮겨요.
  let openPop = null;
  function closePop() {
    if (!openPop) return;
    const { box, back, off } = openPop; openPop = null;
    off(); box.remove();
    if (back && back.isConnected) back.focus({ preventScroll: true });
  }
  // items: { label, icon, on, disabled, hint } | "sep" | { section } | Element
  function popMenu(x, y, items, opts = {}) {
    closePop();
    const box = h("div", { class: "pop" + (opts.wide ? " wide" : ""), role: "menu", "aria-label": opts.label || "메뉴" });
    const pick = it => () => { if (!it.keep) closePop(); it.on(); };
    for (const it of items) {
      if (!it) continue;
      if (it === "sep") box.append(h("hr", {}));
      else if (it instanceof Element) box.append(it);
      else if (it.section) box.append(h("div", { class: "psec", text: it.section }));
      else box.append(h("button", { type: "button", role: "menuitem", class: "pit", disabled: it.disabled || null, onclick: pick(it) },
        h("span", { class: "pic", "aria-hidden": "true", text: it.icon || "" }), h("span", { class: "plb", text: it.label }),
        it.hint ? h("span", { class: "phn", text: it.hint }) : null));
    }
    document.body.append(box);
    const W = window.innerWidth, H = window.innerHeight, bw = box.offsetWidth, bh = box.offsetHeight;
    box.style.left = Math.max(8, Math.min(x, W - bw - 8)) + "px";
    box.style.top = (y + bh > H - 8 ? Math.max(8, y - bh - (opts.above || 0)) : y) + "px";
    const outside = e => { if (!box.contains(e.target)) closePop(); };
    const keys = e => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closePop(); return; }
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const all = [...box.querySelectorAll("button.pit:not(:disabled), input, button:not(.pit)")];
      const i = all.indexOf(document.activeElement);
      e.preventDefault();
      (all[(i + (e.key === "ArrowDown" ? 1 : -1) + all.length) % all.length] || all[0]).focus();
    };
    const born = Date.now();
    const away = e => { if (Date.now() - born > 200 && !box.contains(e.target)) closePop(); };   // 여는 순간의 스크롤(행 고르기)은 넘겨요
    setTimeout(() => { document.addEventListener("mousedown", outside, true); document.addEventListener("contextmenu", outside, true); });
    document.addEventListener("keydown", keys, true);
    window.addEventListener("resize", closePop); document.addEventListener("scroll", away, true);
    openPop = { box, back: opts.back || document.activeElement, off: () => {
      document.removeEventListener("mousedown", outside, true); document.removeEventListener("contextmenu", outside, true);
      document.removeEventListener("keydown", keys, true);
      window.removeEventListener("resize", closePop); document.removeEventListener("scroll", away, true);
    } };
    const first = box.querySelector("input, button.pit:not(:disabled)");
    if (first) first.focus({ preventScroll: true });
    return box;
  }

  // 열 머리 도움말: 머리 위에 잠깐 머물러야 떠요. 그리드를 가로질러 지나갈 때는 뜨지 않아요.
  const TIP_WAIT = 600;
  let tipTimer = null, tipEl = null;
  function hideTip() { clearTimeout(tipTimer); tipTimer = null; if (tipEl) { tipEl.remove(); tipEl = null; } }
  function dwellTip(th, content) {
    th.addEventListener("mouseenter", () => {
      hideTip();
      tipTimer = setTimeout(() => {
        if (openPop || !th.isConnected) return;
        tipEl = h("div", { class: "ctip", role: "tooltip" }, content());
        document.body.append(tipEl);
        const r = th.getBoundingClientRect(), W = window.innerWidth;
        tipEl.style.left = Math.max(8, Math.min(r.left, W - tipEl.offsetWidth - 8)) + "px";
        tipEl.style.top = r.bottom + 6 + "px";
      }, TIP_WAIT);
    });
    th.addEventListener("mouseleave", hideTip);
    th.addEventListener("mousedown", hideTip);
  }
  document.addEventListener("scroll", hideTip, true);

  // 엑셀(.xlsx): 라이브러리 없이 시트 하나짜리 파일을 만들어요(압축하지 않은 zip). 머리 줄은 굵게, 틀 고정.
  // cells: 줄마다 [값...], 숫자는 숫자로, 나머지는 글자로.
  const CRC = (() => { const t = new Uint32Array(256); for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; t[n] = c >>> 0; } return t; })();
  function crc32(b) { let c = 0xFFFFFFFF; for (let i = 0; i < b.length; i++) c = CRC[(c ^ b[i]) & 0xFF] ^ (c >>> 8); return (c ^ 0xFFFFFFFF) >>> 0; }
  function zip(files) {   // [{ name, text }] → Blob, stored (no compression)
    const enc = new TextEncoder(), parts = [], dir = [];
    let at = 0;
    const u16 = v => [v & 255, (v >>> 8) & 255], u32 = v => [v & 255, (v >>> 8) & 255, (v >>> 16) & 255, (v >>> 24) & 255];
    for (const f of files) {
      const name = enc.encode(f.name), data = enc.encode(f.text), crc = crc32(data);
      const common = [...u16(20), ...u16(0x0800), ...u16(0), ...u16(0), ...u16(0x21), ...u32(crc), ...u32(data.length), ...u32(data.length), ...u16(name.length), ...u16(0)];
      const local = new Uint8Array([...u32(0x04034b50), ...common]);
      parts.push(local, name, data);
      dir.push(new Uint8Array([...u32(0x02014b50), ...u16(20), ...common, ...u16(0), ...u16(0), ...u16(0), ...u32(0), ...u32(at)]), name);
      at += local.length + name.length + data.length;
    }
    const size = dir.reduce((s, p) => s + p.length, 0);
    const end = new Uint8Array([...u32(0x06054b50), ...u16(0), ...u16(0), ...u16(files.length), ...u16(files.length), ...u32(size), ...u32(at), ...u16(0)]);
    return new Blob([...parts, ...dir, end], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" });
  }
  // 시트 여럿: [{ name, head, cells[, fmt][, wrap] }]. fmt[열]: 2 천 단위 정수, 3 천 단위 소수 둘째 자리, 5 백분율 (숫자 칸만).
  // wrap: 긴 글을 칸 안에서 줄바꿈해 보여요 (문서 내보내기의 요청·답 시트).
  function xlsxBook(sheets) {
    const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]))
      .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "");
    const col = i => { let s = ""; for (i++; i; i = Math.floor((i - 1) / 26)) s = String.fromCharCode(65 + (i - 1) % 26) + s; return s; };
    const sheetXml = ({ head, cells, fmt = [], wrap }) => {
      const cell = (v, r, c, top) => {
        const ref = col(c) + r, s = top ? 1 : typeof v === "number" ? (fmt[c] || 0) : wrap ? 4 : 0;
        if (v == null || v === "") return "";
        if (typeof v === "number" && isFinite(v)) return `<c r="${ref}"${s ? ` s="${s}"` : ""}><v>${v}</v></c>`;
        return `<c r="${ref}" t="inlineStr"${s ? ` s="${s}"` : ""}><is><t xml:space="preserve">${esc(v)}</t></is></c>`;
      };
      const rowsXml = [head, ...cells].map((row, i) => `<row r="${i + 1}">${row.map((v, c) => cell(v, i + 1, c, i === 0)).join("")}</row>`).join("");
      const widths = head.map((t, c) => Math.min(wrap ? 90 : 60, Math.max(8, ...[t, ...cells.slice(0, 500).map(r => r[c])]
        .map(v => Math.max(...String(v ?? "").split("\n").map(x => x.length)) * 1.6 + 2 + (typeof v === "number" ? 2 : 0)))));
      if (wrap && widths.length > 1) widths[0] = Math.min(widths[0], 34);   // 요청·답 시트: 구분 칸은 좁게, 글 칸을 넓게
      return `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">`
        + `<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>`
        + `<cols>${widths.map((w, i) => `<col min="${i + 1}" max="${i + 1}" width="${w.toFixed(1)}" customWidth="1"/>`).join("")}</cols>`
        + `<sheetData>${rowsXml}</sheetData></worksheet>`;
    };
    const used = new Set();
    const names = sheets.map((sh, i) => {   // 엑셀 시트 이름: 31자, \ / ? * [ ] : 없이, 겹치지 않게
      let n = String(sh.name || "").replace(/[\\/?*[\]:]/g, " ").trim().slice(0, 31) || `Sheet${i + 1}`;
      for (let k = 2; used.has(n.toLowerCase()); k++) n = `${n.slice(0, 28)} (${k})`;
      used.add(n.toLowerCase());
      return esc(n);
    });
    const ids = sheets.map((_, i) => i + 1);
    return zip([
      { name: "[Content_Types].xml", text: `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>${ids.map(i => `<Override PartName="/xl/worksheets/sheet${i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`).join("")}<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>` },
      { name: "_rels/.rels", text: `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>` },
      { name: "xl/workbook.xml", text: `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>${ids.map(i => `<sheet name="${names[i - 1]}" sheetId="${i}" r:id="rId${i}"/>`).join("")}</sheets></workbook>` },
      { name: "xl/_rels/workbook.xml.rels", text: `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${ids.map(i => `<Relationship Id="rId${i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet${i}.xml"/>`).join("")}<Relationship Id="rId${ids.length + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>` },
      { name: "xl/styles.xml", text: `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="맑은 고딕"/></font><font><b/><sz val="11"/><name val="맑은 고딕"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/><xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf><xf numFmtId="10" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>` },
      ...sheets.map((sh, i) => ({ name: `xl/worksheets/sheet${i + 1}.xml`, text: sheetXml(sh) })),
    ]);
  }
  function xlsx(sheetName, head, cells) { return xlsxBook([{ name: sheetName, head, cells }]); }
  function download(blob, name) {
    const a = h("a", { href: URL.createObjectURL(blob), download: name });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); toast("복사했어요"); }
    catch (e) { toast("복사하지 못했어요. 브라우저가 클립보드를 막았어요"); }
  }

  // ---------- 문서 보기의 글 (마크다운 일부) ----------
  // 12/10 사용자: AI의 답은 표가 아니라 LLM이 답하듯 줄글로. 흔한 모양만 그려요: 제목(#), 문단(한 줄 바꿈은 줄바꿈),
  // 목록(-, 1.), 굵게(**), 기울임(*), 코드(`, ```), 표(| a | b |), 인용(>), 가로줄(---). HTML은 해석하지 않고 글자 그대로 둬요.
  const MD_LIST = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
  const MD_TABLE = (a, b) => /^\s*\|.*\|\s*$/.test(a || "") && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(b || "");
  function mdInline(text) {
    const out = [], re = /\*\*([^*]+?)\*\*|`([^`]+)`|(^|[\s(])\*([^*\s][^*]*?)\*(?=$|[\s).,!?])/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      const lead = m[3] || "";
      if (m.index + lead.length > last) out.push(text.slice(last, m.index + lead.length));
      out.push(m[1] != null ? h("strong", { text: m[1] }) : m[2] != null ? h("code", { text: m[2] }) : h("em", { text: m[4] }));
      last = re.lastIndex;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }
  function mdBlocks(src) {
    const lines = String(src ?? "").replace(/\r\n?/g, "\n").split("\n"), out = [];
    const cells = l => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(x => x.trim());
    const starts = (l, next) => /^(#{1,4}\s|```|\s*>|\s*([-*_])\s*\2\s*\2[\s\-*_]*$)/.test(l) || MD_LIST.test(l) || MD_TABLE(l, next);
    let i = 0, m;
    while (i < lines.length) {
      const l = lines[i];
      if (!l.trim()) { i++; continue; }
      if ((m = /^(#{1,4})\s+(.*)$/.exec(l))) { out.push(h("h" + (m[1].length + 2), {}, mdInline(m[2]))); i++; continue; }
      if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(l)) { out.push(h("hr", {})); i++; continue; }
      if (/^```/.test(l)) {
        const buf = []; i++;
        while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
        i++; out.push(h("pre", { text: buf.join("\n") })); continue;
      }
      if (MD_TABLE(l, lines[i + 1])) {
        const head = cells(l), body = []; i += 2;
        while (i < lines.length && /^\s*\|/.test(lines[i])) body.push(cells(lines[i++]));
        out.push(h("div", { class: "mdtable" }, h("table", {},
          h("thead", {}, h("tr", {}, head.map(c => h("th", {}, mdInline(c))))),
          h("tbody", {}, body.map(r => h("tr", {}, head.map((_, k) => h("td", {}, mdInline(r[k] ?? "")))))))));
        continue;
      }
      if (/^\s*>/.test(l)) {
        const buf = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
        out.push(h("blockquote", {}, mdBlocks(buf.join("\n")))); continue;
      }
      if ((m = MD_LIST.exec(l))) {
        const ordered = /\d/.test(m[2]), items = [];
        while (i < lines.length && (m = MD_LIST.exec(lines[i])) && /\d/.test(m[2]) === ordered) {
          const it = { deep: m[1].length >= 2, text: m[3] }; i++;
          while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !MD_LIST.test(lines[i])) it.text += " " + lines[i++].trim();
          items.push(it);
        }
        const first = ordered ? parseInt(MD_LIST.exec(l)[2], 10) : 1;
        out.push(h(ordered ? "ol" : "ul", { start: ordered && first !== 1 ? first : null },
          items.map(it => h("li", { class: it.deep ? "deep" : null }, mdInline(it.text)))));
        continue;
      }
      const buf = [l]; i++;
      while (i < lines.length && lines[i].trim() && !starts(lines[i], lines[i + 1])) buf.push(lines[i++]);
      out.push(h("p", {}, buf.flatMap((x, k) => k ? [h("br", {}), ...mdInline(x)] : mdInline(x))));
    }
    return out;
  }

  // ---------- 요청 상자 (compose) ----------
  // 12/10 사용자: 요청은 줄글로 풀어 쓸 수 있게, 자유도를 많이. 그리드의 처리 버튼 하나를 입력 창 대신 그리드 위 큰 글 상자로 써요.
  // 쓰던 글은 이 브라우저에 남겨 두었다가(다른 화면에 다녀와도) 보내면 지워요. 나머지 항목은 상자 아래 한 줄이에요.
  function Composer(g, b, lookups, onSend) {
    const c = g.compose, key = `compose.${DATA.screen ? DATA.screen.id : ""}.${g.id}`;
    const textField = b.fields.find(f => f.name === c.text);
    const others = b.fields.filter(f => f.name !== c.text);
    const max = c.max || 0;
    const area = h("textarea", { class: "ctext", rows: c.rows || 7, placeholder: c.placeholder || "", spellcheck: "false",
      "aria-label": textField.label, text: prefs.get(key) || "" });
    const inputs = {};
    const boxes = others.map(f => {
      const id = `c-${g.id}-${f.name}`;
      const el = fieldInput(f, fieldStart(f, {}), { id });
      inputs[f.name] = el;
      const lk = f.lookup && !f.readonly ? lookups[f.lookup] : null;
      return h("div", { class: "cfield" }, h("label", { class: "nl", for: id, text: f.label }),
        lk ? withLookup(el, lk, f.lookup_params, () => values()) : el);
    });
    const count = h("span", { class: "ccount", "aria-live": "polite" });
    const err = h("div", { class: "cerr", role: "alert" });
    // AI에게 맡기는 상자(ai: true): ✦ 표시와 AI 색, 보내는 동안 버튼이 반짝이며 '보내는 중'
    const sendLabel = h("span", { text: b.label });
    const send = h("button", { type: "submit", class: c.ai ? "primary ai" : "primary" },
      c.ai ? h("i", { class: "aimark", "aria-hidden": "true", text: "✦" }) : null, sendLabel);
    const clearBtn = h("button", { type: "button", class: "act", title: "쓴 글을 지워요",
      onclick: () => { area.value = ""; changed(); area.focus(); } }, "초기화");
    function values() {
      const out = {};
      for (const f of others) {
        const v = fieldValue(f, inputs[f.name]);
        if (v !== undefined) out[f.name] = v;
      }
      const t = area.value.trim();
      if (t) out[c.text] = t;
      return out;
    }
    function changed() {
      const n = area.value.trim().length;
      count.textContent = max ? `${nf.format(n)} / ${nf.format(max)}자` : `${nf.format(n)}자`;
      count.classList.toggle("over", !!max && n > max);
      prefs.set(key, area.value);
      err.textContent = "";
    }
    let why = "", busy = false;
    function sync() {
      send.disabled = !!why || busy;
      send.title = why ? "잠김: " + why : `${b.title} (${b.tx}) · Ctrl+Enter`;
      send.classList.toggle("locked", !!why);
      send.classList.toggle("sending", busy);
      send.setAttribute("aria-busy", busy ? "true" : "false");
      sendLabel.textContent = busy && c.ai ? "AI에게 보내는 중" : b.label;
    }
    async function submit(e) {
      e.preventDefault();
      if (why || busy) return;
      const v = values();
      if (!v[c.text]) { err.textContent = `${textField.label}을 써 주세요`; area.focus(); return; }
      if (max && v[c.text].length > max) { err.textContent = `${nf.format(max)}자까지 써요`; area.focus(); return; }
      const missing = others.filter(f => f.required && !f.readonly && f.type !== "bool" && inputs[f.name].value.trim() === "");
      if (missing.length) { err.textContent = "넣어 주세요: " + missing.map(f => f.label).join(", "); inputs[missing[0].name].focus(); return; }
      busy = true; sync();
      try {
        await onSend(b, v);
        area.value = ""; changed();
      } catch (ex) {
        err.textContent = ex.message;
      } finally {
        busy = false; sync();
      }
    }
    area.addEventListener("input", changed);
    area.addEventListener("keydown", e => {   // Ctrl+Enter는 조회가 아니라 보내기
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); e.stopPropagation(); form.requestSubmit(); }
    });
    const examples = (c.examples || []).length ? h("div", { class: "cex" }, h("span", { class: "nl", text: "보기" }),
      c.examples.map(x => h("button", { type: "button", class: "cexbtn", title: "상자에 채워요: " + x,
        onclick: () => { area.value = x; changed(); area.focus(); } }, x))) : null;
    const form = h("form", { class: "cform", onsubmit: submit, novalidate: true },
      area, examples, h("div", { class: "cfoot" }, boxes, count, h("div", { class: "cbtns" }, clearBtn, send)), err);
    const el = h("section", { class: c.ai ? "panel compose ai" : "panel compose", "aria-label": c.title || b.title, "data-for": g.id },
      h("div", { class: "phead" }, h("h2", {}, c.ai ? h("i", { class: "aimark", "aria-hidden": "true", text: "✦" }) : null, c.title || b.title),
        h("span", { class: "chint", text: "줄글로 자유롭게 써요 · Ctrl+Enter로 보내요" }),
        h("span", { class: "txid", title: "처리 트랜잭션: " + b.title, text: b.tx })),
      form);
    changed();
    sync();
    return { el, b, lock(reason) { if (reason !== why) { why = reason; sync(); } } };
  }

  function Grid(g, { onSelect, onDrill, leads, onAction, onEdit, onDraft, onInsert, onInserted, onCompose, onCount, lookups }) {
    let rows = [], view = [], sel = -1, sortCol = null, sortDir = 1;
    // 그리드 도구(표 보기): 값으로 거르기(화면을 다시 열면 풀림), 내가 숨긴 열·틀 고정(화면·그리드마다 브라우저가 기억)
    const screenId = DATA.screen ? DATA.screen.id : "";
    const prefKey = `grid.${screenId}.${g.id}`;
    const filters = new Map();   // 열 이름 -> Set(보이는 값의 글자), 그 값들만 남겨요
    const readPref = k => { try { return JSON.parse(prefs.get(prefKey + "." + k) || "null"); } catch (e) { return null; } };
    let gone = new Set((readPref("hide") || []).filter(n => g.columns.some(c => c.name === n)));
    let frozen = g.columns.some(c => c.name === readPref("freeze")) ? readPref("freeze") : null;
    const tools = g.view === "grid" && !g.bands.length;   // 시산표처럼 묶음 머리가 있는 표는 제 순서대로 읽어요
    const sortable = !g.bands.length && !g.emphasis;       // 소계 줄이 있는 표도 제 순서대로 (소계가 제 무리 바로 곁에 있어야 해요)
    let changed = new Map();   // row key -> Set of changed columns ("*" = new row), shown once
    let previous = new Map();  // row key -> the row before this fill (numbers roll from here)
    let loaded = false;
    // a T계정 grid opens as 전표 (an entry's lines down the page, as a journal is written) and turns into T계정 or a
    // table; a grid with a 구성 지도 turns into a table and back (buttons next to the count)
    let mode = g.view === "taccount" ? "voucher" : g.view;
    const keyCol = g.key || g.columns[0].name;
    const rowKey = g.view === "cards" ? () => "card" : r => String(r[keyCol]);   // cards show one row
    const count = h("span", { class: "count" });
    // 목록 안 찾기: a long list (FILTER_FROM rows or more) gets a box that keeps the rows holding the typed text
    // in any column (the code under a name too). Sort, live updates and the map keep to it; Esc empties it.
    let q = "";
    const finder = h("input", { type: "search", class: "gfind", placeholder: "목록에서 찾기", "aria-label": `${g.title}에서 찾기`,
      hidden: true, oninput: () => refind(finder.value), onkeydown: e => { if (e.key === "Escape" && finder.value) { e.stopPropagation(); finder.value = ""; refind(""); } } });
    const metaBox = h("span", { class: "meta" });
    const aboutBox = h("span", { class: "about", title: "목록에서 고른 행" });
    const body = h("div", { class: "gbody" });
    const chartBox = g.chart ? h("div", { class: "chart" }) : null;
    const FILTER_FROM = 20;
    const MODES = { voucher: "전표", taccount: "T계정", map: "지도", grid: "표" };
    const offered = [...new Set([g.view === "taccount" ? "voucher" : null, g.view, g.map ? "map" : null, "grid"])].filter(m => m in MODES);
    const modes = offered.length > 1 ? offered.map(m =>
      h("button", { type: "button", "aria-pressed": m === mode ? "true" : "false", "data-m": m, onclick: () => {
        if (m === mode) return;
        mode = m;
        modes.forEach(b => b.setAttribute("aria-pressed", b.dataset.m === m ? "true" : "false"));
        if (loaded) { morph(body, apply); mark(false); }
      } }, MODES[m])) : null;
    // 처리 버튼 live at the top right of their grid.
    const acts = (g.actions || []).filter(b => !g.compose || b.id !== g.compose.button)
      .map(b => ({ b, btn: h("button", { type: "button", class: "act" + (/(^| )삭제$/.test(b.label) ? " del" : ""),
        onclick: () => inline(b) ? addFresh({ kind: "action", b, fields: b.fields }) : onAction(b, b.needs_row ? view[sel] : null) }, b.label) }));
    const composer = g.compose ? Composer(g, (g.actions || []).find(b => b.id === g.compose.button), lookups, onCompose) : null;
    let meta0 = {};            // the last meta of this grid's transaction: 잠금 이유(lock)가 여기 있어요
    // 체크박스: 여러 행을 골라 한 번에 처리해요. 체크한 행의 키가 같은 이름의 조건으로 다른 그리드와 버튼에 가요.
    const pk = g.pick || null;
    let picked = new Set();
    const pickable = r => !pk.when || r[pk.when] === true;
    function togglePick(r, on) {
      const keys = pk.group && r[pk.group] ? rows.filter(x => x[pk.group] === r[pk.group] && pickable(x)).map(rowKey) : [rowKey(r)];
      keys.forEach(k => on ? picked.add(k) : picked.delete(k));   // 묶음은 함께 체크하고 함께 풀어요
      pickChanged();
    }
    function pickChanged() {
      body.querySelectorAll("tbody tr[data-k]").forEach(tr => {
        const box = tr.querySelector("input.pkbox");
        if (box) { box.checked = picked.has(tr.dataset.k); tr.classList.toggle("picked", box.checked); }
      });
      syncAll(); syncActions(); onEdit();
    }
    let allBox = null;
    function syncAll() {
      if (!allBox) return;
      const can = view.filter(pickable);   // 찾기로 좁혔으면 보이는 행만
      allBox.checked = can.length > 0 && can.every(r => picked.has(rowKey(r)));
      allBox.indeterminate = !allBox.checked && can.some(r => picked.has(rowKey(r)));
    }
    // 화면에서 쓰는 줄: 입력 창으로 한 줄씩 더해요. 저장하지 않고, `줄번호:값:…`을 쉼표로 이어 조건으로 보내요.
    const dr = g.draft || null;
    let drafts = [], nextKey = 1;   // [{ key, text }]
    function addDraft(text) { const key = "N" + nextKey++; drafts.push({ key, text }); return key; }
    if (dr) {   // 다른 화면에서 넘겨받은 줄 (바스켓의 주문 줄로 보내기): 한 번만 받고 주소에서 지워요
      const q = new URLSearchParams(location.search);
      const sent = q.get(dr.param);
      if (sent) {
        sent.split(",").map(x => x.trim()).filter(Boolean).forEach(t => picked.add(addDraft(t)));
        q.delete(dr.param);
        history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : ""));
        setTimeout(() => toast(`넘겨받은 주문 줄 ${drafts.length}개를 체크해 두었어요`), 0);
      }
    }
    function lineText(values) {
      const parts = dr.fields.map(f => String(values[f.name] ?? "").trim());
      if (parts.some(v => /[:,]/.test(v))) throw new Error("값에 쌍점(:)이나 쉼표(,)는 넣을 수 없어요");
      return parts.join(":").toUpperCase();
    }
    function draftLine(values) {
      const key = addDraft(lineText(values));
      picked.add(key);
      onEdit();
      return `줄 ${key}를 더하고 체크했어요`;
    }
    // 공통 버튼(추가·삭제·초기화): 쓴 줄만 다뤄요. 보낸 요청은 결재 화면에서 취소해요.
    const draftBtns = dr ? [
      h("button", { type: "button", class: "act", title: "그리드 맨 아래에 빈 줄을 넣어요. 칸에 쓰고 Enter (저장하지 않아요)",
        onclick: () => mode === "grid" ? addFresh({ kind: "draft", fields: dr.fields }) : onDraft(draftLine) }, "추가"),
      h("button", { type: "button", class: "act del", title: "체크한 쓴 줄을 빼요", onclick: () => {
        const gone = fresh.filter(nr => nr.picked).length;
        fresh = fresh.filter(nr => !nr.picked);
        const n = dropPicked() + gone;
        if (gone) apply();
        onEdit();
        if (n) toast(`쓴 줄 ${n}개를 뺐어요`); else toast("뺄 줄을 체크하세요 (보낸 요청은 빼지 않아요)");
      } }, "삭제"),
      h("button", { type: "button", class: "act", title: "쓴 줄을 모두 비워요 (보낸 요청은 그대로예요)", onclick: () => {
        const n = drafts.length;
        drafts.forEach(d => picked.delete(d.key));
        drafts = [];
        fresh = [];
        if (loaded) { apply(); pickChanged(); } else onEdit();
        toast(n ? `쓴 줄 ${n}개를 모두 비웠어요` : "비울 쓴 줄이 없어요");
      } }, "초기화"),
    ] : [];
    function dropPicked() {
      fresh = fresh.filter(nr => !(nr.kind === "draft" && nr.picked));   // 결재 요청으로 넘어간 새 줄도 화면에서 빠져요
      const before = drafts.length;
      drafts = drafts.filter(d => !picked.has(d.key));
      drafts.forEach(d => picked.delete(d.key));
      return before - drafts.length;
    }
    // 다른 화면으로 넘기기: 이 그리드 모든 행의 한 열 값을 이어서 그 화면의 쓴 줄로 보내요
    const ho = g.handoff || null;
    const handBtn = ho ? h("button", { type: "button", class: "act", title: `${ho.screen}에서 이어서 해요`, onclick: () => {
      const lines = rows.map(r => r[ho.column]).filter(v => v);
      if (!lines.length) return toast("보낼 줄이 없어요 (수량이 있는 줄만 가요)");
      location.href = "/screen/" + ho.screen + "?" + new URLSearchParams({ [ho.param]: lines.join(",") });
    } }, ho.label + " →") : null;
    // 문서 보기(view: doc)의 내보내기: Markdown 파일(.md), 인쇄(브라우저 인쇄 창에서 PDF로 저장), Markdown 복사
    const dc = g.view === "doc" ? g.doc : null;
    const docTitle = () => String((dc && dc.title && meta0[dc.title]) || `${g.title} ${aboutBox.textContent}`).trim();
    const said = () => rows.filter(r => r[dc.who] !== "wait" && r[dc.who] !== "think");   // 기다림·생각 중 표시는 문서가 아니에요
    function docMarkdown() {
      const parts = [`# ${docTitle()}`, ""];
      for (const r of said()) {
        const head = dc.head ? r[dc.head] : "", text = String(r[dc.text] ?? "");
        if (head) parts.push(`## ${head}`, "");
        parts.push(r[dc.who] === "person" ? text.split("\n").map(x => "> " + x).join("\n") : text, "");
      }
      parts.push("---", `${screenId} · ${new Date().toLocaleString("ko-KR")} 내보냄`, "");
      return parts.join("\n");
    }
    function docPrint() {
      const w = window.open("", "_blank");
      if (!w) return toast("팝업이 막혀 인쇄 창을 열지 못했어요. 이 화면의 팝업을 허용해 주세요");
      const d = w.document, art = body.querySelector("article.doc");
      d.title = docTitle(); d.documentElement.lang = "ko";
      const link = d.createElement("link"); link.rel = "stylesheet"; link.href = location.origin + "/static/stpui.css";
      d.head.append(link);
      d.body.className = "docprint";
      d.body.append(d.importNode(h("h1", { class: "dtitle", text: docTitle() }), true));
      if (art) d.body.append(d.importNode(art, true));
      d.body.append(d.importNode(h("p", { class: "dfoot", text: `${screenId} · ${new Date().toLocaleString("ko-KR")} 인쇄` }), true));
      let done = false;
      const go = () => { if (done) return; done = true; w.focus(); w.print(); };
      link.addEventListener("load", go); setTimeout(go, 1200);
    }
    // 엑셀: 붙인 표(sheets 열)마다 시트 하나, 숫자는 숫자로. 맨 앞 시트는 요청·답(글은 마크다운 표시를 걷어 내요).
    const docSheets = () => dc && dc.sheets ? rows.flatMap(r => Array.isArray(r[dc.sheets]) ? r[dc.sheets] : []) : [];
    function docExcel(name) {
      const tables = docSheets();
      const bare = t => String(t ?? "").split("\n").filter(x => !/^\s*\|/.test(x))
        .map(x => x.replace(/\*\*([^*]+)\*\*/g, "$1").replace(/`([^`]+)`/g, "$1")).join("\n").replace(/\n{3,}/g, "\n\n").trim();
      const who = { person: "사람", ai: "AI", system: "시스템" };
      const label = r => { const w = who[r[dc.who]] || r[dc.who], hd = dc.head ? String(r[dc.head] || "") : "";
        return hd.startsWith(w) ? hd : [w, hd].filter(Boolean).join(" · "); };
      const cover = said().map(r => [label(r), bare(r[dc.text])]);
      cover.push(["", ""], ...tables.map(t => [`시트 ${t.name}`, [`${nf.format(t.rows.length)}행`, t.source && `출처 ${t.source}`, t.note]
        .filter(Boolean).join(" · ")]), ["", ""], ["내보냄", `${screenId} · ${new Date().toLocaleString("ko-KR")}`]);
      const sheets = [{ name: "요청·답", head: ["구분", docTitle()], cells: cover, wrap: true },
        ...tables.map(t => {
          const cells = t.rows.map(r => r.map((v, c) => {
            if (!t.number[c] || v == null || v === "") return v ?? "";
            const n = Number(v);
            return isFinite(n) ? n : v;
          }));
          const fmt = t.number.map((isNum, c) => !isNum ? 0 : (t.percent || [])[c] ? 5
            : cells.every(r => typeof r[c] !== "number" || Number.isInteger(r[c])) ? 2 : 3);
          return { name: t.name, head: t.head, cells, fmt };
        })];
      download(xlsxBook(sheets), name + ".xlsx");
      toast(`엑셀로 내보냈어요 (시트 ${sheets.length}개)`);
    }
    const docBtn = dc ? h("button", { type: "button", class: "act", title: "이 문서를 Markdown 파일·엑셀·인쇄(PDF)·복사로 내보내요",
      onclick: e => {
        if (!rows.length) return toast("내보낼 글이 없어요. 목록에서 행을 먼저 고르세요");
        if (rows.length !== said().length) toast("AI가 아직 답을 쓰는 중이에요. 지금까지의 글만 내보내요");
        const r = e.currentTarget.getBoundingClientRect();
        const name = `${screenId}_${docTitle()}`.replace(/[\\/:*?"<>|]/g, " ").trim();
        popMenu(r.left, r.bottom + 4, [
          { label: "Markdown 파일 (.md)", icon: "⤓", hint: "문서 도구·위키에 붙여요", on: () => {
            download(new Blob([docMarkdown()], { type: "text/markdown;charset=utf-8" }), name + ".md"); toast("Markdown 파일로 내보냈어요"); } },
          ...(docSheets().length ? [{ label: "엑셀 (.xlsx)", icon: "▦", hint: `붙인 표 ${docSheets().length}개 · 시트마다 하나`, on: () => docExcel(name) }] : []),
          { label: "인쇄·PDF", icon: "⎙", hint: "인쇄 창에서 PDF로 저장", on: docPrint },
          { label: "Markdown 복사", icon: "⧉", on: () => copyText(docMarkdown()) },
        ], { label: "내보내기", back: e.currentTarget, above: r.height + 8 });
      } }, "내보내기") : null;
    // 입력 그리드: one column is typed in here. Nothing is saved; the values go to the grids that work them out.
    const ed = g.edit || null;
    let edits = new Map();     // row key -> typed text
    let added = [];            // rows put in with 행 추가 (kept when the grid is read again)
    let editTotal = null;      // the footer cell of the typed column
    // 공통 버튼(추가·삭제·초기화): 추가는 찾기 팝업에서 행을 더하고, 삭제는 고른 행을 빼요(더한 행은 없애고,
    // 처음부터 있던 행은 값을 0으로), 초기화는 고친 값과 더한 행을 모두 처음으로 되돌려요.
    const editBtns = ed ? [
      ed.add && lookups && lookups[ed.add] ? h("button", { type: "button", class: "act", title: "그리드 맨 아래에 빈 행을 넣어요. 코드를 치거나 돋보기로 찾고 Enter",
        onclick: () => addFresh({ kind: "edit", fields: [
          { name: keyCol, label: (g.columns.find(c => c.name === keyCol) || {}).label || keyCol, type: "text", required: true, lookup: ed.add, lookup_params: {} },
          { name: ed.column, label: g.columns.find(c => c.name === ed.column).label, type: "text", required: true }] }) }, "추가") : null,
      h("button", { type: "button", class: "act del", title: "고른 행을 빼요 (처음부터 있던 행은 값을 0으로)", onclick: dropRow }, "삭제"),
      h("button", { type: "button", class: "act", title: "고친 값과 더한 행을 모두 처음으로 되돌려요", onclick: resetEdits }, "초기화"),
    ].filter(Boolean) : [];
    // ---------- 새 행 (12/4) ----------
    // 추가는 입력 창 대신 그리드 맨 아래에 번호가 붙은 빈 행(체크 그리드면 체크된 채로)을 넣고 칸에서 바로 써요. 코드 칸은 직접 치거나 돋보기로 찾아요.
    // 처리 버튼의 새 행은 저장(또는 Enter)으로 서버에 가고, 쓴 줄·바스켓의 새 행은 Enter나 행을 벗어나면 그리드에 들어가요.
    // 열이 없는 항목(숨긴 열, 화면에 없는 값)은 새 행 바로 아래 줄에 이름과 함께 나와요.
    let fresh = [], freshNo = 0, drawing = false;   // [{ no, kind, b, fields, inputs, boxes, err, picked }] 넣은 순서대로
    const inline = b => !b.needs_row && /(^| )추가$/.test(b.label) && b.fields.length && mode === "grid" && !g.bands.length;
    const hostOf = name => {        // the drawn column a field's value is shown in (a code drawn under a name: that name)
      const c = g.columns.find(x => x.name === name);
      return c ? (c.inside || c.name) : null;
    };
    function fieldCol(f) {
      if (f.at) return hostOf(f.at);
      const c = g.columns.find(x => x.name === f.name) || (f.source ? g.columns.find(x => x.source === f.source) : null);
      return c ? hostOf(c.name) : null;
    }
    function addFresh(spec) {
      if (!loaded && g.load === "master") return toast("목록에서 행을 먼저 고르세요");
      const nr = { no: ++freshNo, ...spec, inputs: {}, boxes: {}, err: "", picked: true };
      const ctx = Object.assign({}, api.params || {});
      const values = () => freshValues(nr);
      for (const f of nr.fields) {
        if (f.feature && !hasFeature(ACCOUNTS.find(a => a.account_id === ACCOUNT), f.feature)) continue;
        const el = fieldInput(f, fieldStart(f, ctx), { class: "nin", "aria-label": f.label, placeholder: f.readonly ? "" : f.label + (f.required ? " *" : "") });   // 자동 칸의 안내는 autoBox가 써요
        nr.inputs[f.name] = el;
        const lk = f.lookup && !f.readonly && lookups ? lookups[f.lookup] : null;
        nr.boxes[f.name] = f.auto ? autoBox(f, el, nr.inputs) : lk ? withLookup(el, lk, f.lookup_params, values, nr.inputs, { quick: true }) : el.box || el;
      }
      fresh.push(nr);
      if (loaded || !rows.length) apply();
      syncActions();
      const first = nr.fields.find(f => !f.readonly && nr.inputs[f.name]);
      if (first) setTimeout(() => { nr.inputs[first.name].focus(); nr.inputs[first.name].scrollIntoView({ block: "nearest" }); }, 0);
    }
    function freshValues(nr) {
      const out = {};
      for (const f of nr.fields) {
        const el = nr.inputs[f.name];
        if (!el) continue;
        const v = fieldValue(f, el);
        if (v !== undefined) out[f.name] = v;
      }
      return out;
    }
    function freshMissing(nr) {
      return nr.fields.filter(f => {
        const el = nr.inputs[f.name];
        if (!el || f.readonly || f.type === "bool") return false;
        const manual = el.preset && el.preset.value === f.manual;   // 가격 조건이 수기 입력이면 가격을 꼭 써요
        return (f.required || manual) && el.value.trim() === "";
      });
    }
    // 쓴 줄의 새 행 (12/6 사용자): 결재 요청을 누르기 전까지 입력 칸으로 남아요. 다 채운 행은 키 F번호로 서버에 보내
    // 단건·묶음 결과를 그 행의 빈 칸에 보여 주고, 체크했으면 결재 요청에도 들어가요.
    const freshKey = nr => "F" + nr.no;
    function freshLines() {
      const out = [];
      for (const nr of fresh) {
        if (nr.kind !== "draft" || freshMissing(nr).length) continue;
        try { out.push({ key: freshKey(nr), text: lineText(freshValues(nr)), picked: nr.picked }); } catch (e) { /* 쌍점·쉼표: 행에 사유를 남겨요 */ nr.err = e.message; }
      }
      return out;
    }
    const freshRow = nr => rows.find(r => rowKey(r) === freshKey(nr));
    function dropFresh(nr) {
      fresh = fresh.filter(x => x !== nr);
      apply(); syncActions();
    }
    function freshFail(nr, msg, focus) {
      nr.err = msg;
      apply();
      const el = focus && nr.inputs[focus.name];
      if (el) el.focus();
    }
    // 쓴 줄·바스켓의 새 행: 저장하지 않고 그리드에 들여요
    async function commitLocal(nr) {
      if (nr.busy) return;
      nr.busy = true;
      try { await commitNow(nr); } finally { nr.busy = false; }
    }
    async function commitNow(nr) {
      const miss = freshMissing(nr);
      if (miss.length) return freshFail(nr, "넣어 주세요: " + miss.map(f => f.label).join(", "), miss[0]);
      const v = freshValues(nr);
      try {
        if (nr.kind === "draft") {
          fresh = fresh.filter(x => x !== nr);
          const said = draftLine(v);
          if (!nr.picked) { picked.delete(drafts[drafts.length - 1].key); onEdit(); }
          toast(said);
        } else {
          const lk = lookups[ed.add];
          const row = await findCode(lk, {}, v[keyCol]);
          if (!row) return freshFail(nr, `${v[keyCol]}: 목록에 없는 코드예요. 돋보기로 찾아 보세요`, nr.fields[0]);
          fresh = fresh.filter(x => x !== nr);
          const k = String(row[keyCol]);
          if (rows.some(r => rowKey(r) === k)) {   // 이미 있는 행(삭제로 0이 된 행 포함): 그 행의 값을 바꿔요
            edits.set(k, String(v[ed.column]));
            apply(); onEdit();
            toast(`${k}는 이미 있어서 그 행의 값을 ${v[ed.column]}로 바꿨어요`);
          } else addRow(row, v[ed.column]);
        }
        syncActions();
      } catch (ex) {
        fresh.includes(nr) || fresh.push(nr);
        freshFail(nr, ex.message);
      }
    }
    // 처리 버튼의 새 행: 저장을 누르면 위에서부터 하나씩 처리하고, 막히면 그 행에 이유를 두고 멈춰요
    let saving = false;
    async function saveFresh() {
      const todo = fresh.filter(nr => nr.kind === "action");   // 넣은 순서대로
      if (!todo.length) return toast("저장할 새 행이 없어요");
      if (saving) return;
      saving = true; saveBtn.disabled = true;
      const done = [];
      try {
        for (const nr of todo) {
          const miss = freshMissing(nr);
          if (miss.length) { freshFail(nr, "넣어 주세요: " + miss.map(f => f.label).join(", "), miss[0]); break; }
          try {
            const res = await onInsert(nr.b, freshValues(nr));
            fresh = fresh.filter(x => x !== nr);
            done.push({ b: nr.b, res });
          } catch (ex) { freshFail(nr, ex.message); break; }
        }
      } finally {
        saving = false;
        if (loaded) apply();
        syncActions();
      }
      if (done.length) onInserted(done);
    }
    // 12/6 사용자: 새 행은 Enter를 치거나 행을 벗어나도 처리되지 않아요. 저장(쓴 줄은 결재 요청)을 눌러야 처리돼요.
    // Enter는 다음 칸으로 가요. 입력 그리드(바스켓 시뮬레이션)의 새 행만 지금처럼 Enter·행 벗어남으로 시뮬레이션에 들어가요.
    function freshKeyDown(nr, e) {
      e.stopPropagation();   // 칸에서 치는 키는 표의 행 이동·드릴로 가지 않아요
      if (e.key === "Escape") { e.preventDefault(); dropFresh(nr); }
      else if (e.key === "Enter" && !e.isComposing && e.target.tagName !== "BUTTON") {
        e.preventDefault();
        if (nr.kind === "edit") return commitLocal(nr);
        const boxes = [...body.querySelectorAll(`tr[data-n="${nr.no}"] input:not([disabled]):not([readonly]), tr[data-n="${nr.no}"] select:not([disabled])`)]
          .filter(x => !x.classList.contains("pkbox"));
        const next = boxes[boxes.indexOf(e.target) + 1];
        if (next) next.focus();
        else if (nr.kind === "draft") revalidate(nr);
      }
    }
    function revalidate(nr) {
      if (freshMissing(nr).length) return;
      nr.err = "";
      onEdit();
    }
    function freshLeave(nr, e) {
      if (nr.kind === "action" || !fresh.includes(nr) || nr.err || nr.busy || drawing) return;   // 다시 그리는 중에 빠진 포커스는 떠난 게 아니에요
      const to = e.relatedTarget;
      const into = to && to.closest("tr.newrow, tr.newextra");
      if (into && into.dataset.n === String(nr.no)) return;
      if (to && to.closest("dialog")) return;   // 찾기 팝업으로 가는 중
      if (document.querySelector("dialog[open]")) return;
      if (freshMissing(nr).length) return;
      if (nr.kind === "draft") revalidate(nr);   // 처리하지 않고 단건·묶음 결과만 다시 봐요
      else commitLocal(nr);
    }
    // 새 행의 입력 칸이 없는 열: 서버가 계산한 값(종목명, 주문금액, 단건·묶음 결과, 현재가)을 글자로
    function freshCell(c, r) {
      const td = h("td", { class: c.align === "right" ? "r" : null });
      if (!r || r[c.name] == null || r[c.name] === "") return td;
      const text = codeName(c, r[c.name]) ?? fmt(r[c.name], c.format);
      if (c.display === "pill") td.append(h("span", { class: ("pill " + tone(r[c.name], c.color, r)).trim(), text }));
      else td.textContent = text;
      if (c.sub) {
        const sc = g.columns.find(x => x.name === c.sub), sv = fmt(r[c.sub], sc ? sc.format : "text");
        if (sv) td.append(h("span", { class: "csub", text: sv }));
      }
      return td;
    }
    function freshRows(cols) {
      if (viewOnly) return [];   // 조회만 하는 주문일: 쓰던 새 행은 숨겨 두고(지우지 않아요) 주문일을 되돌리면 다시 보여요
      const span = cols.length + 1 + (pk ? 1 : 0);
      const drawn = new Set(cols.map(c => c.name));
      return fresh.flatMap((nr, i) => {
        const sr = nr.kind === "draft" ? freshRow(nr) : null;
        for (const f of nr.fields) {   // 가격 조건으로 정한 지정가: 잠긴 칸에 서버가 정한 가격만 흐리게 (86,290). 조건 이름은 콤보에 보여요
          const el = nr.inputs[f.name];
          if (el && el.preset && el.preset.value !== f.manual)
            el.placeholder = sr && sr[f.name] != null ? fmt(sr[f.name], "money") : "";
        }
        const inCell = new Map(), extra = [];
        for (const f of nr.fields) {
          if (!nr.boxes[f.name]) continue;
          const at = fieldCol(f);
          if (at && drawn.has(at)) (inCell.get(at) || inCell.set(at, []).get(at)).push(f);
          else if (!(f.readonly && f.column)) extra.push(f);   // 고른 목록 행에서 오는 값(그룹 ID 등)은 따로 보이지 않아요
        }
        const handlers = { "data-n": nr.no,
          onclick: e => { const r = nr.kind === "draft" && !e.target.closest("input, select, button") ? freshRow(nr) : null; if (r) { sel = -1; mark(false); onSelect(r); } },
          onkeydown: e => freshKeyDown(nr, e), onfocusout: e => freshLeave(nr, e),
          onchange: e => { if (nr.kind === "draft" && e.target.tagName === "SELECT") revalidate(nr); },   // 가격 조건·매매구분을 바꾸면 결과도 다시
          oninput: () => { if (nr.err) { nr.err = ""; const m = body.querySelector(`tr.newextra[data-n="${nr.no}"] .nerr`); if (m) m.textContent = ""; } } };
        const tr = h("tr", { class: "newrow" + (nr.err ? " bad" : ""), ...handlers },
          h("td", { class: "rn" }, h("span", { class: "nno", text: view.length + i + 1 }),
            h("button", { type: "button", class: "ndrop", title: "이 새 행을 빼요 (Esc)", "aria-label": "새 행 빼기", onclick: () => dropFresh(nr) }, "×")),
          pk ? h("td", { class: "pk" }, h("input", { type: "checkbox", class: "pkbox", checked: nr.picked, "aria-label": "새 행 체크",
            onclick: e => { e.stopPropagation(); nr.picked = e.target.checked; if (nr.kind === "draft") revalidate(nr); } })) : null,
          cols.map(c => inCell.has(c.name) ? h("td", { class: c.align === "right" ? "r" : null }, h("div", { class: "ncells" }, inCell.get(c.name).map(f =>   // 한 칸에 둘이면 옆으로 (12/7 새 행 한 줄)
            h("div", { class: "ncell" + (f.required && !f.readonly ? " req" : ""), title: f.label + (f.required && !f.readonly ? " (필수)" : "") }, nr.boxes[f.name]))))
            : freshCell(c, nr.kind === "draft" ? freshRow(nr) : null)));
        const more = extra.length || nr.err ? h("tr", { class: "newextra", ...handlers }, h("td", { colspan: span },
          h("div", { class: "nmore" }, extra.map(f => h("label", { class: "nx" }, h("span", { class: "nl" }, f.label, f.required && !f.readonly ? h("b", { class: "req", text: " *" }) : null), nr.boxes[f.name])),
            h("span", { class: "nerr", role: "alert", text: nr.err })))) : null;
        return [tr, more].filter(Boolean);
      });
    }
    // 문서 보기(view: doc)에는 새 행이 없어요: '증적 추가' 같은 추가는 입력 창으로 열려서 저장·초기화를 붙이지 않아요
    const hasInlineAdd = g.view !== "doc" && (g.actions || []).some(b => !b.needs_row && /(^| )추가$/.test(b.label) && b.fields.length);
    const saveBtn = hasInlineAdd ? h("button", { type: "button", class: "act save", title: "새 행을 저장해요 (Enter)", onclick: () => saveFresh() }, "저장") : null;
    // 새 행을 쓰는 처리 그리드의 초기화: 저장하지 않은 새 행을 모두 비워요 (쓴 줄·바스켓은 제 초기화가 있어요)
    const freshReset = hasInlineAdd && !dr && !ed ? h("button", { type: "button", class: "act", title: "저장하지 않은 새 행을 모두 비워요",
      onclick: () => { const n = fresh.length; fresh = []; apply(); syncActions(); toast(n ? `새 행 ${n}개를 비웠어요` : "비울 새 행이 없어요"); } }, "초기화") : null;
    // 공통 버튼 순서(12/4): 추가 → 수정 → 초기화 → 저장 → 삭제, 그다음 업무 버튼. 그리드 머리 오른쪽에 붙어요.
    const BTN_ORDER = [/(^| )추가$/, /(^| )수정$/, /^초기화$/, /^저장$/, /(^| )삭제$/];
    const btnRank = btn => { const i = BTN_ORDER.findIndex(re => re.test(btn.textContent.trim())); return i < 0 ? BTN_ORDER.length : i; };
    // 다시 읽기 (12/6 사용자 '현재가 불러오기'): 쓰던 줄·체크는 그대로 두고 그리드만 다시 읽어요 (현재가는 run이 받아 둔 값)
    // 12/6 사용자: 공통 버튼(오른쪽)과 떨어진 왼쪽 끝에, 파란 단추로
    const refreshBtn = g.refresh ? h("button", { type: "button", class: "act accent lead", title: "쓰던 줄은 그대로 두고 다시 읽어요",
      onclick: () => { onEdit(); toast(`${g.refresh}: 쓰던 줄은 그대로 두고 다시 읽어요`); } }, g.refresh) : null;
    // 조회 전용 (12/6 사용자): 주문일이 지금 낼 수 있는 날이 아니면 그날 주문 내역만 보여 주고 주문 작성 칸은 잠가요
    let viewOnly = false;
    function setViewOnly(on) {
      viewOnly = on;
      for (const b of [...draftBtns, refreshBtn].filter(Boolean)) {
        b.disabled = on;
        b.dataset.t ??= b.title;
        b.title = on ? "주문일이 지금 낼 수 있는 날이 아니라 조회만 해요" : b.dataset.t;
      }
      el.classList.toggle("viewonly", on);
    }
    const toolbar = [...editBtns, ...draftBtns, ...acts.map(a => a.btn), freshReset, saveBtn].filter(Boolean)
      .map((btn, i) => [btnRank(btn), i, btn]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map(x => x[2]);

    const chips = h("div", { class: "gchips", hidden: true });
    const el = h("section", { class: "panel" + (g.view === "cards" ? " cards-panel" : ""), "aria-label": g.title, "data-g": g.id },
      h("div", { class: "phead" }, h("h2", { text: g.title }), aboutBox,
        g.live ? h("span", { class: "livechip", title: "DB가 바뀌면 자동으로 다시 조회해요" }, "실시간") : null,
        metaBox, count, finder,
        modes ? h("div", { class: "seg", role: "group", "aria-label": "보기" }, modes) : null,
        h("span", { class: "txid", title: "조회 트랜잭션", text: g.tx }),
        toolbar.length || handBtn || refreshBtn || docBtn ? h("div", { class: "acts" }, refreshBtn, toolbar, handBtn, docBtn) : null),
      chips, chartBox, body);

    // A button is off, and says why, until it has what it works on.
    function syncActions() {
      const row = view[sel];
      for (const { b, btn } of acts) {
        if (!b) continue;
        const unmet = Object.entries(b.when || {}).filter(([c, vals]) => !row || !vals.includes(row[c]));
        let why = "";
        if (!DATA.writable) why = RO_WHY;
        else if (g.load === "master" && !loaded) why = "목록에서 행을 먼저 고르세요";
        else if (b.needs_row && !row) why = "행을 먼저 고르세요";
        else if (unmet.length) why = unmet.map(([c, vals]) => `${g.columns.find(x => x.name === c).label}: ${vals.join("·")}인 행만 처리해요`).join(", ");
        else if (pk && (b.params || []).includes(pk.param) && !picked.size
          && !fresh.some(nr => nr.kind === "draft" && nr.picked && !freshMissing(nr).length)) why = "처리할 행을 먼저 체크하세요";
        const locked = !why && b.lock && meta0[b.lock] ? String(meta0[b.lock]) : "";   // 권한·묶음 검증: 서버가 준 이유
        btn.disabled = !!(why || locked);
        btn.classList.toggle("locked", !!locked);
        btn.title = locked ? "잠김: " + locked : why || (inline(b) ? `그리드 맨 아래에 빈 행을 넣어요 · ${b.title} (${b.tx})` : `${b.title} (${b.tx})`);
      }
      if (composer) composer.lock(!DATA.writable ? RO_WHY
        : composer.b.lock && meta0[composer.b.lock] ? String(meta0[composer.b.lock]) : "");
      if (saveBtn) {
        const n = fresh.filter(nr => nr.kind === "action").length;
        saveBtn.disabled = !DATA.writable || !n || saving;
        saveBtn.classList.toggle("ready", n > 0);
        saveBtn.title = !DATA.writable ? RO_WHY : n ? `새 행 ${n}개를 저장해요 (Enter)` : "추가로 넣은 새 행이 없어요";
      }
    }
    syncActions();

    // A detail grid names the master row it belongs to, next to its title.
    function about(text) { aboutBox.textContent = text || ""; }
    function clear(msg) {
      rows = []; view = []; sel = -1; loaded = false; count.textContent = ""; metaBox.replaceChildren(); about("");
      if (onCount) onCount(null);
      if (chartBox) chartBox.replaceChildren();
      morph(body, () => body.replaceChildren(h("div", { class: "empty", text: msg })));
      syncActions();
    }
    function skeleton() {
      const n = g.view === "cards" ? 1 : 4;
      body.replaceChildren(h("div", { class: "skeleton", "aria-hidden": "true" },
        Array.from({ length: n }, () => h("div", { class: "sk" }))));
    }
    // Keep the old data on screen while a query runs; a thin bar shows progress (after a short delay).
    function busy(on) { el.classList.toggle("busy", on); el.setAttribute("aria-busy", on ? "true" : "false"); }
    function fail(msg) {
      busy(false); rows = []; view = []; sel = -1; loaded = false;
      if (onCount) onCount(null);
      metaBox.replaceChildren();   // 지난 조회의 판단(예: 결재 가능 예)이 오류 옆에 남지 않게
      morph(body, () => body.replaceChildren(h("div", { class: "err", role: "alert", text: msg })));
      syncActions();
    }

    function fill(ds, meta, live) {
      busy(false);
      if (!ds) return fail(`데이터셋 ${g.dataset}이 없어요`);
      meta0 = meta || {};
      setViewOnly(!!(dr && meta0.view_only));
      const fresh = ds.rows.map(r => Object.fromEntries(ds.columns.map((c, i) => [c, r[i]])));
      if (pk) {   // 체크는 아직 있고 체크할 수 있는 행에만 남아요. 빠진 것이 있으면 다른 그리드도 다시 계산해요
        const can = new Set(fresh.filter(pickable).map(rowKey));
        const kept = new Set([...picked].filter(k => can.has(k)));
        if (kept.size !== picked.size) { picked = kept; setTimeout(onEdit, 0); }
      }
      if (ed) {   // rows the user added stay unless the list now has them itself
        const have = new Set(fresh.map(r => rowKey(r)));
        added = added.filter(r => !have.has(rowKey(r)));
        fresh.push(...added);
      }
      const keep = live && view[sel] ? rowKey(view[sel]) : null;
      changed = new Map();
      previous = new Map(rows.map(r => [rowKey(r), r]));
      const same = loaded && (live || g.load === "input");   // same rows updated in place: no cross-fade
      if (live) {
        const before = new Map(rows.map(r => [rowKey(r), r]));
        for (const r of fresh) {
          const old = before.get(rowKey(r));
          if (!old) { changed.set(rowKey(r), new Set(["*"])); continue; }
          const cols = g.columns.filter(c => JSON.stringify(old[c.name]) !== JSON.stringify(r[c.name])).map(c => c.name);
          if (cols.length) changed.set(rowKey(r), new Set(cols));
        }
      } else {
        sortCol = null;
      }
      const hadFocus = body.contains(document.activeElement);
      rows = fresh;
      finder.hidden = !(rows.length >= FILTER_FROM && (g.view === "grid" || g.view === "taccount"));
      if (finder.hidden && q) { finder.value = ""; q = ""; }
      renderMeta(meta || {});
      if (onCount) onCount(rows.length);
      if (same) apply(); else morph(body, apply);
      loaded = true;
      sel = keep ? view.findIndex(r => rowKey(r) === keep) : -1;
      if (keep) mark(false);
      // 기초 정보 → 상세: a grid with details under it opens with a row already picked
      // (the one the transaction names in meta.selected, else the first), so the details are never empty.
      const asked = !live && !leads && WANT.row != null ? view.findIndex(r => rowKey(r) === WANT.row) : -1;
      if (asked >= 0) { WANT.row = null; sel = asked; mark(true); onSelect(view[sel]); }   // 셀 연결(?row=)로 연 화면의 그 행
      if (!live && leads && view.length) {
        // an 알림 link names its row (?row=), once: the first fill of the list that has it
        const wanted = WANT.row != null ? view.findIndex(r => rowKey(r) === WANT.row) : -1;
        if (wanted >= 0) WANT.row = null;
        const named = meta && meta.selected != null ? view.findIndex(r => rowKey(r) === String(meta.selected)) : -1;
        sel = wanted >= 0 ? wanted : named >= 0 ? named : 0;
        mark(wanted >= 0);
        onSelect(view[sel]);
      }
      if (hadFocus) { const t = body.querySelector(".grid, button.day.sel"); if (t) t.focus({ preventScroll: true }); }
      changed = new Map();   // highlight once; a later sort does not flash again
      previous = new Map();
      if (chartBox) renderChart();
      syncActions();
    }

    function editedValue(r) {
      const k = rowKey(r);
      return edits.has(k) ? edits.get(k) : r[ed.column];
    }
    function isEdited(r) {
      const v = editedValue(r);
      return Number(v) !== Number(r[ed.base] ?? 0) || String(v).trim() === "";
    }
    // What the grids on the right get: every row, typed or not. Nothing until the rows are here.
    function editValue() {
      if (!ed || !loaded) return undefined;
      return rows.map(r => `${rowKey(r)}:${String(editedValue(r) ?? 0).trim()}`).join(",");
    }
    function editSum() {
      return rows.reduce((s, r) => s + (Number(editedValue(r)) || 0), 0);
    }
    function showEditTotal() {
      if (!editTotal) return;
      const sum = Math.round(editSum() * 100) / 100;
      editTotal.textContent = fmt(sum, "rate");
      editTotal.classList.toggle("bad", Math.abs(sum - 100) > 0.004);
      editTotal.title = Math.abs(sum - 100) > 0.004 ? "합계가 100이 아니면 계산하지 않아요" : "";
    }
    function shownEdit(v) {   // a number from the server with its two decimals; what was typed as typed
      return typeof v === "number" ? v.toFixed(2) : String(v ?? "");
    }
    function editCell(r) {
      const k = rowKey(r), base = r[ed.base] ?? 0;
      const input = h("input", { type: "text", inputmode: "decimal", class: "einput", autocomplete: "off",
        "aria-label": `${k} ${g.columns.find(c => c.name === ed.column).label}`, value: shownEdit(editedValue(r)) });
      const back = h("button", { type: "button", class: "erevert", title: "이 행만 처음 값으로 되돌려요",
        text: "↺ " + fmt(base, "rate") });
      const box = h("div", { class: "ebox" }, input, back);
      const sync = () => box.classList.toggle("edited", isEdited(r));
      input.addEventListener("input", () => {
        edits.set(k, input.value);
        sync(); showEditTotal(); onEdit();
      });
      input.addEventListener("keydown", e => {
        e.stopPropagation();   // typing here does not move the row or open another screen
        if (e.key === "Enter") { e.preventDefault(); input.blur(); }
      });
      back.addEventListener("click", e => {
        e.stopPropagation();
        edits.delete(k);
        input.value = shownEdit(r[ed.column]);
        sync(); showEditTotal(); onEdit();
      });
      sync();
      return box;
    }
    function resetEdits() {
      edits = new Map();
      fresh = [];
      if (added.length) {
        const gone = new Set(added.map(r => rowKey(r)));
        rows = rows.filter(r => !gone.has(rowKey(r)));
        added = [];
      }
      if (loaded) apply();
      onEdit();
    }
    function dropRow() {
      const r = view[sel];
      if (!r) return toast("뺄 행을 먼저 고르세요");
      const k = rowKey(r);
      if (added.some(x => rowKey(x) === k)) {
        added = added.filter(x => rowKey(x) !== k);
        rows = rows.filter(x => rowKey(x) !== k);
        edits.delete(k);
        sel = -1;
      } else {
        edits.set(k, "0");
      }
      if (loaded) apply();
      onEdit();
      toast(`${k}를 뺐어요`);
    }
    function addRow(picked, value) {
      const k = String(picked[keyCol] ?? "");
      if (!k || rows.some(r => rowKey(r) === k)) { toast(`${k} 이미 바스켓에 있어요`); return; }
      const r = Object.fromEntries(g.columns.map(c => [c.name, picked[c.name] ?? null]));
      r[keyCol] = k; r[ed.base] = 0; r[ed.column] = 0;
      if (value !== undefined && value !== "") edits.set(k, String(value));
      added.push(r); rows.push(r);
      if (loaded) apply();
      showEditTotal();
      toast(`${k}를 더했어요`);
      onEdit();
    }

    function renderMeta(meta) {
      metaBox.replaceChildren(...Object.entries(g.meta || {}).filter(([k]) => k in meta && meta[k] != null && meta[k] !== "").map(([k, label]) => {
        const v = meta[k];
        const cls = typeof v === "boolean" ? (v ? "badge ok" : "badge bad") : "badge";
        const text = typeof v === "boolean" ? (v ? "예" : "아니오") : typeof v === "string" ? v : fmt(v, "number");
        return h("span", { class: cls, "data-meta": k, title: `${label} ${text}` }, label + " ", h("b", { text }));   // 배지 안은 줄바꿈 없이, 넘치면 말줄임 (12/7)
      }));
    }

    function apply() {
      view = rows.filter(r => (!q || hit(r)) && passes(r) && !(dr && rowKey(r).startsWith("F")));   // 새 행의 결과는 그 행에
      if (sortCol) {
        const c = g.columns.find(c => c.name === sortCol);
        const num = NUMERIC.has(c.format);
        view.sort((a, b) => {
          const x = a[sortCol], y = b[sortCol];
          if (x == null) return 1; if (y == null) return -1;
          return (num ? x - y : String(x).localeCompare(String(y), "ko")) * sortDir;
        });
      }
      const narrowed = q || filters.size;
      count.textContent = g.view === "grid" || g.view === "taccount"
        ? (narrowed ? `${nf.format(view.length)} / ${nf.format(rows.length)}건` : `${nf.format(rows.length)}건`) : "";
      renderChips();
      mode === "cards" ? renderCards() : mode === "calendar" ? renderCalendar() : mode === "taccount" ? renderTAccounts() : mode === "voucher" ? renderVouchers()
        : mode === "map" ? renderMap() : mode === "doc" ? renderDoc() : renderTable();
    }

    // 구성 지도: a tile a row. The area is the row's share of the size column, the colour is the tone
    // column against the size (+ red, - blue, deeper the further from zero; no value = hatched).
    // Tiles are the rows: a click picks the row, a double click or Enter moves on like a table row.
    const MAP_TILES = 40, MAP_MIN = 0.005;   // at most 40 tiles, and none under 0.5% of the whole
    const mapWatch = window.ResizeObserver ? new ResizeObserver(() => placeTiles()) : null;
    function squarify(items, x, y, w, hgt) {          // items: [{ v }] largest first; gives each x, y, w, h in px
      const total = items.reduce((a, it) => a + it.v, 0);
      let rest = items.map(it => ({ it, a: it.v / total * w * hgt }));
      while (rest.length && w > 0 && hgt > 0) {
        const short = Math.min(w, hgt);
        const worst = (s, n) => Math.max(short * short * rest[0].a / (s * s), s * s / (short * short * rest[n - 1].a));
        let n = 1, sum = rest[0].a;
        while (n < rest.length && worst(sum + rest[n].a, n + 1) <= worst(sum, n)) { sum += rest[n].a; n++; }
        const thick = sum / short;
        let off = 0;
        for (const e of rest.slice(0, n)) {
          const len = e.a / thick;
          if (w >= hgt) Object.assign(e.it, { x, y: y + off, w: thick, h: len });
          else Object.assign(e.it, { x: x + off, y, w: len, h: thick });
          off += len;
        }
        if (w >= hgt) { x += thick; w -= thick; } else { y += thick; hgt -= thick; }
        rest = rest.slice(n);
      }
    }
    function placeTiles() {
      const box = body.querySelector(".tmap");
      if (!box || !box.clientWidth) return;
      const tiles = [...box.children].map(el => ({ el, v: Number(el.dataset.v) }));
      const rest = tiles.find(t => t.el.classList.contains("rest"));   // 나머지 runs down the right edge, its width its share
      const W = box.clientWidth, H = box.clientHeight;
      const rw = rest ? Math.round(W * rest.v / tiles.reduce((a, t) => a + t.v, 0)) : 0;
      if (rest) Object.assign(rest, { x: W - rw, y: 0, w: rw, h: H });
      squarify(tiles.filter(t => t !== rest), 0, 0, W - rw, H);
      for (const t of tiles) {
        t.el.style.left = t.x + "px"; t.el.style.top = t.y + "px";
        t.el.style.width = Math.max(0, t.w - 2) + "px"; t.el.style.height = Math.max(0, t.h - 2) + "px";
        t.el.classList.toggle("sm", t.w < 96 || t.h < 58);     // room for the name only
        t.el.classList.toggle("xs", t.w < 44 || t.h < 24);     // room for nothing: the hover text says it
      }
    }
    function renderMap() {
      const m = g.map, col = n => g.columns.find(c => c.name === n);
      const size = col(m.size), toneCol = m.tone ? col(m.tone) : null;
      const all = view.map((r, i) => ({ r, i, v: Number(r[m.size]) || 0 })).filter(x => x.v > 0).sort((a, b) => b.v - a.v);
      if (!all.length) return body.replaceChildren(h("div", { class: "empty", text: rows.length ? `${size.label}이 있는 행이 없어요` : "조회된 내역이 없어요" }));
      const total = all.reduce((a, x) => a + x.v, 0);
      // A hundred holdings make a tail of tiles too small for a name. The largest ones keep a tile each (up to
      // MAP_TILES, and only while a tile is at least MAP_MIN of the whole); the rest share one 나머지 tile.
      let cut = all.findIndex((x, k) => k >= MAP_TILES || x.v / total < MAP_MIN);
      if (cut < 0 || all.length - cut < 2) cut = all.length;
      const sized = all.slice(0, cut), tail = all.slice(cut);
      const box = h("div", { class: "tmap", role: "listbox", "aria-label": `${g.title} 구성 지도`, tabindex: "0",
        onkeydown: e => {
          const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
          const at = sized.findIndex(x => x.i === sel);
          if (step) { e.preventDefault(); const to = sized[Math.max(0, Math.min(sized.length - 1, at + step))]; if (to) select(to.i); }
          else if (e.key === "Enter" && view[sel]) { e.preventDefault(); onDrill(view[sel]); }
        } },
        sized.map(({ r, i, v }) => {
          const t = toneCol ? r[m.tone] : undefined;
          const known = t !== null && t !== undefined;
          const ratio = known ? Number(t) / v : 0;
          const share = pf.format(v / total);
          const lines = [`${r[m.label]}`, `${size.label} ${fmt(v, size.format)} (${share})`];
          if (toneCol) lines.push(known ? `${toneCol.label} ${Number(t) > 0 ? "+" : ""}${fmt(t, toneCol.format)} (${ratio > 0 ? "+" : ""}${pf.format(ratio)})` : `${toneCol.label} 없음`);
          const el = h("div", { class: ["mtile", !toneCol ? "" : !known ? "none" : ratio > 0 ? "up" : ratio < 0 ? "down" : ""].join(" ").trim(),
            role: "option", "aria-selected": "false", "data-i": i, "data-v": v, title: lines.join("\n"), "aria-label": lines.join(", "),
            onclick: () => select(i), ondblclick: () => onDrill(r) },
            h("b", { text: r[m.label] }), h("span", { class: "tshare", text: share }), h("span", { class: "tsize", text: fmt(v, size.format) }),
            toneCol ? h("span", { class: "ttone", text: known ? `${Number(t) > 0 ? "+" : ""}${fmt(t, toneCol.format)} (${ratio > 0 ? "+" : ""}${pf.format(ratio)})` : "평가 전" }) : null);
          el.style.setProperty("--k", (known ? 10 + 38 * Math.min(1, Math.abs(ratio) / 0.08) : 0).toFixed(1) + "%");   // full depth at 8%
          return el;
        }), tail.length ? restTile() : null);
      function restTile() {   // not a row: a double click shows them all in the table
        const v = tail.reduce((a, x) => a + x.v, 0), share = pf.format(v / total);
        const tones = toneCol ? tail.map(x => x.r[m.tone]) : [];
        const t = toneCol && tones.every(x => x !== null && x !== undefined) ? tones.reduce((a, x) => a + Number(x), 0) : null;
        const lines = [`나머지 ${nf.format(tail.length)}건`, `${size.label} ${fmt(v, size.format)} (${share})`];
        if (t !== null) lines.push(`${toneCol.label} ${t > 0 ? "+" : ""}${fmt(t, toneCol.format)}`);
        lines.push("두 번 누르면 표로 모두 보여요");
        return h("div", { class: "mtile rest", "data-v": v, title: lines.join("\n"), "aria-label": lines.join(", "),
          ondblclick: () => modes && modes.find(b => b.dataset.m === "grid")?.click() },
          h("b", { text: `나머지 ${nf.format(tail.length)}건` }), h("span", { class: "tshare", text: share }),
          h("span", { class: "tsize", text: fmt(v, size.format) }),
          t !== null ? h("span", { class: "ttone", text: `${t > 0 ? "+" : ""}${fmt(t, toneCol.format)}` }) : null);
      }
      body.replaceChildren(h("div", { class: "tmapbox" }, box,
        h("div", { class: "tlegend" }, h("span", { text: `면적 ${size.label}` }),
          toneCol ? [h("span", { text: `색 ${toneCol.label}` }), h("span", { class: "lg up", text: "이익" }), h("span", { class: "lg down", text: "손실" }),
            all.some(x => x.r[m.tone] === null || x.r[m.tone] === undefined) ? h("span", { class: "lg none", text: "값 없음" }) : null] : null,
          all.length < rows.length ? h("span", { text: `${size.label}이 없는 ${rows.length - all.length}건은 그리지 않았어요` }) : null,
          tail.length ? h("span", { text: `작은 ${nf.format(tail.length)}건은 "나머지" 한 칸으로 묶었어요` }) : null)));
      if (mapWatch) { mapWatch.disconnect(); mapWatch.observe(box); }
      placeTiles();
    }

    // T계정 보기: a journal the way it is taught. A T an account, 차변 on the left and 대변 on the right,
    // a block a 전표; under each block both sums and whether they agree. The columns that are not the
    // account or an amount are the block's heading. The amounts are the rows': nothing is worked out but the sums.
    function renderTAccounts() {
      if (!rows.length) return body.replaceChildren(h("div", { class: "empty", text: "조회된 내역이 없어요" }));
      const t = g.taccount, col = n => g.columns.find(c => c.name === n);
      const facts = g.columns.filter(c => ![t.account, t.name, t.debit, t.credit].includes(c.name));
      const blocks = new Map();
      for (const r of view) {
        const k = t.entry ? String(r[t.entry]) : "";
        if (!blocks.has(k)) blocks.set(k, []);
        blocks.get(k).push(r);
      }
      const amount = v => fmt(v, "money");
      const side = (label, values) => h("div", { class: "tside" }, h("div", { class: "tl", text: label }),
        values.map(v => h("div", { class: "tv", text: amount(v) })));
      body.replaceChildren(h("div", { class: "tview" }, [...blocks.values()].map(lines => {
        const accounts = new Map();
        for (const r of lines) {
          const k = String(r[t.account]);
          if (!accounts.has(k)) accounts.set(k, { name: t.name ? r[t.name] : null, dr: [], cr: [] });
          if (Number(r[t.debit])) accounts.get(k).dr.push(r[t.debit]);
          if (Number(r[t.credit])) accounts.get(k).cr.push(r[t.credit]);
        }
        const dr = lines.reduce((a, r) => a + (Number(r[t.debit]) || 0), 0);
        const cr = lines.reduce((a, r) => a + (Number(r[t.credit]) || 0), 0);
        const shown = facts.filter(c => lines[0][c.name] !== null && lines[0][c.name] !== undefined && lines[0][c.name] !== "");
        return h("section", { class: "tentry", "aria-label": t.entry ? `${col(t.entry).label} ${lines[0][t.entry]}` : g.title },
          shown.length ? h("div", { class: "tfacts" }, shown.map(c => h("span", {}, c.label, h("b", { text: codeName(c, lines[0][c.name]) ?? fmt(lines[0][c.name], c.format) })))) : null,
          h("div", { class: "taccs" }, [...accounts].map(([code, a]) => h("div", { class: "tacc", role: "group",
            "aria-label": `${a.name || code} 차변 ${a.dr.map(amount).join(", ") || "없음"}, 대변 ${a.cr.map(amount).join(", ") || "없음"}` },
            h("h3", {}, a.name || code, a.name ? h("span", { text: code }) : null),
            h("div", { class: "tsides" }, side("차변", a.dr), side("대변", a.cr))))),
          h("div", { class: "tsum" },
            h("span", {}, "차변 합계", h("b", { text: amount(dr) })), h("span", {}, "대변 합계", h("b", { text: amount(cr) })),
            h("span", { class: "pill " + (dr === cr ? "st-ok" : "st-bad"), text: dr === cr ? "차대 일치" : `차대 불일치 ${amount(dr - cr)}` })));
      })));
    }

    // 전표 보기: the way a 전표 is printed in an ERP. One table for the whole event: 차변계정 · 차변과목 · 차변금액 next to
    // 대변계정 · 대변과목 · 대변금액, the k-th debit line beside the k-th credit line, a dotted line between 전표.
    // The 전표's own facts (번호, 회계일, 유형, 원천) sit in a column of their own on the left, over all its lines,
    // so they are not read as one more line; the foot row carries both sums.
    function renderVouchers() {
      if (!rows.length) return body.replaceChildren(h("div", { class: "empty", text: "조회된 내역이 없어요" }));
      const t = g.taccount;
      const facts = g.columns.filter(c => ![t.entry, t.account, t.name, t.debit, t.credit].includes(c.name));
      const entryCol = g.columns.find(c => c.name === t.entry);
      const blocks = new Map();
      for (const r of view) {
        const k = t.entry ? String(r[t.entry]) : "";
        if (!blocks.has(k)) blocks.set(k, []);
        blocks.get(k).push(r);
      }
      const money = v => fmt(v, "money");
      const sum = (rs, c) => rs.reduce((a, r) => a + (Number(r[c]) || 0), 0);
      const side = (r, c) => {           // the credit half starts with a rule on its left
        const edge = c === t.credit ? " vsplit" : "";
        return r ? [h("td", { class: "vcode" + edge, text: r[t.account] }), h("td", { class: "vname", text: t.name ? r[t.name] : "" }),
          h("td", { class: "num", text: money(r[c]) })] : [h("td", { class: edge.trim() || null }), h("td", {}), h("td", {})];
      };
      let DR = 0, CR = 0;
      const groups = [...blocks.values()].map(lines => {
        const drs = lines.filter(r => Number(r[t.debit])), crs = lines.filter(r => Number(r[t.credit]));
        const dr = sum(lines, t.debit), cr = sum(lines, t.credit);
        DR += dr; CR += cr;
        const first = lines[0];
        const shown = facts.filter(c => first[c.name] !== null && first[c.name] !== undefined && first[c.name] !== "");
        const n = Math.max(drs.length, crs.length, 1);
        const card = h("td", { class: "vfacts", rowspan: String(n) },
          entryCol ? h("div", { class: "vno" }, entryCol.label, h("b", { text: fmt(first[t.entry], entryCol.format) })) : null,
          h("dl", {}, shown.flatMap(c => [h("dt", { text: c.label }), h("dd", { text: fmt(first[c.name], c.format) })])),
          dr === cr ? null : h("span", { class: "pill st-bad", text: `차대 불일치 ${money(dr - cr)}` }));
        return h("tbody", {}, Array.from({ length: n }, (_, i) =>
          h("tr", {}, i ? null : card, side(drs[i], t.debit), side(crs[i], t.credit))));
      });
      body.replaceChildren(h("div", { class: "vwrap" }, h("table", { class: "vtable" },
        h("thead", {}, h("tr", {}, ["전표", "차변계정", "차변과목", "차변금액", "대변계정", "대변과목", "대변금액"].map((x, i) =>
          h("th", { class: i === 0 ? "vfacts" : i % 3 === 0 ? "num" : i === 4 ? "vsplit" : null, text: x })))),
        groups,
        h("tfoot", {}, h("tr", {}, h("td", { colspan: "3" }, "합계", h("span", { class: "pill " + (DR === CR ? "st-ok" : "st-bad"),
          text: DR === CR ? "차대 일치" : `차대 불일치 ${money(DR - CR)}` })), h("td", { class: "num", text: money(DR) }),
          h("td", { colspan: "2", class: "vsplit" }), h("td", { class: "num", text: money(CR) }))))));
    }

    function flashed(r, col) {
      const set = changed.get(rowKey(r));
      return !!set && (set.has("*") || set.has(col));
    }

    // 문서 보기: 행 하나가 글 한 덩어리. 사람이 쓴 글은 쓴 그대로(줄바꿈 그대로), AI·시스템 글은 마크다운으로.
    // AI가 일하는 중(wait)이면 답 자리에 생각 중 표시. 같은 문서를 다시 그릴 때 새로 생긴 글만 차례로 나타나요
    // (생각 중 → 답: 답이 문단마다 차례로). 다른 문서로 바뀌면 생각 중 표시만 나타나요.
    let docSeen = { title: null, keys: new Set() };
    // 글 아래 화면 바로가기 (doc.links, 12/21 사용자): 결과를 확인하고 효력이 생기는 일은 그 업무 화면에서 해요.
    // 볼 권한이 없는 화면(DATA.menu에 없음)은 빼요.
    function docLinks(list) {
      const ok = (Array.isArray(list) ? list : []).filter(l => l && DATA.menu.some(m => m.id === l.screen));
      if (!ok.length) return null;
      return h("div", { class: "qlinks dlinks" }, ok.map(l => {
        const m = DATA.menu.find(x => x.id === l.screen), q = new URLSearchParams(l.params || {}).toString();
        return h("a", { class: "qgo", href: "/screen/" + l.screen + (q ? "?" + q : ""), title: `${l.screen} ${m.title} 열기` },
          (l.label || m.title) + " ›");
      }));
    }
    const WHO_NAME = { person: "사람", ai: "AI", system: "시스템", wait: "AI", think: "AI" };
    function renderDoc() {
      if (!rows.length) { docSeen = { title: null, keys: new Set() }; return body.replaceChildren(h("div", { class: "empty", text: "조회된 내역이 없어요" })); }
      const title = docTitle(), same = title === docSeen.title, keys = new Set(), fresh = [];
      const secs = rows.map(r => {
        const who = WHO_NAME[r[dc.who]] ? r[dc.who] : "system";
        const head = dc.head ? String(r[dc.head] ?? "") : "";
        const waiting = who === "wait" || who === "think";
        const key = waiting ? who : `${who}|${head}`;
        keys.add(key);
        const sec = h("section", { class: "dmsg " + (waiting ? "ai wait " + who : who), "aria-busy": waiting ? "true" : null },
          head ? h("div", { class: "dhead" },
            h("span", { class: "dwho" }, who === "ai" || waiting ? h("i", { class: "aimark", "aria-hidden": "true", text: "✦" }) : null, WHO_NAME[who]),
            waiting ? h("span", { class: "dthinking", role: "status", text: head.replace(/^AI\s*·\s*/, "") }) : h("span", { text: head }),
            who === "think" ? h("span", { class: "ddots", "aria-hidden": "true" }, h("i"), h("i"), h("i")) : null) : null,
          who === "person" ? h("div", { class: "dtext plain", text: String(r[dc.text] ?? "") })
            : waiting ? h("div", { class: "dtext md" }, h("div", { class: "dghost", "aria-hidden": "true" }, h("i"), h("i"), h("i")),
                mdBlocks(r[dc.text]))
            : h("div", { class: "dtext md" }, mdBlocks(r[dc.text])),
          dc.links ? docLinks(r[dc.links]) : null);
        if (same ? !docSeen.keys.has(key) : waiting) fresh.push(sec);
        return sec;
      });
      body.replaceChildren(h("article", { class: "doc" }, secs));
      docSeen = { title, keys };
      reveal(fresh);
    }
    // 새로 온 글: 덩어리가 살짝 올라오며 나타나고, AI 답은 문단·표가 차례로 (모션 줄이기면 그냥 보여요)
    function reveal(secs) {
      if (still()) return;
      let at = 0;
      for (const sec of secs) {
        const parts = sec.classList.contains("ai") && !sec.classList.contains("wait")
          ? [sec.querySelector(".dhead"), ...sec.querySelectorAll(".dtext > *")].filter(Boolean).slice(0, 14) : [sec];
        for (const el of parts) {
          el.animate([{ opacity: 0, transform: "translateY(6px)", filter: "blur(2px)" }, { opacity: 1, transform: "none", filter: "none" }],
            { duration: 260, delay: at, easing: EASE, fill: "backwards" });
          at += parts.length > 1 ? 70 : 90;
        }
      }
    }

    function renderCards() {
      const r = rows[0];
      if (!r) return body.replaceChildren(h("div", { class: "empty", text: "조회된 내역이 없어요" }));
      const old = previous.get("card");
      const values = g.columns.map(c => { if (c.display === "link") return h("div", { class: "cv" }, outLink(r[c.name]));
        if (c.display === "screen" || c.display === "tour") return h("div", { class: "cv" }, r[c.name] == null ? "-" : screenLink(r[c.name], c.display === "tour"));
        const named = codeName(c, r[c.name]);
        return h("div", { class: ["cv", c.format === "datetime" ? "dt" : "", tone(r[c.name], c.color, r)].filter(Boolean).join(" "),
          // a card has room for the minute, not the second: the full time is in the tooltip
          text: named ?? ((c.format === "datetime" ? fmt(r[c.name], c.format).slice(0, 16) : fmt(r[c.name], c.format)) || "-"),
          title: named ? String(r[c.name]) : (fmt(r[c.name], c.format) || null) }); });
      body.replaceChildren(h("div", { class: "cards" }, g.columns.map((c, i) =>
        h("div", { class: values[i].textContent.length > 18 ? "card long" : "card" }, h("div", { class: "cl", text: c.label }), values[i]))));
      if (old) g.columns.forEach((c, i) => {
        if (NUMERIC.has(c.format)) roll(values[i], old[c.name], r[c.name], c.format);
        else if (old[c.name] !== r[c.name]) anim(values[i], [{ opacity: 0, transform: "translateY(3px)" }, { opacity: 1, transform: "none" }], 180);
      });
    }

    // 달력 보기: a cell a day, coloured by the state column's colour rule, a block a month.
    // Weekends are drawn only when a row falls on one; a day without a row is a faint number.
    // The other columns are the cell's hover text; picking a cell picks the row, as in a table.
    const iso = v => String(v ?? "").slice(0, 10);
    const dow = d => (new Date(d + "T00:00:00Z").getUTCDay() + 6) % 7;   // Monday = 0
    const dayIndex = () => new Map(view.map((r, i) => [iso(r[g.calendar.date]), i]));
    function renderCalendar() {
      if (!rows.length) return body.replaceChildren(h("div", { class: "empty", text: "조회된 내역이 없어요" }));
      const sc = g.columns.find(c => c.name === g.calendar.state);
      const rest = g.columns.filter(c => c !== sc && c.name !== g.calendar.date);
      const at = dayIndex();
      const span = g.calendar.lines || [...at.keys()].some(d => dow(d) > 4) ? 7 : 5;   // 공지 달력은 늘 일주일 칸
      const dayCell = (d, n, i) => {
        const r = view[i];
        const lines = [`${d} (${WEEK[dow(d)]}) ${fmt(r[sc.name], sc.format)}`, ...rest
          .filter(c => r[c.name] !== null && r[c.name] !== undefined && r[c.name] !== "")
          .map(c => `${c.label} ${codeName(c, r[c.name]) ?? fmt(r[c.name], c.format)}`)];
        // 칸에 적을 제목 (calendar.lines, 공지 캘린더): 세 줄까지, 넘으면 '외 n건'
        const said = g.calendar.lines ? (Array.isArray(r[g.calendar.lines]) ? r[g.calendar.lines] : []) : null;
        if (said) lines.push(...said);
        return h("button", { type: "button", "data-i": i, "data-k": rowKey(r), tabindex: "-1", "aria-pressed": "false",
          class: ["day", tone(r[sc.name], sc.color, r), d === DATA.today ? "today" : "", flashed(r, sc.name) ? "flash" : ""].filter(Boolean).join(" "),
          title: lines.join("\n"), "aria-label": lines.join(", "), onclick: () => select(i) }, said
          ? [h("b", { class: "dn", text: String(n) }), ...said.slice(0, 3).map(t => h("span", { class: "dl", text: t })),
             said.length > 3 ? h("span", { class: "dl more", text: `외 ${said.length - 3}건` }) : null]
          : String(n));
      };
      const months = [...new Set([...at.keys()].map(d => d.slice(0, 7)))].sort().map(m => {
        const [y, mo] = m.split("-").map(Number);
        const lead = dow(m + "-01"), cells = [];
        for (let n = 1, last = new Date(Date.UTC(y, mo, 0)).getUTCDate(); n <= last; n++) {
          const d = `${m}-${String(n).padStart(2, "0")}`, col = dow(d);
          if (col >= span) continue;
          const i = at.get(d);
          const cell = i === undefined ? h("span", { class: "day off", "aria-hidden": "true", text: n }) : dayCell(d, n, i);
          // 휴일 음영 (공지 달력): 토·일과 서버가 준 휴장일(meta.holidays)
          if (g.calendar.lines && (col > 4 || (meta0.holidays || []).includes(d))) {
            cell.classList.add("rest");
            if (col === 6 || (col < 5 && (meta0.holidays || []).includes(d))) cell.classList.add("sun");
          }
          cells.push([cell, col, Math.floor((n - 1 + lead) / 7)]);
        }
        const top = Math.min(...cells.map(c => c[2]));   // a month that starts on a weekend has no first row
        for (const [cell, col, week] of cells) { cell.style.gridColumnStart = col + 1; cell.style.gridRowStart = week - top + 2; }
        return h("section", { class: "month", "aria-label": `${y}년 ${mo}월` }, h("h3", { text: `${y}년 ${mo}월` }),
          h("div", { class: "mgrid" + (span === 7 ? " w7" : "") },
            WEEK.slice(0, span).map(w => h("span", { class: "wd", "aria-hidden": "true", text: w })), cells.map(c => c[0])));
      });
      // The legend is made of what is on screen: each state once, with how many days it has.
      const seen = new Map();
      for (const r of view) {
        const v = fmt(r[sc.name], sc.format), e = seen.get(v) || { cls: tone(r[sc.name], sc.color, r), n: 0 };
        e.n += 1; seen.set(v, e);
      }
      const order = ["st-ok", "st-warn", "st-bad", "st-miss", ""];
      const legend = h("div", { class: "legend" }, [...seen].sort((a, b) => order.indexOf(a[1].cls) - order.indexOf(b[1].cls))
        .map(([v, e]) => h("span", {}, h("i", { class: ("day " + e.cls).trim(), "aria-hidden": "true" }), `${v} ${nf.format(e.n)}일`)));
      body.replaceChildren(h("div", { class: "cal" + (g.calendar.lines ? " agenda" : ""), role: "group", "aria-label": g.title, onkeydown: calKey }, legend, months));
    }
    // ←/→ a day, ↑/↓ a week; days without a row (weekends, days out of range) are stepped over.
    function calKey(e) {
      const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
      if (!step || sel < 0) return;
      e.preventDefault();
      const at = dayIndex(), t = new Date(iso(view[sel][g.calendar.date]) + "T00:00:00Z");
      for (let tries = 0; tries < 14; tries++) {
        t.setUTCDate(t.getUTCDate() + step);
        const i = at.get(t.toISOString().slice(0, 10));
        if (i !== undefined) return select(i);
      }
    }

    function renderTable() {
      if (!rows.length && !fresh.length) return body.replaceChildren(h("div", { class: "empty",
        text: dr ? "추가 버튼으로 주문을 한 줄씩 써요" : "조회된 내역이 없어요" }));
      const cols = g.columns.filter(c => !c.inside && !c.hidden && !gone.has(c.name));   // drawn inside another cell, only there to name the row, or put away
      // 셀 안 막대, 비중 막대: each bar is the value against the largest one in its column
      const scaled = c => c.display === "bar" || (c.display === "meter" && !c.of) || c.display === "target";
      const peak = Object.fromEntries(cols.filter(scaled).map(c =>
        [c.name, Math.max(0, ...rows.map(r => Math.max(Math.abs(Number(r[c.name]) || 0),
          ...(c.goal || []).map(x => Number(r[x]) || 0))))]));
      const more = calm() && (!!g.drill || g.columns.some(c => c.link));   // 새 모양: 줄 끝 ··· (이 줄에서 갈 곳)
      const edges = new Set();   // 묶음 머리: a line down the table where each band after the first starts
      g.bands.reduce((at, b) => { if (at) edges.add(at); return at + b.span; }, 0);
      allBox = pk ? h("input", { type: "checkbox", class: "pkbox", "aria-label": "보이는 행 중 체크할 수 있는 행 모두",
        onclick: e => { e.stopPropagation(); const on = e.target.checked; view.filter(pickable).forEach(r => on ? picked.add(rowKey(r)) : picked.delete(rowKey(r))); pickChanged(); } }) : null;
      // 표 왼쪽 위 모서리(#)는 그리드 메뉴: 보일 열 고르기, 엑셀로 내보내기, 거르기·틀 고정 풀기
      const corner = tools ? h("th", { class: "rn gcorner", scope: "col" }, h("button", { type: "button", title: "그리드 메뉴: 열 고르기, 엑셀로 내보내기",
        "aria-label": "그리드 메뉴", "aria-haspopup": "menu", onclick: e => gridMenu(e.currentTarget) }, "☰"))
        : h("th", { class: "rn", scope: "col", text: "#" });
      const head = h("tr", {}, corner, pk ? h("th", { class: "pk", scope: "col" }, allBox) : null, cols.map((c, ci) => {
        const on = sortCol === c.name;
        const th = h("th", { scope: "col", "data-c": c.name, class: [c.align === "right" ? "r" : "", edges.has(ci) ? "edge" : ""].join(" ").trim() || null,
          "aria-sort": on ? (sortDir > 0 ? "ascending" : "descending") : null,
          oncontextmenu: tools ? e => { e.preventDefault(); columnMenu(c, e.clientX, e.clientY); } : null },
          c.display === "spark" ? c.label   // a run of numbers has no order to sort by
            : c.display === "steps" ? h("div", { class: "steps head" }, c.steps.map(n => h("span", { text: n })))   // each name over its dot
            : !sortable ? c.label   // a banded table (시산표) or one with 소계 rows is read in its own order
            : h("button", { type: "button", onclick: () => sortBy(c.name) }, c.label, on ? (sortDir > 0 ? " ▲" : " ▼") : "",
                filters.has(c.name) ? h("span", { class: "hfil", title: "이 열로 거르고 있어요", text: " ⏷" }) : null,
                frozen === c.name ? h("span", { class: "hpin", title: "여기까지 틀 고정", text: " 📌" }) : null));
        if (tools) {
          th.classList.add("hasmenu");
          th.append(h("button", { type: "button", class: "hmenu", title: "열 메뉴", "aria-label": `${c.label} 열 메뉴`, "aria-haspopup": "menu",
            onclick: e => { e.stopPropagation(); const r = e.currentTarget.getBoundingClientRect(); columnMenu(c, r.right - 270, r.bottom + 4, e.currentTarget); } }, "⋯"));
        }
        dwellTip(th, () => columnHelp(c, peak[c.name]));
        if (c.width) th.style.width = c.width + "px";
        return th;
      }), more ? h("th", { class: "rowmore", scope: "col", "aria-label": "이 줄에서 갈 곳" }) : null);
      const rolls = [];
      const focused = document.activeElement;   // 새 행의 칸에 쓰던 중 결과가 와서 다시 그려도 그 칸에 머물러요
      drawing = true;
      const tbody = h("tbody", {}, view.map((r, i) => h("tr", {
        "data-k": rowKey(r),
        class: [i === sel ? "sel" : "", changed.get(rowKey(r))?.has("*") ? "new" : "",
          g.emphasis && LEVELS.has(r[g.emphasis]) ? "lv-" + r[g.emphasis] : ""].join(" ").trim() || null,
        "aria-selected": i === sel ? "true" : "false",
        onclick: () => select(i), ondblclick: e => {
          const td = e.target.closest("td"), ci = td ? [...td.parentNode.children].indexOf(td) - (pk ? 2 : 1) : -1;
          const url = cols[ci] && linkUrl(cols[ci].link, view[i]);   // 그 열의 성격에 맞는 화면, 없으면 그리드의 drill
          if (url) location.href = url; else onDrill(view[i]);
        },
        oncontextmenu: e => { const td = e.target.closest("td"); const ci = td ? [...td.parentNode.children].indexOf(td) - (pk ? 2 : 1) : -1;
          e.preventDefault(); if (sel !== i) { sel = i; mark(false); onSelect(view[i]); } cellMenu(view[i], cols[ci], e.clientX, e.clientY); },
      }, h("td", { class: "rn", text: i + 1 }), pk ? h("td", { class: "pk" }, pickable(r)
          ? h("input", { type: "checkbox", class: "pkbox", checked: picked.has(rowKey(r)), "aria-label": `${rowKey(r)} 체크`,
              onclick: e => { e.stopPropagation(); togglePick(r, e.target.checked); }, ondblclick: e => e.stopPropagation() })
          : null) : null, cols.map((c, ci) => {
        if (ed && c.name === ed.column) return h("td", { class: "r ecell" }, editCell(r));
        const v = r[c.name];
        const named = codeName(c, v);
        const text = named ?? fmt(v, c.format);
        const drawn = c.display && c.display !== "bar";   // the cell holds an element, not just text
        const td = h("td", { class: [c.align === "right" ? "r" : "", drawn ? "" : tone(v, c.color, r), c.format === "json" ? "js" : "",
          c.display ? "d-" + c.display : "", flashed(r, c.name) ? "flash" : "", edges.has(ci) ? "edge" : "",
          linkUrl(c.link, r) ? "clink" : ""].filter(Boolean).join(" ") || null,
          title: c.format === "json" ? text : named !== null ? String(v) : null, text: drawn ? null : text });
        if (c.sub) {   // a second, smaller line under the value: its time, its rate
          const sc = g.columns.find(x => x.name === c.sub), sv = fmt(r[c.sub], sc ? sc.format : "text");
          if (sv) td.append(h("span", { class: "csub", text: sv }));
        }
        if (c.display === "badge") td.append(badge(r, c, g.columns));
        else if (c.display === "meter") td.append(c.of ? meter(v, r[c.of]) : meter(v, undefined, peak[c.name]));
        else if (c.display === "steps") td.append(steps(v, c.steps));
        else if (c.display === "target") td.append(goalBar(v, c.goal.map(x => r[x]), peak[c.name]));
        else if (c.display === "spark") td.append(spark(v));
        else if (c.display === "pill" && text && (c.working || []).includes(String(v)))   // AI가 일하는 중: ✦와 AI 색으로 반짝여요
          td.append(h("span", { class: "pill aiwork", title: "AI가 일하는 중이에요" }, h("i", { class: "aimark", "aria-hidden": "true", text: "✦" }), text));
        else if (c.display === "pill" && text) td.append(h("span", { class: ("pill " + tone(v, c.color, r)).trim(), text }));
        else if (c.display === "link") td.append(outLink(v, "원문"));
        else if (c.display === "screen" || c.display === "tour") td.append(screenLink(v, c.display === "tour"));
        else if (c.display === "pop") td.append(popCell(text, r[c.pop]));
        else if (c.display === "bar" && peak[c.name]) td.style.setProperty("--p", (Math.abs(Number(v) || 0) / peak[c.name] * 100).toFixed(1) + "%");
        if (NUMERIC.has(c.format) && !drawn && !c.sub && flashed(r, c.name)) {
          const was = previous.get(rowKey(r));
          if (was) rolls.push([td, was[c.name], v, c.format]);
        }
        return td;
      }), more ? h("td", { class: "rowmore" }, goItems(r).length ? h("button", { type: "button", title: "이 줄에서 갈 곳", "aria-label": "이 줄에서 갈 곳", "aria-haspopup": "menu",
          ondblclick: e => e.stopPropagation(),
          onclick: e => { e.stopPropagation(); if (sel !== i) { sel = i; mark(false); onSelect(view[i]); }
            const b = e.currentTarget.getBoundingClientRect(); rowMenu(view[i], b.right - 250, b.bottom + 4, e.currentTarget); } }, "···") : null) : null)), freshRows(cols));
      editTotal = null;
      const foot = g.totals.length ? h("tfoot", {}, h("tr", {}, h("td", { class: "rn", text: q || filters.size ? "보이는 행 합계" : "합계" }), pk ? h("td", {}) : null, cols.map(c =>
        ed && c.name === ed.column ? (editTotal = h("td", { class: "r" }))
        : g.totals.includes(c.name)
          ? (sum => h("td", { class: ("r " + (c.color === "sign" ? tone(sum, "sign") : "")).trim(), text: fmt(sum, c.format) }))(
              (q || filters.size ? view : rows).filter(r => !(g.emphasis && LEVELS.has(r[g.emphasis])))
                .reduce((s, r) => s + (Number(r[c.name]) || 0), 0))
          : h("td", {})), more ? h("td", {}) : null)) : null;
      const table = h("table", { tabindex: "0", role: "grid", "aria-rowcount": rows.length,
        onkeydown: key, class: ["grid", g.bands.length ? "banded" : "", g.emphasis ? "emph" : ""].filter(Boolean).join(" ") },
        h("thead", {}, g.bands.length ? h("tr", { class: "band" }, h("th", { class: "rn", "aria-hidden": "true" }),
          pk ? h("th", { class: "pk", "aria-hidden": "true" }) : null,
          g.bands.map(b => h("th", { scope: "colgroup", colspan: b.span, text: b.label })), more ? h("th", { "aria-hidden": "true" }) : null) : null, head), tbody, foot);
      body.replaceChildren(table, h("div", { class: "selbar", "aria-hidden": "true" }));
      if (focused && focused !== document.activeElement && focused.isConnected && body.contains(focused)) focused.focus({ preventScroll: true });
      drawing = false;
      if (pk) { body.querySelectorAll("tbody tr[data-k]").forEach(tr => tr.classList.toggle("picked", picked.has(tr.dataset.k))); syncAll(); }
      showEditTotal();
      freeze(table, cols);
      rolls.forEach(a => roll(...a));
      if (g.drill) el.classList.add("drillable");
      placeBar(true);
    }

    // ---------- 그리드 도구 ----------
    const valueText = (r, c) => { const t = fmt(r[c.name], c.format); return t === "" ? "(빈 값)" : t; };
    const passes = r => { for (const [n, keep] of filters) { const c = g.columns.find(x => x.name === n); if (c && !keep.has(valueText(r, c))) return false; } return true; };
    const filterable = c => !["series", "json"].includes(c.format) && c.display !== "spark";
    function refilter() {
      const keep = view[sel];
      apply(); sel = keep ? view.indexOf(keep) : -1; mark(false);
    }
    function setFilter(name, keep) { if (keep) filters.set(name, keep); else filters.delete(name); refilter(); }
    function keepPrefs() {
      prefs.set(prefKey + ".hide", JSON.stringify([...gone]));
      prefs.set(prefKey + ".freeze", JSON.stringify(frozen));
    }
    function setGone(next) {
      gone = next;
      if (frozen && gone.has(frozen)) frozen = null;
      keepPrefs(); if (loaded) refilter();
    }
    function setFreeze(name) { frozen = name; keepPrefs(); if (loaded) refilter(); }
    // 틀 고정: # 열부터 고른 열까지 가로로 스크롤해도 왼쪽에 남아요
    function freeze(table, cols) {
      const found = frozen ? cols.findIndex(c => c.name === frozen) : -1;
      if (found < 0) return;
      const upto = found + (pk ? 1 : 0);   // the 체크 column sits between # and the first column
      const head = table.tHead.rows[table.tHead.rows.length - 1];
      let left = 0;
      const lefts = [...head.cells].slice(0, upto + 2).map(th => { const at = left; left += th.offsetWidth; return at; });
      for (const tr of table.rows) {
        if (tr.classList.contains("band") || tr.classList.contains("newextra")) continue;
        [...tr.cells].slice(0, upto + 2).forEach((td, i) => {
          td.classList.add("frz"); td.style.left = lefts[i] + "px";
          if (i === upto + 1) td.classList.add("frz-end");
        });
      }
    }
    function columnHelp(c, peakValue) {
      const said = c.help || (c.comment && c.comment !== c.label ? c.comment : "");
      return [h("b", { text: c.label }), said ? h("p", { text: said }) : null,
        c.display === "meter" && !c.of && peakValue ? h("p", { text: `막대 끝은 이 목록에서 가장 큰 값(${pf.format(peakValue)})이에요.` }) : null,
        c.link ? h("p", { text: `셀을 두 번 누르면 ${linkName(c.link)}로 가요.` }) : null,
        h("hr", {}), h("span", { class: "k", text: c.source || "화면 계산 값" }),
        tools ? h("span", { class: "hint", text: "누르면 정렬 · ⋯ 또는 우클릭은 열 메뉴" }) : null];
    }
    // 열 메뉴(머리의 ⋯, 머리 우클릭): 정렬, 값으로 거르기, 틀 고정, 숨기기
    function columnMenu(c, x, y, back) {
      hideTip();
      const counts = new Map();
      for (const r of rows) { const t = valueText(r, c); counts.set(t, (counts.get(t) || 0) + 1); }
      const vals = [...counts.entries()].sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0]), "ko"));
      const now = filters.get(c.name);
      const ticked = new Set(now ? [...now] : vals.map(v => v[0]));
      const SHOW = 200;
      const list = h("div", { class: "pchk" });
      const find = h("input", { type: "search", placeholder: "값 찾기", "aria-label": "값 찾기", oninput: () => draw() });
      function draw() {
        const f = find.value.trim().toLowerCase();
        const shown = vals.filter(([v]) => !f || String(v).toLowerCase().includes(f));
        list.replaceChildren(...[...shown.slice(0, SHOW).map(([v, n]) => h("label", {},
          h("input", { type: "checkbox", checked: ticked.has(v) || null, onchange: e => { e.target.checked ? ticked.add(v) : ticked.delete(v); } }),
          h("span", { class: "pv", text: v }), h("span", { class: "pn", text: nf.format(n) }))),
          shown.length > SHOW ? h("p", { class: "pmore", text: `값이 많아 ${SHOW}개만 보여요. 찾기로 좁혀 주세요` }) : null].filter(Boolean));
      }
      draw();
      const dir = sortCol === c.name ? sortDir : 0;
      const seg = (label, d) => h("button", { type: "button", "aria-pressed": dir === d ? "true" : "false", onclick: () => { closePop(); sortTo(c.name, d); } }, label);
      const sortRow = h("div", { class: "pseg", role: "group", "aria-label": "정렬" }, seg("▲ 오름차순", 1), seg("▼ 내림차순", -1), seg("원래 순서", 0));
      const filterBox = filterable(c) ? h("div", { class: "pfil" }, find, list,
        h("div", { class: "prow" },
          h("button", { type: "button", onclick: () => { vals.forEach(([v]) => ticked.add(v)); draw(); } }, "모두 선택"),
          h("button", { type: "button", onclick: () => { ticked.clear(); draw(); } }, "모두 해제"),
          h("button", { type: "button", class: "primary", onclick: () => {
            closePop(); setFilter(c.name, ticked.size === vals.length ? null : new Set(ticked)); } }, "적용"))) : null;
      popMenu(x, y, [
        sortable ? { section: "정렬" } : null, sortable ? sortRow : null, sortable ? "sep" : null,
        filterBox ? { section: "값으로 거르기" } : null, filterBox,
        now ? { label: "이 열 거르기 풀기", icon: "✕", on: () => setFilter(c.name, null) } : null,
        filterBox || now ? "sep" : null,
        { section: "보기" },
        frozen === c.name ? { label: "틀 고정 풀기", icon: "📌", on: () => setFreeze(null) } : { label: "여기까지 틀 고정", icon: "📌", on: () => setFreeze(c.name) },
        frozen && frozen !== c.name ? { label: "틀 고정 풀기", icon: "📌", on: () => setFreeze(null) } : null,
        { label: "이 열 숨기기", icon: "⊘", on: () => setGone(new Set([...gone, c.name])),
          disabled: g.columns.filter(x => !x.inside && !x.hidden && !gone.has(x.name)).length <= 1 },
      ], { wide: true, label: `${c.label} 열 메뉴`, back });
    }
    // 열 고르기: 보일 열을 체크로 고르고, 바로 반영돼요
    function chooseColumns(btn) {
      hideTip();
      const all = g.columns.filter(c => !c.inside && !c.hidden);
      const list = h("div", { class: "pchk" }, all.map(c => h("label", {},
        h("input", { type: "checkbox", checked: !gone.has(c.name) || null, onchange: e => {
          const next = new Set(gone);
          if (e.target.checked) next.delete(c.name);
          else if (all.length - next.size > 1) next.add(c.name);
          else { e.target.checked = true; toast("열은 하나 이상 보여야 해요"); return; }
          setGone(next);
        } }), h("span", { class: "pv", text: c.label }))));
      const r = btn.getBoundingClientRect();
      popMenu(r.left, r.bottom + 4, [{ section: "보일 열" }, list, "sep",
        { label: "모든 열 보이기", icon: "↺", on: () => setGone(new Set()), disabled: !gone.size }], { label: "열 고르기", back: btn });
    }
    function gridMenu(btn) {
      hideTip();
      const r = btn.getBoundingClientRect();
      popMenu(r.left, r.bottom + 4, [
        { label: "보일 열 고르기…", icon: "▥", on: () => setTimeout(() => chooseColumns(btn)) },
        "sep",
        { label: `엑셀로 내보내기 (보이는 ${nf.format(view.length)}행)`, icon: "⤓", on: () => exportXlsx(view) },
        view.length !== rows.length ? { label: `전체 ${nf.format(rows.length)}행 내보내기`, icon: "⤓", on: () => exportXlsx(rows) } : null,
        filters.size || frozen || gone.size ? "sep" : null,
        filters.size ? { label: "거르기 모두 풀기", icon: "✕", on: () => { filters.clear(); refilter(); } } : null,
        frozen ? { label: "틀 고정 풀기", icon: "📌", on: () => setFreeze(null) } : null,
        gone.size ? { label: "숨긴 열 모두 보이기", icon: "↺", on: () => setGone(new Set()) } : null,
      ], { label: "그리드 메뉴", back: btn });
    }
    // 이 줄에서 갈 곳: 줄의 값으로 열 수 있는 화면 전부 (열마다의 셀 연결 + 그리드의 상세 화면). 같은 곳은 한 번만.
    function goItems(r, skip) {
      const seen = new Set(skip ? [skip] : []), out = [];
      for (const c of g.columns) {
        const url = linkUrl(c.link, r);
        if (!url || seen.has(url)) continue;
        seen.add(url);
        out.push({ label: `${screenTitle(c.link.screen)} 열기`, icon: "↗", hint: c.link.screen.slice(4), on: () => { location.href = url; } });
      }
      if (g.drill && g.drill.grid) out.unshift({ label: g.drill.label || "이 줄로 다시 보기", icon: "↑", hint: "두 번 누르기", on: () => onDrill(r) });
      const to = g.drill && !g.drill.grid ? (g.drill.by ? r[g.drill.by] : g.drill.screen) : null;
      if (to && (!g.drill.by || (g.drill.screens || []).includes(to)) && to !== screenId)
        out.unshift({ label: `${screenTitle(to)} 열기`, icon: "↗", hint: "두 번 누르기", on: () => onDrill(r) });
      return out;
    }
    function rowMenu(r, x, y, back) {
      hideTip();
      const cols = exportCols();
      popMenu(x, y, [{ section: "이 줄에서 갈 곳" }, ...goItems(r), "sep",
        { label: "행 복사", icon: "≡", hint: "머리 포함", on: () => copyText(cols.map(c => c.label).join("\t") + "\n" + cols.map(c => fmt(r[c.name], c.format)).join("\t")) },
      ], { label: "이 줄에서 갈 곳", back });
    }
    // 셀 우클릭: 이 값만/빼고 보기, 복사, 엑셀
    function cellMenu(r, c, x, y) {
      hideTip();
      const v = c ? valueText(r, c) : null;
      const short = v && v.length > 18 ? v.slice(0, 17) + "…" : v;
      const can = c && tools && filterable(c);
      const only = () => setFilter(c.name, new Set([v]));
      const without = () => {
        const base = filters.get(c.name) || new Set(rows.map(x => valueText(x, c)));
        const next = new Set(base); next.delete(v); setFilter(c.name, next);
      };
      const cols = exportCols();
      popMenu(x, y, [
        can ? { label: `‘${short}’만 보기`, icon: "⏷", on: only } : null,
        can ? { label: `‘${short}’ 빼고 보기`, icon: "⊖", on: without } : null,
        can ? "sep" : null,
        c && linkUrl(c.link, r) ? { label: `${linkName(c.link)} 열기`, icon: "↗", hint: "두 번 누르기", on: () => { location.href = linkUrl(c.link, r); } } : null,
        ...(calm() ? goItems(r, c ? linkUrl(c.link, r) : null) : []),
        c ? { label: "셀 복사", icon: "⧉", on: () => copyText(fmt(r[c.name], c.format)) } : null,
        { label: "행 복사", icon: "≡", hint: "머리 포함", on: () => copyText(cols.map(x => x.label).join("\t") + "\n" + cols.map(x => fmt(r[x.name], x.format)).join("\t")) },
        "sep",
        { label: `엑셀로 내보내기 (보이는 ${nf.format(view.length)}행)`, icon: "⤓", on: () => exportXlsx(view) },
        view.length !== rows.length ? { label: `전체 ${nf.format(rows.length)}행 내보내기`, icon: "⤓", on: () => exportXlsx(rows) } : null,
      ], { label: "셀 메뉴" });
    }
    // 엑셀: 보이는 열(배지 안의 종목코드 같은 열도 따로), 보이는 순서, 숫자는 숫자로
    function exportCols() {
      return g.columns.filter(c => !c.hidden && !gone.has(c.inside || c.name) && c.display !== "steps");
    }
    function exportXlsx(list) {
      if (!list.length) { toast("내보낼 행이 없어요"); return; }
      const cols = exportCols();
      const cells = list.map(r => cols.map(c => {
        const v = r[c.name];
        return NUMERIC.has(c.format) && v != null && v !== "" && isFinite(Number(v)) ? Number(v) : fmt(v, c.format);
      }));
      const day = (DATA.today || new Date().toISOString().slice(0, 10)).replaceAll("-", "");
      download(xlsx(g.title, cols.map(c => c.label), cells), `${screenId}_${g.title}_${day}.xlsx`.replace(/[\\/:*?"<>|]/g, " "));
      toast(`${nf.format(list.length)}행을 엑셀로 내보냈어요`);
    }
    // 거르고 숨긴 것은 그리드 위 한 줄에 칩으로: 하나씩 ×, 모두 풀기, N건 중 M건
    function renderChips() {
      if (!tools) return;
      const items = [...filters].map(([n, keep]) => {
        const c = g.columns.find(x => x.name === n);
        const vs = [...keep];
        const text = vs.length === 0 ? "아무 값도 없음" : vs.length <= 2 ? vs.join(", ") : `${vs.slice(0, 2).join(", ")} 외 ${vs.length - 2}개`;
        return h("span", { class: "chip" }, (c ? c.label : n) + " ", h("b", { text }),
          h("button", { type: "button", title: "이 거르기 풀기", "aria-label": `${c ? c.label : n} 거르기 풀기`, onclick: () => setFilter(n, null) }, "✕"));
      });
      const hid = [...gone].map(n => g.columns.find(c => c.name === n)).filter(Boolean);
      if (hid.length) items.push(h("span", { class: "chip quiet" }, "숨긴 열 ", h("b", { text: hid.map(c => c.label).join(", ") }),
        h("button", { type: "button", title: "모두 다시 보이기", "aria-label": "숨긴 열 다시 보이기", onclick: () => setGone(new Set()) }, "✕")));
      chips.hidden = !items.length;
      chips.replaceChildren(...[...items,
        filters.size > 1 ? h("button", { type: "button", class: "clr", onclick: () => { filters.clear(); refilter(); } }, "거르기 모두 풀기") : null,
        filters.size ? h("span", { class: "cnt", text: `${nf.format(rows.length)}건 중 ${nf.format(view.length)}건` }) : null].filter(Boolean));
    }

    function hit(r) {
      return g.columns.some(c => { const v = r[c.name]; return v != null && (String(v).toLowerCase().includes(q) || fmt(v, c.format).toLowerCase().includes(q)); });
    }
    function refind(text) {
      q = text.trim().toLowerCase();
      const keep = view[sel];
      apply(); sel = keep ? view.indexOf(keep) : -1; mark(false);
    }
    function sortTo(name, dir) {
      sortCol = dir ? name : null; sortDir = dir || 1;
      const keep = view[sel];
      flip(body, () => { apply(); sel = keep ? view.indexOf(keep) : -1; mark(false); });
    }
    function sortBy(name) {
      // 한 번 누를 때마다 오름차순 → 내림차순 → 원래 순서
      if (sortCol !== name) { sortCol = name; sortDir = 1; } else if (sortDir > 0) sortDir = -1; else sortCol = null;
      const keep = view[sel];
      flip(body, () => { apply(); sel = keep ? view.indexOf(keep) : -1; mark(false); });   // the bar slides with its row
    }
    function mark(scroll = true) {
      if (mode === "map") {
        body.querySelectorAll(".mtile").forEach(el => {
          const hit = Number(el.dataset.i) === sel;
          el.classList.toggle("sel", hit); el.setAttribute("aria-selected", hit ? "true" : "false");
        });
        return syncActions();
      }
      if (g.view === "calendar") {
        let on = null;
        body.querySelectorAll("button.day").forEach(b => {
          const hit = Number(b.dataset.i) === sel;
          b.classList.toggle("sel", hit); b.setAttribute("aria-pressed", hit ? "true" : "false"); b.tabIndex = hit ? 0 : -1;
          if (hit) on = b;
        });
        if (on && scroll) on.scrollIntoView({ block: "nearest" });
        else if (on && (on.offsetTop < body.scrollTop || on.offsetTop + on.offsetHeight > body.scrollTop + body.clientHeight)) {
          body.scrollTop = on.offsetTop - body.clientHeight / 2;   // opened on a long range: bring the picked day into view
        }
        if (on && body.contains(document.activeElement)) on.focus({ preventScroll: true });
        return syncActions();
      }
      body.querySelectorAll("tbody tr[data-k]").forEach((tr, i) => {
        tr.classList.toggle("sel", i === sel); tr.setAttribute("aria-selected", i === sel ? "true" : "false");
      });
      const tr = body.querySelectorAll("tbody tr[data-k]")[sel];
      if (tr && scroll) tr.scrollIntoView({ block: "nearest" });
      placeBar(false);
      syncActions();
    }
    // One highlight that slides to the selected row instead of jumping.
    function placeBar(instant) {
      const bar = body.querySelector(".selbar");
      if (!bar) return;
      const tr = body.querySelectorAll("tbody tr[data-k]")[sel];
      if (!tr) { bar.classList.remove("on"); return; }
      const table = tr.closest("table");
      bar.classList.toggle("instant", instant || still() || !bar.classList.contains("on"));
      bar.style.transform = `translateY(${table.offsetTop + tr.offsetTop}px)`;
      bar.style.height = tr.offsetHeight + "px";
      bar.classList.add("on");
      if (bar.classList.contains("instant")) { void bar.offsetHeight; bar.classList.remove("instant"); }
    }
    function select(i) {
      if (i < 0 || i >= view.length) return;
      sel = i; mark(); onSelect(view[i]);
    }
    function key(e) {
      if (e.key === "ArrowDown") { e.preventDefault(); select(Math.min(sel + 1, view.length - 1)); }
      else if (e.key === "ArrowUp") { e.preventDefault(); select(Math.max(sel - 1, 0)); }
      else if (e.key === "Home") { e.preventDefault(); select(0); }
      else if (e.key === "End") { e.preventDefault(); select(view.length - 1); }
      else if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && sel >= 0) { e.preventDefault(); onDrill(view[sel]); }
      else if (e.key === " " && pk && sel >= 0 && pickable(view[sel])) { e.preventDefault(); togglePick(view[sel], !picked.has(rowKey(view[sel]))); }
    }

    // 원형 그래프 (R-152, 12/12 사용자): chart.kind = pie. value 열의 몫으로 '현재' 도넛, target 열이 있으면 같은 색으로 '목표'
    // 도넛을 옆에 그려요. 색은 서버가 준 행 순서(자산군은 공통코드 순서)로 정해 정렬을 바꿔도 같은 항목은 같은 색이고,
    // 항목이 여덟을 넘으면 작은 것부터 '기타'로 묶어요. 조각·범례를 누르면 그 행을 골라요. 숫자는 범례에 글자로 있어요.
    const PIE_SLOTS = 8;
    function renderPie() {
      const { label, value, target } = g.chart;
      const items = rows.map(r => ({ k: rowKey(r), name: String(r[label] ?? ""), v: Math.max(Number(r[value]) || 0, 0),
        t: target ? Math.max(Number(r[target]) || 0, 0) : 0 })).filter(it => it.v > 0 || it.t > 0);
      if (!items.length) return chartBox.replaceChildren(h("div", { class: "pie-empty", text: "그릴 값이 없어요" }));
      let shown = items;
      if (items.length > PIE_SLOTS) {          // 큰 것 일곱 + 기타 (색은 서버 순서를 지켜요)
        const keep = new Set([...items].sort((a, b) => (b.v + b.t) - (a.v + a.t)).slice(0, PIE_SLOTS - 1).map(it => it.k));
        const rest = items.filter(it => !keep.has(it.k));
        shown = [...items.filter(it => keep.has(it.k)), { k: null, name: `기타 ${rest.length}개`, other: true,
          v: rest.reduce((a, it) => a + it.v, 0), t: rest.reduce((a, it) => a + it.t, 0) }];
      }
      shown.forEach((it, i) => { it.c = it.other ? "po" : `p${i + 1}`; });   // 색은 클래스로 (CSP: 인라인 style 금지)
      const sumV = shown.reduce((a, it) => a + it.v, 0), sumT = shown.reduce((a, it) => a + it.t, 0);
      const share = (n, d) => d > 0 ? pf.format(n / d) : "";
      const vCol = g.columns.find(c => c.name === value), tCol = target ? g.columns.find(c => c.name === target) : null;
      const pick = k => { if (k == null) return; const i = view.findIndex(r => rowKey(r) === k); if (i >= 0) select(i); };
      const R = 62, r0 = 38, S = 2 * R + 8;
      const arc = (a0, a1) => {             // 도넛 한 조각 (각도는 12시 방향부터 시계 방향, 라디안)
        const p = (rad, a) => `${(S / 2 + rad * Math.sin(a)).toFixed(2)},${(S / 2 - rad * Math.cos(a)).toFixed(2)}`;
        const big = a1 - a0 > Math.PI ? 1 : 0;
        return `M${p(R, a0)}A${R},${R} 0 ${big} 1 ${p(R, a1)}L${p(r0, a1)}A${r0},${r0} 0 ${big} 0 ${p(r0, a0)}Z`;
      };
      function donut(key, total, caption) {
        const s = svg("svg", { viewBox: `0 0 ${S} ${S}`, class: "pie", role: "img",
          "aria-label": `${g.title} ${caption}: ` + shown.filter(it => it[key] > 0).map(it => `${it.name} ${share(it[key], total)}`).join(", ") });
        let a = 0;
        for (const it of shown) {
          if (!(it[key] > 0)) continue;
          const span = 2 * Math.PI * it[key] / total;
          const parts = span >= 2 * Math.PI - 1e-6 ? [[0, Math.PI], [Math.PI, 2 * Math.PI]] : [[a, a + span]];
          for (const [b0, b1] of parts) {
            const path = svg("path", { d: arc(b0, b1), class: `slice ${it.c}` + (it.k == null ? "" : " pickable") });
            const tip = svg("title", {});
            tip.textContent = `${it.name} ${caption} ${share(it[key], total)} · ${fmt(it[key], key === "v" ? vCol.format : tCol.format)}`;
            path.append(tip);
            path.addEventListener("click", () => pick(it.k));
            s.append(path);
          }
          a += span;
        }
        const mid = svg("text", { x: S / 2, y: S / 2 + 4, class: "pie-cap", "text-anchor": "middle" });
        mid.textContent = caption; s.append(mid);
        return s;
      }
      const legend = h("table", { class: "pie-legend" },
        h("thead", {}, h("tr", {}, h("th", { text: g.columns.find(c => c.name === label).label || "" }),
          h("th", { class: "num", text: "현재" }), target ? h("th", { class: "num", text: "목표" }) : null)),
        h("tbody", {}, shown.map(it => h("tr", { class: it.k == null ? "" : "pickable", onclick: () => pick(it.k) },
          h("td", {}, h("span", { class: `sw ${it.c}` }), it.name),
          h("td", { class: "num", text: share(it.v, sumV) || "-" }),
          target ? h("td", { class: "num", text: share(it.t, sumT) || "-" }) : null))));
      chartBox.replaceChildren(h("div", { class: "pie-row" },
        sumV > 0 ? donut("v", sumV, "현재") : null, target && sumT > 0 ? donut("t", sumT, "목표") : null, legend));
    }

    function renderChart() {
      if (g.chart.kind === "pie") return renderPie();
      const { x, y } = g.chart;
      const money = g.columns.find(c => c.name === y).format === "money";   // won has no decimals
      const yf = v => money ? fmt(Math.round(v), "money") : rf.format(v);
      const pts = rows.filter(r => r[y] != null).map(r => [String(r[x]), Number(r[y])]).sort((a, b) => a[0] < b[0] ? -1 : 1);
      if (pts.length < 2) return chartBox.replaceChildren();
      const W = Math.max(320, Math.round(chartBox.clientWidth - 16)), H = 160, L = 64, R = 12, T = 12, B = 24;
      const ys = pts.map(p => p[1]);
      let lo = Math.min(...ys), hi = Math.max(...ys);
      if (hi === lo) { hi += 1; lo -= 1; }
      const pad = (hi - lo) * 0.1; lo -= pad; hi += pad;
      // Axis ticks in 억/만 so ten-digit won fit the margin, with just enough decimals to tell ticks apart.
      const [u, uName] = !money ? [1, ""] : Math.max(Math.abs(hi), Math.abs(lo)) >= 1e8 ? [1e8, "억"]
        : Math.max(Math.abs(hi), Math.abs(lo)) >= 1e4 ? [1e4, "만"] : [1, ""];
      const dec = Math.min(4, Math.max(0, Math.ceil(-Math.log10((hi - lo) / 3 / u)) + 1));
      const af = v => u === 1 ? yf(v) : (v / u).toLocaleString("ko-KR", { minimumFractionDigits: dec, maximumFractionDigits: dec }) + uName;
      const px = i => L + (W - L - R) * i / (pts.length - 1);
      const py = v => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
      const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "line", role: "img",
        "aria-label": `${g.columns.find(c => c.name === y).label} 추이` });
      for (let k = 0; k <= 3; k++) {
        const v = lo + (hi - lo) * k / 3;
        s.append(svg("line", { x1: L, x2: W - R, y1: py(v), y2: py(v), class: "gl" }));
        const t = svg("text", { x: L - 8, y: py(v) + 4, class: "ax", "text-anchor": "end" }); t.textContent = af(v); s.append(t);
      }
      [0, Math.floor((pts.length - 1) / 2), pts.length - 1].forEach(i => {
        const t = svg("text", { x: px(i), y: H - 6, class: "ax", "text-anchor": i === 0 ? "start" : i === pts.length - 1 ? "end" : "middle" });
        t.textContent = pts[i][0].slice(0, 10); s.append(t);
      });
      s.append(svg("path", { d: pts.map((p, i) => `${i ? "L" : "M"}${px(i).toFixed(1)},${py(p[1]).toFixed(1)}`).join(""), class: "ln" }));
      const last = pts[pts.length - 1];
      s.append(svg("circle", { cx: px(pts.length - 1), cy: py(last[1]), r: 3.5, class: "pt" }));
      const lt = svg("text", { x: px(pts.length - 1) - 6, y: py(last[1]) - 8, class: "lv", "text-anchor": "end" });
      lt.textContent = yf(last[1]); s.append(lt);
      chartBox.replaceChildren(s);
    }

    // 이 그리드가 다른 그리드와 버튼에 주는 값: 체크한 행, 화면에서 쓴 줄
    function given() {
      const out = {};
      const more = dr ? freshLines() : [];
      if (pk) out[pk.param] = [...picked, ...more.filter(x => x.picked).map(x => x.key)].join(",");
      if (dr) out[dr.param] = [...drafts, ...more].map(d => `${d.key}:${d.text}`).join(",");
      return out;
    }
    const api = { el, pre: composer ? composer.el : null, fill, clear, busy, fail, skeleton, about, given, dropPicked, pickedKeys: () => [...picked],
      // 화살표가 옮길 행: 체크한 행, 없으면 고른 행 하나 (체크할 수 있는 행일 때)
      moving: () => picked.size ? [...picked] : pk && loaded && view[sel] && pickable(view[sel]) ? [rowKey(view[sel])] : [],
      unpick: () => { if (picked.size) { picked = new Set(); pickChanged(); } },
      editValue: () => (ed ? editValue() : undefined), forget: () => { edits = new Map(); added = []; },
      // 화면 초기화: 쓴 줄·고친 값·더한 행·체크를 비워요 (그리드 내용은 화면이 다시 읽거나 비워요)
      reset: () => { edits = new Map(); added = []; drafts = []; picked = new Set(); fresh = []; sel = -1; syncActions(); } };
    return api;
  }

  // The tree starts shut where the viewer shut it, and on a narrow window (it would push the screen down).
  const narrow = window.matchMedia && window.matchMedia("(max-width: 900px)").matches;
  if ((prefs.get("nav") || (narrow ? "off" : "on")) === "off") document.body.dataset.nav = "off";
  // 계좌 조건이 콤보의 계좌를 가르는 화면(주식 주문 ↔ 장부 배분 주문): 지금 계좌가 맞지 않으면 짝 화면으로
  // 같은 조회조건(쓴 줄 포함)을 들고 옮겨 가요.
  const fits = (want, a) => !want || (want.startsWith("!") ? !hasFeature(a, want.slice(1)) : hasFeature(a, want));
  function hasFeature(a, f) { return !!((a || {}).features || {})[f]; }
  // 계좌 조건의 권한 (12/6 사용자): 화면을 연 사람이 그 권한을 가진 계좌만. 서버도 처리할 때 같은 권한을 다시 봐요.
  const RIGHT_NAMES = { ORDER_WRITE: "주문 작성", ORDER_APPROVE: "주문 승인", RIGHTS_ADMIN: "권한 관리" };
  const hasRight = (c, a) => !c.right || ((a || {}).rights || []).includes(c.right);
  function allowed(c, a) { return fits(c.accounts, a) && hasRight(c, a) && (a || {}).status !== "CLOSED"; }
  const acctCond = DATA.screen && (DATA.screen.conditions || []).find(c => c.type === "account" && (c.accounts || c.right));
  // 12/4 사용자 '장부 배분 메뉴가 안 들어가짐': 배분 계좌가 아닌 계좌로 메뉴에서 장부 배분 주문을 누르면 말없이 주식 주문으로
  // 옮겨 가서 화면이 안 열리는 것처럼 보였어요. 이제 메뉴·링크로 들어온 화면은 그 화면에서 주문하는 계좌가 있으면 그 계좌로
  // 바꿔 열고, 계좌 선택에서 고른 계좌가 맞지 않거나 맞는 계좌가 없을 때만 짝 화면으로 옮기며, 어느 쪽이든 까닭을 알려요.
  let picked = false;
  try { picked = sessionStorage.getItem(PICKED_KEY) === "1"; sessionStorage.removeItem(PICKED_KEY); } catch (e) { /* private mode */ }
  const here = ACCOUNTS.find(a => a.account_id === ACCOUNT);
  if (acctCond && !fits(acctCond.accounts, here) && acctCond.other) {
    const mine = ACCOUNTS.filter(a => allowed(acctCond, a));
    const say = msg => { try { sessionStorage.setItem(TOAST_KEY, msg); } catch (e) { /* private mode */ } };
    const title = DATA.screen.title;
    if (!picked && mine.length) {
      say(`${title}은 ${ACCOUNT} 계좌에서 쓰지 않아서 ${accountLabel(mine[0])} 계좌로 바꿔 열었어요. 배분 여부는 계좌 관리(STP-4400)에서 정해요.`);
      rememberAccount(mine[0].account_id);
      location.reload();
    } else {
      say(`${title}은 ${ACCOUNT} 계좌에서 쓰지 않아서 ${acctCond.other}로 왔어요.`
        + (mine.length ? "" : " 이 화면을 쓰는 계좌가 아직 없어요. 계좌 관리(STP-4400)에서 배분 여부를 정해요."));
      location.replace("/screen/" + acctCond.other + location.search);
    }
  } else if (acctCond && !hasRight(acctCond, here)) {
    // 지금 계좌에 이 화면의 권한이 없으면 권한 있는 계좌로 바꿔 열어요 (맨 위에서 직접 고른 계좌면 그대로 두고 까닭만)
    const mine = ACCOUNTS.filter(a => allowed(acctCond, a));
    const why = `${ACCOUNT} 계좌에는 ${RIGHT_NAMES[acctCond.right] || acctCond.right} 권한이 없어요`;
    if (!picked && mine.length) {
      try { sessionStorage.setItem(TOAST_KEY, `${why}. ${accountLabel(mine[0])} 계좌로 바꿔 열었어요.`); } catch (e) { /* private mode */ }
      rememberAccount(mine[0].account_id);
      location.reload();
    } else {
      try { sessionStorage.setItem(TOAST_KEY, `${why}. 권한은 결재 권한(STP-5200)에서 줘요.`); } catch (e) { /* private mode */ }
      Screen(DATA.screen);
    }
  } else if (DATA.screen) Screen(DATA.screen); else home();
  try {
    const said = sessionStorage.getItem(TOAST_KEY);
    if (said) { sessionStorage.removeItem(TOAST_KEY); toast(said); }
  } catch (e) { /* private mode */ }
  revealLeaf();
})();
