"""두 DB의 내용이 같은지 견주기 (수동 실행): 같은 씨앗으로 옛 코드와 새 코드가 만든 대량 샘플이 같은 결과인지 볼 때 써요.

    python scripts/perf/compare_dbs.py ministp_sample_bulk_old ministp_sample_bulk_new

테이블마다 행 전체를 글자로 바꿔 정렬한 뒤 해시를 견줘요. 실행할 때마다 달라지는 값은 빼요: 기록 시각(timestamptz
컬럼)과, 시각이 들어가는 감사 로그의 해시 사슬 컬럼. 다른 테이블이 있으면 이름과 행 수를 보여 주고 1로 끝나요.
"""
import os
import sys

import psycopg

ADMIN = os.environ.get("MINISTP_ADMIN_URL", "postgresql://postgres:postgres@localhost:5432/postgres")
SKIP_COLUMNS = {("audit_log", "prev_hash"), ("audit_log", "row_hash"), ("audit_log", "hash")}


def digest(dbname: str) -> dict[str, tuple[int, str]]:
    out = {}
    with psycopg.connect(psycopg.conninfo.make_conninfo(ADMIN, dbname=dbname), autocommit=True) as conn:
        tables = [t for (t,) in conn.execute(
            "select table_name from information_schema.tables where table_schema = 'public'"
            " and table_type = 'BASE TABLE' order by 1")]
        for t in tables:
            cols = [c for c, typ in conn.execute(
                "select column_name, data_type from information_schema.columns where table_schema = 'public'"
                " and table_name = %s order by ordinal_position", (t,))
                if typ != "timestamp with time zone" and (t, c) not in SKIP_COLUMNS]
            if not cols:
                continue
            row = "row(" + ", ".join(f'"{c}"' for c in cols) + ")::text"
            out[t] = conn.execute(f'select count(*), coalesce(md5(string_agg({row}, \'\n\' order by {row})), \'\') '
                                  f'from "{t}"').fetchone()
    return out


def main() -> int:
    a, b = (digest(n) for n in sys.argv[1:3])
    bad = [t for t in sorted(set(a) | set(b)) if a.get(t) != b.get(t)]
    for t in bad:
        print(f"다름: {t}  {sys.argv[1]} {a.get(t, ('없음',))[0]}행 / {sys.argv[2]} {b.get(t, ('없음',))[0]}행")
    rows = sum(n for n, _ in a.values())
    print(f"테이블 {len(a)}개, {rows:,}행: " + ("모두 같아요" if not bad else f"{len(bad)}개가 달라요"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
