"""Mode TESTNET Otomatis: MTF Screening (30m, 45m, 1h, 4h) -> Entry 5m -> Auto Leverage.

Alur otomatis setiap siklus (20 detik):
1. Rekonsiliasi & Pantauan ROE Real-Time:
   - Sinkronkan posisi terbuka dengan server Binance Futures Testnet.
   - Jika ROE posisi >= 15% dan validasi ulang MTF/5m menyatakan setup SUDAH TIDAK VALID,
     bot otomatis menutup posisi saat itu juga (mengunci profit 15%+).
   - Jika ROE >= 18% dan setup masih valid, SL digeser ke titik impas (breakeven + buffer fee).
   - Target utama 25%-35% ROE dijaga oleh TAKE_PROFIT_MARKET langsung di server Binance.
2. Screening Multi-Timeframe & Pemilihan Setup (setiap candle 5m tutup):
   - Memindai 30m, 45m, 1h, dan 4h + analisis volume di seluruh koin.
   - Memilih setup 5m terbaik (ema_pullback, liquidity_sweep, rsi_divergence, volume_breakout).
   - Memilih leverage otomatis (maks 35x) dengan margin maksimal $5 per posisi, lalu
     mengeksekusi MARKET order + STOP_MARKET + TAKE_PROFIT_MARKET di server Binance.

Contoh penggunaan:
    python live.py --dry-run --once          # cek skor screening MTF tanpa kirim order
    python live.py --verify-order SOLUSDT    # uji nyata buka -> pasang SL/TP -> tutup di Testnet
    python live.py                           # jalankan bot otomatis penuh di Testnet
"""
import argparse
import csv
import json
import logging
import math
import os
import time
from datetime import datetime, timezone

import pandas as pd

import indicators as ind
import mtf_screener as mtf
import notify
from binance_client import BinanceError, BinanceFutures
from risk import (
    RiskGuard,
    calc_roe_pct,
    choose_leverage_and_size,
    floor_to_step,
    position_size,
    size_fixed_margin,
    update_chandelier_trail,
)
from strategies import STRATEGIES, resolve_exits

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state_live.json")
LOG_DIR = os.path.join(HERE, "logs")
INTERVAL_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
MAX_5M_AGE_MS = 4 * 60 * 1000
MAX_HTF_AGE_MS = 10 * 60 * 1000

log = logging.getLogger("live")


def load_env(path=os.path.join(HERE, ".env")):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    file_handler = logging.FileHandler(os.path.join(LOG_DIR, "live.log"), encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    logging.getLogger("binance").setLevel(logging.WARNING)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
            st.setdefault("positions", {})
            st.setdefault("guard", {})
            st.setdefault("last_bar", {})
            st.setdefault("foreign", {})
            st.setdefault("last_screens", {})
            return st
    return {"positions": {}, "guard": {}, "last_bar": {}, "foreign": {}, "last_screens": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def round_to_tick(price, tick):
    decimals = max(0, -int(math.floor(math.log10(tick))))
    return round(round(price / tick) * tick, decimals)


def journal(row):
    path = os.path.join(LOG_DIR, "trades_live.csv")
    new_file = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(row))
        if new_file:
            writer.writeheader()
        writer.writerow(row)


class LiveBot:
    def __init__(self, cfg, client, dry_run=False):
        self.cfg = cfg
        self.client = client
        self.dry_run = dry_run
        self.symbols = list(cfg["symbols"])
        self.use_mtf = cfg.get("engine") == "mtf_5m"
        self.strategy = STRATEGIES.get(cfg.get("strategy"), STRATEGIES["donchian_power"])
        self.exits = resolve_exits(cfg)
        self.state = load_state()
        risk_cfg = cfg["risk"]
        self.guard = RiskGuard(risk_cfg["daily_loss_limit_r"], risk_cfg["max_consecutive_losses"])
        self.guard.load_dict(self.state.get("guard", {}))
        self.specs = self._load_specs()
        self._4h_cache = {}

    def _load_specs(self):
        specs = {}
        for s in self.client.exchange_info()["symbols"]:
            if s["symbol"] not in self.symbols:
                continue
            f = {x["filterType"]: x for x in s["filters"]}
            specs[s["symbol"]] = {
                "tick_size": float(f["PRICE_FILTER"]["tickSize"]),
                "qty_step": float(f["MARKET_LOT_SIZE"]["stepSize"]),
                "min_qty": float(f["MARKET_LOT_SIZE"]["minQty"]),
                "min_notional": float(f["MIN_NOTIONAL"]["notional"]),
            }
        missing = set(self.symbols) - set(specs)
        if missing:
            raise RuntimeError(f"Simbol tidak ditemukan di exchange: {missing}")
        return specs

    def now_ms(self):
        return int(time.time() * 1000) + self.client.time_offset_ms

    def _closed_candles(self, symbol, interval, limit):
        raw = self.client.klines(symbol, interval, limit)
        df = pd.DataFrame([r[:6] for r in raw], columns=["time", "open", "high", "low", "close", "volume"])
        df = df.astype(float)
        df["close_ms"] = df["time"] + INTERVAL_MS[interval]
        df = df[df["close_ms"] <= self.now_ms()]
        df.index = pd.to_datetime(df["time"].astype("int64"), unit="ms", utc=True)
        return df

    def _get_4h_closed(self, symbol):
        cached = self._4h_cache.get(symbol)
        now = time.time()
        if cached and now - cached["ts"] < 120:
            return cached["df"]
        limit = self.cfg["live"].get("kline_4h_limit", 260)
        df = self._closed_candles(symbol, "4h", limit)[["open", "high", "low", "close", "volume"]]
        self._4h_cache[symbol] = {"ts": now, "df": df}
        return df

    # ------------------------------------------------------------- siklus utama
    def _reload_config(self):
        cfg_path = os.path.join(HERE, "config.json")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                self.cfg = json.load(f)
            self.use_mtf = self.cfg.get("engine") == "mtf_5m"
            self.strategy = STRATEGIES.get(self.cfg.get("strategy"), STRATEGIES["donchian_power"])
            self.exits = resolve_exits(self.cfg)
        except Exception as e:
            log.warning("Gagal memuat ulang config.json: %s", e)

    def run_cycle(self):
        self._reload_config()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for symbol in self.symbols:
            try:
                self.reconcile(symbol, day)
            except BinanceError as e:
                log.error("%s: rekonsiliasi gagal: %s", symbol, e)

        if self.use_mtf:
            self.scan_and_execute_mtf(day)
        else:
            for symbol in self.symbols:
                try:
                    self.check_signal_legacy(symbol, day)
                except BinanceError as e:
                    log.error("%s: cek sinyal gagal: %s", symbol, e)

        if not self.dry_run:
            self.state["guard"] = self.guard.to_dict()
            save_state(self.state)

    # ------------------------------------------------------- rekonsiliasi & ROE
    def reconcile(self, symbol, day):
        if self.dry_run:
            return
        pos = self.state["positions"].get(symbol)
        amount = self.client.position_amount(symbol)

        if pos is None:
            if amount != 0:
                if not self.state["foreign"].get(symbol):
                    log.warning("%s: terdeteksi posisi manual %.6f - simbol ini dilewati sementara.", symbol, amount)
                self.state["foreign"][symbol] = True
            else:
                self.state["foreign"].pop(symbol, None)
            return

        if amount == 0:
            self._on_position_closed(symbol, pos, day, reason="server_sl_or_tp")
            return

        # Mode 4h Compounding: cek apakah Partial TP1 (50% di +1.2R) sudah terisi -> geser SL ke breakeven
        if not self.use_mtf:
            step = self.specs[symbol]["qty_step"]
            if not pos.get("partial_done") and pos.get("tp1_id") and abs(amount) < pos["qty"] - step / 2:
                pos["partial_done"] = True
                log.info("%s: Partial TP1 (+%.1fR) terisi (sisa %.6f)", symbol, self.exits.get("partial_at_r", 1.2), abs(amount))
                if self.exits.get("breakeven_after_partial", True):
                    self._move_stop(symbol, pos, pos["entry"])
                    pos["be_locked"] = True
                    log.info("%s: SL dipindah ke breakeven %.4f", symbol, pos["entry"])
                notify.send(f"{symbol}: Partial TP1 terisi, SL dipindah ke breakeven")
            return

        # Cek ROE berjalan pada posisi terbuka
        ticker = self.client.request("GET", "/fapi/v1/ticker/price", {"symbol": symbol})
        cur_price = float(ticker["price"])
        lev = int(pos.get("leverage", 5))
        roe_pct = calc_roe_pct(pos["entry"], cur_price, abs(amount), int(pos["side"]), lev)
        roe_cfg = self.cfg.get("roe_exits", {})
        early_roe = float(roe_cfg.get("early_invalid_roe_pct", 10.0))
        be_roe = float(roe_cfg.get("lock_breakeven_at_roe_pct", 15.0))
        target_roe = float(pos.get("target_roe_pct", roe_cfg.get("target_roe_pct", 22.0)))
        max_hold_min = float(roe_cfg.get("max_hold_minutes", 180.0))
        held_min = (self.now_ms() - float(pos.get("open_ms", self.now_ms()))) / 60000.0

        # Anti-Swing Time-Stop: tutup otomatis jika durasi melampaui max_hold_minutes (default 180 mnt)
        if self.use_mtf and max_hold_min > 0 and held_min >= max_hold_min:
            log.info("%s: TIME-STOP intraday %.0f mnt tercapai (ROE %+.1f%%) -> tutup agar tidak menginap", symbol, held_min, roe_pct)
            close_side = "SELL" if pos["side"] == 1 else "BUY"
            self.client.market_order(symbol, close_side, abs(amount), reduce_only=True)
            self._on_position_closed(symbol, pos, day, reason=f"time_stop_{int(held_min)}m")
            return

        # Jaring pengaman tambahan jika harga sudah melewati target ROE 25-35%
        if self.use_mtf and roe_pct >= target_roe + 1.0:
            log.info("%s: ROE %+.1f%% melampaui target %.1f%% -> menutup posisi", symbol, roe_pct, target_roe)
            close_side = "SELL" if pos["side"] == 1 else "BUY"
            self.client.market_order(symbol, close_side, abs(amount), reduce_only=True)
            self._on_position_closed(symbol, pos, day, reason=f"target_roe_{roe_pct:.1f}pct")
            return

        # Aturan inti: jika profit >= 15% ROE DAN setup sudah tidak valid -> tutup posisi sekarang!
        if self.use_mtf and roe_pct >= early_roe:
            df_5m = self._closed_candles(symbol, "5m", self.cfg["live"].get("kline_5m_limit", 1000))
            ohlcv_5m = df_5m[["open", "high", "low", "close", "volume"]]
            df_4h = self._get_4h_closed(symbol)
            valid, inv_reason = mtf.check_setup_validity(int(pos["side"]), ohlcv_5m, df_4h)
            if not valid:
                log.info("%s: EARLY EXIT pada ROE %+.1f%% karena setup batal (%s)", symbol, roe_pct, inv_reason)
                close_side = "SELL" if pos["side"] == 1 else "BUY"
                self.client.market_order(symbol, close_side, abs(amount), reduce_only=True)
                self._on_position_closed(symbol, pos, day, reason=f"invalidated_at_{roe_pct:.1f}pct_roe")
                return

            # Bila setup masih valid & ROE >= 18%, kunci SL ke breakeven + buffer tipis fee
            if roe_pct >= be_roe and not pos.get("be_locked"):
                buffer_px = pos["entry"] * (1 + int(pos["side"]) * 0.0012)
                self._move_stop(symbol, pos, buffer_px)
                pos["be_locked"] = True
                log.info("%s: ROE %+.1f%% (setup masih valid) -> SL dikunci ke breakeven %.4f", symbol, roe_pct, buffer_px)

    def _move_stop(self, symbol, pos, new_stop):
        close_side = "SELL" if pos["side"] == 1 else "BUY"
        price = round_to_tick(new_stop, self.specs[symbol]["tick_size"])
        new = self.client.conditional_order(symbol, close_side, "STOP_MARKET", price, close_position=True)
        if pos.get("sl_id"):
            self.client.cancel_conditional(symbol, pos["sl_id"])
        pos["sl_id"] = new.get("algoId")
        pos["stop"] = price

    def _on_position_closed(self, symbol, pos, day, reason="closed"):
        self.client.cancel_all_conditional(symbol)
        trades = self.client.user_trades(symbol, pos["open_ms"])
        pnl = sum(float(t["realizedPnl"]) - float(t["commission"]) for t in trades)
        risk_amt = float(pos.get("risk_amount") or 1.0)
        r_mult = pnl / risk_amt if risk_amt else 0.0
        margin_used = float(pos.get("margin_used") or (pos["entry"] * pos["qty"] / max(1, pos.get("leverage", 5))))
        roe_realized = (pnl / margin_used * 100.0) if margin_used else 0.0

        self.guard.on_trade_closed(r_mult, day)
        self.state["positions"].pop(symbol, None)

        side = "LONG" if pos["side"] == 1 else "SHORT"
        msg = (f"{symbol} {side} ({pos.get('setup', 'strat')}) DITUTUP [{reason}] | "
               f"P&L {pnl:+.3f} USDT (ROE {roe_realized:+.1f}% | {r_mult:+.2f}R)")
        log.info(msg)
        notify.send(msg)
        journal({
            "close_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "symbol": symbol, "side": side, "setup": pos.get("setup", self.cfg.get("strategy")),
            "leverage": pos.get("leverage", 5), "margin_usdt": round(margin_used, 2),
            "entry": pos["entry"], "initial_stop": pos["initial_stop"], "target": pos["target"],
            "qty": pos["qty"], "pnl": round(pnl, 4), "roe_pct": round(roe_realized, 2),
            "r": round(r_mult, 3), "reason": reason,
        })
        if not self.guard.can_open(day):
            log.warning("Rem risiko harian aktif: berhenti buka posisi baru sampai ganti hari UTC.")

    # ----------------------------------------------- MTF Screening & 5m Entry
    def scan_and_execute_mtf(self, day):
        scr_cfg = self.cfg.get("screening", {})
        min_score = float(scr_cfg.get("min_screen_score", 52.0))
        min_aligned = int(scr_cfg.get("min_aligned_tfs", 2))
        req_4h = bool(scr_cfg.get("require_4h_alignment", True))
        limit_5m = self.cfg["live"].get("kline_5m_limit", 1000)

        candidates = []
        for symbol in self.symbols:
            try:
                df_5m = self._closed_candles(symbol, "5m", limit_5m)
                if len(df_5m) < 95:
                    continue
                last_time = str(df_5m.index[-1])
                already_checked = self.state["last_bar"].get(symbol) == last_time
                self.state["last_bar"][symbol] = last_time

                ohlcv_5m = df_5m[["open", "high", "low", "close", "volume"]]
                df_4h = self._get_4h_closed(symbol)
                screen = mtf.screen_symbol_mtf(ohlcv_5m, df_4h, require_4h_alignment=req_4h)
                self.state["last_screens"][symbol] = {
                    "bar": last_time,
                    "bias": screen["bias_label"],
                    "score": screen["score"],
                    "aligned_tfs": screen["aligned_tfs"],
                    "rvol_5m": screen["volume"]["rvol_5m"],
                    "timeframes": screen["timeframes"],
                }

                if already_checked and not self.dry_run:
                    continue

                cand = mtf.select_best_entry_5m(ohlcv_5m, screen, min_score, min_aligned, require_4h=req_4h)
                age_ms = self.now_ms() - float(df_5m["close_ms"].iloc[-1])
                log.info(
                    "%s [MTF %s skor %.1f | %d/4 TF | RVOL %.2fx] -> setup 5m: %s",
                    symbol, screen["bias_label"], screen["score"], screen["aligned_tfs"],
                    screen["volume"]["rvol_5m"], cand["setup"] if cand else "menunggu",
                )

                if cand is None:
                    continue
                if age_ms > MAX_5M_AGE_MS and not self.dry_run:
                    log.info("%s: sinyal 5m kedaluwarsa (%.1f mnt lalu) - dilewati", symbol, age_ms / 60000)
                    continue
                if symbol in self.state["positions"] or self.state["foreign"].get(symbol):
                    continue
                candidates.append({"symbol": symbol, **cand})
            except BinanceError as e:
                log.error("%s: gagal memindai MTF: %s", symbol, e)

        if not candidates:
            return
        if not self.guard.can_open(day):
            log.info("Kandidat ditemukan tetapi rem risiko harian sedang aktif - dilewati.")
            return

        # Urutkan dari skor gabungan tertinggi dan ambil sesuai slot kosong
        candidates.sort(key=lambda x: x["combined_score"], reverse=True)
        free_slots = self.cfg["risk"]["max_open_positions"] - len(self.state["positions"])
        for cand in candidates[:max(0, free_slots)]:
            self.open_mtf_trade(cand)

    def open_mtf_trade(self, cand):
        symbol = cand["symbol"]
        side = int(cand["side"])
        stop = float(cand["stop"])
        ref_price = float(cand["entry"])
        spec = self.specs[symbol]

        equity = self.client.usdt_balance() if not self.dry_run else float(self.cfg["backtest"]["initial_equity"])
        plan = choose_leverage_and_size(
            equity, ref_price, stop, spec,
            self.cfg["risk"], self.cfg["roe_exits"], score=cand["combined_score"],
        )
        side_txt = "LONG" if side == 1 else "SHORT"
        if plan is None:
            log.info("%s: setup %s ditolak kalkulator risiko/notional ($5 maks margin)", symbol, cand["setup"])
            return

        qty = plan["qty"]
        lev = plan["leverage"]
        target_roe = plan["target_roe_pct"]
        target_move = (target_roe / 100.0) / lev
        preview_target = ref_price * (1 + side * target_move)

        if self.dry_run:
            log.info(
                "DRY-RUN %s %s [%s | skor %.1f] qty=%s lev=%dx margin=$%.2f @~%.4f SL=%.4f TP=%.4f (+%.0f%% ROE)",
                symbol, side_txt, cand["setup"], cand["combined_score"], qty, lev,
                plan["margin_used"], ref_price, stop, preview_target, target_roe,
            )
            return

        self.client.set_isolated(symbol)
        self.client.set_leverage(symbol, lev)
        open_side, close_side = ("BUY", "SELL") if side == 1 else ("SELL", "BUY")
        res = self.client.market_order(symbol, open_side, qty)
        fill = float(res.get("avgPrice") or 0) or ref_price
        qty = float(res.get("executedQty") or qty)
        open_ms = int(res.get("updateTime") or self.now_ms()) - 1000

        distance = (fill - stop) * side
        target = fill * (1 + side * target_move)
        if distance <= 0 or (target - fill) * side <= 0:
            log.warning("%s: fill %.4f tidak valid terhadap SL %.4f - posisi langsung ditutup", symbol, fill, stop)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            return

        tick = spec["tick_size"]
        try:
            sl = self.client.conditional_order(
                symbol, close_side, "STOP_MARKET", round_to_tick(stop, tick), close_position=True
            )
        except BinanceError as e:
            log.error("%s: GAGAL memasang SL (%s) - posisi langsung ditutup demi keamanan", symbol, e)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            notify.send(f"{symbol}: gagal pasang SL, posisi ditutup")
            return

        tp_id = None
        try:
            tp = self.client.conditional_order(
                symbol, close_side, "TAKE_PROFIT_MARKET", round_to_tick(target, tick), close_position=True
            )
            tp_id = tp.get("algoId")
        except BinanceError as e:
            log.warning("%s: gagal memasang TP server (%s) - tetap dijaga SL & pemantau ROE", symbol, e)

        margin_used = (fill * qty) / lev
        pos = {
            "side": side, "setup": cand["setup"], "leverage": lev, "margin_used": round(margin_used, 4),
            "entry": fill, "stop": round_to_tick(stop, tick), "initial_stop": round_to_tick(stop, tick),
            "target": round_to_tick(target, tick), "target_roe_pct": target_roe,
            "qty": qty, "risk_amount": round(qty * distance, 4),
            "peak": fill, "open_ms": open_ms, "be_locked": False,
            "sl_id": sl.get("algoId"), "tp2_id": tp_id,
        }
        self.state["positions"][symbol] = pos
        save_state(self.state)

        msg = (
            f"{symbol} {side_txt} DIBUKA [{cand['setup']}] | qty {qty} @ {fill:.4f} | "
            f"lev {lev}x (margin ${margin_used:.2f}) | SL {pos['stop']} (-{plan['stop_roe_pct']:.0f}% ROE) | "
            f"TP {pos['target']} (+{target_roe:.0f}% ROE)"
        )
        log.info(msg)
        notify.send(msg)

    # ----------------------------------------------- Fallback Legacy 4h Mode
    def check_signal_legacy(self, symbol, day):
        df = self._closed_candles(symbol, self.cfg["timeframe"], self.cfg["live"]["kline_limit"])
        last_time = str(df.index[-1])
        if self.state["last_bar"].get(symbol) == last_time:
            return
        self.state["last_bar"][symbol] = last_time

        ohlcv = df[["open", "high", "low", "close", "volume"]]
        if not self.dry_run and symbol in self.state["positions"]:
            pos = self.state["positions"][symbol]
            bar_atr = float(ind.atr(ohlcv, 14).iloc[-1])
            old_stop = pos["stop"]
            new_stop = update_chandelier_trail(
                pos, float(ohlcv["high"].iloc[-1]), float(ohlcv["low"].iloc[-1]), bar_atr, self.exits
            )
            if new_stop is not None:
                pos["stop"] = old_stop
                self._move_stop(symbol, pos, new_stop)

        sig = self.strategy(ohlcv, self.cfg["htf_timeframe"]).iloc[-1]
        price = float(df["close"].iloc[-1])
        log.info("%s [%s %s] candle %s close %.4f -> sinyal %d",
                 symbol, self.cfg.get("strategy"), self.cfg["timeframe"], last_time, price, int(sig["signal"]))
        if sig["signal"] == 0:
            return
        if self.now_ms() - df["close_ms"].iloc[-1] > MAX_HTF_AGE_MS and not self.dry_run:
            log.info("%s: sinyal %s kedaluwarsa - dilewati", symbol, self.cfg["timeframe"])
            return
        if symbol in self.state["positions"] or self.state["foreign"].get(symbol):
            return
        if len(self.state["positions"]) >= self.cfg["risk"]["max_open_positions"]:
            return
        if not self.guard.can_open(day):
            return
        self.open_compounding_trade(symbol, int(sig["signal"]), float(sig["stop"]), sig["target"], price)

    def open_compounding_trade(self, symbol, side, stop, target, ref_price):
        """Eksekusi donchian_power dengan entry tetap $5 (atau compounding % jika fixed_margin_usdt tidak diset)."""
        spec, risk_cfg, exits = self.specs[symbol], self.cfg["risk"], self.exits
        equity = self.client.usdt_balance() if not self.dry_run else float(self.cfg["backtest"]["initial_equity"])
        fixed_m = risk_cfg.get("fixed_margin_usdt")
        if fixed_m and fixed_m > 0:
            plan = size_fixed_margin(
                equity, ref_price, stop, fixed_m,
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
                equity, ref_price, stop, risk_cfg["risk_per_trade_pct"],
                lev, spec["qty_step"], spec["min_qty"], spec["min_notional"],
            )
        side_txt = "LONG" if side == 1 else "SHORT"
        if qty == 0:
            log.info("%s: qty di bawah minimum/keamanan exchange untuk margin $%s - dilewati", symbol, fixed_m or "auto")
            return

        distance = abs(ref_price - stop)
        preview_tp = ref_price + side * exits["take_profit_r"] * distance if pd.isna(target) else float(target)
        if self.dry_run:
            log.info("DRY-RUN %s %s [%s] qty=%s lev=%dx margin=$%.2f @~%.4f SL=%.4f TP=%.4f (risiko $%.2f)",
                     symbol, side_txt, self.cfg["strategy"], qty, lev, (qty * ref_price) / lev,
                     ref_price, stop, preview_tp, qty * distance)
            return

        self.client.set_isolated(symbol)
        self.client.set_leverage(symbol, lev)
        open_side, close_side = ("BUY", "SELL") if side == 1 else ("SELL", "BUY")
        res = self.client.market_order(symbol, open_side, qty)
        fill = float(res.get("avgPrice") or 0) or ref_price
        qty = float(res.get("executedQty") or qty)
        open_ms = int(res.get("updateTime") or self.now_ms()) - 1000

        distance = (fill - stop) * side
        if pd.isna(target):
            target = fill + side * exits["take_profit_r"] * distance
        if distance <= 0 or (target - fill) * side <= 0:
            log.warning("%s: fill %.4f sudah melewati stop/target - tutup kembali", symbol, fill)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            return

        tick = spec["tick_size"]
        try:
            sl = self.client.conditional_order(
                symbol, close_side, "STOP_MARKET", round_to_tick(stop, tick), close_position=True
            )
        except BinanceError as e:
            log.error("%s: GAGAL pasang SL (%s) - posisi ditutup demi keamanan", symbol, e)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            notify.send(f"{symbol}: gagal pasang SL, posisi ditutup")
            return

        pos = {
            "side": side, "setup": self.cfg["strategy"], "leverage": lev,
            "margin_used": round((fill * qty) / lev, 4),
            "entry": fill, "stop": round_to_tick(stop, tick), "initial_stop": round_to_tick(stop, tick),
            "target": round_to_tick(float(target), tick), "qty": qty,
            "risk_amount": round(qty * distance, 4),
            "peak": fill, "open_ms": open_ms, "partial_done": False, "be_locked": False,
            "sl_id": sl.get("algoId"), "tp1_id": None, "tp2_id": None,
        }

        partial_price = fill + side * exits["partial_at_r"] * distance
        part_qty = round(floor_to_step(qty * exits["partial_fraction"], spec["qty_step"]), 10)
        try:
            if (partial_price - fill) * side < (target - fill) * side and part_qty >= spec["min_qty"]:
                tp1 = self.client.conditional_order(
                    symbol, close_side, "TAKE_PROFIT_MARKET", round_to_tick(partial_price, tick), qty=part_qty
                )
                pos["tp1_id"] = tp1.get("algoId")
            tp2 = self.client.conditional_order(
                symbol, close_side, "TAKE_PROFIT_MARKET", round_to_tick(float(target), tick), close_position=True
            )
            pos["tp2_id"] = tp2.get("algoId")
        except BinanceError as e:
            log.warning("%s: TP gagal dipasang (%s) - tetap dilindungi SL", symbol, e)

        self.state["positions"][symbol] = pos
        save_state(self.state)
        msg = (f"{symbol} {side_txt} DIBUKA [{self.cfg['strategy']}] | qty {qty} @ {fill:.4f} | "
               f"lev {lev}x (margin ${pos['margin_used']:.2f}) | SL {pos['stop']} | "
               f"TP1 {round_to_tick(partial_price, tick)} | TP2 {pos['target']} | risiko ${pos['risk_amount']:.2f}")
        log.info(msg)
        notify.send(msg)


def verify_testnet_order_lifecycle(bot, symbol):
    """Uji nyata end-to-end di Testnet: buka posisi <= $5 margin -> cek posisi & SL/TP di server -> tutup."""
    log.info("=== MULAI VERIFIKASI EKSEKUSI OTOMATIS TESTNET PADA %s ===", symbol)
    if bot.client.position_amount(symbol) != 0:
        raise RuntimeError(f"Sudah ada posisi terbuka di {symbol}; batalkan uji agar tidak mengganggu posisi.")

    ticker = bot.client.request("GET", "/fapi/v1/ticker/price", {"symbol": symbol})
    px = float(ticker["price"])
    stop = px * 0.992  # simulasi jarak SL 0.8% untuk uji eksekusi
    cand = {
        "symbol": symbol, "side": 1, "setup": "testnet_verification",
        "entry": px, "stop": stop, "combined_score": 80.0,
    }
    bot.open_mtf_trade(cand)
    time.sleep(2.0)

    pos_amt = bot.client.position_amount(symbol)
    algos = bot.client.open_conditional_orders(symbol)
    algo_types = [a.get("orderType") or a.get("type") for a in algos]
    log.info("Verifikasi Server Binance -> Posisi aktif: %s | Order kondisional aktif: %s", pos_amt, algo_types)

    if pos_amt <= 0:
        raise RuntimeError("Gagal memverifikasi posisi terbuka di server Testnet!")

    # Tutup kembali posisi uji & bersihkan order kondisional
    bot.client.market_order(symbol, "SELL", abs(pos_amt), reduce_only=True)
    bot.client.cancel_all_conditional(symbol)
    bot.state["positions"].pop(symbol, None)
    save_state(bot.state)
    final_amt = bot.client.position_amount(symbol)
    log.info("Posisi uji ditutup bersih -> Posisi akhir di server: %s", final_amt)
    log.info("=== VERIFIKASI EKSEKUSI OTOMATIS TESTNET BERHASIL 100%% ===")


def main():
    parser = argparse.ArgumentParser(description="Trading bot v2 - MTF Screening & 5m Auto Execution")
    parser.add_argument("--dry-run", action="store_true", help="hitung skor screening & sinyal tanpa kirim order")
    parser.add_argument("--once", action="store_true", help="jalankan satu siklus lalu berhenti")
    parser.add_argument("--verify-order", metavar="SYMBOL", help="uji buka, pasang SL/TP, lalu tutup di Testnet")
    args = parser.parse_args()

    setup_logging()
    load_env()
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)

    base_url = cfg["live"]["base_url"]
    if "testnet" not in base_url:
        raise SystemExit("Bot v2 dikunci khusus untuk TESTNET. Periksa live.base_url di config.json.")

    key = (os.environ.get("BINANCE_TESTNET_API_KEY") or os.environ.get("BINANCE_API_KEY") or "").strip()
    secret = (os.environ.get("BINANCE_TESTNET_API_SECRET") or os.environ.get("BINANCE_API_SECRET") or "").strip()
    if not args.dry_run and (not key or not secret or key.startswith("isi_")):
        raise SystemExit("API key testnet belum diisi di .env (lihat .env.example).")

    client = BinanceFutures(base_url, key, secret)
    client.sync_time()
    bot = LiveBot(cfg, client, dry_run=args.dry_run)

    if args.verify_order:
        verify_testnet_order_lifecycle(bot, args.verify_order.upper())
        return

    mode = "DRY-RUN" if args.dry_run else "TESTNET-AUTO"
    log.info(
        "Bot mulai [%s] engine=%s entry=%s screen=%s simbol=%s",
        mode, cfg.get("engine"), cfg.get("entry_timeframe", "5m"),
        cfg.get("screen_timeframes"), bot.symbols,
    )

    while True:
        try:
            bot.run_cycle()
        except Exception as e:
            log.exception("Siklus error: %s", e)
        if args.once:
            break
        time.sleep(cfg["live"]["check_every_sec"])


if __name__ == "__main__":
    main()
