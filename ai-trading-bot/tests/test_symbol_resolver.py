"""
Tests for deterministic symbol resolution via TradingToolbox.resolve_symbol.
Replaces the v1 Haiku LLM resolver with zero-cost, zero-hallucination lookup
against config/nifty500.csv + approved ETFs.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from src.database.db import Database
from src.database.migrations import run_migrations
from src.mcp.trading_server import TradingToolbox

BOT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def toolbox():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db = Database(tmp.name)
    run_migrations(db)
    tb = TradingToolbox(
        config={"etfs": {"approved": ["NIFTYBEES", "GOLDBEES", "BANKBEES"]}},
        db=db,
        project_root=BOT_ROOT,
    )
    yield tb
    db.close()
    os.unlink(tmp.name)


def test_resolve_empty_query(toolbox):
    res = toolbox.resolve_symbol("")
    assert res["matches"] == []


def test_resolve_exact_ticker(toolbox):
    res = toolbox.resolve_symbol("RELIANCE")
    assert res["exact"] == "RELIANCE"
    assert res["matches"][0]["symbol"] == "RELIANCE"


def test_resolve_long_form_company_names(toolbox):
    # Real Experiment 1 hallucinations that used to require Haiku
    assert toolbox.resolve_symbol("Adani Total Gas")["exact"] == "ATGL"
    assert toolbox.resolve_symbol("Jio Financial Services")["exact"] == "JIOFIN"
    assert toolbox.resolve_symbol("Vedanta")["exact"] == "VEDL"


def test_resolve_approved_etf(toolbox):
    res = toolbox.resolve_symbol("GOLDBEES")
    assert res["exact"] == "GOLDBEES"


def test_resolve_unknown_company_returns_no_exact(toolbox):
    res = toolbox.resolve_symbol("ZZZNONEXISTENTCORP999")
    assert res["exact"] is None
