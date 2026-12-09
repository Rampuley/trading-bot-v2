"""Mesin Multi-Timeframe (MTF) Screening & Eksekusi Intraday Cepat (Anti-Swing).

Prinsip utama untuk rezim market aktif:
1. Kompas Arah Wajib Searah 4h (require_4h_alignment = True):
   - Bot memindai 30m, 45m, 1h, dan 4h + analisis volume.
   - Selama 4h sedang SHORT (downtrend), bot HANYA mengincar peluang SHORT saat harga
     memantul naik (Sell-the-Rally / Bearish Liquidity Sweep) dan dilarang keras membuka
     LONG melawan arus 4h. Sebaliknya otomatis mengincar Buy-the-Dip saat 4h LONG.
2. Napas SL/TP Skala Intraday 15m dengan Eksekusi Presisi tiap 5m:
   - Pemicu dicek setiap candle 5m tutup, tetapi referensi EMA20 & jarak Stop Loss
     mengacu pada ATR(15m) (~1.45x ATR 15m) supaya tidak habis tergerus noise 5m
     maupun taker fee, dengan rata-rata durasi selesai ~45-90 menit (maks 180 menit).
3. Tiga Setup Intraday Pilihan:
   - ema_pullback    : Sell-the-Rally / Buy-the-Dip penolakan EMA20 (skala 15m) searah 4h.
   - liquidity_sweep : Stop hunt melewati high/low 2 jam terakhir lalu tutup reclaim bervolume.
   - rsi_divergence  : Bullish/Bearish RSI(14) divergence searah kompas 4h + konfirmasi volume.
"""
import numpy as np
import pandas as pd

import indicators as ind

SCREEN_TIMEFRAMES = ("30min", "45min", "1h", "4h")


def resample_closed(df_5m, rule, ref_time=None):
    """Bentuk candle timeframe lebih besar HANYA dari candle yang sudah selesai."""
    agg = df_5m.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    cutoff = ref_time if ref_time is not None else (df_5m.index[-1] + pd.Timedelta("5min"))
    return agg[agg.index + pd.Timedelta(rule) <= cutoff]


def analyze_volume(df, period=20):
    """Analisis volume: RVOL (rasio thd rata-rata) dan tekanan beli/jual 5 candle terakhir."""
    if len(df) < period + 2:
        return {"rvol": 1.0, "buy_share_pct": 50.0, "pressure": 0, "climax": False}
    vol = df["volume"]
    avg_vol = float(vol.iloc[-period - 1:-1].mean())
    last_vol = float(vol.iloc[-1])
    rvol = last_vol / avg_vol if avg_vol > 0 else 1.0

    recent = df.iloc[-5:]
    up_vol = float(recent.loc[recent["close"] >= recent["open"], "volume"].sum())
    dn_vol = float(recent.loc[recent["close"] < recent["open"], "volume"].sum())
    total = up_vol + dn_vol
    buy_share = up_vol / total if total > 0 else 0.5
    pressure = 1 if buy_share >= 0.58 else (-1 if buy_share <= 0.42 else 0)
    return {
        "rvol": round(rvol, 2),
        "buy_share_pct": round(buy_share * 100, 1),
        "pressure": pressure,
        "climax": rvol >= 1.8,
    }


def score_single_tf(df_tf):
    """Beri arah (+1 bull, -1 bear, 0 netral) dan skor kekuatan (0-25) untuk satu timeframe."""
    if len(df_tf) < 52:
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

    pts = 10.0 if (direction == 1 and px > e20 > e50) or (direction == -1 and px < e20 < e50) else 6.0
    if adx_val >= 25:
        pts += 10.0
    elif adx_val >= 18:
        pts += 6.0
    else:
        pts += 2.0

    if (direction == 1 and 45 <= rsi_val <= 72) or (direction == -1 and 28 <= rsi_val <= 55):
        pts += 5.0
    elif (direction == 1 and rsi_val > 78) or (direction == -1 and rsi_val < 22):
        pts += 1.0
    else:
        pts += 3.0

    return direction, round(pts, 1), {
        "dir": "LONG" if direction == 1 else ("SHORT" if direction == -1 else "NETRAL"),
        "adx": round(adx_val, 1),
        "rsi": round(rsi_val, 1),
        "score": round(pts, 1),
    }


def screen_symbol_mtf(df_5m, df_4h=None, ref_time=None, require_4h_alignment=True):
    """Jalankan screening 30m, 45m, 1h, dan 4h + analisis volume."""
    frames = {
        "30m": resample_closed(df_5m, "30min", ref_time),
        "45m": resample_closed(df_5m, "45min", ref_time),
        "1h": resample_closed(df_5m, "1h", ref_time),
        "4h": df_4h if df_4h is not None and len(df_4h) >= 52 else resample_closed(df_5m, "4h", ref_time),
    }
    weights = {"30m": 0.15, "45m": 0.15, "1h": 0.25, "4h": 0.45}
    tf_details = {}
    tf_dirs = {}
    bull_score = 0.0
    bear_score = 0.0

    for label, dtf in frames.items():
        d, pts, info = score_single_tf(dtf)
        tf_dirs[label] = d
        tf_details[label] = info or {"dir": "NETRAL", "adx": 0.0, "rsi": 50.0, "score": 0.0}
        w = weights[label] * 4.0
        if d == 1:
            bull_score += pts * w
        elif d == -1:
            bear_score += pts * w

    vol_5m = analyze_volume(df_5m, 20)
    vol_1h = analyze_volume(frames["1h"], 20) if len(frames["1h"]) >= 22 else vol_5m

    # Kunci arah mengikuti kompas 4h bila require_4h_alignment aktif
    dir_4h = tf_dirs.get("4h", 0)
    if require_4h_alignment and dir_4h != 0:
        bias = dir_4h
    else:
        bias = 1 if bull_score >= bear_score else -1

    raw_score = bull_score if bias == 1 else bear_score
    aligned_count = sum(1 for d in tf_dirs.values() if d == bias)

    vol_bonus = 0.0
    if vol_5m["rvol"] >= 1.15 and vol_5m["pressure"] == bias:
        vol_bonus += 8.0
    elif vol_1h["pressure"] == bias:
        vol_bonus += 4.0
    elif vol_5m["pressure"] == -bias and vol_5m["rvol"] >= 1.6:
        vol_bonus -= 6.0

    total_score = round(max(0.0, min(100.0, raw_score + vol_bonus)), 1)
    return {
        "bias": bias,
        "bias_label": "LONG" if bias == 1 else "SHORT",
        "dir_4h": dir_4h,
        "score": total_score,
        "aligned_tfs": aligned_count,
        "timeframes": tf_details,
        "volume": {
            "rvol_5m": vol_5m["rvol"],
            "rvol_1h": vol_1h["rvol"],
            "buy_share_pct": vol_5m["buy_share_pct"],
            "pressure": vol_5m["pressure"],
        },
    }


# ---------------------------------------------------------------------------
# Detektor 3 Setup Intraday Cepat (Pemicu 5m dengan Jangkar Struktur 15m)
# ---------------------------------------------------------------------------
def _detect_ema_pullback(df_5m, df_15m, side, atr_15m, vol_info):
    """Setup 1 (Sell-the-Rally / Buy-the-Dip): Harga memantul menguji EMA20 (skala 15m)
    saat RSI netral lalu ditutup menolak kembali searah kompas 4h."""
    if len(df_15m) < 52:
        return None
    c15 = df_15m["close"]
    e20_15 = float(ind.ema(c15, 20).iloc[-1])
    e50_15 = float(ind.ema(c15, 50).iloc[-1])
    rsi_15 = float(ind.rsi(c15, 14).iloc[-1])

    px = float(df_5m["close"].iloc[-1])
    op = float(df_5m["open"].iloc[-1])
    hi_now = float(df_5m["high"].iloc[-1])
    lo_now = float(df_5m["low"].iloc[-1])
    rng = max(hi_now - lo_now, 1e-9)
    vol_ok = vol_info["rvol_5m"] >= 1.30 and vol_info["pressure"] == side and (abs(px - op) / rng) >= 0.50
    hi_recent = float(df_5m["high"].iloc[-3:].max())
    lo_recent = float(df_5m["low"].iloc[-3:].min())

    if side == -1:
        # Sell-the-Rally: EMA20_15 < EMA50_15, harga menyentuh EMA20_15m lalu ditolak candle merah bervolume
        if e20_15 < e50_15 and hi_recent >= e20_15 * 0.9995 and px < e20_15 and px < op and 46 <= rsi_15 <= 66 and vol_ok:
            stop = max(hi_recent + 0.35 * atr_15m, px + 1.45 * atr_15m)
            stop = min(stop, px + 2.6 * atr_15m)
            return {"setup": "ema_pullback", "quality": 85.0 + min(10.0, vol_info["rvol_5m"] * 4), "stop": stop}
    else:
        # Buy-the-Dip: EMA20_15 > EMA50_15, harga menyentuh EMA20_15m lalu memantul candle hijau bervolume
        if e20_15 > e50_15 and lo_recent <= e20_15 * 1.0005 and px > e20_15 and px > op and 34 <= rsi_15 <= 54 and vol_ok:
            stop = min(lo_recent - 0.35 * atr_15m, px - 1.45 * atr_15m)
            stop = max(stop, px - 2.6 * atr_15m)
            return {"setup": "ema_pullback", "quality": 85.0 + min(10.0, vol_info["rvol_5m"] * 4), "stop": stop}
    return None


def _detect_liquidity_sweep(df_5m, side, atr_15m, vol_info):
    """Setup 2: Stop hunt melewati swing 24 candle 5m (2 jam) lalu tutup reclaim bervolume."""
    if len(df_5m) < 30 or vol_info["rvol_5m"] < 1.05:
        return None
    c, o, h, l = df_5m["close"], df_5m["open"], df_5m["high"], df_5m["low"]
    px, op = float(c.iloc[-1]), float(o.iloc[-1])
    hi_now = float(h.iloc[-2:].max())
    lo_now = float(l.iloc[-2:].min())

    prev_window = df_5m.iloc[-26:-2]
    swing_lo = float(prev_window["low"].min())
    swing_hi = float(prev_window["high"].max())

    if side == -1 and hi_now > swing_hi and px < swing_hi and px < op:
        stop = max(hi_now + 0.3 * atr_15m, px + 1.45 * atr_15m)
        stop = min(stop, px + 2.6 * atr_15m)
        return {"setup": "liquidity_sweep", "quality": 88.0 + min(10.0, vol_info["rvol_5m"] * 5), "stop": stop}

    if side == 1 and lo_now < swing_lo and px > swing_lo and px > op:
        stop = min(lo_now - 0.3 * atr_15m, px - 1.45 * atr_15m)
        stop = max(stop, px - 2.6 * atr_15m)
        return {"setup": "liquidity_sweep", "quality": 88.0 + min(10.0, vol_info["rvol_5m"] * 5), "stop": stop}
    return None


def _detect_rsi_divergence(df_5m, side, atr_15m, vol_info):
    """Setup 3: Bullish/Bearish RSI(14) divergence searah kompas 4h + konfirmasi volume."""
    if len(df_5m) < 35 or vol_info["rvol_5m"] < 1.0:
        return None
    c, o, h, l = df_5m["close"], df_5m["open"], df_5m["high"], df_5m["low"]
    r = ind.rsi(c, 14)
    if r.iloc[-25:].isna().any():
        return None

    px, op = float(c.iloc[-1]), float(o.iloc[-1])
    recent_slice = slice(-6, -1)
    older_slice = slice(-24, -6)

    if side == 1 and px > op:
        lo_recent, lo_older = float(l.iloc[recent_slice].min()), float(l.iloc[older_slice].min())
        rsi_recent, rsi_older = float(r.iloc[recent_slice].min()), float(r.iloc[older_slice].min())
        if lo_recent <= lo_older * 1.001 and rsi_recent >= rsi_older + 3.0 and rsi_older < 40:
            stop = max(min(lo_recent - 0.35 * atr_15m, px - 1.45 * atr_15m), px - 2.6 * atr_15m)
            return {"setup": "rsi_divergence", "quality": 86.0 + min(10.0, rsi_recent - rsi_older), "stop": stop}

    if side == -1 and px < op:
        hi_recent, hi_older = float(h.iloc[recent_slice].max()), float(h.iloc[older_slice].max())
        rsi_recent, rsi_older = float(r.iloc[recent_slice].max()), float(r.iloc[older_slice].max())
        if hi_recent >= hi_older * 0.999 and rsi_recent <= rsi_older - 3.0 and rsi_older > 60:
            stop = min(max(hi_recent + 0.35 * atr_15m, px + 1.45 * atr_15m), px + 2.6 * atr_15m)
            return {"setup": "rsi_divergence", "quality": 86.0 + min(10.0, rsi_older - rsi_recent), "stop": stop}
    return None


def select_best_entry_5m(df_5m, screen_result, min_screen_score=52.0, min_aligned_tfs=2, require_4h=True):
    """Pilih setup intraday terbaik yang SEARAH kompas 4h."""
    if len(df_5m) < 90:
        return None

    side = screen_result["bias"]
    dir_4h = screen_result.get("dir_4h", side)
    if require_4h and dir_4h != 0 and side != dir_4h:
        return None

    score = screen_result["score"]
    aligned = screen_result["aligned_tfs"]
    vol_info = screen_result["volume"]
    if score < min_screen_score or aligned < min_aligned_tfs:
        return None

    df_15m = resample_closed(df_5m, "15min")
    atr_5m_val = float(ind.atr(df_5m, 14).iloc[-1])
    atr_15m = float(ind.atr(df_15m, 14).iloc[-1]) if len(df_15m) >= 16 else atr_5m_val * 1.8
    atr_15m = max(atr_15m, atr_5m_val * 1.5)
    px = float(df_5m["close"].iloc[-1])
    if atr_15m <= 0 or px <= 0:
        return None

    candidates = []
    if aligned >= 4 and score >= 70.0:
        ep = _detect_ema_pullback(df_5m, df_15m, side, atr_15m, vol_info)
        if ep:
            candidates.append(ep)
    ls = _detect_liquidity_sweep(df_5m, side, atr_15m, vol_info)
    if ls:
        candidates.append(ls)
    rd = _detect_rsi_divergence(df_5m, side, atr_15m, vol_info)
    if rd:
        candidates.append(rd)

    if not candidates:
        return None

    best = max(candidates, key=lambda x: x["quality"])
    combined_score = round(0.50 * score + 0.50 * best["quality"], 1)
    return {
        "side": side,
        "setup": best["setup"],
        "entry": px,
        "stop": round(best["stop"], 8),
        "atr_15m": atr_15m,
        "combined_score": combined_score,
        "screen_score": score,
        "aligned_tfs": aligned,
        "rvol_5m": vol_info["rvol_5m"],
    }


def check_setup_validity(pos_side, df_5m, df_4h=None, ref_time=None):
    """Cek apakah setup posisi terbuka masih valid ketika ROE >= 10%."""
    if len(df_5m) < 60:
        return True, "data belum cukup"

    screen = screen_symbol_mtf(df_5m, df_4h=df_4h, ref_time=ref_time)
    df_15m = resample_closed(df_5m, "15min", ref_time)
    c = df_5m["close"]
    e20_5 = float(ind.ema(c, 20).iloc[-1])
    e50_5 = float(ind.ema(c, 50).iloc[-1])
    rsi_5m = float(ind.rsi(c, 14).iloc[-1])
    px = float(c.iloc[-1])
    vol = screen["volume"]

    if screen.get("dir_4h", pos_side) == -pos_side:
        return False, f"kompas 4h telah berbalik arah ke {screen['bias_label']}"

    if len(df_15m) >= 22:
        e20_15 = float(ind.ema(df_15m["close"], 20).iloc[-1])
        if pos_side == -1 and px > e20_15 and px > e20_5 and vol["pressure"] == 1:
            return False, "harga menembus kembali ke atas EMA20 (15m & 5m) disertai volume beli"
        if pos_side == 1 and px < e20_15 and px < e20_5 and vol["pressure"] == -1:
            return False, "harga patah ke bawah EMA20 (15m & 5m) disertai volume jual"

    if pos_side == 1 and rsi_5m >= 76 and float(c.iloc[-1]) < float(df_5m["open"].iloc[-1]):
        return False, f"RSI 5m jenuh beli ({rsi_5m:.1f}) disertai candle penolakan"
    if pos_side == -1 and rsi_5m <= 24 and float(c.iloc[-1]) > float(df_5m["open"].iloc[-1]):
        return False, f"RSI 5m jenuh jual ({rsi_5m:.1f}) disertai candle pantulan"

    if pos_side == 1 and px < e20_5 and px < e50_5 and vol["pressure"] == -1:
        return False, "struktur 5m patah di bawah EMA20 & EMA50"
    if pos_side == -1 and px > e20_5 and px > e50_5 and vol["pressure"] == 1:
        return False, "struktur 5m patah di atas EMA20 & EMA50"

    return True, "setup masih valid"


# ---------------------------------------------------------------------------
# Versi Ter-vektorisasi untuk Backtest Cepat 5m (bebas look-ahead)
# ---------------------------------------------------------------------------
def _tf_score_series(df_5m, rule):
    agg = df_5m.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    e20 = ind.ema(agg["close"], 20)
    e50 = ind.ema(agg["close"], 50)
    adx_s = ind.adx(agg, 14).fillna(15.0)
    rsi_s = ind.rsi(agg["close"], 14).fillna(50.0)
    px = agg["close"]

    direction = np.where((px > e20) & (e20 > e50), 1,
                np.where((px < e20) & (e20 < e50), -1,
                np.where(px > e50, 1, np.where(px < e50, -1, 0))))
    direction = pd.Series(direction, index=agg.index)

    aligned_ema = ((direction == 1) & (px > e20) & (e20 > e50)) | ((direction == -1) & (px < e20) & (e20 < e50))
    pts = pd.Series(np.where(aligned_ema, 10.0, 6.0), index=agg.index)
    pts += np.where(adx_s >= 25, 10.0, np.where(adx_s >= 18, 6.0, 2.0))
    healthy_rsi = ((direction == 1) & rsi_s.between(45, 72)) | ((direction == -1) & rsi_s.between(28, 55))
    exhausted_rsi = ((direction == 1) & (rsi_s > 78)) | ((direction == -1) & (rsi_s < 22))
    pts += np.where(healthy_rsi, 5.0, np.where(exhausted_rsi, 1.0, 3.0))
    pts = pts.where(e20.notna() & e50.notna(), 0.0)
    direction = direction.where(e20.notna() & e50.notna(), 0)

    out = pd.DataFrame({"dir": direction, "pts": pts}, index=agg.index + pd.Timedelta(rule))
    return out.reindex(df_5m.index, method="ffill").fillna(0)


def prepare_mtf_5m_table(df_5m, min_screen_score=52.0, min_aligned_tfs=2, require_4h=True):
    weights = {"30min": 0.15, "45min": 0.15, "1h": 0.25, "4h": 0.45}
    bull_score = pd.Series(0.0, index=df_5m.index)
    bear_score = pd.Series(0.0, index=df_5m.index)
    tf_dirs = {}

    for rule, w in weights.items():
        tdf = _tf_score_series(df_5m, rule)
        tf_dirs[rule] = tdf["dir"]
        bull_score += np.where(tdf["dir"] == 1, tdf["pts"] * w * 4.0, 0.0)
        bear_score += np.where(tdf["dir"] == -1, tdf["pts"] * w * 4.0, 0.0)

    dir_4h = tf_dirs["4h"]
    if require_4h:
        bias = pd.Series(np.where(dir_4h != 0, dir_4h, np.where(bull_score >= bear_score, 1, -1)), index=df_5m.index)
    else:
        bias = pd.Series(np.where(bull_score >= bear_score, 1, -1), index=df_5m.index)

    raw_score = pd.Series(np.where(bias == 1, bull_score, bear_score), index=df_5m.index)
    aligned = sum((d == bias).astype(int) for d in tf_dirs.values())

    vol = df_5m["volume"]
    avg_vol = vol.shift(1).rolling(20).mean()
    rvol = (vol / avg_vol.replace(0, np.nan)).fillna(1.0)
    up_v = vol.where(df_5m["close"] >= df_5m["open"], 0.0).rolling(5).sum()
    tot_v = vol.rolling(5).sum().replace(0, np.nan)
    buy_share = (up_v / tot_v).fillna(0.5)
    pressure = pd.Series(np.where(buy_share >= 0.58, 1, np.where(buy_share <= 0.42, -1, 0)), index=df_5m.index)

    vol_bonus = np.where((rvol >= 1.15) & (pressure == bias), 8.0,
                np.where((rvol >= 1.6) & (pressure == -bias), -6.0, 2.0))
    screen_score = np.clip(raw_score + vol_bonus, 0.0, 100.0)

    # Referensi skala 15m (tanpa look-ahead: digeser +15min setelah selesai)
    agg_15 = df_5m.resample("15min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    i15 = pd.DataFrame({
        "e20_15": ind.ema(agg_15["close"], 20),
        "e50_15": ind.ema(agg_15["close"], 50),
        "rsi_15": ind.rsi(agg_15["close"], 14),
        "atr_15": ind.atr(agg_15, 14),
    }, index=agg_15.index + pd.Timedelta("15min")).reindex(df_5m.index, method="ffill")

    c, o, h, l = df_5m["close"], df_5m["open"], df_5m["high"], df_5m["low"]
    atr_5m = ind.atr(df_5m, 14)
    atr_s = np.maximum(i15["atr_15"].fillna(atr_5m * 1.8), atr_5m * 1.5)
    rsi_5m = ind.rsi(c, 14)
    e20_5 = ind.ema(c, 20)
    e50_5 = ind.ema(c, 50)

    gate = (screen_score >= min_screen_score) & (aligned >= min_aligned_tfs)
    if require_4h:
        gate = gate & (dir_4h == bias) & (dir_4h != 0)

    # 1) Sell-the-Rally / Buy-the-Dip (Penolakan EMA20 15m searah kompas 4h + konfirmasi volume)
    hi_3, lo_3 = h.rolling(3).max(), l.rolling(3).min()
    rng_5 = (h - l).replace(0, 1e-9)
    strong_body = (c - o).abs() / rng_5 >= 0.50
    gate_ep = gate & (aligned >= 4) & (screen_score >= 70.0)
    ep_s = gate_ep & (bias == -1) & (i15["e20_15"] < i15["e50_15"]) & (hi_3 >= i15["e20_15"] * 0.9995) & (c < i15["e20_15"]) & (c < o) & i15["rsi_15"].between(46, 66) & (rvol >= 1.30) & (pressure == -1) & strong_body
    ep_l = gate_ep & (bias == 1) & (i15["e20_15"] > i15["e50_15"]) & (lo_3 <= i15["e20_15"] * 1.0005) & (c > i15["e20_15"]) & (c > o) & i15["rsi_15"].between(34, 54) & (rvol >= 1.30) & (pressure == 1) & strong_body
    ep_stop_s = np.minimum(np.maximum(hi_3 + 0.35 * atr_s, c + 1.45 * atr_s), c + 2.6 * atr_s)
    ep_stop_l = np.maximum(np.minimum(lo_3 - 0.35 * atr_s, c - 1.45 * atr_s), c - 2.6 * atr_s)

    # 2) Liquidity Sweep (2 jam = 24 candle 5m)
    hi_2, lo_2 = h.rolling(2).max(), l.rolling(2).min()
    sw_hi, sw_lo = h.shift(2).rolling(24).max(), l.shift(2).rolling(24).min()
    ls_s = gate & (bias == -1) & (rvol >= 1.05) & (hi_2 > sw_hi) & (c < sw_hi) & (c < o)
    ls_l = gate & (bias == 1) & (rvol >= 1.05) & (lo_2 < sw_lo) & (c > sw_lo) & (c > o)
    ls_stop_s = np.minimum(np.maximum(hi_2 + 0.3 * atr_s, c + 1.45 * atr_s), c + 2.6 * atr_s)
    ls_stop_l = np.maximum(np.minimum(lo_2 - 0.3 * atr_s, c - 1.45 * atr_s), c - 2.6 * atr_s)

    # 3) RSI Divergence
    lo_rec, lo_old = l.shift(1).rolling(5).min(), l.shift(6).rolling(18).min()
    hi_rec, hi_old = h.shift(1).rolling(5).max(), h.shift(6).rolling(18).max()
    r_lo_rec, r_lo_old = rsi_5m.shift(1).rolling(5).min(), rsi_5m.shift(6).rolling(18).min()
    r_hi_rec, r_hi_old = rsi_5m.shift(1).rolling(5).max(), rsi_5m.shift(6).rolling(18).max()
    rd_l = gate & (bias == 1) & (c > o) & (rvol >= 1.0) & (lo_rec <= lo_old * 1.001) & (r_lo_rec >= r_lo_old + 3.0) & (r_lo_old < 40)
    rd_s = gate & (bias == -1) & (c < o) & (rvol >= 1.0) & (hi_rec >= hi_old * 0.999) & (r_hi_rec <= r_hi_old - 3.0) & (r_hi_old > 60)
    rd_stop_l = np.maximum(np.minimum(lo_rec - 0.35 * atr_s, c - 1.45 * atr_s), c - 2.6 * atr_s)
    rd_stop_s = np.minimum(np.maximum(hi_rec + 0.35 * atr_s, c + 1.45 * atr_s), c + 2.6 * atr_s)

    sig = pd.Series(0, index=df_5m.index, dtype=int)
    setup = pd.Series("", index=df_5m.index, dtype=object)
    stop = pd.Series(np.nan, index=df_5m.index)
    qual = pd.Series(0.0, index=df_5m.index)

    for name, q_base, cond_l, cond_s, st_l, st_s in [
        ("ema_pullback", 85.0, ep_l, ep_s, ep_stop_l, ep_stop_s),
        ("rsi_divergence", 86.0, rd_l, rd_s, rd_stop_l, rd_stop_s),
        ("liquidity_sweep", 88.0, ls_l, ls_s, ls_stop_l, ls_stop_s),
    ]:
        hit = cond_l | cond_s
        sig = np.where(hit, np.where(cond_l, 1, -1), sig)
        setup = np.where(hit, name, setup)
        stop = np.where(cond_l, st_l, np.where(cond_s, st_s, stop))
        qual = np.where(hit, q_base + np.minimum(10.0, rvol * 4.0), qual)

    comb_score = 0.50 * screen_score + 0.50 * qual

    inv_long = (dir_4h == -1) | ((c < i15["e20_15"]) & (c < e20_5) & (pressure == -1)) | ((rsi_5m >= 76) & (c < o)) | ((c < e20_5) & (c < e50_5) & (pressure == -1))
    inv_short = (dir_4h == 1) | ((c > i15["e20_15"]) & (c > e20_5) & (pressure == 1)) | ((rsi_5m <= 24) & (c > o)) | ((c > e20_5) & (c > e50_5) & (pressure == 1))

    return pd.DataFrame({
        "signal": sig,
        "setup": setup,
        "stop": stop,
        "score": np.round(comb_score, 1),
        "inv_long": inv_long,
        "inv_short": inv_short,
    }, index=df_5m.index)
