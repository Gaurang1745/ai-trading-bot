"""Regression tests for DhanDataClient construction & token refresh."""

from src.broker.dhan_client import DhanDataClient


def test_init_sets_symbol_maps_and_limiter():
    c = DhanDataClient("1000000001", "dummy-token")
    assert c._symbol_to_secid == {}
    assert c._symbol_info == {}
    assert "NSE:NIFTY 50" in c._aliases
    assert c._limiter is not None


def test_refresh_access_token_preserves_state():
    c = DhanDataClient("1000000001", "old-token")
    c._symbol_to_secid["NSE:RELIANCE"] = 2885
    c._symbol_info["NSE:RELIANCE"] = (2885, "NSE_EQ")
    old_sdk = c.dhan
    c.refresh_access_token("new-token")
    assert c.dhan is not old_sdk
    assert c._symbol_to_secid["NSE:RELIANCE"] == 2885
    assert c._symbol_info["NSE:RELIANCE"] == (2885, "NSE_EQ")
