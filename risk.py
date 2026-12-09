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


def position_size(equity, entry, stop, risk_pct, max_leverage, qty_step, min_qty, min_notional,
                  fixed_margin_usdt=None, min_leverage=10, max_stop_roe_pct=65.0):
    """Hitung jumlah unit (qty). Jika fixed_margin_usdt diisi (mis. $5), gunakan margin tetap <= $5.
    Return 0.0 kalau trade tidak memenuhi minimum atau keamanan bursa."""
    distance = abs(entry - stop)
    if equity <= 0 or entry <= 0 or distance <= 0:
        return 0.0

    if fixed_margin_usdt and fixed_margin_usdt > 0:
        plan = size_fixed_margin(
            equity, entry, stop, fixed_margin_usdt,
            min_leverage=min_leverage, max_leverage=max_leverage,
            max_stop_roe_pct=max_stop_roe_pct,
            qty_step=qty_step, min_qty=min_qty, min_notional=min_notional,
        )
        return plan["qty"] if plan else 0.0

    risk_amount = equity * risk_pct / 100.0
    qty = risk_amount / distance
    max_qty = equity * max_leverage / entry  # batas notional
    qty = floor_to_step(min(qty, max_qty), qty_step)
    qty = round(qty, 10)
    if qty < min_qty or qty * entry < min_notional:
        return 0.0
    return qty


def size_fixed_margin(equity, entry, stop, margin_usdt, min_leverage=10, max_leverage=20,
                      max_stop_roe_pct=65.0, qty_step=0.001, min_qty=0.001, min_notional=5.0):
    """Hitung ukuran posisi & leverage aman untuk entry margin tetap (mis. $5 per trade)."""
    distance = abs(entry - stop)
    if equity <= 0 or entry <= 0 or distance <= 0:
        return None
    margin = min(float(margin_usdt), equity * 0.95)
    if margin <= 0:
        return None

    stop_pct = distance / entry
    safe_lev = max(1, int(math.floor(max_stop_roe_pct / max(stop_pct * 100.0, 0.05))))
    lev = min(int(min_leverage), safe_lev, int(max_leverage))
    if lev < 1:
        return None

    need_notional = max(float(min_notional), float(min_qty) * entry)
    if margin * lev < need_notional:
        needed = int(math.ceil(need_notional / margin * 1.02))
        if needed > min(int(max_leverage), safe_lev):
            return None
        lev = needed

    raw_qty = (margin * lev) / entry
    qty = round(floor_to_step(raw_qty, qty_step), 10)
    if qty < min_qty or qty * entry < min_notional:
        # Coba naikkan 1 tingkat leverage jika masih dalam batas aman karena pembulatan qty_step
        if lev + 2 <= min(int(max_leverage), safe_lev):
            lev += 2
            qty = round(floor_to_step((margin * lev) / entry, qty_step), 10)
        if qty < min_qty or qty * entry < min_notional:
            return None

    actual_margin = (qty * entry) / lev
    return {
        "qty": qty,
        "leverage": lev,
        "margin_used": round(actual_margin, 4),
        "risk_usdt": round(qty * distance, 4),
        "stop_roe_pct": round((qty * distance) / actual_margin * 100.0, 1) if actual_margin else 0.0,
    }


def choose_leverage_and_size(equity, entry, stop, spec, risk_cfg, roe_cfg, score=75.0):
    """Pilih leverage otomatis (maks 35x) & ukuran koin dengan batas margin <= $5 per posisi.

    Logika pemilihan leverage:
    - Target profit ROE berada di rentang 25-35% (titik tengah 30%).
    - Agar target 30% ROE tetap setara ~2R dari jarak Stop Loss struktural,
      leverage ideal dihitung dari: target_roe / (target_rr * stop_pct).
    - Dijaga ketat agar kerugian saat kena SL tidak melebihi max_stop_roe_pct (55% ROE),
      sehingga likuidasi Isolated Margin (~90% ROE) selalu jauh di luar SL.
    Return dict {qty, leverage, margin_used, target_roe_pct, target_price, stop_roe_pct, risk_usdt}
    atau None jika order tidak memenuhi syarat minimum atau keamanan bursa.
    """
    stop_dist = abs(entry - stop)
    if equity <= 0 or entry <= 0 or stop_dist <= 0:
        return None

    stop_pct = stop_dist / entry
    min_lev = int(risk_cfg.get("min_leverage", 10))
    max_lev = int(risk_cfg.get("max_leverage", 35))
    max_margin = min(float(risk_cfg.get("max_margin_usdt", 5.0)), equity * 0.45)
    if max_margin <= 0:
        return None

    # Sesuaikan target ROE dalam koridor 25% - 35% berdasarkan skor konfluensi
    roe_lo = float(roe_cfg.get("target_roe_low_pct", 25.0))
    roe_hi = float(roe_cfg.get("target_roe_high_pct", 35.0))
    if score >= 82:
        target_roe = roe_hi        # setup sangat kuat -> kejar 35% ROE
    elif score >= 70:
        target_roe = float(roe_cfg.get("target_roe_pct", 30.0))
    else:
        target_roe = roe_lo        # setup standar -> kunci di 25% ROE

    desired_rr = float(risk_cfg.get("target_rr_for_leverage", 2.0))
    ideal_lev = round(target_roe / max(desired_rr * stop_pct * 100.0, 0.05))
    lev = max(min_lev, min(max_lev, int(ideal_lev)))

    # Batasi leverage agar saat kena SL tidak terlalu dekat dengan likuidasi
    max_stop_roe = float(risk_cfg.get("max_stop_roe_pct", 55.0))
    safe_max_lev = int(math.floor(max_stop_roe / max(stop_pct * 100.0, 0.01)))
    if safe_max_lev < min_lev:
        return None  # stop terlalu lebar untuk leverage minimum
    lev = min(lev, safe_max_lev, max_lev)

    # Pastikan memenuhi min_notional exchange dengan margin <= $5 (naikkan lev hanya jika tetap aman)
    min_notional = float(spec["min_notional"])
    min_qty = float(spec["min_qty"])
    qty_step = float(spec["qty_step"])
    need_notional = max(min_notional, min_qty * entry)

    if max_margin * lev < need_notional:
        needed_lev = int(math.ceil(need_notional / max_margin))
        if needed_lev > min(max_lev, safe_max_lev):
            return None  # tidak bisa mencapai min_notional secara aman dengan margin $5
        lev = needed_lev

    # Hitung ukuran koin dibatasi oleh margin maksimal ($5) DAN batas risiko % saldo
    max_risk_usdt = max(equity * float(risk_cfg.get("risk_per_trade_pct", 1.0)) / 100.0, max_margin * 0.35)
    qty_by_margin = (max_margin * lev) / entry
    qty_by_risk = max_risk_usdt / stop_dist
    raw_qty = min(qty_by_margin, qty_by_risk)

    # Jika dibatasi qty_by_risk membuat di bawah min_notional tetapi qty_by_margin mencukupi & aman, pakai min_notional
    if raw_qty * entry < need_notional <= qty_by_margin * entry:
        if (need_notional / entry) * stop_dist <= max_margin * (max_stop_roe / 100.0):
            raw_qty = need_notional / entry * 1.01

    qty = round(floor_to_step(raw_qty, qty_step), 10)
    if qty < min_qty or qty * entry < min_notional:
        return None

    notional = qty * entry
    margin_used = notional / lev
    if margin_used > max_margin + 1e-6:
        return None

    stop_roe_pct = (stop_dist * qty) / margin_used * 100.0
    if stop_roe_pct > max_stop_roe + 1.0:
        return None

    return {
        "qty": qty,
        "leverage": lev,
        "margin_used": round(margin_used, 4),
        "target_roe_pct": round(target_roe, 1),
        "stop_roe_pct": round(stop_roe_pct, 1),
        "risk_usdt": round(qty * stop_dist, 4),
    }


def calc_roe_pct(entry, current_price, qty, side, leverage):
    """Hitung persentase ROE terhadap margin awal seperti di panel Binance Futures."""
    if entry <= 0 or qty <= 0 or leverage <= 0:
        return 0.0
    margin = (entry * qty) / leverage
    unrealized = (current_price - entry) * qty * side
    return (unrealized / margin) * 100.0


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
