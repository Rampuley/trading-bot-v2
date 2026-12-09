"""Mesin backtest - mensimulasikan strategi pada data historis secara realistis.

Realisme yang dijaga:
- Sinyal di close candle, entry di OPEN candle berikutnya (tanpa look-ahead).
- SL/TP dicek pakai high/low tiap candle. Kalau SL dan TP sama-sama tersentuh
  di candle yang sama, diasumsikan SL duluan (konservatif).
- Biaya: fee taker tiap sisi, slippage tiap eksekusi market, dan funding.
- Ukuran posisi & rem harian memakai risk.py yang sama dengan mode testnet.

Contoh:
    python backtest.py                       # bandingkan semua strategi
    python backtest.py --strategy momentum   # satu strategi saja
"""
import argparse
import json
import os

import pandas as pd

import data
import indicators as ind
import mtf_screener as mtf
from risk import (
    RiskGuard,
    calc_roe_pct,
    choose_leverage_and_size,
    floor_to_step,
    position_size,
    update_chandelier_trail,
)
from strategies import STRATEGIES, resolve_exits

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS_DIR = os.path.join(HERE, "results")
# Data ekstra sebelum start untuk pemanasan indikator (EMA200 di timeframe besar)
WARMUP_DAYS = {"4h": 60, "1D": 260}


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Eksekusi simulasi
# ---------------------------------------------------------------------------
def _exit_fill(pos, price, qty, cost):
    """Jual/beli balik sebagian/seluruh posisi. Return P&L bersih (sudah dipotong fee)."""
    slip = cost["slippage_pct"] / 100.0
    fill = price * (1 - slip * pos["side"])  # slippage selalu merugikan
    gross = (fill - pos["entry"]) * qty * pos["side"]
    fee = fill * qty * cost["taker_fee_pct"] / 100.0
    return gross - fee


def try_open(symbol, pending, row, time, equity, cfg):
    """Buka posisi di open candle. Return dict posisi atau None kalau batal."""
    side = pending["side"]
    cost, exits, risk_cfg = cfg["costs"], cfg["exits"], cfg["risk"]
    spec = cfg["symbols"][symbol]

    entry = row["open"] * (1 + cost["slippage_pct"] / 100.0 * side)
    stop = pending["stop"]
    distance = (entry - stop) * side
    if distance <= 0:
        return None  # harga sudah gap melewati stop

    qty = position_size(
        equity, entry, stop, risk_cfg["risk_per_trade_pct"],
        risk_cfg["max_leverage"], spec["qty_step"],
        spec["min_qty"], spec["min_notional"],
        fixed_margin_usdt=risk_cfg.get("fixed_margin_usdt"),
        min_leverage=risk_cfg.get("min_leverage", 10),
        max_stop_roe_pct=risk_cfg.get("max_stop_roe_pct", 65.0),
    )
    if qty == 0:
        return None

    target = pending["target"]
    if pd.isna(target):
        target = entry + side * exits["take_profit_r"] * distance
    if (target - entry) * side <= 0:
        return None

    partial_price = entry + side * exits["partial_at_r"] * distance
    if (partial_price - entry) * side >= (target - entry) * side:
        partial_price = None  # target lebih dekat dari level partial

    fee = entry * qty * cost["taker_fee_pct"] / 100.0
    return {
        "symbol": symbol, "side": side, "entry": entry,
        "stop": stop, "initial_stop": stop, "target": target,
        "partial_price": partial_price, "partial_done": False,
        "qty": qty, "initial_qty": qty, "risk_amount": qty * distance,
        "peak": entry, "open_time": time, "realized": -fee,
    }


def manage_bar(pos, row, cfg):
    """Proses satu candle untuk posisi terbuka.
    Return (perubahan_equity, alasan_tutup_atau_None)."""
    cost, exits = cfg["costs"], cfg["exits"]
    side = pos["side"]
    o, h, l, c = row["open"], row["high"], row["low"], row["close"]

    def reached(level):
        return h >= level if side == 1 else l <= level

    def stop_touched():
        return l <= pos["stop"] if side == 1 else h >= pos["stop"]

    # 1) Stop Loss dicek duluan (asumsi terburuk)
    if stop_touched():
        price = pos["stop"]
        gapped = o < pos["stop"] if side == 1 else o > pos["stop"]
        if gapped:
            price = o
        trailed = (pos["stop"] - pos["initial_stop"]) * side > 1e-9
        reason = "breakeven" if pos["partial_done"] else ("trail" if trailed else "stop")
        return _exit_fill(pos, price, pos["qty"], cost), reason

    delta = 0.0
    # 2) Partial take profit di 1R, lalu stop ke breakeven
    if pos["partial_price"] is not None and not pos["partial_done"] and reached(pos["partial_price"]):
        step = cfg["symbols"][pos["symbol"]]["qty_step"]
        part_qty = round(floor_to_step(pos["qty"] * exits["partial_fraction"], step), 10)
        if part_qty > 0:
            delta += _exit_fill(pos, pos["partial_price"], part_qty, cost)
            pos["qty"] = round(pos["qty"] - part_qty, 10)
        pos["partial_done"] = True
        if exits["breakeven_after_partial"]:
            pos["stop"] = pos["entry"]
        if reached(pos["target"]):
            return delta + _exit_fill(pos, pos["target"], pos["qty"], cost), "target"
        # Setelah partial, harga masih bisa balik ke breakeven di candle yang sama:
        # candle berlawanan arah -> low/high terjadi setelah partial; kalau searah -> lihat close
        against = c < o if side == 1 else c > o
        back_to_be = stop_touched() if against else ((c <= pos["stop"]) if side == 1 else (c >= pos["stop"]))
        if back_to_be:
            return delta + _exit_fill(pos, pos["stop"], pos["qty"], cost), "breakeven"
        return delta, None

    # 3) Take Profit
    if reached(pos["target"]):
        return _exit_fill(pos, pos["target"], pos["qty"], cost), "target"
    return 0.0, None


def funding_cost(pos, close_time, cost):
    hours = (close_time - pos["open_time"]).total_seconds() / 3600.0 + 1
    notional = pos["entry"] * pos["initial_qty"]
    return notional * cost["funding_pct_per_8h"] / 100.0 * hours / 8.0


# ---------------------------------------------------------------------------
# Loop utama backtest
# ---------------------------------------------------------------------------
def run_backtest(cfg, strategy_name, frames, start, end):
    """frames: dict symbol -> DataFrame (termasuk data pemanasan sebelum start)."""
    strategy = STRATEGIES[strategy_name]
    run_cfg = {**cfg, "exits": resolve_exits(cfg, strategy_name)}
    risk_cfg = run_cfg["risk"]
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)

    rows = {}
    for symbol, df in frames.items():
        bar_atr = ind.atr(df, 14).rename("bar_atr")
        prepared = pd.concat([df, strategy(df, run_cfg["htf_timeframe"]), bar_atr], axis=1)
        prepared = prepared[(prepared.index >= start_ts) & (prepared.index < end_ts)]
        rows[symbol] = prepared.to_dict("index")
    timeline = sorted(set().union(*[set(r.keys()) for r in rows.values()]))

    equity = float(cfg["backtest"]["initial_equity"])
    guard = RiskGuard(risk_cfg["daily_loss_limit_r"], risk_cfg["max_consecutive_losses"])
    positions, pending, trades, curve = {}, {}, [], []

    for t in timeline:
        day = t.strftime("%Y-%m-%d")
        for symbol in rows:
            row = rows[symbol].get(t)
            if row is None:
                continue

            # 1) Eksekusi sinyal dari candle sebelumnya di open candle ini
            if symbol in pending:
                p = pending.pop(symbol)
                if (symbol not in positions and len(positions) < risk_cfg["max_open_positions"]
                        and guard.can_open(day)):
                    pos = try_open(symbol, p, row, t, equity, run_cfg)
                    if pos:
                        equity += pos["realized"]  # fee entry
                        positions[symbol] = pos

            # 2) Kelola posisi terbuka
            if symbol in positions:
                pos = positions[symbol]
                delta, reason = manage_bar(pos, row, run_cfg)
                equity += delta
                pos["realized"] += delta
                if reason:
                    fund = funding_cost(pos, t, run_cfg["costs"])
                    equity -= fund
                    pos["realized"] -= fund
                    r_mult = pos["realized"] / pos["risk_amount"]
                    guard.on_trade_closed(r_mult, day)
                    trades.append({
                        "symbol": symbol, "side": "LONG" if pos["side"] == 1 else "SHORT",
                        "open_time": pos["open_time"], "close_time": t,
                        "entry": round(pos["entry"], 6), "stop": round(pos["initial_stop"], 6),
                        "target": round(pos["target"], 6), "qty": pos["initial_qty"],
                        "reason": reason, "pnl": round(pos["realized"], 4),
                        "r": round(r_mult, 3), "equity": round(equity, 2),
                    })
                    del positions[symbol]
                else:
                    update_chandelier_trail(pos, row["high"], row["low"], row["bar_atr"], run_cfg["exits"])

            # 3) Sinyal baru di close candle -> dieksekusi candle berikutnya
            if symbol not in positions and row["signal"] != 0:
                pending[symbol] = {"side": int(row["signal"]), "stop": row["stop"],
                                   "target": row["target"]}

        # Equity mark-to-market (termasuk posisi yang belum ditutup)
        unrealized = 0.0
        for symbol, pos in positions.items():
            close = rows[symbol][t]["close"] if t in rows[symbol] else pos["entry"]
            unrealized += (close - pos["entry"]) * pos["qty"] * pos["side"]
        curve.append((t, equity + unrealized))

    # Tutup paksa posisi yang masih terbuka di akhir periode
    for symbol, pos in positions.items():
        last_t = max(rows[symbol].keys())
        delta = _exit_fill(pos, rows[symbol][last_t]["close"], pos["qty"], cfg["costs"])
        delta -= funding_cost(pos, last_t, cfg["costs"])
        equity += delta
        pos["realized"] += delta
        trades.append({
            "symbol": symbol, "side": "LONG" if pos["side"] == 1 else "SHORT",
            "open_time": pos["open_time"], "close_time": last_t,
            "entry": round(pos["entry"], 6), "stop": round(pos["initial_stop"], 6),
            "target": round(pos["target"], 6), "qty": pos["initial_qty"],
            "reason": "end_of_test", "pnl": round(pos["realized"], 4),
            "r": round(pos["realized"] / pos["risk_amount"], 3), "equity": round(equity, 2),
        })

    trades_df = pd.DataFrame(trades)
    curve_s = pd.Series([v for _, v in curve], index=[k for k, _ in curve], name=strategy_name)
    return trades_df, curve_s


# ---------------------------------------------------------------------------
# Mesin Backtest MTF (30m/45m/1h/4h Screening -> 5m Entry -> ROE Exits)
# ---------------------------------------------------------------------------
def run_mtf_5m_backtest(cfg, frames_5m, start, end):
    scr_cfg = cfg.get("screening", {})
    risk_cfg = cfg["risk"]
    roe_cfg = cfg["roe_exits"]
    cost = cfg["costs"]
    early_roe = float(roe_cfg.get("early_invalid_roe_pct", 10.0))
    be_roe = float(roe_cfg.get("lock_breakeven_at_roe_pct", 15.0))
    max_hold_min = float(roe_cfg.get("max_hold_minutes", 180.0))
    req_4h = bool(scr_cfg.get("require_4h_alignment", True))

    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)

    rows = {}
    for sym, df in frames_5m.items():
        tbl = mtf.prepare_mtf_5m_table(
            df,
            min_screen_score=float(scr_cfg.get("min_screen_score", 52.0)),
            min_aligned_tfs=int(scr_cfg.get("min_aligned_tfs", 2)),
            require_4h=req_4h,
        )
        merged = pd.concat([df, tbl], axis=1)
        merged = merged[(merged.index >= start_ts) & (merged.index < end_ts)]
        rows[sym] = merged.to_dict("index")

    timeline = sorted(set().union(*[set(r.keys()) for r in rows.values()]))
    equity = float(cfg["backtest"]["initial_equity"])
    guard = RiskGuard(risk_cfg["daily_loss_limit_r"], risk_cfg["max_consecutive_losses"])
    positions, pending, trades, curve = {}, {}, [], []

    for idx_t, t in enumerate(timeline):
        day = t.strftime("%Y-%m-%d")

        # 1) Eksekusi kandidat terbaik dari close candle 5m sebelumnya pada OPEN candle ini
        if pending:
            ordered = sorted(pending.items(), key=lambda kv: kv[1]["score"], reverse=True)
            pending.clear()
            for sym, p in ordered:
                row = rows[sym].get(t)
                if row is None or sym in positions:
                    continue
                if len(positions) >= risk_cfg["max_open_positions"] or not guard.can_open(day):
                    break
                side = p["side"]
                entry = row["open"] * (1 + cost["slippage_pct"] / 100.0 * side)
                stop = p["stop"]
                if (entry - stop) * side <= 0:
                    continue
                plan = choose_leverage_and_size(
                    equity, entry, stop, cfg["symbols"][sym], risk_cfg, roe_cfg, score=p["score"]
                )
                if plan is None:
                    continue
                qty, lev = plan["qty"], plan["leverage"]
                target_roe = plan["target_roe_pct"]
                target = entry * (1 + side * (target_roe / 100.0) / lev)
                fee = entry * qty * cost["taker_fee_pct"] / 100.0
                equity -= fee
                positions[sym] = {
                    "symbol": sym, "side": side, "setup": p["setup"], "leverage": lev,
                    "margin_used": plan["margin_used"], "entry": entry, "stop": stop,
                    "initial_stop": stop, "target": target, "target_roe_pct": target_roe,
                    "qty": qty, "initial_qty": qty, "risk_amount": max(plan["risk_usdt"], 0.05),
                    "open_time": t, "realized": -fee, "be_locked": False,
                }

        # 2) Kelola posisi terbuka pada bar 5m ini
        for sym in list(positions.keys()):
            row = rows[sym].get(t)
            if row is None:
                continue
            pos = positions[sym]
            side = pos["side"]
            o, h, l, c = row["open"], row["high"], row["low"], row["close"]

            stop_hit = l <= pos["stop"] if side == 1 else h >= pos["stop"]
            tp_hit = h >= pos["target"] if side == 1 else l <= pos["target"]
            close_reason = None
            exit_px = None

            if stop_hit:
                gapped = o < pos["stop"] if side == 1 else o > pos["stop"]
                exit_px = o if gapped else pos["stop"]
                close_reason = "breakeven_lock" if pos["be_locked"] else "stop_loss"
            elif tp_hit:
                exit_px = pos["target"]
                close_reason = f"target_{pos['target_roe_pct']:.0f}pct_roe"
            else:
                roe_now = calc_roe_pct(pos["entry"], c, pos["qty"], side, pos["leverage"])
                held_min = (t - pos["open_time"]).total_seconds() / 60.0 + 5.0
                invalidated = bool(row["inv_long"]) if side == 1 else bool(row["inv_short"])
                if roe_now >= early_roe and invalidated:
                    exit_px = c
                    close_reason = f"invalidated_at_{roe_now:.1f}pct_roe"
                elif max_hold_min > 0 and held_min >= max_hold_min:
                    exit_px = c
                    close_reason = f"time_stop_{int(held_min)}m"
                elif roe_now >= be_roe and not pos["be_locked"]:
                    pos["stop"] = pos["entry"] * (1 + side * 0.0012)
                    pos["be_locked"] = True

            if close_reason is not None:
                delta = _exit_fill(pos, exit_px, pos["qty"], cost)
                fund = funding_cost(pos, t, cost)
                net_delta = delta - fund
                equity += net_delta
                pos["realized"] += net_delta
                r_mult = pos["realized"] / pos["risk_amount"]
                roe_realized = pos["realized"] / pos["margin_used"] * 100.0
                guard.on_trade_closed(r_mult, day)
                trades.append({
                    "symbol": sym, "side": "LONG" if side == 1 else "SHORT",
                    "setup": pos["setup"], "leverage": pos["leverage"],
                    "margin_usdt": round(pos["margin_used"], 2),
                    "open_time": pos["open_time"], "close_time": t,
                    "entry": round(pos["entry"], 6), "stop": round(pos["initial_stop"], 6),
                    "target": round(pos["target"], 6), "qty": pos["initial_qty"],
                    "reason": close_reason, "roe_pct": round(roe_realized, 2),
                    "pnl": round(pos["realized"], 4), "r": round(r_mult, 3),
                    "equity": round(equity, 2),
                })
                del positions[sym]

        # 3) Kumpulkan sinyal baru dari close candle 5m ini
        for sym in rows:
            if sym in positions:
                continue
            row = rows[sym].get(t)
            if row is not None and row["signal"] != 0 and pd.notna(row["stop"]):
                pending[sym] = {
                    "side": int(row["signal"]), "setup": row["setup"],
                    "stop": float(row["stop"]), "score": float(row["score"]),
                }

        if idx_t % 12 == 0 or idx_t == len(timeline) - 1:
            unreal = sum(
                (rows[s][t]["close"] - p["entry"]) * p["qty"] * p["side"]
                for s, p in positions.items() if t in rows[s]
            )
            curve.append((t, equity + unreal))

    return pd.DataFrame(trades), pd.Series([v for _, v in curve], index=[k for k, _ in curve], name="mtf_auto")


# ---------------------------------------------------------------------------
# Statistik
# ---------------------------------------------------------------------------
def summarize(trades, curve=None, initial=None):
    if trades is None or len(trades) == 0:
        return {"trades": 0}
    r = trades["r"]
    wins, losses = r[r > 0], r[r <= 0]
    gross_win = trades.loc[trades["pnl"] > 0, "pnl"].sum()
    gross_loss = -trades.loc[trades["pnl"] <= 0, "pnl"].sum()

    streak = longest = 0
    for value in r:
        streak = streak + 1 if value <= 0 else 0
        longest = max(longest, streak)

    stats = {
        "trades": len(trades),
        "win_rate_%": round(100 * len(wins) / len(trades), 1),
        "avg_win_R": round(wins.mean(), 2) if len(wins) else 0.0,
        "avg_loss_R": round(losses.mean(), 2) if len(losses) else 0.0,
        "expectancy_R": round(r.mean(), 3),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "max_loss_streak": longest,
    }
    if curve is not None and initial:
        peak = curve.cummax()
        stats["return_%"] = round(100 * (curve.iloc[-1] / initial - 1), 1)
        stats["max_dd_%"] = round(100 * ((peak - curve) / peak).max(), 1)
    return stats


def main():
    parser = argparse.ArgumentParser(description="Backtest strategi trading bot v2")
    parser.add_argument("--mode", choices=["mtf", "4h"], help="mtf (5m) atau 4h compounding (default ikut config.engine)")
    parser.add_argument("--strategy", choices=list(STRATEGIES), help="khusus --mode 4h: satu strategi saja")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--timeframe", choices=["1h", "4h"], help="khusus --mode 4h: timpa timeframe")
    parser.add_argument("--no-partial", action="store_true", help="khusus --mode 4h: tanpa partial TP")
    args = parser.parse_args()

    cfg = load_config()
    os.makedirs(RESULTS_DIR, exist_ok=True)
    mode = args.mode or ("mtf" if cfg.get("engine") == "mtf_5m" else "4h")

    if mode == "mtf" and not args.strategy:
        bt = cfg["backtest"]
        start = args.start or bt["start"]
        end = args.end or bt["end"]
        initial = float(bt["initial_equity"])
        warmup_start = (pd.Timestamp(start) - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
        symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        print(f"Memuat data 5m {symbols} {warmup_start}..{end} untuk MTF Screening (30m/45m/1h/4h)...")
        frames_5m = {s: data.load_klines(s, "5m", warmup_start, end) for s in symbols}
        trades, curve = run_mtf_5m_backtest(cfg, frames_5m, start, end)
        trades.to_csv(os.path.join(RESULTS_DIR, "trades_mtf_auto.csv"), index=False)
        stats = summarize(trades, curve, initial)
        print(f"\n=== HASIL BACKTEST MTF (30m/45m/1h/4h -> Entry 5m | Margin Maks $5 | Lev Maks 35x) ===")
        print(f"Periode: {start} s/d {end} | Modal Awal: ${initial:,.2f} | Akhir: ${curve.iloc[-1] if len(curve) else initial:,.2f}")
        print(pd.DataFrame([{"engine": "mtf_auto_5m", **stats}]).to_string(index=False))
        if len(trades):
            print("\nDistribusi Setup & Alasan Exit:")
            print(trades.groupby("setup")["pnl"].agg(["count", "sum"]).round(3).to_string())
            print(trades["reason"].value_counts().head(8).to_string())
        return

    if args.timeframe:
        cfg["timeframe"] = args.timeframe
        cfg["htf_timeframe"] = {"1h": "4h", "4h": "1D"}[args.timeframe]
    if args.no_partial:
        cfg["exits"]["partial_at_r"] = 999
    bt = cfg["backtest"]
    start = args.start or bt.get("legacy_4h_start", "2024-01-01")
    end = args.end or bt["end"]
    initial = float(bt["initial_equity"])
    names = [args.strategy] if args.strategy else list(STRATEGIES)
    symbols_4h = list(cfg["symbols"].keys())

    warmup = WARMUP_DAYS[cfg["htf_timeframe"]]
    warmup_start = (pd.Timestamp(start) - pd.Timedelta(days=warmup)).strftime("%Y-%m-%d")
    print(f"Memuat data {symbols_4h} {cfg['timeframe']} {warmup_start}..{end}")
    frames = {s: data.load_klines(s, cfg["timeframe"], warmup_start, end) for s in symbols_4h}

    # Batas in-sample / out-of-sample (OOS = data "belum pernah dilihat")
    s_ts, e_ts = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
    split = s_ts + (e_ts - s_ts) * bt["in_sample_fraction"]

    os.makedirs(RESULTS_DIR, exist_ok=True)
    rows, curves = [], {}
    for name in names:
        print(f"Backtest {name} ...")
        trades, curve = run_backtest(cfg, name, frames, start, end)
        curves[name] = curve
        trades.to_csv(os.path.join(RESULTS_DIR, f"trades_{name}.csv"), index=False)

        rows.append({"strategy": name, "period": "FULL", **summarize(trades, curve, initial)})
        if len(trades):
            ins = trades[trades["open_time"] < split]
            oos = trades[trades["open_time"] >= split]
            rows.append({"strategy": name, "period": "IN-SAMPLE", **summarize(ins)})
            rows.append({"strategy": name, "period": "OUT-OF-SAMPLE", **summarize(oos)})

    summary = pd.DataFrame(rows)
    summary.to_csv(os.path.join(RESULTS_DIR, "summary.csv"), index=False)
    print(f"\nPeriode {start} s/d {end} | TF {cfg['timeframe']} (filter {cfg['htf_timeframe']}) | "
          f"modal awal ${initial:,.0f} | split OOS mulai {split.date()}")
    print(summary.to_string(index=False))

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(11, 5))
        for name, curve in curves.items():
            ax.plot(curve.index, curve.values, label=name)
        ax.axvline(split, color="gray", linestyle="--", label="mulai out-of-sample")
        ax.axhline(initial, color="black", linewidth=0.6)
        ax.set_title("Equity curve per strategi")
        ax.set_ylabel("Equity (USDT)")
        ax.legend()
        fig.tight_layout()
        out = os.path.join(RESULTS_DIR, "equity_curves.png")
        fig.savefig(out, dpi=120)
        print(f"\nGrafik disimpan: {out}")
    except ImportError:
        pass


if __name__ == "__main__":
    main()
