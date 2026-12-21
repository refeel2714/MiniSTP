"""화면 안내 (STP-0100): 처음 쓰는 사람과 새 화면을 설명하려고 모든 화면을 메뉴트리 순서로 보여 줘요.

원천은 둘뿐이에요. 분류(대분류·중분류)는 menu.yaml, 화면코드·이름·한 줄 요약·설명·설명 단계는 화면 YAML(summary,
purpose, guide). 여기에는 아무것도 따로 적지 않아서 화면을 더하거나 고치면 안내도 저절로 바뀌어요(중복 관리 없음).
화면 사이의 연결(두 번 눌러 가는 화면, 셀 연결, 넘기기, 딸린 화면)도 같은 정의에서 거꾸로 찾아요.
"""
from __future__ import annotations

import datetime as dt
from functools import lru_cache

from ..queries import Dataset
from . import definitions as d

NEW_DAYS = 14   # 이 날수 안에 처음 연 화면은 '새 화면'


@lru_cache(maxsize=1)
def _defs() -> tuple[list[d.MenuArea], dict[str, d.Screen]]:
    return d.load_menu(), d.load_screens()


_labels: dict[str, dict] = {}


def _catalog(conn) -> dict:
    """열 이름(DB 주석)을 읽으려는 스키마 목록. 화면 서버가 떠 있는 동안 스키마는 그대로라 DB마다 한 번만 읽어요."""
    key = conn.info.dbname
    if key not in _labels:
        from ..store import erd
        _labels[key] = erd.read_catalog(conn, "public")
    return _labels[key]


def _label(x, catalog: dict) -> str:
    return x.label or d.short(d.column_comment(catalog, x.source)) or x.name


def _is_new(s: d.Screen, today: dt.date) -> bool:
    try:
        return 0 <= (today - dt.date.fromisoformat(s.added)).days <= NEW_DAYS
    except ValueError:
        return False


def _hit(words: list[str], *texts) -> bool:
    blob = " ".join(t for t in texts if t).lower()
    return all(w in blob for w in words)


def _screen_text(s: d.Screen) -> list[str]:
    return [s.id, s.id.removeprefix("STP-"), s.title, s.summary, s.purpose] + [x for g in s.guide for x in (g.title, g.text)]


TREE_COLUMNS = ("node", "level", "menu", "screen_id", "title", "summary", "steps", "subs", "added", "fresh", "path")


def tree(today: dt.date, keyword: str | None = None, only_new: bool = False) -> Dataset:
    """메뉴트리 그대로: 대분류 줄 → 중분류 줄 → 화면 줄(딸린 화면은 대표 화면 바로 아래). 검색하면 맞는 화면과 그 분류 줄만."""
    menu, screens = _defs()
    words = (keyword or "").lower().split()
    rows = []
    for a in d.menu_tree(menu, screens):
        area_rows = []
        for g in a["groups"]:
            group_rows = []
            for m in g["screens"]:
                s = screens[m["id"]]
                subs = [screens[x["id"]] for x in m["subs"]]
                # 딸린 화면이 맞으면 대표 화면도 함께 보여 줘요(어디서 들어가는지 알아야 하니까)
                keep = [x for x in [s, *subs] if (not words or _hit(words, *_screen_text(x), a["name"], g["name"]))
                        and (not only_new or _is_new(x, today))]
                if not keep:
                    continue
                for x in [s, *subs]:
                    if x is not s and x not in keep:
                        continue
                    sub = x is not s
                    group_rows.append((f"S:{x.id}", "", "", x.id, ("└ " if sub else "") + x.title, x.summary,
                                       len(x.guide), None if sub else len(subs), x.added or None,
                                       "새 화면" if _is_new(x, today) else "",
                                       " › ".join(filter(None, (a["name"], g["name"], m.get("section"))))))
            if group_rows:
                area_rows.append((f"G:{g['id']}", "sub", f"{g['id']} {g['name']}", None, None, None, None, None, None,
                                  "", a["name"]))
                area_rows += group_rows
        if area_rows:
            rows.append((f"A:{a['id']}", "class", f"{a['id']} {a['name']}", None, None, None, None, None, None,
                         "", ""))
            rows += area_rows
    return Dataset(TREE_COLUMNS, tuple(rows))


def counts(today: dt.date) -> dict:
    _, screens = _defs()
    reps = [s for s in screens.values() if not d.parent_id(s.id)]
    return {"screens": f"대표 {len(reps)} · 딸린 {len(screens) - len(reps)}",
            "fresh": sum(_is_new(s, today) for s in screens.values())}


def _node(node: str | None):
    """줄 키(A:1, G:12, S:STP-1310)를 대분류·중분류·화면으로."""
    menu, screens = _defs()
    kind, _, key = (node or "").partition(":")
    if kind == "S" and key in screens:
        return "S", screens[key]
    for a in menu:
        if kind == "A" and a.id == key:
            return "A", a
        for g in a.groups:
            if kind == "G" and g.id == key:
                return "G", (a, g)
    return None, None


ABOUT_COLUMNS = ("screen_id", "title", "path", "parent", "added", "steps", "tour", "summary", "purpose")


def about(node: str | None) -> Dataset:
    """개요 카드. 화면이면 분류 경로·대표 화면·한 줄 요약·설명 전문, 분류 줄이면 그 분류의 설명과 화면 수."""
    menu, screens = _defs()
    kind, x = _node(node)
    if kind is None:
        return Dataset(ABOUT_COLUMNS, ())
    if kind == "S":
        pid = d.parent_id(x.id)
        parent = f"{pid} {screens[pid].title}" if pid in screens else "대표 화면"
        path = " › ".join(d.menu_path(menu, x.id))
        row = (x.id, x.title, path, parent, x.added or None, len(x.guide), x.id if x.guide else None,
               x.summary, x.purpose)
    elif kind == "A":
        n = sum(1 for s in screens if s.removeprefix("STP-")[0] == x.id)
        row = (None, x.name, f"대분류 {x.id}", None, None, None, None, f"화면 {n}개", x.note)
    else:
        a, g = x
        n = sum(1 for s in screens if s.removeprefix("STP-")[:2] == g.id)
        row = (None, g.name, f"{a.name} › 중분류 {g.id}", None, None, None, None, f"화면 {n}개", a.note)
    return Dataset(ABOUT_COLUMNS, (row,))


def _where(target: str, s: d.Screen, catalog: dict) -> str:
    """설명 단계가 가리키는 곳을 사람 말로 (grid.trial.col.name → 합계잔액시산표 › 계정과목)."""
    if target == "conditions":
        return "조회조건"
    parts = target.split(".")
    if parts[0] == "cond":
        c = next((c for c in s.conditions if c.name == parts[1]), None)
        return f"조회조건 › {_label(c, catalog)}" if c else target
    g = next((g for g in s.grids if g.id == parts[1]), None)
    if g is None:
        return target
    rest = parts[2:]
    if not rest:
        return g.title
    if rest[0] == "col" and len(rest) > 1:
        c = next((c for c in g.columns if c.name == rest[1]), None)
        return f"{g.title} › {_label(c, catalog) if c else rest[1]}"
    if rest[0] == "meta" and len(rest) > 1:
        return f"{g.title} › {g.meta.get(rest[1], rest[1])}"
    return f"{g.title} › " + {"tools": "처리 버튼", "compose": "요청 상자"}.get(rest[0], rest[0])


STEP_COLUMNS = ("step_no", "place", "step_title", "text", "rule")


def steps(conn, node: str | None) -> Dataset:
    """설명 보기 단계 (화면 YAML의 guide): 화면에서 '설명 보기'를 누르면 이 순서로 말풍선이 떠요."""
    kind, s = _node(node)
    if kind != "S":
        return Dataset(STEP_COLUMNS, ())
    catalog = _catalog(conn)
    from .info_pages import rule_codes
    return Dataset(STEP_COLUMNS, tuple((i, _where(x.target, s, catalog), x.title, x.text, rule_codes(x.rule))
                                       for i, x in enumerate(s.guide, 1)))


PART_COLUMNS = ("kind", "name", "detail", "screen_id")


def _goes_to(s: d.Screen, catalog: dict) -> list[tuple[str, str]]:
    """이 화면에서 갈 수 있는 화면과 그 방법."""
    out = []
    for g in s.grids:
        if g.drill:
            for t in ([g.drill["screen"]] if g.drill.get("screen") else list(g.drill.get("screens") or [])):
                out.append((t, f"{g.title} 줄 두 번 누르기"))
        for c in g.columns:
            link = d.cell_link(c, g, s.id)
            if link:
                out.append((link["screen"], f"{g.title} › {_label(c, catalog)} 셀 두 번 누르기"))
        if g.handoff and g.handoff.get("screen"):
            out.append((g.handoff["screen"], f"{g.title} 넘기기"))
    for c in s.conditions:
        if c.other:
            out.append((c.other, "계좌가 맞지 않으면 옮겨 가는 화면"))
    seen, uniq = set(), []
    for t, how in out:
        if t != s.id and (t, how) not in seen:
            seen.add((t, how))
            uniq.append((t, how))
    return uniq


def parts(conn, node: str | None) -> Dataset:
    """화면 구성과 연결: 조회조건, 목록(그리드), 처리 버튼, 딸린 화면, 가는 화면, 들어오는 화면."""
    _, screens = _defs()
    kind, s = _node(node)
    if kind != "S":
        return Dataset(PART_COLUMNS, ())
    catalog = _catalog(conn)
    rows = []
    for c in s.conditions:
        if c.type != "account":
            rows.append(("조회조건", _label(c, catalog), "꼭 넣어요" if c.required else "", None))
    for g in s.grids:
        rows.append(("목록", g.title, g.tx, None))
        for b in g.actions:
            rows.append(("처리 버튼", f"{g.title} › {b.label}", b.tx, None))
    for sid in sorted(screens):
        if d.parent_id(sid) == s.id:
            rows.append(("딸린 화면", screens[sid].title, "이 화면에서 들어가요", sid))
    for t, how in _goes_to(s, catalog):
        rows.append(("가는 화면", screens[t].title if t in screens else t, how, t))
    for other in sorted(screens.values(), key=lambda x: x.id):
        for t, how in _goes_to(other, catalog):
            if t == s.id:
                rows.append(("들어오는 화면", other.title, how, other.id))
    return Dataset(PART_COLUMNS, tuple(rows))
