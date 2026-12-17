"""상품 유형과 묶음 (R-162, ERD v2.54): 코드의 원본과 DB 표가 같고, 사용 전 유형은 종목으로 등록할 수 없어요."""
import datetime as dt

import psycopg
import pytest

from db.test_ops import URL, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import asset_catalog, codes
from ministp.instruments import AssetType


def test_tables_hold_the_catalog(conn):  # noqa: F811
    groups = conn.execute("select group_no, name, description from asset_groups order by group_no").fetchall()
    assert [tuple(r) for r in groups] == asset_catalog.group_rows()
    types = conn.execute("select asset_type, group_no, name, order_route, account_type, in_use, description, master_groups"
                         " from asset_types").fetchall()
    assert sorted(map(tuple, types)) == sorted(asset_catalog.type_rows())
    assert codes.check(conn) == []


def test_catalog_covers_every_asset_type_and_nine_groups():
    assert {t.asset_type for t in asset_catalog.TYPES} == set(AssetType)
    assert [g.group_no for g in asset_catalog.GROUPS] == list(range(1, 10))
    assert {t.group_no for t in asset_catalog.TYPES} == set(range(1, 10))
    assert set(asset_catalog.in_use()) == {AssetType.STOCK, AssetType.ETF, AssetType.BOND}
    assert asset_catalog.group_of("MMF").name == "단기금융" and asset_catalog.info("GOLD").account_type == "GOLD"


def test_an_unused_asset_type_cannot_become_an_instrument(conn):  # noqa: F811
    with pytest.raises(psycopg.errors.RaiseException, match="사용 전인 상품 유형"):
        conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q500001', 'ETN', 'KOSPI', 'ETN')")
    conn.execute("update asset_types set in_use = true where asset_type = 'ETN'")      # 구현한 유형은 받아요
    conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q500001', 'ETN', 'KOSPI', 'ETN')")


def test_asset_types_command_lists_groups(conn, capsys):  # noqa: F811
    assert cli.run(["asset", "types"], environ={"MINISTP_DATABASE_URL": URL},
                   now=lambda: dt.datetime(2026, 12, 17, 10, 0)) == 0
    out = capsys.readouterr().out
    assert "8 단기금융" in out and "발행어음" in out and "거래 등록" in out and "사용 3개 / 전체 15개" in out
