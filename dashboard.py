"""Server Dashboard Dinamis untuk Trading Bot v2.

Fitur utama:
- Streaming data real-time lewat Server-Sent Events (/api/stream) setiap 3 detik.
- Radar kanal Donchian & tren harian langsung dari Binance Futures Testnet.
- Pantauan posisi terbuka, kalkulator risiko otomatis, rem harian, serta
  perbandingan laboratorium backtest dalam satu layar.

Cara menjalankan:
    python dashboard.py
Lalu buka http://localhost:8080 di browser.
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
from binance_client import BinanceFutures
from live import load_env
from risk import position_size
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
    """Baca file hanya jika waktu modifikasinya berubah."""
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


def compute_symbol_radar(symbol, raw_klines, ticker_price, cfg, equity):
    """Hitung posisi harga terhadap kanal Donchian 30 candle & EMA200 harian."""
    df = pd.DataFrame(
        [r[:6] for r in raw_klines],
        columns=["time", "open", "high", "low", "close", "volume"],
    ).astype(float)
    df.index = pd.to_datetime(df["time"].astype("int64"), unit="ms", utc=True)
    ohlcv = df[["open", "high", "low", "close", "volume"]]

    # Gunakan candle yang sudah selesai untuk batas kanal, dan harga live untuk posisi saat ini
    closed = ohlcv.iloc[:-1]
    d = add_htf(closed, cfg.get("htf_timeframe", "1D"))
    d["atr"] = ind.atr(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)

    donchian_high = float(d["high"].iloc[-30:].max())
    donchian_low = float(d["low"].iloc[-30:].min())
    ema200 = float(d["htf_ema200"].iloc[-1]) if pd.notna(d["htf_ema200"].iloc[-1]) else None
    atr_val = float(d["atr"].iloc[-1]) if pd.notna(d["atr"].iloc[-1]) else 0.0
    rsi_val = float(d["rsi"].iloc[-1]) if pd.notna(d["rsi"].iloc[-1]) else 50.0
    vol_avg = float(d["volume"].iloc[-20:].mean())
    vol_ratio = float(d["volume"].iloc[-1] / vol_avg) if vol_avg > 0 else 1.0

    bias = "NETRAL"
    if ema200 is not None:
        bias = "LONG" if ticker_price > ema200 else "SHORT"

    span = max(donchian_high - donchian_low, 1e-9)
    channel_pos = max(0.0, min(100.0, (ticker_price - donchian_low) / span * 100.0))

    exits = resolve_exits(cfg)
    sl_mult = 1.5 if cfg.get("strategy") == "trend_runner" else 2.0
    if bias == "LONG":
        trigger = donchian_high
        dist_pct = (donchian_high - ticker_price) / ticker_price * 100.0
        sim_side = 1
        sim_stop = ticker_price - sl_mult * atr_val
    else:
        trigger = donchian_low
        dist_pct = (ticker_price - donchian_low) / ticker_price * 100.0
        sim_side = -1
        sim_stop = ticker_price + sl_mult * atr_val

    spec = cfg["symbols"][symbol]
    risk_cfg = cfg["risk"]
    sim_qty = position_size(
        equity, ticker_price, sim_stop,
        risk_cfg["risk_per_trade_pct"], risk_cfg["max_leverage"],
        spec["qty_step"], spec["min_qty"], spec["min_notional"],
    )
    stop_dist = abs(ticker_price - sim_stop)
    milestone_r = exits.get("trail_after_r", 1.5) if exits.get("partial_at_r", 999) >= 100 else exits["partial_at_r"]
    sim_tp1 = ticker_price + sim_side * milestone_r * stop_dist
    sim_tp2 = ticker_price + sim_side * exits["take_profit_r"] * stop_dist

    recent = ohlcv.iloc[-48:]
    candles = [
        {
            "t": ts.astimezone(WIB).strftime("%d %b %H:%M"),
            "o": round(float(r["open"]), 4),
            "h": round(float(r["high"]), 4),
            "l": round(float(r["low"]), 4),
            "c": round(float(r["close"]), 4),
        }
        for ts, r in recent.iterrows()
    ]
    if candles:
        candles[-1]["c"] = round(ticker_price, 4)

    change_24h = 0.0
    if len(closed) >= 6 and closed["close"].iloc[-6] > 0:
        change_24h = (ticker_price / float(closed["close"].iloc[-6]) - 1.0) * 100.0

    return {
        "symbol": symbol,
        "price": ticker_price,
        "change_24h_pct": round(change_24h, 2),
        "donchian_high": round(donchian_high, 4),
        "donchian_low": round(donchian_low, 4),
        "channel_pos_pct": round(channel_pos, 1),
        "htf_ema200": round(ema200, 4) if ema200 else None,
        "atr": round(atr_val, 4),
        "rsi": round(rsi_val, 1),
        "vol_ratio": round(vol_ratio, 2),
        "bias": bias,
        "trigger_price": round(trigger, 4),
        "dist_to_trigger_pct": round(dist_pct, 2),
        "preview": {
            "side": "LONG" if sim_side == 1 else "SHORT",
            "entry": round(ticker_price, 4),
            "stop": round(sim_stop, 4),
            "tp1": round(sim_tp1, 4),
            "tp2": round(sim_tp2, 4),
            "qty": sim_qty,
            "risk_usdt": round(sim_qty * stop_dist, 2),
        },
        "candles": candles,
    }


def load_backtest_bundle(cfg):
    """Muat ringkasan dan riwayat trade dari hasil backtest untuk tab Laboratorium."""
    summary_rows = read_cached(os.path.join(RESULTS_DIR, "summary.csv"), lambda p: load_csv_rows(p, 50)) or []
    active_strat = cfg.get("strategy", "donchian_breakout")
    curves = {}
    initial = float(cfg.get("backtest", {}).get("initial_equity", 1000))

    for strat in STRATEGIES:
        path = os.path.join(RESULTS_DIR, f"trades_{strat}.csv")
        rows = read_cached(path, lambda p: load_csv_rows(p, 400))
        if not rows:
            continue
        pts = [{"t": "Awal", "eq": initial}]
        for r in rows:
            pts.append({"t": str(r.get("close_time", ""))[:10], "eq": float(r.get("equity", initial))})
        curves[strat] = pts

    active_trades = read_cached(
        os.path.join(RESULTS_DIR, f"trades_{active_strat}.csv"),
        lambda p: load_csv_rows(p, 120),
    ) or []

    return {
        "initial_equity": initial,
        "summary": summary_rows,
        "curves": curves,
        "recent_trades": list(reversed(active_trades[-60:])),
    }


class TelemetryWorker:
    """Mengambil harga & klines Testnet di latar belakang agar dashboard tetap ringan."""

    def __init__(self):
        load_env()
        self.klines_cache = {}
        self.last_klines_fetch = 0.0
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
        tf = cfg.get("timeframe", "4h")

        # Klines 4h diperbarui setiap 45 detik (cukup untuk EMA200 1D = 1500 bar)
        if now - self.last_klines_fetch >= 45 or not self.klines_cache:
            for sym in symbols:
                try:
                    self.klines_cache[sym] = client.klines(sym, tf, 1500)
                except Exception:
                    pass
            self.last_klines_fetch = now

        # Saldo wallet asli Testnet diperbarui tiap 15 detik bila API key tersedia
        if has_keys and now - self.last_balance_fetch >= 15:
            try:
                client.sync_time()
                self.wallet_balance = round(client.usdt_balance(), 2)
                self.last_balance_fetch = now
            except Exception:
                pass

        # Harga ticker cepat setiap siklus (3-4 detik)
        prices = {}
        for sym in symbols:
            try:
                res = client.request("GET", "/fapi/v1/ticker/price", {"symbol": sym})
                prices[sym] = float(res["price"])
            except Exception:
                if sym in self.klines_cache and self.klines_cache[sym]:
                    prices[sym] = float(self.klines_cache[sym][-1][4])

        state = read_cached(STATE_PATH, load_json) or {"positions": {}, "guard": {}, "last_bar": {}}
        live_trades = read_cached(LIVE_TRADES_PATH, lambda p: load_csv_rows(p, 200)) or []
        live_logs = read_cached(LIVE_LOG_PATH, load_log_tail) or []

        realized_pnl = sum(float(t.get("pnl", 0)) for t in live_trades)
        base_equity = float(cfg.get("backtest", {}).get("initial_equity", 1000))
        equity = self.wallet_balance if self.wallet_balance is not None else round(base_equity + realized_pnl, 2)

        radar = []
        for sym in symbols:
            raw = self.klines_cache.get(sym)
            px = prices.get(sym)
            if raw and px is not None:
                radar.append(compute_symbol_radar(sym, raw, px, cfg, equity))

        # Lengkapi posisi terbuka dengan harga mark/ticker terbaru & progres R
        open_positions = []
        unrealized_total = 0.0
        for sym, pos in state.get("positions", {}).items():
            cur = prices.get(sym, pos["entry"])
            side = int(pos["side"])
            qty = float(pos["qty"])
            unreal = (cur - pos["entry"]) * qty * side
            unrealized_total += unreal
            risk_amt = float(pos.get("risk_amount") or 1.0)
            cur_r = unreal / risk_amt if risk_amt else 0.0
            open_positions.append({
                "symbol": sym,
                "side": "LONG" if side == 1 else "SHORT",
                "qty": qty,
                "entry": pos["entry"],
                "current": cur,
                "stop": pos["stop"],
                "initial_stop": pos.get("initial_stop", pos["stop"]),
                "target": pos["target"],
                "partial_done": bool(pos.get("partial_done")),
                "risk_amount": round(risk_amt, 2),
                "unrealized_pnl": round(unreal, 2),
                "current_r": round(cur_r, 2),
            })

        wins = [t for t in live_trades if float(t.get("pnl", 0)) > 0]
        guard = state.get("guard", {})

        payload = {
            "ready": True,
            "server_time_wib": datetime.now(WIB).strftime("%d %b %Y · %H:%M:%S WIB"),
            "has_api_keys": has_keys,
            "bot_state_exists": os.path.exists(STATE_PATH),
            "config": {
                "strategy": cfg.get("strategy"),
                "timeframe": tf,
                "htf_timeframe": cfg.get("htf_timeframe", "1D"),
                "risk_per_trade_pct": cfg.get("risk", {}).get("risk_per_trade_pct", 1.0),
                "max_leverage": cfg.get("risk", {}).get("max_leverage", 5),
                "max_open_positions": cfg.get("risk", {}).get("max_open_positions", 2),
                "daily_loss_limit_r": cfg.get("risk", {}).get("daily_loss_limit_r", 3),
                "max_consecutive_losses": cfg.get("risk", {}).get("max_consecutive_losses", 3),
                "partial_at_r": cfg.get("exits", {}).get("partial_at_r", 1.5),
                "take_profit_r": cfg.get("exits", {}).get("take_profit_r", 4.0),
            },
            "account": {
                "equity": equity,
                "equity_source": "Saldo Wallet Testnet" if self.wallet_balance is not None else "Simulasi Modal Kerja",
                "unrealized_pnl": round(unrealized_total, 2),
                "realized_pnl": round(realized_pnl, 2),
                "live_trades": len(live_trades),
                "live_win_rate": round(len(wins) / len(live_trades) * 100, 1) if live_trades else 0.0,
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
    print("Mengambil data awal pasar dari Binance Futures Testnet...")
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
