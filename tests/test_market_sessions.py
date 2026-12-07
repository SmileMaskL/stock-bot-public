from copy import deepcopy
from datetime import date, datetime, time
from unittest.mock import MagicMock

import pytest

from ai_advisor import build_user_prompt
from config import DEFAULTS, ConfigError, validate_config
from market_sessions import ET, KST, research_context, us_reference_session
from risk_manager import RiskManager, _kr_holidays


@pytest.mark.parametrize("stamp,expected,day", [
    ("2026-12-07T10:59:00", "closed", "2026-12-06"),
    ("2026-12-07T11:00:00", "overnight", "2026-12-07"),
    ("2026-12-07T18:00:00", "pre_market", "2026-12-07"),
    ("2026-12-07T23:30:00", "regular", "2026-12-07"),
    ("2026-12-08T06:00:00", "after_market", "2026-12-07"),
    ("2026-12-08T10:00:00", "maintenance", "2026-12-07"),
    ("2026-12-08T11:00:00", "overnight", "2026-12-08"),
    ("2026-12-12T11:00:00", "closed", "2026-12-12"),
    ("2027-07-06T10:00:00", "overnight", "2027-07-06"),
    ("2027-07-06T09:00:00", "maintenance", "2027-07-05"),
    ("2026-12-04T11:00:00", "closed", "2026-12-04"),
])
def test_us_session_boundaries(stamp, expected, day):
    assert us_reference_session(datetime.fromisoformat(stamp).replace(tzinfo=KST)) == (expected, date.fromisoformat(day))


def test_timezone_required():
    with pytest.raises(ValueError):
        us_reference_session(datetime(2026, 12, 7))


def test_research_prompt_converts_timezone_and_labels_limitations():
    now = datetime(2026, 12, 6, 21, tzinfo=ET)
    prompt = build_user_prompt(now, ["005930"], [], 3)
    assert "2026년 12월 07일" in prompt
    assert "overnight" in prompt
    assert "실시간 개장 판정이 아니다" in prompt
    assert "출처 URL" in prompt


@pytest.mark.parametrize("key,value", [("open_time", "08:00"), ("close_time", "20:00")])
def test_reject_unsupported_order_hours(key, value):
    raw = deepcopy(DEFAULTS)
    raw["market"][key] = value
    with pytest.raises(ConfigError):
        validate_config(raw)


def test_runtime_guard_even_without_config_validation():
    risk = RiskManager({}, {"open_time": "08:00", "close_time": "20:00"}, MagicMock())
    assert not risk.is_market_open(datetime(2026, 12, 7, 8, 30, tzinfo=KST))
    assert risk.is_market_open(datetime(2026, 12, 7, 9, 30, tzinfo=KST))
    assert not risk.is_market_open(datetime(2026, 12, 7, 17, tzinfo=KST))


def test_year_end_weekend():
    assert date(2023, 12, 29) in _kr_holidays(2023)
    assert date(2023, 12, 28) not in _kr_holidays(2023)
    assert date(2026, 12, 31) in _kr_holidays(2026)
