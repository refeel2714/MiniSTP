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
    assert set(asset_catalog.in_use()) == {AssetType.STOCK, AssetType.ETF, AssetType.ETN, AssetType.BOND,
                                             AssetType.RP, AssetType.NOTE, AssetType.MMF, AssetType.BILL}
    assert asset_catalog.group_of("MMF").name == "단기금융" and asset_catalog.info("GOLD").account_type == "GOLD"


def test_an_unused_asset_type_cannot_become_an_instrument(conn):  # noqa: F811
    with pytest.raises(psycopg.errors.RaiseException, match="사용 전인 상품 유형"):
        conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q500001', 'ELW', 'KOSPI', 'ELW')")
    conn.execute("update asset_types set in_use = true where asset_type = 'ELW'")      # 구현한 유형은 받아요
    conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q500001', 'ELW', 'KOSPI', 'ELW')")


def test_asset_types_command_lists_groups(conn, capsys):  # noqa: F811
    assert cli.run(["asset", "types"], environ={"MINISTP_DATABASE_URL": URL},
                   now=lambda: dt.datetime(2026, 12, 17, 10, 0)) == 0
    out = capsys.readouterr().out
    assert "8 단기금융" in out and "발행어음" in out and "거래 등록" in out and "사용 8개 / 전체 15개" in out


def test_etn_trades_like_an_etf_and_reits_are_stocks():
    """R-163: ETN은 1주 단위·T+2·거래세 없음·ETF 호가단위, 리츠·인프라·투자회사는 주식(STOCK)으로 마스터에서 받아요."""
    from decimal import Decimal

    from ministp import asset_rules, master, ticks
    from ministp.fees import FeeSchedule
    from ministp.instruments import Instrument, Market
    rule = asset_rules.rule_for(AssetType.ETN, dt.date(2026, 12, 17))
    assert (rule.qty_unit, rule.price_base, rule.settle_days) == (1, 1, 2)
    etn = Instrument("580001", "어느 ETN", Market.KOSPI, AssetType.ETN)
    assert FeeSchedule.spec_v1().costs(etn, True, 1_000_000).taxes == 0
    assert ticks.tick_size(Decimal(12_345), AssetType.ETN) == ticks.tick_size(Decimal(12_345), AssetType.ETF) == 5
    assert master.GROUP_ASSET["EN"] is AssetType.ETN
    assert all(master.GROUP_ASSET[g] is AssetType.STOCK for g in ("ST", "RT", "MF", "SC", "IF"))
    assert "EW" not in master.GROUP_ASSET


def test_unset_reit_is_alternative_not_domestic_equity(conn):  # noqa: F811
    """R-163: 자산군을 정하지 않은 리츠(증권그룹 RT)는 국내주식이 아니라 대체·리츠로 자동 분류해요."""
    from ministp import asset_allocation as aa
    load = conn.execute("insert into master_loads (base_date, fetched_at, kospi_sha256, kosdaq_sha256, rows_total,"
                        " rows_new, rows_changed, rows_delisted) values ('2026-12-16', now(), %s, %s, 2, 2, 0, 0)"
                        " returning load_id", ("a" * 64, "b" * 64)).fetchone()[0]
    for sym, name, group in (("395400", "SK리츠", "RT"), ("005930", "삼성전자", "ST")):
        conn.execute("insert into instrument_master (symbol, valid_from, load_id, listed, isin, name, market, sec_group,"
                     " lot, par_value, listed_shares_k, preferred, spac, halted, liquidation, managed, warning)"
                     " values (%s, '2026-12-16', %s, true, %s, %s, 'KOSPI', %s, 1, 500, 1, '0', false, false, false,"
                     " false, '00')", (sym, load, f"KR7{sym}000", name, group))
    got = aa.classify(conn, [("395400", "STOCK"), ("005930", "STOCK"), ("069500", "ETF")], dt.date(2026, 12, 17))
    assert (got["395400"].class_code, got["395400"].subclass_code) == ("ALT", "ALT_REIT")
    assert (got["005930"].class_code, got["005930"].subclass_code) == ("KR_EQ", "KR_EQ_COMMON")
    assert got["069500"].class_code is None
