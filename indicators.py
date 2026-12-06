"""Indikator teknikal sederhana berbasis pandas (EMA, RSI, ATR, Bollinger, MACD, ADX)."""
import pandas as pd


def ema(series, period):
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def wilder(series, period):
    """Rata-rata ala Wilder (dipakai RSI, ATR, ADX)."""
    return series.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def rsi(close, period=14):
    change = close.diff()
    gain = wilder(change.clip(lower=0), period)
    loss = wilder(-change.clip(upper=0), period)
    rs = gain / loss
    return 100 - 100 / (1 + rs)


def true_range(df):
    prev_close = df["close"].shift(1)
    return pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)


def atr(df, period=14):
    return wilder(true_range(df), period)


def bollinger(close, period=20, mult=2.0):
    mid = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    return mid, mid + mult * sd, mid - mult * sd


def macd_hist(close, fast=12, slow=26, signal=9):
    line = ema(close, fast) - ema(close, slow)
    return line - line.ewm(span=signal, adjust=False).mean()


def adx(df, period=14):
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = wilder(true_range(df), period)
    plus_di = 100 * wilder(plus_dm, period) / tr
    minus_di = 100 * wilder(minus_dm, period) / tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    return wilder(dx, period)
