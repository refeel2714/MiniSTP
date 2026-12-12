import datetime as dt
import os

import pytest

from ministp.calendar import BusinessCalendar
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Ledger

# 무작위(속성 기반) 시험의 씨앗. 시험 파일이 읽히기 전에 정해야 각 시험의 settings가 물려받아요.
# - 평소·PR(CI): 늘 같은 흐름(derandomize). 코드를 고친 사람과 상관없는 우연한 실패가 PR을 막지 않고, 실패가 그대로 재현돼요.
# - 깊게 돌릴 때(야간 `.github/workflows/properties.yml`, MINISTP_PROPERTY_RANDOM=1): 돌릴 때마다 새 흐름.
#   실패하면 재현용 `@reproduce_failure(...)` 한 줄이 함께 찍혀요.
try:
    from hypothesis import settings as _settings
except ImportError:      # hypothesis 없이도 나머지 시험은 돌아요
    pass
else:
    _settings.register_profile("fixed", derandomize=True, print_blob=True)
    _settings.register_profile("random", derandomize=False, print_blob=True)
    _settings.load_profile("random" if os.environ.get("MINISTP_PROPERTY_RANDOM") == "1" else "fixed")


def d(s: str) -> dt.date:
    """'11-02' -> 2026-11-02"""
    return dt.date.fromisoformat(f"2026-{s}")


@pytest.fixture
def calendar() -> BusinessCalendar:
    # 2026-11 has no exchange holidays; weekends only (spec 04 전제).
    return BusinessCalendar(loaded_years={2026}, holidays=set())


@pytest.fixture
def instruments() -> dict[str, Instrument]:
    return {
        "A": Instrument("A", "가상종목A", Market.KOSPI, AssetType.STOCK),
        "B": Instrument("B", "가상종목B", Market.KOSPI, AssetType.STOCK),
        "E": Instrument("E", "가상ETF", Market.KOSPI, AssetType.ETF),
    }


@pytest.fixture
def ledger(calendar, instruments) -> Ledger:
    return Ledger(calendar=calendar, fees=FeeSchedule.spec_v1(), instruments=instruments)
