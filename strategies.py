"""Empat strategi yang dibandingkan secara objektif lewat mesin backtest yang sama.

Aturan bersama:
- Input: candle (default 4h) ber-index waktu buka candle (UTC).
- Sinyal dihitung saat candle DITUTUP. Entry dilakukan di OPEN candle berikutnya.
- Output: DataFrame dengan kolom
    signal : 1 = long, -1 = short, 0 = tidak ada
    stop   : harga Stop Loss struktural (invalidation)
    target : harga Take Profit khusus (NaN = pakai take_profit_r dari config)
- Data timeframe besar (default 1D) hanya dipakai setelah candle-nya selesai (tanpa look-ahead).
"""
import numpy as np
import pandas as pd

import indicators as ind


def add_htf(df, rule="1D"):
    """Tambahkan kolom tren timeframe besar ke data utama, tanpa mengintip masa depan."""
    htf = df.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    htf["htf_close"] = htf["close"]
    htf["htf_ema50"] = ind.ema(htf["close"], 50)
    htf["htf_ema200"] = ind.ema(htf["close"], 200)
    htf["htf_adx"] = ind.adx(htf, 14)

    # Geser index sebesar durasi candle supaya hanya dipakai setelah candle selesai
    htf.index = htf.index + pd.Timedelta(rule)
    cols = ["htf_close", "htf_ema50", "htf_ema200", "htf_adx"]
    merged = htf[cols].reindex(df.index, method="ffill")
    return pd.concat([df, merged], axis=1)


def _empty_output(df):
    out = pd.DataFrame(index=df.index)
    out["signal"] = 0
    out["stop"] = np.nan
    out["target"] = np.nan
    return out


# ---------------------------------------------------------------------------
# 1) Donchian Power (Juara Pertumbuhan +158%: Breakout 30-bar + ADX Menanjak + Vol 1.2x)
# ---------------------------------------------------------------------------
def donchian_power(df, htf="1D", lookback=30):
    """Breakout penutupan 30 candle searah EMA200 harian, wajib disertai ekspansi
    tenaga ADX(14) yang sedang menanjak dan lonjakan volume >= 1.2x rata-rata 20 candle."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    d["adx"] = ind.adx(d, 14)
    prev_high = d["high"].shift(1).rolling(lookback).max()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    vol_avg = d["volume"].rolling(20).mean()

    adx_rising = d["adx"] > d["adx"].shift(2)
    uptrend = d["htf_close"] > d["htf_ema200"]
    downtrend = d["htf_close"] < d["htf_ema200"]

    long_ok = uptrend & (d["close"] > prev_high) & (d["volume"] > 1.2 * vol_avg) & adx_rising
    short_ok = downtrend & (d["close"] < prev_low) & (d["volume"] > 1.2 * vol_avg) & adx_rising

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 2.0 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 2.0 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 2) Trend Runner (High R:R & High Return: 100% posisi dikawal Chandelier Trail)
# ---------------------------------------------------------------------------
def trend_runner(df, htf="1D", lookback=20):
    """Breakout 20 candle searah EMA200 harian + volume di atas rata-rata,
    Stop Loss 1.5x ATR, tanpa partial TP — dikawal Chandelier Trailing 3x ATR
    setelah mencapai +1.5R hingga target 6.0R."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    prev_high = d["high"].shift(1).rolling(lookback).max()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    vol_avg = d["volume"].rolling(20).mean()

    uptrend = d["htf_close"] > d["htf_ema200"]
    downtrend = d["htf_close"] < d["htf_ema200"]

    long_ok = uptrend & (d["close"] > prev_high) & (d["volume"] > vol_avg)
    short_ok = downtrend & (d["close"] < prev_low) & (d["volume"] > vol_avg)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 1.5 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 1.5 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 2) Donchian Breakout (5 hari / 30 bar 4h searah tren harian EMA200)
# ---------------------------------------------------------------------------
def donchian_breakout(df, htf="1D", lookback=30):
    """Breakout penutupan di atas high / di bawah low 30 candle terakhir,
    searah EMA200 timeframe besar, dikonfirmasi volume di atas rata-rata."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    prev_high = d["high"].shift(1).rolling(lookback).max()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    vol_avg = d["volume"].rolling(20).mean()

    uptrend = d["htf_close"] > d["htf_ema200"]
    downtrend = d["htf_close"] < d["htf_ema200"]

    long_ok = uptrend & (d["close"] > prev_high) & (d["volume"] > vol_avg)
    short_ok = downtrend & (d["close"] < prev_low) & (d["volume"] > vol_avg)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 2.0 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 2.0 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 2) Donchian Strict (Tren 1D terkonfirmasi EMA50 > EMA200, minimalkan false signal)
# ---------------------------------------------------------------------------
def donchian_strict(df, htf="1D", lookback=30):
    """Seperti donchian_breakout, tetapi mensyaratkan EMA50 dan EMA200 timeframe
    besar sudah selaras agar tidak masuk saat pasar baru transisi / choppy."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    prev_high = d["high"].shift(1).rolling(lookback).max()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    vol_avg = d["volume"].rolling(20).mean()

    uptrend = (d["htf_close"] > d["htf_ema50"]) & (d["htf_ema50"] > d["htf_ema200"])
    downtrend = (d["htf_close"] < d["htf_ema50"]) & (d["htf_ema50"] < d["htf_ema200"])

    long_ok = uptrend & (d["close"] > prev_high) & (d["volume"] > vol_avg)
    short_ok = downtrend & (d["close"] < prev_low) & (d["volume"] > vol_avg)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 2.0 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 2.0 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 3) Squeeze Breakout (Volatilitas menyempit dulu sebelum pecah)
# ---------------------------------------------------------------------------
def squeeze_breakout(df, htf="1D", lookback=30):
    """Hanya ambil breakout setelah Bollinger Band menyempit (kompresi volatilitas),
    untuk menyaring sinyal palsu saat harga sudah terlalu melar."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    mid, upper, lower = ind.bollinger(d["close"], 20, 2.0)
    bb_width = (upper - lower) / mid
    width_rank = bb_width.rolling(100).rank(pct=True)
    was_squeezed = width_rank.shift(1).rolling(6).min() < 0.35

    prev_high = d["high"].shift(1).rolling(lookback).max()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    vol_avg = d["volume"].rolling(20).mean()

    uptrend = d["htf_close"] > d["htf_ema200"]
    downtrend = d["htf_close"] < d["htf_ema200"]

    long_ok = uptrend & was_squeezed & (d["close"] > prev_high) & (d["volume"] > vol_avg)
    short_ok = downtrend & was_squeezed & (d["close"] < prev_low) & (d["volume"] > vol_avg)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 2.0 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 2.0 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 4) Trend-following Pullback
# ---------------------------------------------------------------------------
def trend_pullback(df, htf="1D"):
    """Ikuti tren timeframe besar, masuk saat harga pullback ke EMA20 lalu memantul."""
    d = add_htf(df, htf)
    d["ema20"] = ind.ema(d["close"], 20)
    d["ema50"] = ind.ema(d["close"], 50)
    d["atr"] = ind.atr(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)
    swing_low = d["low"].rolling(5).min()
    swing_high = d["high"].rolling(5).max()

    uptrend = (d["htf_ema50"] > d["htf_ema200"]) & (d["htf_close"] > d["htf_ema50"])
    downtrend = (d["htf_ema50"] < d["htf_ema200"]) & (d["htf_close"] < d["htf_ema50"])

    long_ok = (uptrend & (d["low"] <= d["ema20"]) & (d["close"] > d["ema20"])
               & (d["close"] > d["open"]) & (d["close"] > d["ema50"])
               & d["rsi"].between(40, 70))
    short_ok = (downtrend & (d["high"] >= d["ema20"]) & (d["close"] < d["ema20"])
                & (d["close"] < d["open"]) & (d["close"] < d["ema50"])
                & d["rsi"].between(30, 60))

    long_stop = np.minimum(swing_low - 0.25 * d["atr"], d["close"] - 1.0 * d["atr"])
    short_stop = np.maximum(swing_high + 0.25 * d["atr"], d["close"] + 1.0 * d["atr"])

    long_ok &= (d["close"] - long_stop) <= 3 * d["atr"]
    short_ok &= (short_stop - d["close"]) <= 3 * d["atr"]

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = long_stop[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = short_stop[short_ok]
    return out


# ---------------------------------------------------------------------------
# 5) Mean Reversion (hanya saat pasar sideways)
# ---------------------------------------------------------------------------
def mean_reversion(df, htf="1D"):
    """Saat ADX timeframe besar < 20, beli di bawah Bollinger bawah, jual di atas Bollinger atas."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)
    mid, upper, lower = ind.bollinger(d["close"], 20, 2.0)

    ranging = d["htf_adx"] < 20
    long_ok = ranging & (d["close"] < lower) & (d["rsi"] < 30)
    short_ok = ranging & (d["close"] > upper) & (d["rsi"] > 70)

    long_stop = d["close"] - 1.5 * d["atr"]
    short_stop = d["close"] + 1.5 * d["atr"]

    long_ok &= (mid - d["close"]) >= (d["close"] - long_stop)
    short_ok &= (d["close"] - mid) >= (short_stop - d["close"])

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = long_stop[long_ok]
    out.loc[long_ok, "target"] = mid[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = short_stop[short_ok]
    out.loc[short_ok, "target"] = mid[short_ok]
    return out


# ---------------------------------------------------------------------------
# 6) Momentum (versi rapi dari ide bot lama: EMA + RSI + MACD + volume)
# ---------------------------------------------------------------------------
def momentum(df, htf="1D"):
    """Tren timeframe besar searah + momentum menguat (MACD naik, RSI 55-70, volume tinggi)."""
    d = add_htf(df, htf)
    d["ema20"] = ind.ema(d["close"], 20)
    d["atr"] = ind.atr(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)
    hist = ind.macd_hist(d["close"])
    vol_avg = d["volume"].rolling(20).mean()
    high_volume = d["volume"] > 1.2 * vol_avg

    uptrend = (d["htf_ema50"] > d["htf_ema200"]) & (d["htf_close"] > d["htf_ema50"])
    downtrend = (d["htf_ema50"] < d["htf_ema200"]) & (d["htf_close"] < d["htf_ema50"])

    long_ok = (uptrend & (hist > 0) & (hist > hist.shift(1)) & d["rsi"].between(55, 70)
               & (d["close"] > d["ema20"]) & high_volume)
    short_ok = (downtrend & (hist < 0) & (hist < hist.shift(1)) & d["rsi"].between(30, 45)
                & (d["close"] < d["ema20"]) & high_volume)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = (d["close"] - 1.5 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = (d["close"] + 1.5 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 8) Liquidity Sweep / Stop Hunt + Reclaim + Volume
# ---------------------------------------------------------------------------
def liquidity_sweep(df, htf="1D", lookback=15):
    """Harga menyapu swing low/high 15 candle lalu ditutup kembali (reclaim) disertai volume."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    vol_avg = d["volume"].rolling(20).mean()
    prev_low = d["low"].shift(1).rolling(lookback).min()
    prev_high = d["high"].shift(1).rolling(lookback).max()

    uptrend = d["htf_close"] > d["htf_ema200"]
    downtrend = d["htf_close"] < d["htf_ema200"]

    long_ok = uptrend & (d["low"] < prev_low) & (d["close"] > prev_low) & (d["close"] > d["open"]) & (d["volume"] > 1.15 * vol_avg)
    short_ok = downtrend & (d["high"] > prev_high) & (d["close"] < prev_high) & (d["close"] < d["open"]) & (d["volume"] > 1.15 * vol_avg)

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = np.minimum(d["low"] - 0.35 * d["atr"], d["close"] - 1.5 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = np.maximum(d["high"] + 0.35 * d["atr"], d["close"] + 1.5 * d["atr"])[short_ok]
    return out


# ---------------------------------------------------------------------------
# 9) RSI Divergence (Reversal berkonfirmasi Volume)
# ---------------------------------------------------------------------------
def rsi_divergence(df, htf="1D"):
    """Bullish/Bearish RSI(14) divergence antara ayunan 5 candle terakhir vs ayunan sebelumnya."""
    d = add_htf(df, htf)
    d["atr"] = ind.atr(d, 14)
    d["rsi"] = ind.rsi(d["close"], 14)
    vol_avg = d["volume"].rolling(20).mean()

    lo_recent = d["low"].shift(1).rolling(5).min()
    lo_older = d["low"].shift(6).rolling(16).min()
    rsi_lo_recent = d["rsi"].shift(1).rolling(5).min()
    rsi_lo_older = d["rsi"].shift(6).rolling(16).min()

    hi_recent = d["high"].shift(1).rolling(5).max()
    hi_older = d["high"].shift(6).rolling(16).max()
    rsi_hi_recent = d["rsi"].shift(1).rolling(5).max()
    rsi_hi_older = d["rsi"].shift(6).rolling(16).max()

    long_ok = ((lo_recent <= lo_older * 1.001) & (rsi_lo_recent >= rsi_lo_older + 3.0)
               & (rsi_lo_older < 40) & (d["close"] > d["open"]) & (d["volume"] > vol_avg))
    short_ok = ((hi_recent >= hi_older * 0.999) & (rsi_hi_recent <= rsi_hi_older - 3.0)
                & (rsi_hi_older > 60) & (d["close"] < d["open"]) & (d["volume"] > vol_avg))

    out = _empty_output(d)
    out.loc[long_ok, "signal"] = 1
    out.loc[long_ok, "stop"] = np.minimum(lo_recent - 0.4 * d["atr"], d["close"] - 1.5 * d["atr"])[long_ok]
    out.loc[short_ok, "signal"] = -1
    out.loc[short_ok, "stop"] = np.maximum(hi_recent + 0.4 * d["atr"], d["close"] + 1.5 * d["atr"])[short_ok]
    return out


STRATEGIES = {
    "donchian_power": donchian_power,
    "trend_runner": trend_runner,
    "donchian_strict": donchian_strict,
    "donchian_breakout": donchian_breakout,
    "squeeze_breakout": squeeze_breakout,
    "trend_pullback": trend_pullback,
    "liquidity_sweep": liquidity_sweep,
    "rsi_divergence": rsi_divergence,
    "mean_reversion": mean_reversion,
    "momentum": momentum,
}

# Profil exit khusus per strategi (menimpa config["exits"] bila ada)
STRATEGY_EXITS = {
    "trend_runner": {
        "take_profit_r": 6.0,
        "partial_at_r": 999,
        "partial_fraction": 0.0,
        "breakeven_after_partial": False,
        "trail_atr_mult": 3.0,
        "trail_after_r": 1.5,
    },
}


def resolve_exits(cfg, strategy_name=None):
    """Gabungkan pengaturan exit global dengan profil khusus strategi."""
    name = strategy_name or cfg.get("strategy")
    merged = dict(cfg.get("exits", {}))
    merged.update(STRATEGY_EXITS.get(name, {}))
    return merged
