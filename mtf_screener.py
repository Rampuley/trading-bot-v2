"""Mesin Multi-Timeframe (MTF) Screening & Pemilihan Setup Entry 5 Menit.

Alur kerja otomatis:
1. Screening 4 Timeframe (30m, 45m, 1h, 4h):
   - Menilai arah & kekuatan tren tiap timeframe (EMA20, EMA50, ADX).
   - Menganalisis kualitas Volume (RVOL = rasio volume terhadap rata-rata 20 candle,
     serta dominasi volume beli vs jual).
   - Catatan teknis: Binance tidak menyediakan endpoint native '45m', sehingga candle
     45m dibentuk otomatis secara presisi dari agregasi candle 5m/15m yang sudah tutup.
2. Pemilihan Setup di Timeframe Entry (5m):
   - ema_pullback    : EMA20/50 searah tren MTF + harga 5m pullback ke EMA20 lalu memantul dengan volume.
   - liquidity_sweep : Stop hunt menembus swing high/low 5m lalu tutup kembali (reclaim) disertai lonjakan volume.
   - rsi_divergence  : Bullish/Bearish RSI(14) divergence pada struktur swing 5m + konfirmasi candle & volume.
   - volume_breakout : Penembusan kanal Donchian 20-bar di 5m searah MTF dengan ledakan volume (RVOL >= 1.5x).
3. Validasi Ulang Posisi Terbuka (untuk aturan Early Exit >= 15% ROE):
   - Mengecek apakah struktur MTF & momentum 5m masih mendukung posisi; jika setup sudah
     batal/patah saat ROE >= 15%, bot langsung mengunci profit.
"""
import numpy as np
import pandas as pd

import indicators as ind

SCREEN_TIMEFRAMES = ("30min", "45min", "1h", "4h")


def resample_closed(df_5m, rule, ref_time=None):
    """Bentuk candle timeframe lebih besar (30m, 45m, 1h, 4h) HANYA dari candle yang sudah selesai."""
    agg = df_5m.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    cutoff = ref_time if ref_time is not None else (df_5m.index[-1] + pd.Timedelta("5min"))
    finished = agg[agg.index + pd.Timedelta(rule) <= cutoff]
    return finished


def analyze_volume(df, period=20):
    """Analisis volume: RVOL (rasio thd rata-rata) dan tekanan beli/jual 5 candle terakhir."""
    if len(df) < period + 2:
        return {"rvol": 1.0, "pressure": 0, "climax": False}
    vol = df["volume"]
    avg_vol = float(vol.iloc[-period - 1:-1].mean())
    last_vol = float(vol.iloc[-1])
    rvol = last_vol / avg_vol if avg_vol > 0 else 1.0

    recent = df.iloc[-5:]
    up_vol = float(recent.loc[recent["close"] >= recent["open"], "volume"].sum())
    dn_vol = float(recent.loc[recent["close"] < recent["open"], "volume"].sum())
    total = up_vol + dn_vol
    buy_share = up_vol / total if total > 0 else 0.5
    pressure = 1 if buy_share >= 0.60 else (-1 if buy_share <= 0.40 else 0)
    return {
        "rvol": round(rvol, 2),
        "buy_share_pct": round(buy_share * 100, 1),
        "pressure": pressure,
        "climax": rvol >= 1.8,
    }


def score_single_tf(df_tf):
    """Beri arah (+1 bull, -1 bear, 0 netral) dan skor kekuatan (0-25) untuk satu timeframe."""
    if len(df_tf) < 55:
        return 0, 0.0, {}
    close = df_tf["close"]
    e20 = ind.ema(close, 20).iloc[-1]
    e50 = ind.ema(close, 50).iloc[-1]
    adx_s = ind.adx(df_tf, 14)
    adx_val = float(adx_s.iloc[-1]) if pd.notna(adx_s.iloc[-1]) else 15.0
    rsi_val = float(ind.rsi(close, 14).iloc[-1])
    px = float(close.iloc[-1])

    if pd.isna(e20) or pd.isna(e50):
        return 0, 0.0, {}

    if px > e20 and e20 > e50:
        direction = 1
    elif px < e20 and e20 < e50:
        direction = -1
    elif px > e50:
        direction = 1
    elif px < e50:
        direction = -1
    else:
        direction = 0

    # Skor kualitas per TF (maks 25 poin x 4 TF = 100 poin)
    pts = 10.0 if (direction == 1 and px > e20 > e50) or (direction == -1 and px < e20 < e50) else 5.0
    if adx_val >= 25:
        pts += 10.0
    elif adx_val >= 18:
        pts += 6.0
    else:
        pts += 2.0

    if (direction == 1 and 48 <= rsi_val <= 72) or (direction == -1 and 28 <= rsi_val <= 52):
        pts += 5.0
    elif (direction == 1 and rsi_val > 78) or (direction == -1 and rsi_val < 22):
        pts += 1.0  # terlalu jenuh
    else:
        pts += 3.0

    return direction, round(pts, 1), {
        "dir": "LONG" if direction == 1 else ("SHORT" if direction == -1 else "NETRAL"),
        "adx": round(adx_val, 1),
        "rsi": round(rsi_val, 1),
        "score": round(pts, 1),
    }


def screen_symbol_mtf(df_5m, df_4h=None, ref_time=None):
    """Jalankan screening 30m, 45m, 1h, dan 4h + analisis volume."""
    frames = {
        "30m": resample_closed(df_5m, "30min", ref_time),
        "45m": resample_closed(df_5m, "45min", ref_time),
        "1h": resample_closed(df_5m, "1h", ref_time),
        "4h": df_4h if df_4h is not None and len(df_4h) >= 55 else resample_closed(df_5m, "4h", ref_time),
    }
    weights = {"30m": 0.20, "45m": 0.20, "1h": 0.25, "4h": 0.35}
    tf_details = {}
    bull_score = 0.0
    bear_score = 0.0
    aligned_bull = 0
    aligned_bear = 0

    for label, dtf in frames.items():
        d, pts, info = score_single_tf(dtf)
        tf_details[label] = info or {"dir": "NETRAL", "adx": 0.0, "rsi": 50.0, "score": 0.0}
        w = weights[label] * 4.0  # normalisasi ke total 100
        if d == 1:
            bull_score += pts * w
            aligned_bull += 1
        elif d == -1:
            bear_score += pts * w
            aligned_bear += 1

    vol_5m = analyze_volume(df_5m, 20)
    vol_1h = analyze_volume(frames["1h"], 20) if len(frames["1h"]) >= 22 else vol_5m

    bias = 1 if bull_score >= bear_score else -1
    raw_score = max(bull_score, bear_score)
    aligned_count = aligned_bull if bias == 1 else aligned_bear

    # Bonus/penalti konfirmasi volume
    vol_bonus = 0.0
    if vol_5m["rvol"] >= 1.2 and vol_5m["pressure"] == bias:
        vol_bonus += 8.0
    elif vol_1h["pressure"] == bias:
        vol_bonus += 4.0
    elif vol_5m["pressure"] == -bias and vol_5m["rvol"] >= 1.5:
        vol_bonus -= 8.0

    total_score = round(max(0.0, min(100.0, raw_score + vol_bonus)), 1)
    return {
        "bias": bias,
        "bias_label": "LONG" if bias == 1 else "SHORT",
        "score": total_score,
        "aligned_tfs": aligned_count,
        "timeframes": tf_details,
        "volume": {
            "rvol_5m": vol_5m["rvol"],
            "rvol_1h": vol_1h["rvol"],
            "buy_share_pct": vol_5m.get("buy_share_pct", 50.0),
            "pressure": vol_5m["pressure"],
        },
    }


# ---------------------------------------------------------------------------
# Detektor 4 Setup Entry pada Timeframe 5 Menit
# ---------------------------------------------------------------------------
def _detect_ema_pullback(df_5m, side, atr_val, vol_info):
    """Setup 1: EMA20 & EMA50 searah tren MTF, harga koreksi dalam ke area EMA50 lalu pantul bervolume."""
    c = df_5m["close"]
    o = df_5m["open"]
    h = df_5m["high"]
    l = df_5m["low"]
    e20 = ind.ema(c, 20)
    e50 = ind.ema(c, 50)
    rsi_val = float(ind.rsi(c, 14).iloc[-1])

    if pd.isna(e20.iloc[-1]) or pd.isna(e50.iloc[-1]):
        return None

    px = float(c.iloc[-1])
    op = float(o.iloc[-1])
    e20_now = float(e20.iloc[-1])
    e50_now = float(e50.iloc[-1])
    body = abs(px - op)
    rng = max(float(h.iloc[-1] - l.iloc[-1]), 1e-9)
    vol_ok = vol_info["rvol_5m"] >= 1.25 and vol_info["pressure"] == side and (body / rng) >= 0.50

    if side == 1:
        touched_deep = float(l.iloc[-3:].min()) <= e50_now * 1.0015
        if e20_now > e50_now and touched_deep and px > e20_now and px > op and 40 <= rsi_val <= 62 and vol_ok:
            swing_lo = float(l.iloc[-10:].min())
            stop = min(swing_lo - 0.3 * atr_val, px - 1.5 * atr_val)
            stop = max(stop, px - 3.0 * atr_val)
            return {"setup": "ema_pullback", "quality": 83.0 + min(12.0, vol_info["rvol_5m"] * 5), "stop": stop}
    else:
        touched_deep = float(h.iloc[-3:].max()) >= e50_now * 0.9985
        if e20_now < e50_now and touched_deep and px < e20_now and px < op and 38 <= rsi_val <= 60 and vol_ok:
            swing_hi = float(h.iloc[-10:].max())
            stop = max(swing_hi + 0.3 * atr_val, px + 1.5 * atr_val)
            stop = min(stop, px + 3.0 * atr_val)
            return {"setup": "ema_pullback", "quality": 83.0 + min(12.0, vol_info["rvol_5m"] * 5), "stop": stop}
    return None


def _detect_liquidity_sweep(df_5m, side, atr_val, vol_info):
    """Setup 2: Stop hunt / sapuan likuiditas melewati swing 15 candle lalu reclaim bervolume."""
    if len(df_5m) < 25:
        return None
    c = df_5m["close"]
    o = df_5m["open"]
    h = df_5m["high"]
    l = df_5m["low"]
    px, op = float(c.iloc[-1]), float(o.iloc[-1])
    hi_now, lo_now = float(h.iloc[-1]), float(l.iloc[-1])

    prev_window = df_5m.iloc[-18:-1]
    swing_lo = float(prev_window["low"].min())
    swing_hi = float(prev_window["high"].max())
    vol_ok = vol_info["rvol_5m"] >= 1.15

    if side == 1:
        swept = lo_now < swing_lo and px > swing_lo and px > op
        if swept and vol_ok:
            stop = min(lo_now - 0.35 * atr_val, px - 1.4 * atr_val)
            stop = max(stop, px - 3.0 * atr_val)
            return {"setup": "liquidity_sweep", "quality": 86.0 + min(12.0, vol_info["rvol_5m"] * 5), "stop": stop}
    else:
        swept = hi_now > swing_hi and px < swing_hi and px < op
        if swept and vol_ok:
            stop = max(hi_now + 0.35 * atr_val, px + 1.4 * atr_val)
            stop = min(stop, px + 3.0 * atr_val)
            return {"setup": "liquidity_sweep", "quality": 86.0 + min(12.0, vol_info["rvol_5m"] * 5), "stop": stop}
    return None


def _detect_rsi_divergence(df_5m, side, atr_val, vol_info):
    """Setup 3: Bullish/Bearish RSI(14) divergence antara swing terbaru vs swing sebelumnya + konfirmasi candle."""
    if len(df_5m) < 35:
        return None
    c = df_5m["close"]
    o = df_5m["open"]
    h = df_5m["high"]
    l = df_5m["low"]
    r = ind.rsi(c, 14)
    if r.iloc[-25:].isna().any():
        return None

    px, op = float(c.iloc[-1]), float(o.iloc[-1])
    recent_slice = slice(-6, -1)   # 5 candle sebelum candle konfirmasi
    older_slice = slice(-24, -6)   # 18 candle ayunan sebelumnya

    if side == 1 and px > op and vol_info["rvol_5m"] >= 1.0:
        lo_recent = float(l.iloc[recent_slice].min())
        lo_older = float(l.iloc[older_slice].min())
        rsi_recent = float(r.iloc[recent_slice].min())
        rsi_older = float(r.iloc[older_slice].min())
        # Harga Lower Low (atau Double Bottom tipis), RSI Higher Low di area jenuh jual
        if lo_recent <= lo_older * 1.001 and rsi_recent >= rsi_older + 3.0 and rsi_older < 40:
            stop = min(lo_recent - 0.4 * atr_val, px - 1.5 * atr_val)
            stop = max(stop, px - 3.0 * atr_val)
            return {"setup": "rsi_divergence", "quality": 84.0 + min(10.0, (rsi_recent - rsi_older)), "stop": stop}

    if side == -1 and px < op and vol_info["rvol_5m"] >= 1.0:
        hi_recent = float(h.iloc[recent_slice].max())
        hi_older = float(h.iloc[older_slice].max())
        rsi_recent = float(r.iloc[recent_slice].max())
        rsi_older = float(r.iloc[older_slice].max())
        # Harga Higher High, RSI Lower High di area jenuh beli
        if hi_recent >= hi_older * 0.999 and rsi_recent <= rsi_older - 3.0 and rsi_older > 60:
            stop = max(hi_recent + 0.4 * atr_val, px + 1.5 * atr_val)
            stop = min(stop, px + 3.0 * atr_val)
            return {"setup": "rsi_divergence", "quality": 84.0 + min(10.0, (rsi_older - rsi_recent)), "stop": stop}
    return None


def _detect_volume_breakout(df_5m, side, atr_val, vol_info):
    """Setup 4: Breakout Donchian 60 candle (5 jam) pada 5m disertai ledakan volume (RVOL >= 1.8x)."""
    if len(df_5m) < 65 or vol_info["rvol_5m"] < 1.8 or vol_info["pressure"] != side:
        return None
    c = df_5m["close"]
    o = df_5m["open"]
    h = df_5m["high"]
    l = df_5m["low"]
    px, op = float(c.iloc[-1]), float(o.iloc[-1])
    hi60 = float(h.iloc[-61:-1].max())
    lo60 = float(l.iloc[-61:-1].min())
    rng = max(float(h.iloc[-1] - l.iloc[-1]), 1e-9)

    if side == 1 and px > hi60 and px > op and (px - float(l.iloc[-1])) / rng >= 0.70:
        stop = px - 1.8 * atr_val
        return {"setup": "volume_breakout", "quality": 80.0 + min(15.0, vol_info["rvol_5m"] * 5), "stop": stop}
    if side == -1 and px < lo60 and px < op and (float(h.iloc[-1]) - px) / rng >= 0.70:
        stop = px + 1.8 * atr_val
        return {"setup": "volume_breakout", "quality": 80.0 + min(15.0, vol_info["rvol_5m"] * 5), "stop": stop}
    return None


def select_best_entry_5m(df_5m, screen_result, min_screen_score=58.0, min_aligned_tfs=3):
    """Evaluasi semua kandidat setup 5m yang cocok dengan hasil screening MTF,
    lalu pilih satu setup terbaik (atau None jika belum ada yang memenuhi syarat)."""
    if len(df_5m) < 60:
        return None

    side = screen_result["bias"]
    score = screen_result["score"]
    aligned = screen_result["aligned_tfs"]
    vol_info = screen_result["volume"]

    atr_s = ind.atr(df_5m, 14)
    atr_5m_val = float(atr_s.iloc[-1]) if pd.notna(atr_s.iloc[-1]) else 0.0
    df_30m = resample_closed(df_5m, "30min")
    atr_30m = float(ind.atr(df_30m, 14).iloc[-1]) if len(df_30m) >= 16 else atr_5m_val * 2.5
    atr_val = max(atr_5m_val, 0.55 * atr_30m)
    px = float(df_5m["close"].iloc[-1])
    if atr_val <= 0 or px <= 0:
        return None

    candidates = []
    # 3 setup inti berkonfirmasi Volume: EMA Crossover+Pullback, Liquidity Sweep, RSI Divergence
    if score >= min_screen_score and aligned >= min_aligned_tfs:
        for fn in (_detect_ema_pullback, _detect_liquidity_sweep):
            hit = fn(df_5m, side, atr_val, vol_info)
            if hit:
                candidates.append(hit)

    # Reversal divergence & sweep juga boleh saat minimal 2 TF selaras (terutama 4h/1h)
    if score >= (min_screen_score - 5.0) and aligned >= 2:
        div = _detect_rsi_divergence(df_5m, side, atr_val, vol_info)
        if div:
            candidates.append(div)

    if not candidates:
        return None

    best = max(candidates, key=lambda x: x["quality"])
    combined_score = round(0.55 * score + 0.45 * best["quality"], 1)
    return {
        "side": side,
        "setup": best["setup"],
        "entry": px,
        "stop": round(best["stop"], 8),
        "atr_5m": atr_val,
        "combined_score": combined_score,
        "screen_score": score,
        "aligned_tfs": aligned,
        "rvol_5m": vol_info["rvol_5m"],
    }


def check_setup_validity(pos_side, df_5m, df_4h=None, ref_time=None):
    """Cek apakah setup pada posisi terbuka masih valid.
    Dipakai ketika profit posisi sudah mencapai >= 15% ROE:
    bila fungsi ini mengembalikan (False, alasan), bot langsung menutup posisi."""
    if len(df_5m) < 55:
        return True, "data belum cukup"

    screen = screen_symbol_mtf(df_5m, df_4h=df_4h, ref_time=ref_time)
    c = df_5m["close"]
    e20 = float(ind.ema(c, 20).iloc[-1])
    e50 = float(ind.ema(c, 50).iloc[-1])
    rsi_5m = float(ind.rsi(c, 14).iloc[-1])
    px = float(c.iloc[-1])
    vol = screen["volume"]

    # 1. Arah mayoritas MTF (30m/45m/1h/4h) sudah berbalik melawan posisi
    if screen["bias"] != pos_side and screen["aligned_tfs"] >= 3:
        return False, f"mayoritas MTF ({screen['aligned_tfs']}/4 TF) berbalik ke {screen['bias_label']}"

    # 2. Struktur 5m patah (tembus EMA20 & EMA50 berlawanan arah dengan tekanan volume lawan)
    if pos_side == 1 and px < e20 and px < e50 and vol["pressure"] == -1:
        return False, "struktur 5m patah di bawah EMA20 & EMA50 disertai volume jual"
    if pos_side == -1 and px > e20 and px > e50 and vol["pressure"] == 1:
        return False, "struktur 5m patah di atas EMA20 & EMA50 disertai volume beli"

    # 3. Momentum jenuh ekstrem lalu candle berbalik tajam
    if pos_side == 1 and rsi_5m >= 78 and float(c.iloc[-1]) < float(df_5m["open"].iloc[-1]):
        return False, f"RSI 5m jenuh beli ({rsi_5m:.1f}) dan muncul candle penolakan"
    if pos_side == -1 and rsi_5m <= 22 and float(c.iloc[-1]) > float(df_5m["open"].iloc[-1]):
        return False, f"RSI 5m jenuh jual ({rsi_5m:.1f}) dan muncul candle pantulan"

    return True, "setup masih valid"


# ---------------------------------------------------------------------------
# Versi Ter-vektorisasi untuk Backtest Cepat 5m (bebas look-ahead)
# ---------------------------------------------------------------------------
def _tf_score_series(df_5m, rule):
    """Hitung arah (+1/-1) dan skor (0-25) pada timeframe `rule`, digeser selesai tanpa look-ahead."""
    agg = df_5m.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    e20 = ind.ema(agg["close"], 20)
    e50 = ind.ema(agg["close"], 50)
    adx_s = ind.adx(agg, 14).fillna(15.0)
    rsi_s = ind.rsi(agg["close"], 14).fillna(50.0)
    px = agg["close"]

    direction = pd.Series(0, index=agg.index, dtype=int)
    direction = np.where((px > e20) & (e20 > e50), 1,
                np.where((px < e20) & (e20 < e50), -1,
                np.where(px > e50, 1, np.where(px < e50, -1, 0))))
    direction = pd.Series(direction, index=agg.index)

    aligned_ema = ((direction == 1) & (px > e20) & (e20 > e50)) | ((direction == -1) & (px < e20) & (e20 < e50))
    pts = pd.Series(np.where(aligned_ema, 10.0, 5.0), index=agg.index)
    pts += np.where(adx_s >= 25, 10.0, np.where(adx_s >= 18, 6.0, 2.0))
    healthy_rsi = ((direction == 1) & rsi_s.between(48, 72)) | ((direction == -1) & rsi_s.between(28, 52))
    exhausted_rsi = ((direction == 1) & (rsi_s > 78)) | ((direction == -1) & (rsi_s < 22))
    pts += np.where(healthy_rsi, 5.0, np.where(exhausted_rsi, 1.0, 3.0))
    pts = pts.where(e20.notna() & e50.notna(), 0.0)
    direction = direction.where(e20.notna() & e50.notna(), 0)

    out = pd.DataFrame({"dir": direction, "pts": pts}, index=agg.index + pd.Timedelta(rule))
    return out.reindex(df_5m.index, method="ffill").fillna(0)


def prepare_mtf_5m_table(df_5m, min_screen_score=58.0, min_aligned_tfs=3):
    """Pra-hitung skor MTF (30m, 45m, 1h, 4h), setup 5m terpilih, dan sinyal invalidasi."""
    weights = {"30min": 0.20, "45min": 0.20, "1h": 0.25, "4h": 0.35}
    bull_score = pd.Series(0.0, index=df_5m.index)
    bear_score = pd.Series(0.0, index=df_5m.index)
    aligned_bull = pd.Series(0, index=df_5m.index, dtype=int)
    aligned_bear = pd.Series(0, index=df_5m.index, dtype=int)

    for rule, w in weights.items():
        tdf = _tf_score_series(df_5m, rule)
        bull_score += np.where(tdf["dir"] == 1, tdf["pts"] * w * 4.0, 0.0)
        bear_score += np.where(tdf["dir"] == -1, tdf["pts"] * w * 4.0, 0.0)
        aligned_bull += (tdf["dir"] == 1).astype(int)
        aligned_bear += (tdf["dir"] == -1).astype(int)

    bias = pd.Series(np.where(bull_score >= bear_score, 1, -1), index=df_5m.index)
    raw_score = np.maximum(bull_score, bear_score)
    aligned = pd.Series(np.where(bias == 1, aligned_bull, aligned_bear), index=df_5m.index)

    # Analisis volume 5m
    vol = df_5m["volume"]
    avg_vol = vol.shift(1).rolling(20).mean()
    rvol = (vol / avg_vol.replace(0, np.nan)).fillna(1.0)
    up_v = vol.where(df_5m["close"] >= df_5m["open"], 0.0).rolling(5).sum()
    tot_v = vol.rolling(5).sum().replace(0, np.nan)
    buy_share = (up_v / tot_v).fillna(0.5)
    pressure = pd.Series(np.where(buy_share >= 0.60, 1, np.where(buy_share <= 0.40, -1, 0)), index=df_5m.index)

    vol_bonus = np.where((rvol >= 1.2) & (pressure == bias), 8.0,
                np.where((rvol >= 1.5) & (pressure == -bias), -8.0, 2.0))
    screen_score = np.clip(raw_score + vol_bonus, 0.0, 100.0)

    c, o, h, l = df_5m["close"], df_5m["open"], df_5m["high"], df_5m["low"]
    e20 = ind.ema(c, 20)
    e50 = ind.ema(c, 50)
    atr_5m = ind.atr(df_5m, 14)
    agg_30 = df_5m.resample("30min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    atr_30_s = ind.atr(agg_30, 14)
    atr_30_s.index = atr_30_s.index + pd.Timedelta("30min")
    atr_30_ff = atr_30_s.reindex(df_5m.index, method="ffill").fillna(atr_5m * 2.5)
    atr_s = np.maximum(atr_5m, 0.55 * atr_30_ff)
    rsi_s = ind.rsi(c, 14)

    gate_trend = (screen_score >= min_screen_score) & (aligned >= min_aligned_tfs)
    gate_div = (screen_score >= (min_screen_score - 5.0)) & (aligned >= 2)

    # 1) EMA Crossover + Deep Pullback ke EMA50 + reclaim EMA20 bervolume
    rng = (h - l).replace(0, 1e-9)
    strong_body = (c - o).abs() / rng >= 0.50
    ep_l = gate_trend & (bias == 1) & (e20 > e50) & (l.rolling(3).min() <= e50 * 1.0015) & (c > e20) & (c > o) & rsi_s.between(40, 62) & (rvol >= 1.25) & (pressure == 1) & strong_body
    ep_s = gate_trend & (bias == -1) & (e20 < e50) & (h.rolling(3).max() >= e50 * 0.9985) & (c < e20) & (c < o) & rsi_s.between(38, 60) & (rvol >= 1.25) & (pressure == -1) & strong_body
    ep_stop_l = np.maximum(np.minimum(l.rolling(10).min() - 0.3 * atr_s, c - 1.5 * atr_s), c - 3.0 * atr_s)
    ep_stop_s = np.minimum(np.maximum(h.rolling(10).max() + 0.3 * atr_s, c + 1.5 * atr_s), c + 3.0 * atr_s)

    # 2) Liquidity Sweep
    sw_lo = l.shift(1).rolling(17).min()
    sw_hi = h.shift(1).rolling(17).max()
    ls_l = gate_trend & (bias == 1) & (l < sw_lo) & (c > sw_lo) & (c > o) & (rvol >= 1.15)
    ls_s = gate_trend & (bias == -1) & (h > sw_hi) & (c < sw_hi) & (c < o) & (rvol >= 1.15)
    ls_stop_l = np.maximum(np.minimum(l - 0.35 * atr_s, c - 1.4 * atr_s), c - 3.0 * atr_s)
    ls_stop_s = np.minimum(np.maximum(h + 0.35 * atr_s, c + 1.4 * atr_s), c + 3.0 * atr_s)

    # 3) RSI Divergence
    lo_rec, lo_old = l.shift(1).rolling(5).min(), l.shift(6).rolling(18).min()
    hi_rec, hi_old = h.shift(1).rolling(5).max(), h.shift(6).rolling(18).max()
    r_lo_rec, r_lo_old = rsi_s.shift(1).rolling(5).min(), rsi_s.shift(6).rolling(18).min()
    r_hi_rec, r_hi_old = rsi_s.shift(1).rolling(5).max(), rsi_s.shift(6).rolling(18).max()
    rd_l = gate_div & (bias == 1) & (c > o) & (rvol >= 1.0) & (lo_rec <= lo_old * 1.001) & (r_lo_rec >= r_lo_old + 3.0) & (r_lo_old < 40)
    rd_s = gate_div & (bias == -1) & (c < o) & (rvol >= 1.0) & (hi_rec >= hi_old * 0.999) & (r_hi_rec <= r_hi_old - 3.0) & (r_hi_old > 60)
    rd_stop_l = np.maximum(np.minimum(lo_rec - 0.4 * atr_s, c - 1.5 * atr_s), c - 3.0 * atr_s)
    rd_stop_s = np.minimum(np.maximum(hi_rec + 0.4 * atr_s, c + 1.5 * atr_s), c + 3.0 * atr_s)

    # 4) Volume Breakout (60 candle = 5 jam)
    hi60, lo60 = h.shift(1).rolling(60).max(), l.shift(1).rolling(60).min()
    vb_l = gate_trend & (bias == 1) & (rvol >= 1.8) & (pressure == 1) & (c > hi60) & (c > o) & ((c - l) / rng >= 0.70)
    vb_s = gate_trend & (bias == -1) & (rvol >= 1.8) & (pressure == -1) & (c < lo60) & (c < o) & ((h - c) / rng >= 0.70)
    vb_stop_l = c - 1.8 * atr_s
    vb_stop_s = c + 1.8 * atr_s

    # Pilih prioritas kualitas tertinggi: liquidity_sweep > rsi_divergence > ema_pullback
    sig = pd.Series(0, index=df_5m.index, dtype=int)
    setup = pd.Series("", index=df_5m.index, dtype=object)
    stop = pd.Series(np.nan, index=df_5m.index)
    qual = pd.Series(0.0, index=df_5m.index)

    for name, q_base, cond_l, cond_s, st_l, st_s in [
        ("ema_pullback", 84.0, ep_l, ep_s, ep_stop_l, ep_stop_s),
        ("rsi_divergence", 86.0, rd_l, rd_s, rd_stop_l, rd_stop_s),
        ("liquidity_sweep", 88.0, ls_l, ls_s, ls_stop_l, ls_stop_s),
    ]:
        hit = cond_l | cond_s
        sig = np.where(hit, np.where(cond_l, 1, -1), sig)
        setup = np.where(hit, name, setup)
        stop = np.where(cond_l, st_l, np.where(cond_s, st_s, stop))
        qual = np.where(hit, q_base + np.minimum(10.0, rvol * 4.0), qual)

    comb_score = 0.55 * screen_score + 0.45 * qual

    # Flag invalidasi posisi terbuka (untuk aturan Early Exit >= 15% ROE)
    inv_long = ((bias == -1) & (aligned >= 3)) | ((c < e20) & (c < e50) & (pressure == -1)) | ((rsi_s >= 78) & (c < o))
    inv_short = ((bias == 1) & (aligned >= 3)) | ((c > e20) & (c > e50) & (pressure == 1)) | ((rsi_s <= 22) & (c > o))

    return pd.DataFrame({
        "signal": sig,
        "setup": setup,
        "stop": stop,
        "score": np.round(comb_score, 1),
        "inv_long": inv_long,
        "inv_short": inv_short,
    }, index=df_5m.index)
