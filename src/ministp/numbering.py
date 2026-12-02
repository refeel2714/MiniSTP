"""화면에 보이는 날마다 매기는 번호 (12/1 사용자 규칙, 12/2 채번 규칙 정리).

날짜는 번호에 넣지 않고 따로 칸으로 보여요. 번호는 업무별 알파벳 한 글자 + 그날 순번 4자리,
그 안의 순번은 하이픈 뒤 2자리예요. 순번은 **주문일 하나에 한 줄**로 세요(계좌와 무관). 그래서 여러 계좌를
함께 봐도 같은 날 번호가 겹치지 않아요.

- 주문지 번호 `R0001-01`: 결재 요청(= 주문지, 단건·바스켓 모두 요청 한 번이 하나)의 주문일 안 순번(request_no)과
  줄 번호(line_no). 결재 요청 때 DB 잠금을 걸고 그날 최댓값 + 1.
- 주문 ID `S0001`: 이 시스템이 증권사로 보낸 주문. 키는 `S20261120-0001`(계좌 접두어 없음), 보낼 때 그날 모든 계좌의
  최댓값 + 1. 주문지 줄 하나가 주문 하나가 돼요.
- 체결번호 `E0001-01`: 체결이 나온 주문의 순번을 따라가요(S0003의 두 번째 체결 = `E0003-02`). 하이픈 뒤는 그 주문의
  몇 번째 체결인지(원장 체결 ID의 끝 순번). 체결되지 않은 주문의 번호는 비어요. 이 시스템이 보낸 주문을 찾지 못한
  체결(주문 기록 전 데이터 등)은 `X0001-01`로, 그날 처음 체결된 순서대로 따로 세요.
  원장의 체결 ID(`YYYYMMDD-증권사주문번호-순번`)는 증권사 주문번호와 맞추는 키라 그대로 두고, 이 번호는 거기서 다시
  계산해요. 원장은 추가만 되므로 한 번 보인 번호는 바뀌지 않아요.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Iterable

_EXEC_ID = re.compile(r"^\d{8}-(?P<order>.+)-(?P<seq>\d+)$")


def exec_parts(exec_id: str) -> tuple[str, int]:
    """(증권사 주문번호, 그 주문 안의 체결 순번). 모양이 다르면 체결 ID 자체를 주문 하나로 봐요."""
    m = _EXEC_ID.match(exec_id)
    return (m["order"], int(m["seq"])) if m else (exec_id, 1)


def exec_numbers(fills: Iterable[tuple[dt.date, str]],
                 order_seqs: dict[tuple[dt.date, str], int] | None = None) -> dict[str, str]:
    """원장 순서대로 (체결일, 체결 ID)를 받아 체결 ID → `E0003-02`. 같은 체결이 여러 번 와도 돼요(장부별 몫).
    `order_seqs`는 (주문일, 증권사 주문번호) → 그 주문의 주문 ID 순번이에요. 거기 없는 주문은 `X` + 그날 첫 체결 순서."""
    order_seqs = order_seqs or {}
    other: dict[tuple[dt.date, str], int] = {}
    out: dict[str, str] = {}
    for day, exec_id in fills:
        if exec_id in out:
            continue
        order, seq = exec_parts(exec_id)
        mine = order_seqs.get((day, order))
        if mine is not None:
            out[exec_id] = f"E{mine:04d}-{seq:02d}"
        else:
            n = other.setdefault((day, order), sum(1 for d, _ in other if d == day) + 1)
            out[exec_id] = f"X{n:04d}-{seq:02d}"
    return out


_CLIENT_ID = re.compile(r"^(?:[A-Z0-9]+-)?(?P<kind>[A-Z])(?P<day>\d{8})-(?P<seq>\d+)$")   # 예전 다른 계좌 키 A0002-S… 도


def order_seq(client_id: str | None) -> int | None:
    """주문 ID 키 `S20261120-0003` → 3."""
    m = _CLIENT_ID.match(client_id or "")
    return int(m["seq"]) if m else None


def order_number(client_id: str | None) -> str | None:
    """주문 ID 키 `S20261120-0003` → 화면 번호 `S0003`. 모양이 다르면 그대로."""
    m = _CLIENT_ID.match(client_id or "")
    return f"{m['kind']}{int(m['seq']):04d}" if m else client_id


def request_number(request_no: int | None, line_no: int | None = None) -> str | None:
    """결재 요청 번호 `R0001`, 줄까지면 `R0001-01`."""
    if request_no is None:
        return None
    return f"R{request_no:04d}" + (f"-{line_no:02d}" if line_no is not None else "")


_REQUEST_LINE = re.compile(r"^(?P<day>\d{8})-(?P<rno>\d+):(?P<lno>\d+)$")


def request_line_label(key: str | None) -> tuple[dt.date | None, str | None]:
    """요청 줄 키 `20261120-1:1` → (주문일, `R0001-01`)."""
    m = _REQUEST_LINE.match(key or "")
    if not m:
        return None, key
    return dt.datetime.strptime(m["day"], "%Y%m%d").date(), request_number(int(m["rno"]), int(m["lno"]))
