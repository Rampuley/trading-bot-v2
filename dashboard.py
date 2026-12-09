"""Server Dashboard Dinamis untuk Trading Bot v2 (MTF Screening 30m/45m/1h/4h + Entry 5m).

Fitur utama:
- Streaming data real-time lewat Server-Sent Events (/api/stream) setiap 3 detik.
- Radar Multi-Timeframe (30m, 45m, 1h, 4h) + analisis volume & deteksi setup 5m.
- Pantauan ROE posisi terbuka (early exit 15% ROE bila setup batal, target 25-35% ROE),
  pratinjau leverage otomatis (maks 35x, margin maks $5), serta laboratorium backtest.
"""
import csv
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pandas as pd

import indicators as ind
import mtf_screener as mtf
from binance_client import BinanceFutures
from live import load_env
from risk import calc_roe_pct, choose_leverage_and_size, position_size, size_fixed_margin
from strategies import STRATEGIES, add_htf, resolve_exits

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state_live.json")
LIVE_TRADES_PATH = os.path.join(HERE, "logs", "trades_live.csv")
LIVE_LOG_PATH = os.path.join(HERE, "logs", "live.log")
RESULTS_DIR = os.path.join(HERE, "results")
WIB = timezone(timedelta(hours=7))

_file_cache = {}
_live_snapshot = {"ready": False}
_snapshot_lock = threading.Lock()


def read_cached(path, loader):
    if not os.path.exists(path):
        return None
    mtime = os.path.getmtime(path)
    cached = _file_cache.get(path)
    if cached and cached["mtime"] == mtime:
        return cached["data"]
    data = loader(path)
    _file_cache[path] = {"mtime": mtime, "data": data}
    return data


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_csv_rows(path, limit=250):
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return rows[-limit:]


def load_log_tail(path, limit=60):
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = [line.strip() for line in f if line.strip()]
    return lines[-limit:]


def _to_df(raw):
    df = pd.DataFrame([r[:6] for r in raw], columns=["time", "open", "high", "low", "close", "volume"]).astype(float)
    df.index = pd.to_datetime(df["time"].astype("int64"), unit="ms", utc=True)
    return df[["open", "high", "low", "close", "volume"]]


def compute_4h_power_radar(symbol, raw_4h, ticker_price, cfg, equity):
    """Radar untuk mode 4h_compounding (donchian_power + compounding 2% ekuitas)."""
    df_4h = _to_df(raw_4h)
    closed = df_4h.iloc[:-1]
    d = add_htf(closed, cfg.get("htf_timeframe", "1D"))
    d["atr"] = ind.atr(d, 14)
    d["adx"] = ind.adx(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)

    hi_30 = float(d["high"].iloc[-30:].max())
    lo_30 = float(d["low"].iloc[-30:].min())
    ema200 = float(d["htf_ema200"].iloc[-1]) if pd.notna(d["htf_ema200"].iloc[-1]) else None
    atr_val = float(d["atr"].iloc[-1]) if pd.notna(d["atr"].iloc[-1]) else 0.0
    adx_now = float(d["adx"].iloc[-1]) if pd.notna(d["adx"].iloc[-1]) else 0.0
    adx_prev = float(d["adx"].iloc[-3]) if len(d) >= 3 and pd.notna(d["adx"].iloc[-3]) else adx_now
    adx_rising = adx_now > adx_prev
    rsi_val = float(d["rsi"].iloc[-1]) if pd.notna(d["rsi"].iloc[-1]) else 50.0
    vol_avg = float(d["volume"].iloc[-20:].mean())
    vol_ratio = round(float(d["volume"].iloc[-1] / vol_avg), 2) if vol_avg > 0 else 1.0

    bias_side = 1 if (ema200 is None or ticker_price > ema200) else -1
    bias_label = "LONG" if bias_side == 1 else "SHORT"
    span = max(hi_30 - lo_30, 1e-9)
    channel_pos = max(0.0, min(100.0, (ticker_price - lo_30) / span * 100.0))

    trigger = hi_30 if bias_side == 1 else lo_30
    dist_pct = ((hi_30 - ticker_price) if bias_side == 1 else (ticker_price - lo_30)) / ticker_price * 100.0
    sim_stop = ticker_price - bias_side * 2.0 * atr_val

    spec = cfg["symbols"][symbol]
    risk_cfg = cfg["risk"]
    exits = resolve_exits(cfg)
    fixed_m = risk_cfg.get("fixed_margin_usdt")
    if fixed_m and fixed_m > 0:
        plan = size_fixed_margin(
            equity, ticker_price, sim_stop, fixed_m,
            min_leverage=risk_cfg.get("min_leverage", 10),
            max_leverage=risk_cfg.get("max_leverage", 20),
            max_stop_roe_pct=risk_cfg.get("max_stop_roe_pct", 65.0),
            qty_step=spec["qty_step"], min_qty=spec["min_qty"], min_notional=spec["min_notional"],
        )
        qty = plan["qty"] if plan else 0.0
        lev = plan["leverage"] if plan else int(risk_cfg.get("min_leverage", 10))
    else:
        lev = int(risk_cfg.get("max_leverage", 10))
        qty = position_size(
            equity, ticker_price, sim_stop, risk_cfg["risk_per_trade_pct"],
            lev, spec["qty_step"], spec["min_qty"], spec["min_notional"],
        )
    stop_dist = abs(ticker_price - sim_stop)
    tp1 = ticker_price + bias_side * exits["partial_at_r"] * stop_dist
    tp2 = ticker_price + bias_side * exits["take_profit_r"] * stop_dist
    margin_used = (qty * ticker_price / lev) if lev > 0 else 0.0

    recent = df_4h.iloc[-54:]
    candles = [
        {
            "t": ts.astimezone(WIB).strftime("%d %b %H:%M"),
            "o": round(float(r["open"]), 6),
            "h": round(float(r["high"]), 6),
            "l": round(float(r["low"]), 6),
            "c": round(float(r["close"]), 6),
        }
        for ts, r in recent.iterrows()
    ]
    if candles:
        candles[-1]["c"] = round(ticker_price, 6)

    change_24h = 0.0
    if len(closed) >= 6 and closed["close"].iloc[-6] > 0:
        change_24h = (ticker_price / float(closed["close"].iloc[-6]) - 1.0) * 100.0

    adx_txt = f"ADX {adx_now:.1f} {'↑ Naik' if adx_rising else '↓ Turun'}"
    ema_txt = f"EMA200 1D ${ema200:,.2f}" if ema200 and ema200 >= 10 else (f"EMA200 1D ${ema200:.4f}" if ema200 else "EMA200 —")
    ready = dist_pct <= 0 and adx_rising and vol_ratio >= 1.2

    return {
        "symbol": symbol,
        "mode": "4h_compounding",
        "price": ticker_price,
        "change_24h_pct": round(change_24h, 2),
        "donchian_high": round(hi_30, 6),
        "donchian_low": round(lo_30, 6),
        "channel_pos_pct": round(channel_pos, 1),
        "atr": round(atr_val, 6),
        "rsi": round(rsi_val, 1),
        "vol_ratio": vol_ratio,
        "bias": bias_label,
        "adx_rising": adx_rising,
        "dist_to_trigger_pct": round(dist_pct, 2),
        "trigger_price": round(trigger, 6),
        "tf_summary": f"{ema_txt} · {adx_txt}",
        "active_setup": cfg.get("strategy", "donchian_power") if ready else None,
        "preview": {
            "side": bias_label,
            "setup": cfg.get("strategy", "donchian_power"),
            "entry": round(ticker_price, 6),
            "stop": round(sim_stop, 6),
            "tp1": round(tp1, 6),
            "tp2": round(tp2, 6),
            "qty": qty,
            "leverage": lev,
            "margin_usdt": round(margin_used, 2),
            "partial_r": exits["partial_at_r"],
            "target_r": exits["take_profit_r"],
            "risk_pct": risk_cfg["risk_per_trade_pct"],
            "risk_usdt": round(qty * stop_dist, 2),
        },
        "candles": candles,
    }


def compute_symbol_radar(symbol, raw_5m, raw_4h, ticker_price, cfg, equity):
    """Hitung skor MTF (30m, 45m, 1h, 4h), kanal 5m, dan pratinjau leverage & ROE."""
    df_5m = _to_df(raw_5m)
    df_4h = _to_df(raw_4h).iloc[:-1] if raw_4h and len(raw_4h) > 55 else None
    closed_5m = df_5m.iloc[:-1]

    scr_cfg = cfg.get("screening", {})
    req_4h = bool(scr_cfg.get("require_4h_alignment", True))
    screen = mtf.screen_symbol_mtf(closed_5m, df_4h=df_4h, require_4h_alignment=req_4h)
    cand = mtf.select_best_entry_5m(
        closed_5m, screen,
        min_screen_score=float(scr_cfg.get("min_screen_score", 52.0)),
        min_aligned_tfs=int(scr_cfg.get("min_aligned_tfs", 2)),
        require_4h=req_4h,
    )

    atr_5m = float(ind.atr(closed_5m, 14).iloc[-1])
    rsi_5m = float(ind.rsi(closed_5m["close"], 14).iloc[-1])
    hi_30 = float(closed_5m["high"].iloc[-30:].max())
    lo_30 = float(closed_5m["low"].iloc[-30:].min())
    span = max(hi_30 - lo_30, 1e-9)
    channel_pos = max(0.0, min(100.0, (ticker_price - lo_30) / span * 100.0))

    sim_side = screen["bias"]
    sim_setup = cand["setup"] if cand else "menunggu trigger 5m"
    sim_stop = cand["stop"] if cand else (ticker_price - sim_side * 1.6 * atr_5m)
    sim_score = cand["combined_score"] if cand else screen["score"]

    plan = choose_leverage_and_size(
        equity, ticker_price, sim_stop,
        cfg["symbols"][symbol], cfg["risk"], cfg.get("roe_exits", {}), score=sim_score,
    )

    if plan:
        lev = plan["leverage"]
        target_roe = plan["target_roe_pct"]
        early_roe = float(cfg.get("roe_exits", {}).get("early_invalid_roe_pct", 15.0))
        tp_early = ticker_price * (1 + sim_side * (early_roe / 100.0) / lev)
        tp_main = ticker_price * (1 + sim_side * (target_roe / 100.0) / lev)
        preview = {
            "side": "LONG" if sim_side == 1 else "SHORT",
            "setup": sim_setup,
            "entry": round(ticker_price, 6),
            "stop": round(sim_stop, 6),
            "tp1": round(tp_early, 6),
            "tp2": round(tp_main, 6),
            "qty": plan["qty"],
            "leverage": lev,
            "margin_usdt": round(plan["margin_used"], 2),
            "target_roe_pct": target_roe,
            "stop_roe_pct": plan["stop_roe_pct"],
            "risk_usdt": round(plan["risk_usdt"], 2),
        }
    else:
        preview = {
            "side": "LONG" if sim_side == 1 else "SHORT",
            "setup": sim_setup,
            "entry": round(ticker_price, 6),
            "stop": round(sim_stop, 6),
            "tp1": round(ticker_price, 6),
            "tp2": round(ticker_price, 6),
            "qty": 0.0,
            "leverage": 0,
            "margin_usdt": 0.0,
            "target_roe_pct": 30.0,
            "stop_roe_pct": 0.0,
            "risk_usdt": 0.0,
        }

    tfs = screen["timeframes"]
    tf_badge_str = " · ".join(f"{k}:{v['dir'][0]}" for k, v in tfs.items())

    recent = df_5m.iloc[-60:]
    candles = [
        {
            "t": ts.astimezone(WIB).strftime("%H:%M"),
            "o": round(float(r["open"]), 6),
            "h": round(float(r["high"]), 6),
            "l": round(float(r["low"]), 6),
            "c": round(float(r["close"]), 6),
        }
        for ts, r in recent.iterrows()
    ]
    if candles:
        candles[-1]["c"] = round(ticker_price, 6)

    change_24h = 0.0
    if len(closed_5m) >= 288 and closed_5m["close"].iloc[-288] > 0:
        change_24h = (ticker_price / float(closed_5m["close"].iloc[-288]) - 1.0) * 100.0

    return {
        "symbol": symbol,
        "price": ticker_price,
        "change_24h_pct": round(change_24h, 2),
        "donchian_high": round(hi_30, 6),
        "donchian_low": round(lo_30, 6),
        "channel_pos_pct": round(channel_pos, 1),
        "atr": round(atr_5m, 6),
        "rsi": round(rsi_5m, 1),
        "vol_ratio": screen["volume"]["rvol_5m"],
        "bias": screen["bias_label"],
        "mtf_score": screen["score"],
        "aligned_tfs": screen["aligned_tfs"],
        "tf_summary": tf_badge_str,
        "active_setup": cand["setup"] if cand else None,
        "preview": preview,
        "candles": candles,
    }


def load_backtest_bundle(cfg):
    summary_rows = read_cached(os.path.join(RESULTS_DIR, "summary.csv"), lambda p: load_csv_rows(p, 50)) or []
    curves = {}
    initial_4h = float(cfg.get("backtest", {}).get("initial_equity", 50))

    for strat in STRATEGIES:
        path = os.path.join(RESULTS_DIR, f"trades_{strat}.csv")
        rows = read_cached(path, lambda p: load_csv_rows(p, 400))
        if not rows:
            continue
        pts = [{"t": "Awal", "eq": initial_4h}]
        for r in rows:
            pts.append({"t": str(r.get("close_time", ""))[:10], "eq": float(r.get("equity", initial_4h))})
        curves[strat] = pts

    active_strat = cfg.get("strategy", "donchian_power")
    strat_trades = read_cached(os.path.join(RESULTS_DIR, f"trades_{active_strat}.csv"), lambda p: load_csv_rows(p, 120))
    mtf_trades = read_cached(os.path.join(RESULTS_DIR, "trades_mtf_auto.csv"), lambda p: load_csv_rows(p, 120))
    recent_bt = strat_trades if (cfg.get("engine") != "mtf_5m" and strat_trades) else (mtf_trades or strat_trades or [])

    return {
        "initial_equity": initial_4h,
        "summary": summary_rows,
        "curves": curves,
        "recent_trades": list(reversed(recent_bt[-60:])),
    }


class TelemetryWorker:
    def __init__(self):
        load_env()
        self.klines_5m = {}
        self.klines_4h = {}
        self.last_5m_fetch = 0.0
        self.last_4h_fetch = 0.0
        self.wallet_balance = None
        self.last_balance_fetch = 0.0

    def refresh_once(self):
        cfg = read_cached(CONFIG_PATH, load_json) or {}
        base_url = cfg.get("live", {}).get("base_url", "https://testnet.binancefuture.com")
        key = (os.environ.get("BINANCE_TESTNET_API_KEY") or os.environ.get("BINANCE_API_KEY") or "").strip()
        secret = (os.environ.get("BINANCE_TESTNET_API_SECRET") or os.environ.get("BINANCE_API_SECRET") or "").strip()
        has_keys = bool(key and secret and not key.startswith("isi_"))
        client = BinanceFutures(base_url, key if has_keys else "", secret if has_keys else "")

        now = time.time()
        symbols = list(cfg.get("symbols", {}).keys())
        is_mtf = cfg.get("engine") == "mtf_5m"

        if now - self.last_4h_fetch >= (120 if is_mtf else 45) or not self.klines_4h:
            for sym in symbols:
                try:
                    self.klines_4h[sym] = client.klines(sym, "4h", 200 if is_mtf else 1500)
                except Exception:
                    pass
            self.last_4h_fetch = now

        if is_mtf and (now - self.last_5m_fetch >= 20 or not self.klines_5m):
            for sym in symbols:
                try:
                    self.klines_5m[sym] = client.klines(sym, "5m", 950)
                except Exception:
                    pass
            self.last_5m_fetch = now

        if has_keys and now - self.last_balance_fetch >= 15:
            try:
                client.sync_time()
                self.wallet_balance = round(client.usdt_balance(), 2)
                self.last_balance_fetch = now
            except Exception:
                pass

        prices = {}
        for sym in symbols:
            try:
                res = client.request("GET", "/fapi/v1/ticker/price", {"symbol": sym})
                prices[sym] = float(res["price"])
            except Exception:
                if sym in self.klines_5m and self.klines_5m[sym]:
                    prices[sym] = float(self.klines_5m[sym][-1][4])

        state = read_cached(STATE_PATH, load_json) or {"positions": {}, "guard": {}, "last_bar": {}}
        live_trades = read_cached(LIVE_TRADES_PATH, lambda p: load_csv_rows(p, 200)) or []
        live_logs = read_cached(LIVE_LOG_PATH, load_log_tail) or []

        realized_pnl = sum(float(t.get("pnl", 0)) for t in live_trades)
        base_equity = float(cfg.get("backtest", {}).get("initial_equity", 100))
        equity = self.wallet_balance if self.wallet_balance is not None else round(base_equity + realized_pnl, 2)

        radar = []
        for sym in symbols:
            px = prices.get(sym)
            if px is None:
                continue
            if is_mtf:
                r5 = self.klines_5m.get(sym)
                if r5:
                    radar.append(compute_symbol_radar(sym, r5, self.klines_4h.get(sym), px, cfg, equity))
            else:
                r4 = self.klines_4h.get(sym)
                if r4 and len(r4) > 55:
                    radar.append(compute_4h_power_radar(sym, r4, px, cfg, equity))

        open_positions = []
        unrealized_total = 0.0
        for sym, pos in state.get("positions", {}).items():
            cur = prices.get(sym, pos["entry"])
            side = int(pos["side"])
            qty = float(pos["qty"])
            lev = int(pos.get("leverage", 5))
            unreal = (cur - pos["entry"]) * qty * side
            unrealized_total += unreal
            roe_now = calc_roe_pct(pos["entry"], cur, qty, side, lev)
            open_positions.append({
                "symbol": sym,
                "side": "LONG" if side == 1 else "SHORT",
                "setup": pos.get("setup", "mtf"),
                "leverage": lev,
                "margin_used": round(float(pos.get("margin_used", pos["entry"] * qty / lev)), 2),
                "qty": qty,
                "entry": pos["entry"],
                "current": cur,
                "stop": pos["stop"],
                "target": pos["target"],
                "be_locked": bool(pos.get("be_locked")),
                "unrealized_pnl": round(unreal, 3),
                "current_roe_pct": round(roe_now, 2),
            })

        wins = [t for t in live_trades if float(t.get("pnl", 0)) > 0]
        losses = [t for t in live_trades if float(t.get("pnl", 0)) <= 0]
        gross_win = sum(float(t.get("pnl", 0)) for t in wins)
        gross_loss = abs(sum(float(t.get("pnl", 0)) for t in losses))
        live_pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        guard = state.get("guard", {})

        payload = {
            "ready": True,
            "server_time_wib": datetime.now(WIB).strftime("%d %b %Y · %H:%M:%S WIB"),
            "has_api_keys": has_keys,
            "config": {
                "engine": cfg.get("engine", "4h_compounding"),
                "strategy": cfg.get("strategy", "donchian_power"),
                "timeframe": cfg.get("entry_timeframe", "5m") if is_mtf else cfg.get("timeframe", "4h"),
                "htf_timeframe": "/".join(cfg.get("screen_timeframes", ["30m", "45m", "1h", "4h"])) if is_mtf else cfg.get("htf_timeframe", "1D"),
                "fixed_margin_usdt": cfg.get("risk", {}).get("fixed_margin_usdt", 5.0),
                "risk_per_trade_pct": cfg.get("risk", {}).get("risk_per_trade_pct", 2.0),
                "max_margin_usdt": cfg.get("risk", {}).get("max_margin_usdt", 5.0),
                "max_leverage": cfg.get("risk", {}).get("max_leverage", 10),
                "max_open_positions": cfg.get("risk", {}).get("max_open_positions", 3),
                "daily_loss_limit_r": cfg.get("risk", {}).get("daily_loss_limit_r", 3),
                "max_consecutive_losses": cfg.get("risk", {}).get("max_consecutive_losses", 3),
                "early_roe_pct": cfg.get("roe_exits", {}).get("early_invalid_roe_pct", 10.0),
                "target_roe_low": cfg.get("roe_exits", {}).get("target_roe_low_pct", 20.0),
                "target_roe_high": cfg.get("roe_exits", {}).get("target_roe_high_pct", 25.0),
            },
            "account": {
                "equity": equity,
                "equity_source": "Saldo Wallet Testnet" if self.wallet_balance is not None else "Simulasi Modal Kerja",
                "unrealized_pnl": round(unrealized_total, 2),
                "realized_pnl": round(realized_pnl, 2),
                "live_trades": len(live_trades),
                "live_wins": len(wins),
                "live_losses": len(losses),
                "live_win_rate": round(len(wins) / len(live_trades) * 100, 1) if live_trades else 0.0,
                "live_profit_factor": live_pf,
                "day_r": round(float(guard.get("day_r", 0.0)), 2),
                "consecutive_losses": int(guard.get("consecutive_losses", 0)),
                "paused": guard.get("paused_day") == datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            },
            "radar": radar,
            "open_positions": open_positions,
            "live_trades": list(reversed(live_trades[-50:])),
            "live_logs": list(reversed(live_logs[-40:])),
            "backtest": load_backtest_bundle(cfg),
        }
        with _snapshot_lock:
            _live_snapshot.clear()
            _live_snapshot.update(payload)

    def loop_forever(self):
        while True:
            try:
                self.refresh_once()
            except Exception as e:
                with _snapshot_lock:
                    _live_snapshot["error"] = str(e)
            time.sleep(3.5)


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def do_GET(self):
        if self.path.startswith("/api/snapshot"):
            with _snapshot_lock:
                body = json.dumps(_live_snapshot, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/api/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                while True:
                    with _snapshot_lock:
                        payload = json.dumps(_live_snapshot, default=str)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(3.0)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        return super().do_GET()

    def log_message(self, format, *args):
        pass


def main(port=8080):
    worker = TelemetryWorker()
    print("Mengambil data awal MTF (5m & 4h) dari Binance Futures Testnet...")
    try:
        worker.refresh_once()
    except Exception as e:
        print(f"Peringatan data awal: {e}")

    thread = threading.Thread(target=worker.loop_forever, daemon=True)
    thread.start()

    server = ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)
    print(f"Dashboard aktif di http://localhost:{port}")
    print("Tekan Ctrl+C untuk menghentikan.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
