"""12/4 사용자: 샘플 DB에서도 상장 종목 전체. 이 PC에 받아 둔 KIS 마스터가 있으면 sample-db가 그 종목을 다 넣어요."""
import datetime as dt

import pytest

from db.test_ops import URL, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import master_db
from ministp.instruments import Market
from unit.test_master import KOSDAQ, KOSPI, downloads, line

pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

HYNIX = line(Market.KOSPI, "000660", "SK하이닉스", base_price=180_000)
FETCHED = dt.date(2026, 12, 4)


def env(tmp_path):
    return {"MINISTP_DATABASE_URL": URL, "MINISTP_SAMPLE_DATABASE_URL": URL, "MINISTP_MASTER_DIR": str(tmp_path)}


def sample(conn, tmp_path, capsys):  # noqa: F811
    assert cli.run(["sample-db", "--days", "3", "--accounts", "1"], environ=env(tmp_path)) == 0
    said = capsys.readouterr().out
    day = conn.execute("select max(base_date) from master_loads").fetchone()[0]
    return said, master_db.listing(conn, day).rows


def test_the_sample_takes_every_listed_symbol_fetched_on_this_pc(conn, tmp_path, capsys):  # noqa: F811
    _, before = sample(conn, tmp_path, capsys)
    assert "000660" not in before and "900010" in before
    now = lambda: dt.datetime.combine(FETCHED, dt.time(8, 30))  # noqa: E731
    assert cli.run(["master", "fetch"], environ=env(tmp_path), now=now,
                   master_download=downloads([*KOSPI, HYNIX], KOSDAQ)) == 0
    said, rows = sample(conn, tmp_path, capsys)
    assert f"{FETCHED}의 상장 종목" in said
    assert rows["000660"].name == "SK하이닉스" and "900010" in rows        # 받은 종목과 샘플 종목이 같이 있어요
    assert rows["069500"].name == "KODEX 200"                              # 겹치면 샘플 이름 그대로


def test_without_a_fetched_master_the_sample_says_how_to_get_one(conn, tmp_path, capsys):  # noqa: F811
    said, _ = sample(conn, tmp_path, capsys)
    assert "받아 둔 파일이 없어 샘플 종목만" in said and "master fetch" in said
