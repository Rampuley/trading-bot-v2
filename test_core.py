"""Tes inti (jalankan: python -m unittest -v)."""
import unittest

import numpy as np
import pandas as pd

import backtest
import mtf_screener as mtf
from risk import RiskGuard, calc_roe_pct, choose_leverage_and_size, position_size, update_chandelier_trail
from strategies import STRATEGIES, add_htf

CFG = {
    "symbols": {"TEST": {"qty_step": 0.001, "min_qty": 0.001, "min_notional": 5, "tick_size": 0.01}},
    "risk": {"risk_per_trade_pct": 1.0, "max_leverage": 5, "max_open_positions": 2,
             "daily_loss_limit_r": 3, "max_consecutive_losses": 3},
    "exits": {"take_profit_r": 2.0, "partial_at_r": 1.0, "partial_fraction": 0.5,
              "breakeven_after_partial": True},
    "costs": {"taker_fee_pct": 0.0, "slippage_pct": 0.0, "funding_pct_per_8h": 0.0},
}


def make_pos(entry=100.0, stop=90.0, target=120.0, qty=1.0):
    return {"symbol": "TEST", "side": 1, "entry": entry, "stop": stop, "initial_stop": stop,
            "target": target, "partial_price": entry + (entry - stop), "partial_done": False,
            "qty": qty, "initial_qty": qty, "risk_amount": qty * (entry - stop),
            "open_time": pd.Timestamp("2025-01-01", tz="UTC"), "realized": 0.0}


def random_candles(n=1600, freq="4h", seed=1):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.008, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.008, n))
    idx = pd.date_range("2025-01-01", periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": rng.uniform(100, 300, n)}, index=idx)


class TestRisk(unittest.TestCase):
    def test_size_from_stop_distance(self):
        # equity 1000, risiko 1% = 10 USDT, jarak stop 2 -> 5 unit
        self.assertAlmostEqual(position_size(1000, 100, 98, 1.0, 5, 0.001, 0.001, 5), 5.0)

    def test_leverage_cap(self):
        # stop sangat dekat -> dibatasi notional 5x equity = 5000 / 100 = 50 unit
        self.assertAlmostEqual(position_size(1000, 100, 99.99, 1.0, 5, 0.001, 0.001, 5), 50.0)

    def test_below_minimum_skipped(self):
        self.assertEqual(position_size(10, 100, 90, 1.0, 5, 0.001, 0.001, 100), 0.0)

    def test_guard_pauses_after_losses(self):
        g = RiskGuard(daily_loss_limit_r=3, max_consecutive_losses=3)
        for _ in range(3):
            g.on_trade_closed(-1.0, "2025-01-01")
        self.assertFalse(g.can_open("2025-01-01"))
        self.assertTrue(g.can_open("2025-01-02"))  # hari baru -> boleh lagi

    def test_chandelier_trail_ratchets_up_only(self):
        pos = make_pos(entry=100.0, stop=90.0, target=160.0)
        exits = {"trail_atr_mult": 3.0, "trail_after_r": 1.5}
        # Belum mencapai +1.5R (115) -> belum bergeser
        self.assertIsNone(update_chandelier_trail(pos, high=112.0, low=98.0, bar_atr=5.0, exits=exits))
        # Mencapai 120 (+2R) -> peak=120, new SL = 120 - 15 = 105
        new_sl = update_chandelier_trail(pos, high=120.0, low=110.0, bar_atr=5.0, exits=exits)
        self.assertAlmostEqual(new_sl, 105.0)
        # Harga turun ke 114 -> SL tidak boleh turun dari 105
        self.assertIsNone(update_chandelier_trail(pos, high=114.0, low=108.0, bar_atr=5.0, exits=exits))
        self.assertAlmostEqual(pos["stop"], 105.0)

    def test_auto_leverage_and_5usd_margin_cap(self):
        spec = {"qty_step": 0.01, "min_qty": 0.01, "min_notional": 5.0, "tick_size": 0.01}
        risk_cfg = {
            "max_margin_usdt": 5.0, "risk_per_trade_pct": 1.0,
            "min_leverage": 10, "max_leverage": 35, "max_stop_roe_pct": 55.0,
            "target_rr_for_leverage": 2.0,
        }
        roe_cfg = {"target_roe_low_pct": 25.0, "target_roe_high_pct": 35.0, "target_roe_pct": 30.0}
        plan = choose_leverage_and_size(100.0, entry=50.0, stop=49.6, spec=spec,
                                        risk_cfg=risk_cfg, roe_cfg=roe_cfg, score=85.0)
        self.assertIsNotNone(plan)
        self.assertLessEqual(plan["margin_used"], 5.0)
        self.assertLessEqual(plan["leverage"], 35)
        self.assertGreaterEqual(plan["leverage"], 10)
        self.assertEqual(plan["target_roe_pct"], 35.0)
        self.assertLessEqual(plan["stop_roe_pct"], 55.0)

    def test_roe_calculation(self):
        # Entry 100 -> 101 (+1%) pada leverage 30x = +30% ROE
        self.assertAlmostEqual(calc_roe_pct(100.0, 101.0, 1.0, 1, 30), 30.0)


class TestMtfScreener(unittest.TestCase):
    def test_mtf_screen_and_no_lookahead_5m(self):
        df5 = random_candles(n=1200, freq="5min", seed=7)
        cut = df5.index[900]
        s_full = mtf.prepare_mtf_5m_table(df5).loc[:cut]
        s_part = mtf.prepare_mtf_5m_table(df5.loc[:cut])
        self.assertTrue((s_full["signal"].values == s_part["signal"].values).all())
        res = mtf.screen_symbol_mtf(df5.loc[:cut])
        self.assertEqual(set(res["timeframes"].keys()), {"30m", "45m", "1h", "4h"})


class TestBacktestFills(unittest.TestCase):
    def test_stop_first_when_both_touched(self):
        pos = make_pos()
        row = {"open": 100, "high": 125, "low": 85, "close": 110}
        delta, reason = backtest.manage_bar(pos, row, CFG)
        self.assertEqual(reason, "stop")
        self.assertAlmostEqual(delta, -10.0)

    def test_partial_then_target(self):
        pos = make_pos()
        row = {"open": 100, "high": 121, "low": 99, "close": 120}
        delta, reason = backtest.manage_bar(pos, row, CFG)
        self.assertEqual(reason, "target")
        self.assertAlmostEqual(delta, 0.5 * 10 + 0.5 * 20)

    def test_partial_then_breakeven(self):
        pos = make_pos()
        backtest.manage_bar(pos, {"open": 100, "high": 111, "low": 101, "close": 109}, CFG)
        self.assertTrue(pos["partial_done"])
        self.assertEqual(pos["stop"], 100)
        delta, reason = backtest.manage_bar(pos, {"open": 105, "high": 106, "low": 99, "close": 100}, CFG)
        self.assertEqual(reason, "breakeven")
        self.assertAlmostEqual(delta, 0.0)


class TestNoLookahead(unittest.TestCase):
    def test_htf_uses_only_finished_candles(self):
        df = random_candles()
        full = add_htf(df, "1D")
        cut = df.index[1350]
        partial = add_htf(df[df.index <= cut], "1D")
        cols = ["htf_close", "htf_ema50", "htf_ema200"]
        a = full.loc[cut, cols].astype(float)
        b = partial.loc[cut, cols].astype(float)
        self.assertFalse(a.isna().any())
        self.assertTrue(np.allclose(a.values, b.values))

    def test_signals_do_not_change_with_future_data(self):
        df = random_candles()
        cut = df.index[1400]
        for name, fn in STRATEGIES.items():
            full = fn(df, "1D").loc[:cut]
            partial = fn(df[df.index <= cut], "1D")
            self.assertTrue((full["signal"].values == partial["signal"].values).all(), name)


if __name__ == "__main__":
    unittest.main()
