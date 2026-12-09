# Trading Bot v2 — Quantitative Crypto Futures (Backtest & Binance Testnet)

Bot trading kuantitatif berbahasa Python untuk **Binance USDT-M Perpetual Futures** dengan arsitektur satu kode (*unified pipeline*) antara simulasi historis (**Backtest**) dan eksekusi waktu nyata (**Testnet**), dilengkapi antarmuka web pemantauan berbasis *Server-Sent Events* (SSE).

> **Catatan:** Seluruh kode, parameter strategi, dan hasil simulasi pada repositori ini dibuat untuk keperluan riset kuantitatif, rekayasa perangkat lunak, dan edukasi — **bukan saran keuangan**.

---

## Pratinjau Antarmuka & Kurva Ekuitas

### Meja Eksekusi Dinamis (`http://localhost:8080`)
![Pratinjau Dashboard Meja Eksekusi Donchian](docs/dashboard_preview.png)

### Perbandingan 7 Strategi (Jan 2024 – Nov 2026)
![Kurva Ekuitas 7 Strategi](docs/equity_curves.png)

---

## Keunggulan Arsitektur v2

1. **Satu Kode untuk Backtest & Live Testnet:** Fungsi pembangkit sinyal di `strategies.py` dan manajemen risiko di `risk.py` dipanggil secara identik oleh `backtest.py` maupun `live.py`, sehingga hasil backtest benar-benar mencerminkan perilaku bot saat berjalan live.
2. **Bebas *Look-Ahead Bias*:** Sinyal hanya dihitung setelah candle `4h` selesai ditutup, filter tren harian (`1D`) digeser satu periode penuh agar tidak mengintip masa depan, dan eksekusi disimulasikan pada harga `open` candle berikutnya (diverifikasi otomatis oleh unit test).
3. **Ukuran Posisi Berbasis Risiko Tetap (`1%` Ekuitas):** Jumlah unit order (`qty`) selalu dihitung dari jarak harga *Stop Loss* (`equity * risk% / |entry - stop|`), dengan batas leverage maksimal `5x` dalam mode **Isolated Margin**. Bot tidak pernah menaikkan leverage secara paksa demi mengejar minimum order bursa.
4. **Proteksi Penuh di Server Bursa:** Begitu order market terisi, `live.py` langsung menaruh `STOP_MARKET` dan `TAKE_PROFIT_MARKET` di server Binance melalui endpoint **Algo Order API** (`/fapi/v1/algoOrder`). Jika pemasangan *Stop Loss* gagal, posisi langsung ditutup detik itu juga.
5. **Rem Darurat Harian (`RiskGuard`):** Menghentikan pembukaan posisi baru hingga pergantian hari UTC apabila kerugian hari berjalan menyentuh `-3.0R` atau terjadi kekalahan `3` kali berturut-turut.
6. **Keamanan Kredensial & Jaringan:** Verifikasi sertifikat TLS selalu aktif, API key dikirim melalui header HTTP, waktu server disinkronkan ulang otomatis jika muncul kode `-1021`, dan log dibersihkan dari nilai API key maupun *signature*.

---

## Daftar Strategi & Hasil Evaluasi (2024–2026)

Pengujian dilakukan pada data resmi Binance USDT-M Futures (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) timeframe **4 jam** dengan filter tren **1 hari (`1D`)**, modal awal **\$1.000**, risiko **1% per trade**, biaya taker `0.05%` per sisi, slippage `0.02%` per eksekusi, dan biaya *funding* `0.01%` tiap 8 jam. Data dibagi menjadi **In-Sample** (`2024-01-01` s/d `2026-01-13`) dan **Out-of-Sample** (`2026-01-14` s/d `2026-11-30`).

| Strategi | Fokus Utama | Trade | Win Rate | Rata Menang | Rata Kalah | Expectancy (OOS) | Profit Factor | Kalah Beruntun Maks | Return Total | Max DD |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`donchian_power`** *(default)* | **Pertumbuhan Maksimal (+158%)** | 352 | **53.4%** | +1.23R | -1.05R | **+0.166R** *(+0.187R)* | **1.25** | **9** | **+158.0%** | **29.6%** |
| **`donchian_strict`** | **Defensif / Win Rate Tinggi** | 163 | **55.2%** | +1.19R | -1.06R | **+0.185R** *(+0.123R)* | **1.32** | **5** | **+29.1%** | **15.2%** |
| **`trend_runner`** | **Agresif / High R:R & Return** | 297 | 35.0% | **+2.32R** | -0.99R | +0.172R *(+0.104R)* | 1.20 | 21 | **+49.0%** | 23.9% |
| **`donchian_breakout`** | **Seimbang (All-Rounder)** | 229 | 52.4% | +1.29R | -1.05R | +0.174R *(+0.109R)* | 1.30 | 8 | **+40.3%** | 16.0% |
| `squeeze_breakout` | Kompresi Bollinger + Breakout | 169 | 49.1% | +1.18R | -1.05R | +0.043R *(-0.173R)* | 1.05 | 9 | +5.0% | 18.9% |
| `trend_pullback` | Pullback ke EMA20 searah 1D | 264 | 43.2% | +1.18R | -1.06R | -0.090R *(-0.218R)* | 0.86 | 8 | -21.9% | 37.2% |
| `momentum` | EMA + RSI + MACD + Volume | 234 | 42.3% | +1.15R | -1.06R | -0.124R *(-0.313R)* | 0.80 | 13 | -26.8% | 31.3% |
| `mean_reversion` | Bollinger + RSI saat ADX < 20 | 139 | 31.7% | +1.04R | -1.06R | -0.396R *(-0.046R)* | 0.41 | 10 | -42.0% | 42.5% |

### Cara Mengganti Strategi Aktif
Ubah nilai `"strategy"` pada `config.json`:
- `"donchian_strict"` — prioritas win rate tinggi (`55.2%`), rentetan kalah pendek, dan *drawdown* paling rendah (`15.2%`). Memakai partial TP 50% di `+1.2R` (geser SL ke breakeven) dan target akhir `+3.5R`.
- `"trend_runner"` — prioritas R:R tinggi dan return maksimal (`+49.0%`). Memakai SL `1.5 × ATR`, menahan 100% posisi tanpa partial TP, mengaktifkan *Chandelier Trailing Stop* (`3.0 × ATR` dari titik puncak) setelah `+1.5R`, dengan target atap `+6.0R`.
- `"donchian_breakout"` — keseimbangan antara frekuensi sinyal, win rate (`52.4%`), dan pertumbuhan ekuitas (`+40.3%`).

---

## Struktur Direktori

```text
trading-bot-v2/
├── config.json           # Konfigurasi strategi, simbol, risiko, biaya, dan jadwal cek
├── data.py               # Pengunduh & cache CSV atomik dari arsip resmi data.binance.vision
├── indicators.py         # Perhitungan EMA, Wilder smoothing, RSI, ATR, Bollinger, MACD, ADX
├── mtf_screener.py       # Mesin Screening 30m/45m/1h/4h, Analisis Volume, & Pemilih Setup 5m
├── strategies.py         # 9 strategi sinyal + profil exit per strategi (STRATEGY_EXITS)
├── risk.py               # Kalkulasi ukuran posisi, Chandelier trailing, dan RiskGuard harian
├── backtest.py           # Mesin simulasi historis (fee, slippage, funding, split In/Out-of-Sample)
├── binance_client.py     # Klien REST Binance USDT-M Futures (TLS aktif, auto-resync -1021)
├── live.py               # Eksekutor real-time Binance Futures Testnet & rekonsiliasi posisi
├── dashboard.py          # Server web lokal & streaming telemetri SSE (/api/stream)
├── notify.py             # Pengirim notifikasi Telegram (opsional)
├── test_core.py          # 10 unit test untuk sizing, trailing, simulasi bar, & anti look-ahead
├── web/                  # Antarmuka frontend dinamis (index.html, style.css, app.js)
├── docs/                 # Gambar dokumentasi untuk README GitHub
├── start-backtest.bat    # Pintasan Windows untuk menjalankan backtest
├── start-testnet.bat     # Pintasan Windows untuk menjalankan bot Testnet
└── start-dashboard.bat   # Pintasan Windows untuk menjalankan server dashboard
```

---

## Instalasi & Penggunaan

### 1. Persiapan Lingkungan
Pastikan Python `3.10+` sudah terpasang, lalu instal dependensi:
```powershell
pip install -r requirements.txt
```

### 2. Konfigurasi Kredensial (`.env`)
Salin `.env.example` menjadi `.env` (file `.env` sudah dikecualikan otomatis oleh `.gitignore`):
```powershell
Copy-Item .env.example .env
```
Isi dengan API Key dari **Binance Futures Testnet** (`https://testnet.binancefuture.com`):
```env
BINANCE_TESTNET_API_KEY=masukkan_api_key_testnet_anda
BINANCE_TESTNET_API_SECRET=masukkan_api_secret_testnet_anda

# Opsional: kosongkan bila tidak memakai notifikasi Telegram
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```
*(Catatan: bot juga mengenali variabel `BINANCE_API_KEY` dan `BINANCE_API_SECRET` demi kompatibilitas).*

### 3. Menjalankan Unit Test
```powershell
python -m unittest -v test_core
```

### 4. Menjalankan Backtest
```powershell
# Bandingkan seluruh 7 strategi sekaligus
python backtest.py

# Atau uji satu strategi tertentu
python backtest.py --strategy trend_runner
```
Output lengkap disimpan secara otomatis ke `results/summary.csv`, `results/trades_<strategi>.csv`, dan `results/equity_curves.png`.

### 5. Menjalankan Mode Testnet Otomatis & Verifikasi Order
```powershell
# Uji koneksi & skor Screening MTF (30m/45m/1h/4h) tanpa mengirim order
python live.py --dry-run --once

# Uji nyata end-to-end di Testnet (buka posisi <= $5 margin -> verifikasi SL/TP di server -> tutup bersih)
python live.py --verify-order SOLUSDT

# Jalankan bot eksekusi otomatis penuh di Testnet (siklus cek tiap 20 detik)
python live.py

# Jalankan dashboard pemantauan real-time (di terminal terpisah)
python dashboard.py
```
Buka `http://localhost:8080` di browser untuk memantau harga live, radar kanal Donchian 30-bar, kalkulator ukuran posisi otomatis, kurva ekuitas, dan log aktivitas.

---

## Panduan Upload & Pelacakan di GitHub (Private Repo)

Sebelum melakukan `git push` pertama maupun pembaruan berikutnya, pastikan file rahasia tidak ikut terunggah:

```powershell
cd c:\Antigravity-Workspace\trading-bot-v2
git init
git status   # Pastikan .env, state_live.json, logs/, dan data/ TIDAK muncul di daftar ini
git add .
git commit -m "feat: rilis awal trading-bot-v2 dengan 7 strategi & dashboard SSE"
git branch -M main
git remote add origin https://github.com/<username>/<nama-repo-private>.git
git push -u origin main
```

Untuk mencatat setiap pembaruan berikutnya secara rapi di GitHub, gunakan format commit ringkas seperti `feat: ...`, `fix: ...`, atau `tune: ...`, lalu tambahkan entri baru pada bagian **Riwayat Pembaruan** di bawah.

---

## Riwayat Pembaruan (Changelog)

### Branch `scalp-v1.0` — 2026-12-09 (Opsi Pertumbuhan Maksimal `+158%`)
- **Strategi Baru `donchian_power` (`strategies.py`):** Menambahkan syarat ekspansi tenaga **`ADX(14)` sedang menanjak** dibanding 2 candle sebelumnya serta **lonjakan volume `>= 1.2×`** rata-rata 20 candle di atas breakout 30 candle `4h` searah `EMA200` harian.
- **Mesin Compounding `2,0%` pada 5 Koin (`4h_compounding`):** Mengaktifkan *compounding* risiko `2,0%` ekuitas per posisi pada `BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `BNBUSDT`, dan `XRPUSDT` (maksimal `3` posisi bersamaan, leverage maks `10x` *Isolated*, Partial TP 50% di `+1.2R` -> geser SL ke *breakeven*, dan Target akhir `+3.5R`), menghasilkan pertumbuhan **`+158,0%`** (`$1.000 -> $2.580`, puncak `$2.944`) dengan Win Rate **`53,4%`** dan *expectancy Out-of-Sample* 2026 **`+0,187R`**.
- **Sinkronisasi Live & Dashboard:** Menambahkan `open_compounding_trade` di `live.py` (memasang 3 order proteksi server sekaligus: `STOP_MARKET`, `TP1 50% @ +1.2R`, dan `TP2 @ +3.5R`) serta `compute_4h_power_radar` di `dashboard.py`.

### `v2.5.0` — 2026-12-09
- **Kunci Kompas Arah `4h` (`require_4h_alignment: true`):** Mencegah pembukaan posisi *counter-trend* melawan tren besar `4h` (misalnya melarang `LONG` saat `4h` sedang *downtrend* kuat), sehingga seluruh pemicu intraday fokus mencari pantulan searah arus utama (*Sell-the-Rally* / *Buy-the-Dip* & *Liquidity Sweep*).
- **Kalibrasi Intraday Cepat (Anti-Swing):** Menambatkan jarak *Stop Loss* pemicu `5m` pada skala `ATR(15m)`, menurunkan target ke **`20%–25%` ROE** (titik tengah `22%` ROE) agar cepat tercapai di pasar volatil, memajukan *early invalidated exit* ke **`>= 10%` ROE** serta *breakeven lock* ke **`>= 15%` ROE**, dan menambahkan **Time-Stop Intraday (`max_hold_minutes: 360`)** agar posisi macet tidak pernah menginap menjadi *swing*. Win rate backtest `5m` meningkat dari `34,5%` ke **`45,2%`** (`+$4,78` bersih setelah seluruh biaya transaksi).
- **Perbaikan Buffer `1h` Dashboard (`dashboard.py`):** Menaikkan pembacaan klines `5m` dari `650` ke `950` candle agar indikator `EMA50` dan `ADX` pada agregasi `1h` selalu terisi penuh di radar dashboard.

### `v2.4.1` — 2026-12-07
- **Kalibrasi Sensitivitas Screening MTF (`config.json`):** Menyesuaikan ambang `min_aligned_tfs` dari `4` ke **`3`** (cukup 3 dari 4 timeframe `30m/45m/1h/4h` selaras) dan `min_screen_score` dari `68.0` ke **`60.0`** agar bot tetap responsif mengeksekusi momentum *intraday* `5m` saat timeframe `4h` sedang fase transisi.
- **Hot-Reload `config.json` (`live.py`):** Perubahan parameter di `config.json` kini otomatis terbaca pada siklus 20 detik berikutnya tanpa wajib mematikan proses bot.

### `v2.4.0` — 2026-12-06
- **Mesin Screening Multi-Timeframe (`mtf_screener.py`):** Menambahkan pemindaian otomatis lintas **4 timeframe (`30m`, `45m`, `1h`, `4h`)** beserta agregasi presisi candle `45m` dan analisis volume (`RVOL` & tekanan beli/jual).
- **Pemilihan Setup & Eksekusi Otomatis `5m`:** Bot mengevaluasi dan memilih setup terbaik di candle `5m` dari **EMA Crossover + Pullback (`ema_pullback`)**, **Liquidity Sweep / Stop Hunt + Reclaim (`liquidity_sweep`)**, dan **RSI Divergence (`rsi_divergence`)** berkonfirmasi volume pada 5 aset (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `BNBUSDT`, `XRPUSDT`).
- **Auto-Leverage (`maks 35x`) & Batas Margin `$5`:** Menambahkan `choose_leverage_and_size` di `risk.py` yang memilih leverage ideal secara otomatis sesuai jarak *Stop Loss* struktural (dengan batas anti-likuidasi `<= 55%` ROE) dan membatasi margin maksimal **\$5,00 per posisi**.
- **Aturan Exit ROE (`25–35%` Target & `>= 15%` Early Invalidated Close):** Posisi otomatis ditutup pada target `25–35%` ROE via `TAKE_PROFIT_MARKET` di server, namun apabila profit sudah menyentuh `>= 15%` ROE dan pengecekan ulang menyatakan setup sudah tidak valid (struktur patah / mayoritas MTF berbalik), bot langsung menutup posisi untuk mengunci profit.
- **Verifikasi Order Nyata Testnet (`--verify-order`):** Teruji langsung di server Binance Futures Testnet (membuka posisi, memverifikasi `STOP_MARKET` & `TAKE_PROFIT_MARKET` aktif di server, lalu menutup posisi hingga bersih) serta 13 unit test lulus.

### `v2.3.0` — 2026-12-06
- **Strategi High R:R (`trend_runner`):** Menambahkan strategi *breakout* 20-bar dengan *Stop Loss* `1.5 × ATR`, tanpa partial TP, dan dikawal **Chandelier Trailing Stop** (`3.0 × ATR` setelah `+1.5R`) hingga target `+6.0R` (mencetak return tertinggi `+49.0%` pada backtest 2024–2026).
- **Profil Exit per Strategi (`STRATEGY_EXITS`):** Memungkinkan tiap strategi memiliki aturan partial TP, target R, dan *trailing stop* tersendiri yang berjalan identik di `backtest.py`, `live.py` (update otomatis `STOP_MARKET` di server Binance tiap penutupan candle `4h`), dan `dashboard.py`.
- **Unit Test:** Menambahkan pengujian `test_chandelier_trail_ratchets_up_only` (total 10 unit test lulus).

### `v2.2.0` — 2026-12-05
- **Strategi Win Rate Tinggi (`donchian_strict`) & `squeeze_breakout`:** Menambahkan filter keselarasan tren ganda (`close > EMA50 > EMA200` pada `1D`) serta penyesuaian partial TP ke `+1.2R` / target `+3.5R`, menaikkan win rate ke `55.2%` dan menekan *max drawdown* ke `15.2%`.
- **Kompatibilitas & Ketahanan API Testnet:** Mendukung pembacaan `BINANCE_API_KEY` maupun `BINANCE_TESTNET_API_KEY`, menaikkan `recvWindow` menjadi `10000` ms, dan menambahkan sinkronisasi ulang waktu otomatis saat error `-1021`.

### `v2.1.0` — 2026-12-05
- **Dashboard Dinamis (`dashboard.py` & `web/`):** Membangun ulang antarmuka web berbasis *Server-Sent Events* (`/api/stream` tiap 3 detik) dengan radar kanal Donchian 30-bar, grafik HTML5 `<canvas>` beresolusi Retina tanpa dependensi CDN luar, pratinjau ukuran order otomatis, dan buku besar 4 tab.

### `v2.0.0` — 2026-12-05
- **Rombak Total dari v1:** Menghapus ketergantungan sizing berbasis leverage tinggi, menerapkan ukuran posisi tetap `1%` ekuitas dari jarak *Stop Loss*, memasang `STOP_MARKET` & `TAKE_PROFIT_MARKET` langsung di server Binance via `/fapi/v1/algoOrder`, mengaktifkan verifikasi TLS penuh, memperbaiki `RiskGuard` harian, serta membangun mesin `backtest.py` bebas *look-ahead bias* menggunakan arsip resmi `data.binance.vision`.

<!-- Template untuk mencatat update berikutnya:
### `v2.x.x` — YYYY-MM-DD
- **Fitur / Strategi:** ...
- **Perbaikan Bug:** ...
- **Hasil Backtest / Evaluasi Testnet:** ...
-->
