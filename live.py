"""Mode TESTNET: menjalankan strategi secara real-time di Binance Futures Testnet.

Alur tiap siklus:
1. Rekonsiliasi: cocokkan catatan bot dengan posisi asli di exchange
   (deteksi SL/TP yang sudah terisi, geser SL ke breakeven setelah partial TP).
2. Saat candle baru ditutup: hitung sinyal dengan fungsi strategi yang SAMA
   dengan backtest, cek rem risiko, lalu buka posisi.
3. Setiap posisi langsung diberi STOP_MARKET + TAKE_PROFIT_MARKET di server
   Binance, jadi tetap terlindungi walau bot/laptop mati.

Contoh:
    python live.py --dry-run --once   # cek koneksi & sinyal, TANPA order
    python live.py                    # jalan terus di testnet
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
import notify
from binance_client import BinanceError, BinanceFutures
from risk import RiskGuard, floor_to_step, position_size, update_chandelier_trail
from strategies import STRATEGIES, resolve_exits

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state_live.json")
LOG_DIR = os.path.join(HERE, "logs")
INTERVAL_MS = {"1h": 3_600_000, "4h": 14_400_000}
MAX_SIGNAL_AGE_MS = 10 * 60 * 1000  # sinyal dari candle yang tutup > 10 menit lalu diabaikan

log = logging.getLogger("live")


# ---------------------------------------------------------------------------
# Utilitas
# ---------------------------------------------------------------------------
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
    root.setLevel(logging.INFO)
    file_handler = logging.FileHandler(os.path.join(LOG_DIR, "live.log"), encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    logging.getLogger("binance").setLevel(logging.WARNING)  # detail API cukup di level warning


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"positions": {}, "guard": {}, "last_bar": {}, "foreign": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)  # tulis atomik: file tidak korup kalau bot mati di tengah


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


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class LiveBot:
    def __init__(self, cfg, client, dry_run=False):
        self.cfg = cfg
        self.client = client
        self.dry_run = dry_run
        self.symbols = list(cfg["symbols"])
        self.strategy = STRATEGIES[cfg["strategy"]]
        self.exits = resolve_exits(cfg)
        self.state = load_state()
        risk_cfg = cfg["risk"]
        self.guard = RiskGuard(risk_cfg["daily_loss_limit_r"], risk_cfg["max_consecutive_losses"])
        self.guard.load_dict(self.state.get("guard", {}))
        self.specs = self._load_specs()

    def _load_specs(self):
        """Aturan order (tick, step, minimum) diambil langsung dari exchange."""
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
            raise RuntimeError(f"Simbol tidak ada di exchange: {missing}")
        return specs

    def now_ms(self):
        return int(time.time() * 1000) + self.client.time_offset_ms

    # ------------------------------------------------------------- siklus
    def run_cycle(self):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for symbol in self.symbols:
            try:
                self.reconcile(symbol, day)
            except BinanceError as e:
                log.error("%s: rekonsiliasi gagal: %s", symbol, e)
        for symbol in self.symbols:
            try:
                self.check_signal(symbol, day)
            except BinanceError as e:
                log.error("%s: cek sinyal gagal: %s", symbol, e)
        if not self.dry_run:
            self.state["guard"] = self.guard.to_dict()
            save_state(self.state)

    # ------------------------------------------------------- rekonsiliasi
    def reconcile(self, symbol, day):
        if self.dry_run:
            return
        pos = self.state["positions"].get(symbol)
        amount = self.client.position_amount(symbol)

        if pos is None:
            if amount != 0:
                if not self.state["foreign"].get(symbol):
                    log.warning("%s: ada posisi %.6f yang bukan dari bot - bot tidak akan "
                                "trading di simbol ini sampai posisinya ditutup.", symbol, amount)
                self.state["foreign"][symbol] = True
            else:
                self.state["foreign"].pop(symbol, None)
            return

        if amount == 0:
            self._on_position_closed(symbol, pos, day)
            return

        # Partial TP terisi -> pindahkan SL ke breakeven
        step = self.specs[symbol]["qty_step"]
        if not pos["partial_done"] and pos.get("tp1_id") and abs(amount) < pos["qty"] - step / 2:
            pos["partial_done"] = True
            log.info("%s: partial TP terisi (sisa %.6f)", symbol, abs(amount))
            if self.exits.get("breakeven_after_partial"):
                self._move_stop(symbol, pos, pos["entry"])
            notify.send(f"{symbol}: partial TP terisi, SL dipindah ke breakeven")

    def _move_stop(self, symbol, pos, new_stop):
        close_side = "SELL" if pos["side"] == 1 else "BUY"
        price = round_to_tick(new_stop, self.specs[symbol]["tick_size"])
        new = self.client.conditional_order(symbol, close_side, "STOP_MARKET", price, close_position=True)
        if pos.get("sl_id"):
            self.client.cancel_conditional(symbol, pos["sl_id"])
        pos["sl_id"] = new.get("algoId")
        pos["stop"] = price
        log.info("%s: SL dipindah ke %s", symbol, price)

    def _on_position_closed(self, symbol, pos, day):
        self.client.cancel_all_conditional(symbol)
        trades = self.client.user_trades(symbol, pos["open_ms"])
        pnl = sum(float(t["realizedPnl"]) - float(t["commission"]) for t in trades)
        r_mult = pnl / pos["risk_amount"] if pos["risk_amount"] else 0.0
        self.guard.on_trade_closed(r_mult, day)
        del self.state["positions"][symbol]

        side = "LONG" if pos["side"] == 1 else "SHORT"
        msg = f"{symbol} {side} DITUTUP | P&L {pnl:+.2f} USDT ({r_mult:+.2f}R)"
        log.info(msg)
        notify.send(msg)
        journal({
            "close_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "symbol": symbol, "side": side, "entry": pos["entry"], "initial_stop": pos["initial_stop"],
            "target": pos["target"], "qty": pos["qty"], "pnl": round(pnl, 4), "r": round(r_mult, 3),
        })
        if not self.guard.can_open(day):
            log.warning("Rem risiko aktif: tidak ada trade baru sampai hari UTC berikutnya.")

    # -------------------------------------------------------------- sinyal
    def _closed_candles(self, symbol):
        tf = self.cfg["timeframe"]
        raw = self.client.klines(symbol, tf, self.cfg["live"]["kline_limit"])
        df = pd.DataFrame([r[:6] for r in raw], columns=["time", "open", "high", "low", "close", "volume"])
        df = df.astype(float)
        df["close_ms"] = df["time"] + INTERVAL_MS[tf]
        df = df[df["close_ms"] <= self.now_ms()]  # buang candle yang belum tutup
        df.index = pd.to_datetime(df["time"].astype("int64"), unit="ms", utc=True)
        return df

    def check_signal(self, symbol, day):
        df = self._closed_candles(symbol)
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
                pos["stop"] = old_stop  # kembalikan jika API gagal
                self._move_stop(symbol, pos, new_stop)

        sig = self.strategy(ohlcv, self.cfg["htf_timeframe"]).iloc[-1]
        age = self.now_ms() - df["close_ms"].iloc[-1]
        price = float(df["close"].iloc[-1])
        log.info("%s candle %s close %.4f -> sinyal %s", symbol, last_time, price, int(sig["signal"]))

        if sig["signal"] == 0:
            return
        if age > MAX_SIGNAL_AGE_MS:
            log.info("%s: sinyal kedaluwarsa (candle tutup %.0f menit lalu) - dilewati", symbol, age / 60000)
            return
        if symbol in self.state["positions"] or self.state["foreign"].get(symbol):
            return
        if len(self.state["positions"]) >= self.cfg["risk"]["max_open_positions"]:
            log.info("%s: slot posisi penuh - dilewati", symbol)
            return
        if not self.guard.can_open(day):
            log.info("%s: rem risiko aktif - dilewati", symbol)
            return
        self.open_trade(symbol, int(sig["signal"]), float(sig["stop"]), sig["target"], price)

    # --------------------------------------------------------------- order
    def open_trade(self, symbol, side, stop, target, ref_price):
        spec, risk_cfg, exits = self.specs[symbol], self.cfg["risk"], self.exits
        equity = self.client.usdt_balance() if not self.dry_run else 1000.0
        qty = position_size(equity, ref_price, stop, risk_cfg["risk_per_trade_pct"],
                            risk_cfg["max_leverage"], spec["qty_step"], spec["min_qty"],
                            spec["min_notional"])
        side_txt = "LONG" if side == 1 else "SHORT"
        if qty == 0:
            log.info("%s: qty di bawah minimum exchange - dilewati", symbol)
            return
        if self.dry_run:
            log.info("DRY-RUN %s %s qty %s @~%.4f SL %.4f (tidak ada order dikirim)",
                     symbol, side_txt, qty, ref_price, stop)
            return

        self.client.set_isolated(symbol)
        self.client.set_leverage(symbol, risk_cfg["max_leverage"])
        open_side, close_side = ("BUY", "SELL") if side == 1 else ("SELL", "BUY")
        res = self.client.market_order(symbol, open_side, qty)
        fill = float(res.get("avgPrice") or 0) or ref_price
        qty = float(res.get("executedQty") or qty)
        open_ms = int(res.get("updateTime") or self.now_ms()) - 1000

        distance = (fill - stop) * side
        if pd.isna(target):
            target = fill + side * exits["take_profit_r"] * distance
        if distance <= 0 or (target - fill) * side <= 0:
            log.warning("%s: harga fill %.4f sudah melewati stop/target - tutup lagi", symbol, fill)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            return

        tick = spec["tick_size"]
        try:
            sl = self.client.conditional_order(symbol, close_side, "STOP_MARKET",
                                               round_to_tick(stop, tick), close_position=True)
        except BinanceError as e:
            log.error("%s: GAGAL pasang SL (%s) - posisi ditutup demi keamanan", symbol, e)
            self.client.market_order(symbol, close_side, qty, reduce_only=True)
            notify.send(f"{symbol}: gagal pasang SL, posisi ditutup")
            return

        pos = {
            "side": side, "entry": fill, "stop": stop, "initial_stop": stop,
            "target": float(target), "qty": qty, "risk_amount": qty * distance,
            "peak": fill, "open_ms": open_ms, "partial_done": False,
            "sl_id": sl.get("algoId"), "tp1_id": None, "tp2_id": None,
        }

        partial_price = fill + side * exits["partial_at_r"] * distance
        part_qty = round(floor_to_step(qty * exits["partial_fraction"], spec["qty_step"]), 10)
        try:
            if (partial_price - fill) * side < (target - fill) * side and part_qty >= spec["min_qty"]:
                tp1 = self.client.conditional_order(symbol, close_side, "TAKE_PROFIT_MARKET",
                                                    round_to_tick(partial_price, tick), qty=part_qty)
                pos["tp1_id"] = tp1.get("algoId")
            tp2 = self.client.conditional_order(symbol, close_side, "TAKE_PROFIT_MARKET",
                                                round_to_tick(target, tick), close_position=True)
            pos["tp2_id"] = tp2.get("algoId")
        except BinanceError as e:
            log.warning("%s: TP gagal dipasang (%s) - posisi tetap dilindungi SL", symbol, e)

        self.state["positions"][symbol] = pos
        save_state(self.state)
        msg = (f"{symbol} {side_txt} DIBUKA qty {qty} @ {fill:.4f} | SL {stop:.4f} | "
               f"TP {target:.4f} | risiko {pos['risk_amount']:.2f} USDT")
        log.info(msg)
        notify.send(msg)


def main():
    parser = argparse.ArgumentParser(description="Trading bot v2 - mode testnet")
    parser.add_argument("--dry-run", action="store_true", help="hitung sinyal saja, tanpa order")
    parser.add_argument("--once", action="store_true", help="jalankan satu siklus lalu berhenti")
    args = parser.parse_args()

    setup_logging()
    load_env()
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)

    base_url = cfg["live"]["base_url"]
    if "testnet" not in base_url:
        raise SystemExit("Bot v2 hanya boleh dijalankan di TESTNET. Cek live.base_url di config.json.")

    key = (os.environ.get("BINANCE_TESTNET_API_KEY") or os.environ.get("BINANCE_API_KEY") or "").strip()
    secret = (os.environ.get("BINANCE_TESTNET_API_SECRET") or os.environ.get("BINANCE_API_SECRET") or "").strip()
    if not args.dry_run and (not key or not secret or key.startswith("isi_")):
        raise SystemExit("API key testnet belum diisi di .env (lihat .env.example).")

    client = BinanceFutures(base_url, key, secret)
    client.sync_time()
    bot = LiveBot(cfg, client, dry_run=args.dry_run)
    mode = "DRY-RUN" if args.dry_run else "TESTNET"
    log.info("Bot mulai [%s] strategi=%s tf=%s simbol=%s",
             mode, cfg["strategy"], cfg["timeframe"], bot.symbols)

    while True:
        try:
            bot.run_cycle()
        except Exception as e:  # jangan sampai satu error mematikan bot
            log.exception("Siklus error: %s", e)
        if args.once:
            break
        time.sleep(cfg["live"]["check_every_sec"])


if __name__ == "__main__":
    main()
