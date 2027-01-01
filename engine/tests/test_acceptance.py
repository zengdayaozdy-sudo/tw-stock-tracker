"""免費來源與追蹤範圍的驗收測試。"""

from engine.cli import runtime_config
from engine.config import load_settings


def test_free_settings_require_no_market_data_token():
    settings = load_settings("free")
    assert set(settings.sources) >= {"twse", "tpex", "taifex", "mops", "markets", "archive", "tdcc"}
    assert not any("budget" in k for k in runtime_config(settings))
    assert not any("token" in s for s in settings.sources["markets"].values())


def test_plan_switch_unlocks_without_code_change():
    free, sponsor = load_settings("free"), load_settings("sponsor")
    for feature in ("full_market_scan", "market_percentile", "top_percent_list", "market_wide_groups", "full_backtest"):
        assert not free.enabled(feature) and sponsor.enabled(feature)
    assert free.locked_features() and len(sponsor.locked_features()) < len(free.locked_features())
