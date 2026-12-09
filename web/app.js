/* Antarmuka Dinamis Meja Eksekusi Donchian (tanpa ketergantungan CDN eksternal) */
(function () {
  "use strict";

  const state = {
    snapshot: null,
    selectedSymbol: "BTCUSDT",
    chartMode: "channel",
    ledgerTab: "backtest-summary",
    lastPrices: {},
    streamPaused: false,
    eventSource: null,
    hoverX: null,
  };

  const STRAT_COLORS = {
    donchian_power: "#10b981",
    trend_runner: "#eab308",
    donchian_breakout: "#14b8a6",
    donchian_strict: "#a855f7",
    squeeze_breakout: "#22c55e",
    liquidity_sweep: "#06b6d4",
    rsi_divergence: "#ec4899",
    trend_pullback: "#f97316",
    momentum: "#38bdf8",
    mean_reversion: "#f43f5e",
  };

  const el = (id) => document.getElementById(id);

  function fmtPrice(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const n = Number(val);
    const dec = n >= 1000 ? 2 : n >= 10 ? 2 : 4;
    return n.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }

  function fmtUsd(val) {
    if (val === null || val === undefined) return "—";
    const n = Number(val);
    const sign = n > 0 ? "+" : n < 0 ? "-" : "";
    return sign + "$" + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtR(val) {
    const n = Number(val || 0);
    return (n > 0 ? "+" : "") + n.toFixed(2) + "R";
  }

  function toneClass(val) {
    const n = Number(val);
    return n > 0 ? "pos" : n < 0 ? "neg" : "";
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  /* ---------------- Masthead & Strip Akun ---------------- */
  function renderTop(snap) {
    const cfg = snap.config || {};
    const acc = snap.account || {};

    el("cfg-pill").textContent = `${cfg.strategy || "mtf_auto"} · entry ${cfg.timeframe || "5m"} (${cfg.htf_timeframe || "30m/45m/1h/4h"})`;
    el("server-clock").textContent = snap.server_time_wib || "—";

    const keyPill = el("key-pill");
    if (snap.has_api_keys) {
      keyPill.textContent = "API Key Testnet terhubung";
      keyPill.className = "pill pill-ok";
    } else {
      keyPill.textContent = "Mode pantau publik (.env belum diisi)";
      keyPill.className = "pill pill-warn";
    }

    el("equity-source").textContent = acc.equity_source || "Ekuitas kerja";
    el("acc-equity").textContent = "$" + Number(acc.equity || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    const unreal = Number(acc.unrealized_pnl || 0);
    const unrealEl = el("acc-unrealized");
    unrealEl.textContent = `Unrealized ${fmtUsd(unreal)}`;
    unrealEl.className = "stat-delta " + toneClass(unreal);

    const real = Number(acc.realized_pnl || 0);
    const realEl = el("acc-realized");
    realEl.textContent = fmtUsd(real);
    realEl.className = "stat-figure " + toneClass(real);

    const pfVal = Number(acc.live_profit_factor || 0);
    el("acc-pf").textContent = acc.live_trades ? `PF ${pfVal.toFixed(2)}` : "Belum ada trade";

    const wr = Number(acc.live_win_rate || 0);
    const wrPctEl = el("acc-winrate-pct");
    wrPctEl.textContent = acc.live_trades ? `${wr.toFixed(1)}%` : "0.0%";
    wrPctEl.className = "mono-val " + (acc.live_trades ? (wr >= 50 ? "pos" : "neg") : "");

    const wrBar = el("winrate-bar");
    wrBar.style.width = `${acc.live_trades ? Math.min(100, wr) : 0}%`;
    wrBar.style.backgroundColor = wr >= 50 ? "#14b8a6" : "#f43f5e";

    el("acc-winrate").textContent = `${acc.live_wins || 0} menang · ${acc.live_losses || 0} kalah (${acc.live_trades || 0} trade)`;

    const limitR = Number(cfg.daily_loss_limit_r || 3);
    const dayR = Number(acc.day_r || 0);
    el("guard-day-r").textContent = `${fmtR(dayR)} / -${limitR.toFixed(1)}R`;
    const usedPct = dayR < 0 ? Math.min(100, (Math.abs(dayR) / limitR) * 100) : 0;
    const bar = el("guard-day-bar");
    bar.style.width = `${usedPct}%`;
    bar.style.backgroundColor = usedPct >= 80 ? "#f43f5e" : usedPct >= 45 ? "#f59e0b" : "#14b8a6";

    const statusNote = el("guard-status-note");
    if (acc.paused) {
      statusNote.textContent = "Rem darurat aktif — jeda sampai hari UTC berikutnya";
      statusNote.className = "stat-note neg";
    } else {
      statusNote.textContent = "Rem risiko aman · Siap mengeksekusi sinyal";
      statusNote.className = "stat-note";
    }

    const openCount = (snap.open_positions || []).length;
    const isComp = cfg.engine === "4h_compounding";
    el("slot-text").textContent = `Slot ${openCount}/${cfg.max_open_positions || 3}`;
    el("risk-rule-note").textContent = cfg.fixed_margin_usdt
      ? `Entry $${cfg.fixed_margin_usdt}/trade · Lev 10-${cfg.max_leverage || 20}x`
      : (isComp
          ? `Compounding ${cfg.risk_per_trade_pct || 2}% · Maks ${cfg.max_leverage || 10}x`
          : `Margin maks $${cfg.max_margin_usdt || 5} · Lev maks ${cfg.max_leverage || 35}x`);

    const maxConsec = Number(cfg.max_consecutive_losses || 3);
    const consec = Number(acc.consecutive_losses || 0);
    const dotsHtml = [];
    for (let i = 0; i < maxConsec; i++) {
      dotsHtml.push(`<span class="loss-dot ${i < consec ? "hit" : ""}"></span>`);
    }
    el("loss-dots").innerHTML = dotsHtml.join("");
  }

  /* ---------------- Radar Kanal Donchian ---------------- */
  function renderRadar(snap) {
    const list = el("radar-list");
    const items = snap.radar || [];
    if (!items.length) {
      list.innerHTML = `<div class="empty-box">Menunggu data klines dari Binance Futures Testnet...</div>`;
      return;
    }

    if (!items.some((x) => x.symbol === state.selectedSymbol)) {
      state.selectedSymbol = items[0].symbol;
    }
    list.querySelectorAll(".empty-box").forEach((n) => n.remove());
    el("selected-sym-label").textContent = state.selectedSymbol;

    items.forEach((item) => {
      let row = list.querySelector(`[data-symbol="${item.symbol}"]`);
      if (!row) {
        row = document.createElement("div");
        row.className = "radar-row";
        row.tabIndex = 0;
        row.dataset.symbol = item.symbol;
        row.addEventListener("click", () => selectSymbol(item.symbol));
        row.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            selectSymbol(item.symbol);
          }
        });
        row.innerHTML = `
          <div>
            <div class="sym-title">
              <span class="sym-code"></span>
              <span class="bias-tag"></span>
            </div>
            <div class="sym-sub"></div>
          </div>
          <div class="price-cell">
            <span class="price-live"></span>
            <span class="chg-24h"></span>
          </div>
          <div class="channel-wrap">
            <div class="channel-bounds">
              <span class="bound-low"></span>
              <span class="bound-pos"></span>
              <span class="bound-high"></span>
            </div>
            <div class="channel-rail">
              <div class="channel-fill"></div>
              <div class="channel-marker"></div>
            </div>
          </div>
          <div class="trigger-summary">
            <span class="trigger-dist"></span>
            <span class="trigger-meta"></span>
          </div>
        `;
        list.appendChild(row);
      }

      row.classList.toggle("selected", item.symbol === state.selectedSymbol);
      row.querySelector(".sym-code").textContent = item.symbol;
      const biasEl = row.querySelector(".bias-tag");
      biasEl.textContent = item.mode === "4h_compounding"
        ? `Tren 1D ${item.bias}`
        : `MTF ${item.bias} · ${item.aligned_tfs || 0}/4 TF`;
      biasEl.className = `bias-tag bias-${item.bias}`;
      row.querySelector(".sym-sub").textContent =
        `${item.tf_summary || ""} · Vol ${item.vol_ratio}x`;

      const priceCell = row.querySelector(".price-cell");
      const prev = state.lastPrices[item.symbol];
      if (prev !== undefined && prev !== item.price) {
        const cls = item.price > prev ? "flash-up" : "flash-down";
        priceCell.classList.remove("flash-up", "flash-down");
        void priceCell.offsetWidth;
        priceCell.classList.add(cls);
        setTimeout(() => priceCell.classList.remove(cls), 550);
      }
      state.lastPrices[item.symbol] = item.price;

      row.querySelector(".price-live").textContent = "$" + fmtPrice(item.price);
      const chgEl = row.querySelector(".chg-24h");
      const chg = Number(item.change_24h_pct || 0);
      chgEl.textContent = `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}% (24j)`;
      chgEl.className = `chg-24h ${toneClass(chg)}`;

      row.querySelector(".bound-low").textContent = `Low $${fmtPrice(item.donchian_low)}`;
      row.querySelector(".bound-pos").textContent = `Posisi kanal ${item.channel_pos_pct.toFixed(0)}%`;
      row.querySelector(".bound-high").textContent = `High $${fmtPrice(item.donchian_high)}`;
      row.querySelector(".channel-fill").style.width = `${item.channel_pos_pct}%`;
      row.querySelector(".channel-marker").style.left = `${item.channel_pos_pct}%`;

      const distEl = row.querySelector(".trigger-dist");
      if (item.active_setup) {
        distEl.textContent = `BREAKOUT SIAP: ${item.active_setup}`;
        distEl.className = "trigger-dist pos";
      } else if (item.mode === "4h_compounding") {
        distEl.textContent = `${Number(item.dist_to_trigger_pct || 0).toFixed(2)}% ke pemicu ${item.bias}`;
        distEl.className = "trigger-dist";
      } else {
        distEl.textContent = `Skor MTF ${Number(item.mtf_score || 0).toFixed(1)} / 100`;
        distEl.className = "trigger-dist";
      }
      row.querySelector(".trigger-meta").textContent = item.mode === "4h_compounding"
        ? `Pemicu $${fmtPrice(item.trigger_price)} · Vol ≥1.2x (${item.vol_ratio}x)`
        : `Entry 5m · RSI ${item.rsi} · Vol ${item.vol_ratio}x`;
    });
  }

  function selectSymbol(symbol) {
    state.selectedSymbol = symbol;
    el("selected-sym-label").textContent = symbol;
    if (state.snapshot) {
      renderRadar(state.snapshot);
      renderSidePanels(state.snapshot);
      drawMainCanvas();
    }
  }

  /* ---------------- Panel Samping: Posisi & Kalkulator ---------------- */
  function renderSidePanels(snap) {
    const open = snap.open_positions || [];
    el("open-pos-badge").textContent = `${open.length} aktif`;
    const openBox = el("open-positions-box");

    if (!open.length) {
      openBox.innerHTML = `
        <div class="empty-box" style="padding: 10px 2px;">
          Belum ada posisi terbuka. Begitu candle 4 jam ditutup menembus kanal Donchian searah EMA200 harian, bot otomatis memasang entry beserta <code>STOP_MARKET</code> dan <code>TAKE_PROFIT_MARKET</code> di server Binance.
        </div>`;
    } else {
      openBox.innerHTML = open.map((p) => `
        <div class="pos-card">
          <div class="pos-top">
            <div>
              <strong>${esc(p.symbol)}</strong>
              <span class="bias-tag bias-${esc(p.side)}">${esc(p.side)} ${p.leverage || ""}x</span>
              <span class="pill">${esc(p.setup || "mtf")}</span>
              ${p.be_locked ? `<span class="pill pill-ok">BE Terkunci</span>` : ""}
            </div>
            <strong class="mono-val ${toneClass(p.unrealized_pnl)}">
              ${fmtUsd(p.unrealized_pnl)} (${p.current_roe_pct >= 0 ? "+" : ""}${Number(p.current_roe_pct || 0).toFixed(1)}% ROE)
            </strong>
          </div>
          <div class="ruler-grid">
            <div class="ruler-item"><span>Entry (Margin $${p.margin_used})</span><strong>$${fmtPrice(p.entry)}</strong></div>
            <div class="ruler-item"><span>Sekarang</span><strong>$${fmtPrice(p.current)}</strong></div>
            <div class="ruler-item"><span>Stop Loss</span><strong class="neg">$${fmtPrice(p.stop)}</strong></div>
            <div class="ruler-item"><span>Target 25-35%</span><strong class="pos">$${fmtPrice(p.target)}</strong></div>
          </div>
        </div>
      `).join("");
    }

    const item = (snap.radar || []).find((x) => x.symbol === state.selectedSymbol);
    el("preview-sym-tag").textContent = state.selectedSymbol;
    const prevBox = el("order-preview-box");
    if (!item || !item.preview) {
      prevBox.innerHTML = `<div class="empty-box">Pilih simbol pada radar di atas.</div>`;
      return;
    }
    const pv = item.preview;
    const isCompPv = item.mode === "4h_compounding";
    const qtyNote = pv.qty > 0
      ? (isCompPv
          ? `${pv.qty} koin · Lev ${pv.leverage}x · Margin $${pv.margin_usdt.toFixed(2)} (risiko $${pv.risk_usdt.toFixed(2)})`
          : `${pv.qty} koin · Lev ${pv.leverage}x · Margin $${pv.margin_usdt.toFixed(2)}`)
      : "Jarak SL 4h saat ini terlalu lebar untuk batas aman margin $5";

    prevBox.innerHTML = `
      <div class="pos-card">
        <div class="pos-top">
          <span>Strategi: <strong>${esc(pv.setup)}</strong></span>
          <span class="bias-tag bias-${pv.side}">${pv.side} ${pv.leverage ? pv.leverage + "x" : ""}</span>
        </div>
        <div class="sym-sub" style="margin-bottom: 8px;">Alokasi: <strong style="color: var(--ink)">${esc(qtyNote)}</strong></div>
        <div class="ruler-grid">
          <div class="ruler-item"><span>${isCompPv ? "Stop (2×ATR)" : `Stop (-${pv.stop_roe_pct}% ROE)`}</span><strong class="neg">$${fmtPrice(pv.stop)}</strong></div>
          <div class="ruler-item"><span>Harga Saat Ini</span><strong>$${fmtPrice(pv.entry)}</strong></div>
          <div class="ruler-item"><span>${isCompPv ? `Partial +${pv.partial_r}R` : "Jaga ≥10% ROE"}</span><strong class="warn">$${fmtPrice(pv.tp1)}</strong></div>
          <div class="ruler-item"><span>${isCompPv ? `Target +${pv.target_r}R` : `TP +${pv.target_roe_pct}% ROE`}</span><strong class="pos">$${fmtPrice(pv.tp2)}</strong></div>
        </div>
      </div>
    `;
  }

  /* ---------------- Grafik Canvas Interaktif (Retina) ---------------- */
  function drawMainCanvas() {
    const canvas = el("main-canvas");
    if (!canvas || !state.snapshot) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const width = Math.max(300, rect.width - 24);
    const height = Math.max(220, rect.height - 24);
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    if (state.chartMode === "channel") {
      drawChannelChart(ctx, width, height);
    } else {
      drawEquityCurves(ctx, width, height);
    }
  }

  function drawChannelChart(ctx, w, h) {
    const item = (state.snapshot.radar || []).find((x) => x.symbol === state.selectedSymbol);
    if (!item || !item.candles || !item.candles.length) return;

    const candles = item.candles;
    const pad = { top: 18, right: 76, bottom: 28, left: 14 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    let minP = Math.min(item.donchian_low, ...candles.map((c) => c.l));
    let maxP = Math.max(item.donchian_high, ...candles.map((c) => c.h));
    const margin = (maxP - minP) * 0.08 || 1;
    minP -= margin;
    maxP += margin;

    const yOf = (p) => pad.top + (1 - (p - minP) / (maxP - minP)) * plotH;
    const stepX = plotW / candles.length;

    // Grid horizontal
    ctx.strokeStyle = "#172636";
    ctx.lineWidth = 1;
    ctx.font = "11px 'JetBrains Mono', monospace";
    ctx.fillStyle = "#6e869f";
    for (let i = 0; i <= 4; i++) {
      const p = minP + ((maxP - minP) * i) / 4;
      const y = yOf(p);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(fmtPrice(p), w - pad.right + 8, y + 4);
    }

    // Koridor Donchian 30-bar
    const yHigh = yOf(item.donchian_high);
    const yLow = yOf(item.donchian_low);
    ctx.fillStyle = "rgba(56, 189, 248, 0.05)";
    ctx.fillRect(pad.left, yHigh, plotW, yLow - yHigh);

    ctx.setLineDash([5, 4]);
    ctx.strokeStyle = "rgba(20, 184, 166, 0.7)";
    ctx.beginPath();
    ctx.moveTo(pad.left, yHigh);
    ctx.lineTo(w - pad.right, yHigh);
    ctx.stroke();

    ctx.strokeStyle = "rgba(244, 63, 94, 0.7)";
    ctx.beginPath();
    ctx.moveTo(pad.left, yLow);
    ctx.lineTo(w - pad.right, yLow);
    ctx.stroke();
    ctx.setLineDash([]);

    // Candlesticks
    const bodyW = Math.max(3, Math.min(11, stepX * 0.62));
    candles.forEach((c, idx) => {
      const cx = pad.left + idx * stepX + stepX / 2;
      const up = c.c >= c.o;
      ctx.strokeStyle = up ? "#14b8a6" : "#f43f5e";
      ctx.fillStyle = up ? "#14b8a6" : "#f43f5e";

      ctx.beginPath();
      ctx.moveTo(cx, yOf(c.h));
      ctx.lineTo(cx, yOf(c.l));
      ctx.stroke();

      const topY = yOf(Math.max(c.o, c.c));
      const botY = yOf(Math.min(c.o, c.c));
      ctx.fillRect(cx - bodyW / 2, topY, bodyW, Math.max(1.5, botY - topY));

      if (idx % 10 === 0) {
        ctx.fillStyle = "#5f778f";
        ctx.fillText(c.t.slice(0, 6), cx - 16, h - 8);
      }
    });

    // Hover crosshair
    if (state.hoverX !== null && state.hoverX >= pad.left && state.hoverX <= w - pad.right) {
      const idx = Math.min(candles.length - 1, Math.max(0, Math.floor((state.hoverX - pad.left) / stepX)));
      const c = candles[idx];
      const cx = pad.left + idx * stepX + stepX / 2;
      ctx.strokeStyle = "rgba(245, 158, 11, 0.55)";
      ctx.beginPath();
      ctx.moveTo(cx, pad.top);
      ctx.lineTo(cx, h - pad.bottom);
      ctx.stroke();
      el("chart-readout").textContent =
        `${item.symbol} [${c.t}] O:${fmtPrice(c.o)} H:${fmtPrice(c.h)} L:${fmtPrice(c.l)} C:${fmtPrice(c.c)}`;
    } else {
      el("chart-readout").textContent =
        `${item.symbol} · High 30-bar $${fmtPrice(item.donchian_high)} · Low 30-bar $${fmtPrice(item.donchian_low)}`;
    }
  }

  function drawEquityCurves(ctx, w, h) {
    const bt = state.snapshot.backtest || {};
    const curves = bt.curves || {};
    const names = Object.keys(curves);
    if (!names.length) return;

    const pad = { top: 20, right: 74, bottom: 28, left: 16 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    let minEq = bt.initial_equity || 1000;
    let maxEq = minEq;
    names.forEach((n) => {
      curves[n].forEach((pt) => {
        if (pt.eq < minEq) minEq = pt.eq;
        if (pt.eq > maxEq) maxEq = pt.eq;
      });
    });
    const span = (maxEq - minEq) * 0.08 || 50;
    minEq -= span;
    maxEq += span;

    const yOf = (v) => pad.top + (1 - (v - minEq) / (maxEq - minEq)) * plotH;

    ctx.strokeStyle = "#172636";
    ctx.font = "11px 'JetBrains Mono', monospace";
    ctx.fillStyle = "#6e869f";
    for (let i = 0; i <= 4; i++) {
      const v = minEq + ((maxEq - minEq) * i) / 4;
      const y = yOf(v);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText("$" + Math.round(v), w - pad.right + 8, y + 4);
    }

    // Garis modal awal $1,000
    const yBase = yOf(bt.initial_equity || 1000);
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "#35506b";
    ctx.beginPath();
    ctx.moveTo(pad.left, yBase);
    ctx.lineTo(w - pad.right, yBase);
    ctx.stroke();
    ctx.setLineDash([]);

    names.forEach((name) => {
      const pts = curves[name];
      if (pts.length < 2) return;
      ctx.strokeStyle = STRAT_COLORS[name] || "#94a3b8";
      ctx.lineWidth = name === "donchian_power" ? 2.6 : 1.4;
      ctx.beginPath();
      pts.forEach((pt, i) => {
        const x = pad.left + (i / (pts.length - 1)) * plotW;
        const y = yOf(pt.eq);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
    });

    // Legenda ringkas di sudut kiri atas canvas
    let lx = pad.left + 8;
    names.forEach((name) => {
      const pts = curves[name];
      const last = pts[pts.length - 1]?.eq ?? 1000;
      ctx.fillStyle = STRAT_COLORS[name] || "#94a3b8";
      ctx.fillRect(lx, pad.top + 4, 10, 10);
      ctx.fillStyle = "#d6e3f0";
      const label = `${name} ($${Math.round(last)})`;
      ctx.fillText(label, lx + 15, pad.top + 13);
      lx += ctx.measureText(label).width + 34;
    });

    el("chart-readout").textContent = "Perbandingan ekuitas bersih setelah fee taker, slippage, dan funding (2024–2026)";
  }

  /* ---------------- Buku Besar (4 Tab) ---------------- */
  function renderLedger(snap) {
    const box = el("ledger-body");
    const meta = el("ledger-meta");

    if (state.ledgerTab === "backtest-summary") {
      const rows = snap.backtest?.summary || [];
      meta.textContent = `${rows.length} baris evaluasi (In-Sample & Out-of-Sample)`;
      box.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Strategi</th><th>Periode Uji</th><th class="num">Trade</th><th class="num">Win Rate</th>
              <th class="num">Rata Menang</th><th class="num">Rata Kalah</th><th class="num">Expectancy</th>
              <th class="num">Profit Factor</th><th class="num">Return</th><th class="num">Max DD</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map((r) => {
              const exp = Number(r.expectancy_R || 0);
              const hi = r.strategy === "donchian_power" && r.period === "FULL" ? "row-highlight" : "";
              return `<tr class="${hi}">
                <td><strong>${esc(r.strategy)}</strong></td>
                <td>${esc(r.period)}</td>
                <td class="num">${esc(r.trades)}</td>
                <td class="num">${esc(r["win_rate_%"])}%</td>
                <td class="num pos">+${esc(r.avg_win_R)}R</td>
                <td class="num neg">${esc(r.avg_loss_R)}R</td>
                <td class="num ${toneClass(exp)}">${exp > 0 ? "+" : ""}${esc(r.expectancy_R)}R</td>
                <td class="num">${esc(r.profit_factor)}</td>
                <td class="num">${r["return_%"] && r["return_%"] !== "" ? esc(r["return_%"]) + "%" : "—"}</td>
                <td class="num">${r["max_dd_%"] && r["max_dd_%"] !== "" ? esc(r["max_dd_%"]) + "%" : "—"}</td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>`;
      return;
    }

    if (state.ledgerTab === "live-trades") {
      const rows = snap.live_trades || [];
      meta.textContent = `${rows.length} transaksi Testnet tercatat`;
      if (!rows.length) {
        box.innerHTML = `<div class="empty-box">Belum ada posisi yang ditutup pada mode Testnet. Jalankan <code>python live.py</code> setelah mengisi API key Testnet di <code>.env</code>.</div>`;
        return;
      }
      box.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Waktu Tutup (UTC)</th><th>Simbol</th><th>Arah</th><th class="num">Entry</th>
              <th class="num">Stop Awal</th><th class="num">Target</th><th class="num">Qty</th>
              <th class="num">P&amp;L Bersih</th><th class="num">Hasil (R)</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map((r) => `<tr>
              <td class="mono-val">${esc(r.close_time)}</td>
              <td><strong>${esc(r.symbol)}</strong></td>
              <td><span class="bias-tag bias-${esc(r.side)}">${esc(r.side)}</span></td>
              <td class="num">$${fmtPrice(r.entry)}</td>
              <td class="num">$${fmtPrice(r.initial_stop)}</td>
              <td class="num">$${fmtPrice(r.target)}</td>
              <td class="num">${esc(r.qty)}</td>
              <td class="num ${toneClass(r.pnl)}">${fmtUsd(r.pnl)}</td>
              <td class="num ${toneClass(r.r)}">${fmtR(r.r)}</td>
            </tr>`).join("")}
          </tbody>
        </table>`;
      return;
    }

    if (state.ledgerTab === "backtest-trades") {
      const rows = snap.backtest?.recent_trades || [];
      meta.textContent = `60 transaksi terakhir strategi aktif (${snap.config?.strategy})`;
      box.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Buka</th><th>Tutup</th><th>Simbol</th><th>Arah</th><th class="num">Entry</th>
              <th class="num">Keluar</th><th class="num">P&amp;L</th><th class="num">R</th><th class="num">Ekuitas</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map((r) => `<tr>
              <td class="mono-val">${esc(String(r.open_time).slice(0, 16))}</td>
              <td class="mono-val">${esc(String(r.close_time).slice(0, 16))}</td>
              <td><strong>${esc(r.symbol)}</strong></td>
              <td><span class="bias-tag bias-${esc(r.side)}">${esc(r.side)}</span></td>
              <td class="num">$${fmtPrice(r.entry)}</td>
              <td>${esc(r.reason)}</td>
              <td class="num ${toneClass(r.pnl)}">${fmtUsd(r.pnl)}</td>
              <td class="num ${toneClass(r.r)}">${fmtR(r.r)}</td>
              <td class="num">$${fmtPrice(r.equity)}</td>
            </tr>`).join("")}
          </tbody>
        </table>`;
      return;
    }

    const logs = snap.live_logs || [];
    meta.textContent = `${logs.length} baris log terbaru dari logs/live.log`;
    if (!logs.length) {
      box.innerHTML = `<div class="empty-box">Belum ada file log live. Jalankan <code>python live.py --dry-run --once</code> atau <code>python live.py</code> untuk mulai merekam aktivitas.</div>`;
      return;
    }
    box.innerHTML = `<div class="log-list">${logs.map((l) => `<div class="log-line">${esc(l)}</div>`).join("")}</div>`;
  }

  function applySnapshot(snap) {
    if (!snap || !snap.ready) return;
    state.snapshot = snap;
    renderTop(snap);
    renderRadar(snap);
    renderSidePanels(snap);
    drawMainCanvas();
    renderLedger(snap);
  }

  /* ---------------- Koneksi Streaming SSE ---------------- */
  function setStreamBadge(online, text) {
    const dot = el("stream-dot");
    dot.className = "pulse-dot " + (state.streamPaused ? "paused" : online ? "online" : "");
    el("stream-label").textContent = text;
  }

  function connectStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    if (state.streamPaused) {
      setStreamBadge(false, "Streaming dijeda");
      return;
    }
    const es = new EventSource("/api/stream");
    state.eventSource = es;
    es.onopen = () => setStreamBadge(true, "Live SSE · tiap 3 dtk");
    es.onmessage = (ev) => {
      try {
        applySnapshot(JSON.parse(ev.data));
      } catch (err) {
        console.error(err);
      }
    };
    es.onerror = () => {
      setStreamBadge(false, "Menyambung ulang...");
    };
  }

  /* ---------------- Event Listeners ---------------- */
  document.querySelectorAll("[data-chart]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.chartMode = btn.dataset.chart;
      document.querySelectorAll("[data-chart]").forEach((b) => b.classList.toggle("active", b === btn));
      drawMainCanvas();
    });
  });

  document.querySelectorAll("[data-ledger]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.ledgerTab = btn.dataset.ledger;
      document.querySelectorAll("[data-ledger]").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.snapshot) renderLedger(state.snapshot);
    });
  });

  el("toggle-stream-btn").addEventListener("click", () => {
    state.streamPaused = !state.streamPaused;
    el("toggle-stream-btn").textContent = state.streamPaused ? "Lanjutkan live" : "Jeda live";
    connectStream();
  });

  const canvas = el("main-canvas");
  canvas.addEventListener("mousemove", (ev) => {
    const r = canvas.getBoundingClientRect();
    state.hoverX = ev.clientX - r.left;
    if (state.chartMode === "channel") drawMainCanvas();
  });
  canvas.addEventListener("mouseleave", () => {
    state.hoverX = null;
    if (state.chartMode === "channel") drawMainCanvas();
  });
  window.addEventListener("resize", () => drawMainCanvas());

  fetch("/api/snapshot")
    .then((r) => r.json())
    .then(applySnapshot)
    .catch(() => {})
    .finally(connectStream);
})();
