"""Manajemen risiko - dipakai SAMA PERSIS oleh backtest dan testnet.

Prinsip:
1. Ukuran posisi dihitung dari jarak Stop Loss (risiko tetap % equity), bukan leverage.
2. Leverage hanya batas atas notional (supaya likuidasi jauh di luar stop).
3. Berhenti trading hari itu kalau rugi harian >= N R atau kalah beruntun >= N kali.
"""
import math


def floor_to_step(value, step):
    """Bulatkan ke bawah sesuai kelipatan step (mis. qty 0.0137 step 0.001 -> 0.013)."""
    return math.floor(value / step + 1e-9) * step


def position_size(equity, entry, stop, risk_pct, max_leverage, qty_step, min_qty, min_notional):
    """Hitung jumlah unit (qty). Return 0 kalau trade tidak layak diambil."""
    distance = abs(entry - stop)
    if equity <= 0 or distance <= 0:
        return 0.0
    risk_amount = equity * risk_pct / 100.0
    qty = risk_amount / distance
    max_qty = equity * max_leverage / entry  # batas notional
    qty = floor_to_step(min(qty, max_qty), qty_step)
    qty = round(qty, 10)
    if qty < min_qty or qty * entry < min_notional:
        return 0.0
    return qty


def update_chandelier_trail(pos, high, low, bar_atr, exits):
    """Geser Stop Loss searah profit (Chandelier Exit) saat candle ditutup.
    Return harga SL baru jika bergeser, atau None jika tidak berubah."""
    trail_mult = exits.get("trail_atr_mult")
    if not trail_mult or not bar_atr or math.isnan(bar_atr):
        return None
    after_r = exits.get("trail_after_r", 1.5)
    init_dist = abs(pos["entry"] - pos["initial_stop"])
    side = pos["side"]
    peak = pos.get("peak", pos["entry"])

    if side == 1:
        peak = max(peak, high)
        pos["peak"] = peak
        if (peak - pos["entry"]) >= after_r * init_dist:
            candidate = peak - trail_mult * bar_atr
            if candidate > pos["stop"]:
                pos["stop"] = candidate
                return candidate
    else:
        peak = min(peak, low)
        pos["peak"] = peak
        if (pos["entry"] - peak) >= after_r * init_dist:
            candidate = peak + trail_mult * bar_atr
            if candidate < pos["stop"]:
                pos["stop"] = candidate
                return candidate
    return None


class RiskGuard:
    """Rem darurat harian: batas rugi harian (dalam R) dan batas kalah beruntun."""

    def __init__(self, daily_loss_limit_r, max_consecutive_losses):
        self.daily_loss_limit_r = daily_loss_limit_r
        self.max_consecutive_losses = max_consecutive_losses
        self.day = None
        self.day_r = 0.0
        self.consecutive_losses = 0
        self.paused_day = None

    def _roll_day(self, day):
        if day != self.day:
            self.day = day
            self.day_r = 0.0
            if self.paused_day is not None and self.paused_day != day:
                self.paused_day = None
                self.consecutive_losses = 0

    def can_open(self, day):
        """day = tanggal UTC dalam string 'YYYY-MM-DD'."""
        self._roll_day(day)
        return self.paused_day is None

    def on_trade_closed(self, r_multiple, day):
        self._roll_day(day)
        self.day_r += r_multiple
        if r_multiple < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        if (self.day_r <= -self.daily_loss_limit_r
                or self.consecutive_losses >= self.max_consecutive_losses):
            self.paused_day = day

    # --- simpan / muat (dipakai mode testnet) ---
    def to_dict(self):
        return {"day": self.day, "day_r": self.day_r,
                "consecutive_losses": self.consecutive_losses,
                "paused_day": self.paused_day}

    def load_dict(self, data):
        self.day = data.get("day")
        self.day_r = data.get("day_r", 0.0)
        self.consecutive_losses = data.get("consecutive_losses", 0)
        self.paused_day = data.get("paused_day")
