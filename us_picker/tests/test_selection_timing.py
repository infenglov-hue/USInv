"""Regression tests for historical selection and held-position state."""
from datetime import date, timedelta
from math import isnan

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from us_picker.backtest import engine as bt
from us_picker.db.schema import Base, Company, DailyPrice, PortfolioSelection
from us_picker.portfolio.selector import PortfolioSelector, _aligned_correlation


@pytest.fixture
def session():
    db = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(db)
    with Session(db) as session:
        yield session
    db.dispose()


def test_matching_intervals_not_offsets():
    left = {(i, i + 1): (-1) ** i for i in range(32)}
    right = {(i, i + 1): (-1) ** i for i in range(1, 33)}
    right[(1, 3)] = -500
    assert _aligned_correlation(left, right) == pytest.approx(1)
    assert isnan(_aligned_correlation(left, {(i, i + 2): i for i in range(32)}))


def test_only_known_stops_and_all_incumbents(session):
    day = date(2026, 3, 16)
    for i, offset in enumerate([-29, -28, 0, 1, None, None], start=1):
        session.add(Company(id=i, ticker=f"T{i}", name=f"T{i}"))
        session.add(PortfolioSelection(
            company_id=i, selection_date=day - timedelta(days=40 + i),
            portfolio="ALPHA", entry_price=100,
            exit_date=None if offset is None else day + timedelta(days=offset),
            exit_reason=None if offset is None else "STOP_LOSS",
        ))
    session.flush()
    selector = PortfolioSelector(scoring_date=day)
    assert selector._load_cooldown_tickers(session) == {"T2", "T3"}
    assert set(selector._load_current_holdings("ALPHA", session)) == {4, 5, 6}


def test_zero_is_not_neutral(monkeypatch, session):
    selector = PortfolioSelector()
    monkeypatch.setattr(selector, "_relative_strength_score", lambda *args: 50)
    rows = selector._apply_index_aware_scores([
        {"score": 80, "ticker": "A", "technical_score": value} for value in (0, None, 50)
    ], session)
    assert rows[0]["score"] < rows[1]["score"] == rows[2]["score"]


def test_four_week_cooldown_starts_on_exit_and_removes_unfilled(session, monkeypatch, tmp_path):
    day = date(2026, 3, 16)
    calls = []

    def select(self, portfolio, session, current_holdings=None, exclude_tickers=None):
        calls.append((set(current_holdings or ()), set(exclude_tickers)))
        if len(calls) > 1:
            return []
        return [{"company_id": i, "ticker": ticker, "score": 90}
                for i, ticker in enumerate(("STOP", "NOFILL", "KEEP", "TARGET"), 1)]

    engine = bt.BacktestEngine(session)
    monkeypatch.setattr(bt, "_ensure_scores_for_date", lambda *a, **kw: True)
    monkeypatch.setattr(PortfolioSelector, "select", select)
    monkeypatch.setattr(engine, "_get_cash_pct", lambda *a, **kw: 0)
    monkeypatch.setattr(engine, "_get_entry_price",
                        lambda ticker, *a: (0 if ticker == "NOFILL" else 100, day))
    monkeypatch.setattr(engine, "_get_weekly_exit", lambda ticker, *a, **kw: {
        "STOP": (90, True, "STOP_LOSS", day + timedelta(days=24)),
        "TARGET": (110, True, "TAKE_PROFIT", day + timedelta(days=20)),
        "KEEP": (100, False, None, None),
    }[ticker])
    engine.run_1y_backtest(
        start_date=day, end_date=day + timedelta(weeks=12), rebalance_every_n_weeks=4,
        export_dir=tmp_path, export_csv=False, persist_model_performance=False,
    )
    assert calls == [(set(), set()), ({3}, {"STOP"}), (set(), set())]

def test_split_is_not_volatility_and_future_action_is_ignored(session):
    from us_picker.db.schema import CorporateAction

    day = date(2026, 3, 16)
    session.add(Company(id=1, ticker="A", name="A"))
    for i in range(25):
        factor = 2 if i > 4 else 1
        session.add(DailyPrice(company_id=1, date=day - timedelta(days=i),
                               high=51 * factor, low=49 * factor, close=50 * factor))
    for offset in (-4, 1):
        session.add(CorporateAction(company_id=1, action_type="SPLIT", adjustment_factor=2,
                                    action_date=day + timedelta(days=offset)))
    session.flush()
    from us_picker.scoring.factors.technical import TechnicalScorer

    selector = PortfolioSelector(day)
    assert selector._atr_value(1, session) == pytest.approx(2)
    assert TechnicalScorer().calculate_atr(1, session, scoring_date=day) == pytest.approx(2)
    bar = session.query(DailyPrice).filter_by(date=day).one()
    bar.adjusted_close = 6.25
    session.flush()
    pick = selector._build_pick({"company_id": 1, "ticker": "A", "score": 90}, 1, session)
    assert pick["stop_loss"] * 8 == pytest.approx(selector._compute_atr_stop(1, 50, session), abs=0.04)


def test_reference_uses_latest_bar_and_preserves_sector(session):
    day = date(2026, 3, 16)
    session.add_all([
        Company(id=1, ticker="A", name="A"),
        DailyPrice(company_id=1, date=day - timedelta(days=3), close=90, adjusted_close=80),
        DailyPrice(company_id=1, date=day, close=100),
        DailyPrice(company_id=1, date=day + timedelta(days=1), close=70, adjusted_close=70),
    ])
    session.flush()
    pick = PortfolioSelector(day)._build_pick(
        {"company_id": 1, "ticker": "A", "score": 90, "sector_custom": "energy"}, 1, session
    )
    assert pick["entry_price"] == 100
    assert pick["sector_key"] == "energy"
