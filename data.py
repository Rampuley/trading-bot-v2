"""Pengunduh data candle Binance USDT-M Futures dari data.binance.vision.

Data resmi Binance (arsip zip bulanan + harian), disimpan sebagai CSV di folder
data/ supaya tidak perlu diunduh ulang.

Contoh:
    python data.py BTCUSDT 1h 2024-01-01 2026-11-30
"""
import io
import os
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import requests

BASE_URL = "https://data.binance.vision/data/futures/um"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
COLUMNS = ["open_time", "open", "high", "low", "close", "volume"]


def _download_zip(url):
    """Unduh satu file zip berisi CSV. Return DataFrame, atau None kalau belum ada (404)."""
    r = requests.get(url, timeout=60)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    archive = zipfile.ZipFile(io.BytesIO(r.content))
    text = archive.read(archive.namelist()[0]).decode()
    df = pd.read_csv(io.StringIO(text), header=None, usecols=range(6))
    df = df[df[0] != "open_time"]  # file baru punya baris header, file lama tidak
    df.columns = COLUMNS
    return df.astype(float)


def _cached(path, url):
    """Ambil dari cache CSV kalau ada, kalau tidak unduh lalu simpan secara atomik."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return pd.read_csv(path)
    df = _download_zip(url)
    if df is not None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        df.to_csv(tmp, index=False)
        os.replace(tmp, path)
    return df


def _month_data(symbol, interval, year, month):
    folder = os.path.join(DATA_DIR, symbol, interval)
    ym = f"{year}-{month:02d}"
    monthly_url = f"{BASE_URL}/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{ym}.zip"
    df = _cached(os.path.join(folder, f"{ym}.csv"), monthly_url)
    if df is not None:
        return df

    # File bulanan belum terbit (bulan berjalan) -> pakai file harian sampai kemarin
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    day = date(year, month, 1)
    frames = []
    while day.month == month and day <= yesterday:
        d = day.isoformat()
        daily_url = f"{BASE_URL}/daily/klines/{symbol}/{interval}/{symbol}-{interval}-{d}.zip"
        part = _cached(os.path.join(folder, "daily", f"{d}.csv"), daily_url)
        if part is not None:
            frames.append(part)
        day += timedelta(days=1)
    if not frames:
        return None
    return pd.concat(frames)


def load_klines(symbol, interval, start, end):
    """Return DataFrame OHLCV ber-index waktu UTC (waktu buka candle) untuk [start, end]."""
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)

    frames = []
    year, month = start_ts.year, start_ts.month
    while (year, month) <= (end_ts.year, end_ts.month):
        df = _month_data(symbol, interval, year, month)
        if df is not None:
            frames.append(df)
        month += 1
        if month == 13:
            year, month = year + 1, 1

    if not frames:
        raise RuntimeError(f"Tidak ada data untuk {symbol} {interval} {start}..{end}")

    df = pd.concat(frames)
    # Jaga-jaga: beberapa arsip memakai mikrodetik, bukan milidetik
    df.loc[df["open_time"] > 1e14, "open_time"] = df["open_time"] / 1000
    df["time"] = pd.to_datetime(df["open_time"].astype("int64"), unit="ms", utc=True)
    df = df.drop_duplicates("time").set_index("time").sort_index()
    df = df[["open", "high", "low", "close", "volume"]]
    return df[(df.index >= start_ts) & (df.index < end_ts)]


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print("Pakai: python data.py SYMBOL INTERVAL START END")
        sys.exit(1)
    data = load_klines(*sys.argv[1:])
    print(data.head(3))
    print("...")
    print(data.tail(3))
    print(f"{len(data)} candle")
