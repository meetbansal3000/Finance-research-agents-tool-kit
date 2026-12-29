/* MERIDIAN TERMINAL — Pure Vanilla JS + TradingView Lightweight Charts v5 */
(() => {
  "use strict";

  const CORE_WATCHLIST = ["BTC/USD", "SPY", "QQQ", "NVDA", "AAPL", "MSFT"];
  const VALID_VIEWS = new Set(["GP", "FA", "FILINGS", "NEWS", "AI", "MACRO", "DESK"]);
  const VIEW_ALIASES = {
    CHART: "GP",
    PRICE: "GP",
    GRAPH: "GP",
    FIN: "FA",
    FUNDAMENTALS: "FA",
    FINANCIALS: "FA",
    SEC: "FILINGS",
    EDGAR: "FILINGS",
    HEADLINES: "NEWS",
    RESEARCH: "AI",
    BRIEF: "AI",
    RATES: "MACRO",
    YIELD: "MACRO",
    PORTFOLIO: "DESK",
    POSITIONS: "DESK",
  };
  const VALID_TIMEFRAMES = new Set(["1m", "5m", "15m", "1h", "1D"]);

  const state = {
    activeSymbol: "SPY",
    activeView: "GP",
    timeframe: "1D",
    simMode: false,
    sma20Enabled: false,
    sma50Enabled: false,
    watchlist: [...CORE_WATCHLIST],
    quotes: new Map(), // symbol -> { price, openPrice, prevPrice, changePct, lastTs }
    bars: [], // current chart OHLCVBar[]
    deskState: null,
    faStatementFilter: "all",
    faData: null,
    filingsFilter: "ALL",
    filingsData: null,
    aiData: null,
    aiSelectedIndex: 0,
    ws: null,
    wsReconnectTimer: null,
    wsReconnectAttempt: 0,
    healthTimer: null,
    deskTimer: null,
  };

  // Lightweight Charts v5 references
  let chart = null;
  let candleSeries = null;
  let volumeSeries = null;
  let sma20Series = null;
  let sma50Series = null;
  let activePriceLines = [];
  let chartResizeObserver = null;

  const $ = (id) => document.getElementById(id);

  // =========================================================================
  // URL & FORMATTING HELPERS
  // =========================================================================
  function encodeSymbolPath(symbol) {
    return String(symbol || "")
      .trim()
      .toUpperCase()
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
  }

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatPrice(val, symbol = "") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = Number(val);
    if (Math.abs(num) >= 1000) {
      return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (Math.abs(num) < 1 && symbol.includes("/")) {
      return num.toFixed(4);
    }
    return num.toFixed(2);
  }

  function formatMoney(val, currency = "$") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = Number(val);
    const sign = num < 0 ? "-" : "";
    const abs = Math.abs(num);
    if (abs >= 1e12) return `${sign}${currency}${(abs / 1e12).toFixed(2)}T`;
    if (abs >= 1e9) return `${sign}${currency}${(abs / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${sign}${currency}${(abs / 1e6).toFixed(2)}M`;
    if (abs >= 1e3) {
      return `${sign}${currency}${abs.toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })}`;
    }
    return `${sign}${currency}${abs.toFixed(2)}`;
  }

  function formatSignedMoney(val, currency = "$") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = Number(val);
    const prefix = num > 0 ? "+" : "";
    return `${prefix}${formatMoney(num, currency)}`;
  }

  function formatPct(val, alreadyPct = true) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = alreadyPct ? Number(val) : Number(val) * 100;
    const sign = num > 0 ? "+" : "";
    return `${sign}${num.toFixed(2)}%`;
  }

  function formatVolume(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = Number(val);
    if (num >= 1e9) return `${(num / 1e9).toFixed(2)}B`;
    if (num >= 1e6) return `${(num / 1e6).toFixed(2)}M`;
    if (num >= 1e3) return `${(num / 1e3).toFixed(1)}K`;
    return num.toFixed(num % 1 === 0 ? 0 : 2);
  }

  function formatCompactNumber(val) {
    if (val === null || val === undefined || val === "") return "--";
    if (typeof val === "string" && Number.isNaN(Number(val))) return val;
    const num = Number(val);
    if (Number.isNaN(num)) return String(val);
    const abs = Math.abs(num);
    if (abs >= 1e12) return `${(num / 1e12).toFixed(2)}T`;
    if (abs >= 1e9) return `${(num / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${(num / 1e6).toFixed(2)}M`;
    if (abs >= 1e3) return num.toLocaleString("en-US", { maximumFractionDigits: 2 });
    return num.toFixed(Math.abs(num) < 10 ? 2 : 1);
  }

  function setStatus(msg) {
    const el = $("status-message");
    if (el) el.textContent = msg;
  }

  function showWarnings(elementId, warnings) {
    const el = $(elementId);
    if (!el) return;
    const clean = (warnings || []).filter(Boolean);
    if (!clean.length) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.classList.remove("hidden");
    el.innerHTML = clean.map((w) => `<div>[WARN] ${escapeHtml(w)}</div>`).join("");
  }

  async function apiGet(url) {
    const resp = await fetch(url, { headers: { Accept: "application/json" } });
    if (!resp.ok) {
      let detail = `${resp.status} ${resp.statusText}`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_err) {
        // ignore JSON parse errors
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  async function apiPost(url, payload = {}) {
    const resp = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      let detail = `${resp.status} ${resp.statusText}`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_err) {
        // ignore JSON parse errors
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  // =========================================================================
  // CLOCK & HEALTH
  // =========================================================================
  function startClock() {
    const update = () => {
      const now = new Date();
      const el = $("clock-utc");
      if (el) {
        el.textContent = `${now.toISOString().slice(11, 19)} UTC`;
      }
    };
    update();
    setInterval(update, 1000);
  }

  async function refreshHealth() {
    try {
      const h = await apiGet("/api/health");
      const feed = (h.feed || h.market_feed || "iex").toUpperCase();
      const feedEl = $("feed-label");
      if (feedEl) feedEl.textContent = h.sim_mode ? `${feed} (SIM)` : feed;
      const apiEl = $("status-health");
      if (apiEl) {
        const clients = h.connected_clients ?? h.ws_clients ?? 0;
        apiEl.textContent = `API: OK (${clients} WS)`;
      }
      if (h.sim_mode && !state.simMode) {
        state.simMode = true;
        syncSimButtons();
      }
    } catch (_err) {
      const apiEl = $("status-health");
      if (apiEl) apiEl.textContent = "API: ERR";
    }
  }

  // =========================================================================
  // COMMAND BAR PARSER (<TICKER> <VIEW> | MACRO | DESK)
  // =========================================================================
  function parseCommand(raw) {
    const cleaned = String(raw || "")
      .trim()
      .toUpperCase()
      .replace(/\s+/g, " ");
    if (!cleaned) return null;

    const parts = cleaned.split(" ");
    const first = parts[0];
    const resolvedFirst = VIEW_ALIASES[first] || first;

    // Single token command
    if (parts.length === 1) {
      if (VALID_VIEWS.has(resolvedFirst)) {
        return { symbol: state.activeSymbol, view: resolvedFirst };
      }
      // Treat single token as a ticker -> GP (or keep current ticker-scoped view)
      const targetView =
        state.activeView === "MACRO" || state.activeView === "DESK" ? "GP" : state.activeView;
      return { symbol: first, view: targetView };
    }

    // Two+ tokens: <TICKER> <VIEW> [optional timeframe]
    const second = VIEW_ALIASES[parts[1]] || parts[1];
    if (VALID_VIEWS.has(second)) {
      const result = { symbol: first, view: second };
      if (parts[2] && VALID_TIMEFRAMES.has(parts[2])) {
        result.timeframe = parts[2];
      }
      return result;
    }

    // Fallback: maybe <VIEW> <TICKER>
    if (VALID_VIEWS.has(resolvedFirst)) {
      return { symbol: parts[1], view: resolvedFirst };
    }

    return { symbol: first, view: "GP" };
  }

  async function executeCommand(raw) {
    const parsed = parseCommand(raw);
    if (!parsed) return;

    const symbolChanged = parsed.symbol && parsed.symbol !== state.activeSymbol;
    if (parsed.symbol && parsed.view !== "MACRO" && parsed.view !== "DESK") {
      state.activeSymbol = parsed.symbol;
      ensureSymbolInWatchlist(parsed.symbol);
    }
    if (parsed.timeframe) {
      state.timeframe = parsed.timeframe;
      syncTimeframeButtons();
    }

    setStatus(`EXEC: ${parsed.view === "MACRO" || parsed.view === "DESK" ? parsed.view : `${state.activeSymbol} ${parsed.view}`}`);
    await navigateTo(parsed.view, { forceReload: symbolChanged || true });
  }

  function ensureSymbolInWatchlist(symbol) {
    const norm = String(symbol || "").trim().toUpperCase();
    if (!norm) return;
    if (!state.watchlist.includes(norm)) {
      state.watchlist.unshift(norm);
      renderWatchlist();
      sendWsSubscribe();
    }
  }

  // =========================================================================
  // WATCHLIST TAPE
  // =========================================================================
  function mergeWatchlist(serverList) {
    const seen = new Set();
    const merged = [];
    for (const sym of [...CORE_WATCHLIST, ...(serverList || []), ...state.watchlist]) {
      const clean = String(sym || "").trim().toUpperCase();
      if (clean && !seen.has(clean)) {
        seen.add(clean);
        merged.push(clean);
      }
    }
    state.watchlist = merged;
  }

  function getHeldSymbolsSet() {
    const held = new Set();
    const positions = (state.deskState && state.deskState.positions) || [];
    for (const pos of positions) {
      if (pos && pos.symbol) {
        held.add(String(pos.symbol).toUpperCase());
      }
    }
    return held;
  }

  function renderWatchlist() {
    const container = $("watchlist-list");
    const countEl = $("watchlist-count");
    if (!container) return;

    if (countEl) countEl.textContent = String(state.watchlist.length);
    const held = getHeldSymbolsSet();

    container.innerHTML = state.watchlist
      .map((sym) => {
        const q = state.quotes.get(sym) || {};
        const isActive = sym === state.activeSymbol;
        const priceStr = q.price !== undefined ? formatPrice(q.price, sym) : "--";
        const chg = q.changePct;
        const chgStr = chg !== undefined && chg !== null ? formatPct(chg, true) : "--";
        const chgClass = chg > 0 ? "pos" : chg < 0 ? "neg" : "muted";
        const posDot = held.has(sym)
          ? '<span class="watch-pos-dot" title="Open Desk Position"></span>'
          : "";
        return `
          <div class="watch-row${isActive ? " active" : ""}" data-symbol="${escapeHtml(sym)}" role="listitem">
            <div class="watch-sym-wrap">
              ${posDot}
              <span class="watch-sym">${escapeHtml(sym)}</span>
            </div>
            <span class="watch-price tabular-nums">${priceStr}</span>
            <span class="watch-chg tabular-nums ${chgClass}">${chgStr}</span>
          </div>
        `;
      })
      .join("");
  }

  function updateQuote(symbol, price, explicitOpen = null) {
    const sym = String(symbol || "").trim().toUpperCase();
    const numPrice = Number(price);
    if (!sym || Number.isNaN(numPrice) || numPrice <= 0) return;

    const existing = state.quotes.get(sym) || {};
    const prevPrice = existing.price;
    const openPrice =
      explicitOpen !== null && Number(explicitOpen) > 0
        ? Number(explicitOpen)
        : existing.openPrice || numPrice;
    const changePct = openPrice > 0 ? ((numPrice - openPrice) / openPrice) * 100 : 0;

    state.quotes.set(sym, {
      price: numPrice,
      openPrice,
      prevPrice,
      changePct,
      lastTs: Date.now(),
    });

    // Update watchlist row in-place with flash animation
    const row = document.querySelector(`.watch-row[data-symbol="${CSS.escape(sym)}"]`);
    if (row) {
      const priceEl = row.querySelector(".watch-price");
      const chgEl = row.querySelector(".watch-chg");
      if (priceEl) priceEl.textContent = formatPrice(numPrice, sym);
      if (chgEl) {
        chgEl.textContent = formatPct(changePct, true);
        chgEl.className = `watch-chg tabular-nums ${changePct > 0 ? "pos" : changePct < 0 ? "neg" : "muted"}`;
      }
      if (prevPrice !== undefined && numPrice !== prevPrice) {
        const cls = numPrice > prevPrice ? "flash-up" : "flash-down";
        row.classList.remove("flash-up", "flash-down");
        // force reflow so consecutive flashes re-trigger cleanly
        void row.offsetWidth;
        row.classList.add(cls);
      }
    }

    if (sym === state.activeSymbol) {
      updateActiveSecurityHeader();
    }
  }

  function updateActiveSecurityHeader() {
    const symEl = $("active-symbol-badge");
    const priceEl = $("active-price");
    const chgEl = $("active-change");
    if (symEl) symEl.textContent = state.activeSymbol;

    const q = state.quotes.get(state.activeSymbol);
    if (priceEl) {
      priceEl.textContent = q && q.price !== undefined ? formatPrice(q.price, state.activeSymbol) : "--";
    }
    if (chgEl) {
      if (q && q.changePct !== undefined) {
        const diff = q.openPrice ? q.price - q.openPrice : 0;
        const sign = diff > 0 ? "+" : "";
        chgEl.textContent = `${sign}${formatPrice(diff, state.activeSymbol)} (${formatPct(q.changePct, true)})`;
        chgEl.className = `active-change tabular-nums ${q.changePct > 0 ? "pos" : q.changePct < 0 ? "neg" : "muted"}`;
      } else {
        chgEl.textContent = "--";
        chgEl.className = "active-change tabular-nums muted";
      }
    }
  }

  // =========================================================================
  // WEBSOCKET /ws/market LIVE STREAMING
  // =========================================================================
  function setWsBadge(mode, text) {
    const badge = $("ws-status");
    const txt = $("ws-status-text");
    if (!badge || !txt) return;
    badge.classList.remove("status-connected", "status-sim", "status-disconnected");
    if (mode === "sim") badge.classList.add("status-sim");
    else if (mode === "connected") badge.classList.add("status-connected");
    else badge.classList.add("status-disconnected");
    txt.textContent = text;
  }

  function connectWebSocket() {
    if (state.wsReconnectTimer) {
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = null;
    }
    if (state.ws) {
      try {
        state.ws.onclose = null;
        state.ws.close();
      } catch (_err) {
        // ignore
      }
      state.ws = null;
    }

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const query = state.simMode ? "?sim=1" : "";
    const wsUrl = `${proto}//${window.location.host}/ws/market${query}`;
    setWsBadge("disconnected", "WS: CONN...");

    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      state.wsReconnectAttempt = 0;
      setWsBadge(state.simMode ? "sim" : "connected", state.simMode ? "WS: SIM" : "WS: LIVE");
      sendWsSubscribe();
    };

    ws.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data);
        handleWsMessage(msg);
      } catch (_err) {
        // ignore malformed frame
      }
    };

    ws.onerror = () => {
      setWsBadge("disconnected", "WS: ERR");
    };

    ws.onclose = () => {
      setWsBadge("disconnected", "WS: RECONN");
      const delay = Math.min(10000, 800 * Math.pow(1.6, state.wsReconnectAttempt));
      state.wsReconnectAttempt += 1;
      state.wsReconnectTimer = setTimeout(connectWebSocket, delay);
    };
  }

  function sendWsSubscribe() {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    const symbols = Array.from(new Set([...state.watchlist, state.activeSymbol]));
    state.ws.send(
      JSON.stringify({
        action: "subscribe",
        symbols,
        timeframe: state.timeframe,
      })
    );
  }

  function handleWsMessage(msg) {
    if (!msg || typeof msg !== "object") return;

    if (msg.type === "tick") {
      const sym = String(msg.symbol || (msg.tick && msg.tick.symbol) || "").toUpperCase();
      const price = msg.price ?? (msg.tick && msg.tick.price);
      if (sym && price !== undefined) {
        updateQuote(sym, price);
        const tickEl = $("status-last-tick");
        if (tickEl) {
          tickEl.textContent = `LAST TICK: ${sym} ${formatPrice(price, sym)}`;
        }
      }
      return;
    }

    if (msg.type === "bar") {
      const bar = msg.bar || msg;
      const sym = String(msg.symbol || bar.symbol || "").toUpperCase();
      const tf = msg.timeframe || bar.timeframe;
      if (sym && bar.close !== undefined) {
        updateQuote(sym, bar.close);
      }
      if (sym === state.activeSymbol && (!tf || tf === state.timeframe)) {
        applyLiveBarUpdate(bar);
      }
      return;
    }

    if ((msg.type === "status" || msg.type === "subscribed") && msg.sim_mode !== undefined) {
      if (msg.sim_mode && !state.simMode) {
        state.simMode = true;
        syncSimButtons();
        setWsBadge("sim", "WS: SIM");
      }
    }
  }

  // =========================================================================
  // TRADINGVIEW LIGHTWEIGHT CHARTS v5 (GP PANEL)
  // =========================================================================
  function initChart() {
    const container = $("gp-chart-container");
    if (!container || chart || typeof LightweightCharts === "undefined") return;

    chart = LightweightCharts.createChart(container, {
      layout: {
        background: { type: "solid", color: "#0b0e14" },
        textColor: "#94a3b8",
        fontFamily: "'JetBrains Mono', Consolas, monospace",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "rgba(31, 41, 55, 0.55)" },
        horzLines: { color: "rgba(31, 41, 55, 0.55)" },
      },
      crosshair: {
        mode: LightweightCharts.CrosshairMode ? LightweightCharts.CrosshairMode.Normal : 0,
        vertLine: { color: "rgba(245, 158, 11, 0.5)", labelBackgroundColor: "#f59e0b" },
        horzLine: { color: "rgba(245, 158, 11, 0.5)", labelBackgroundColor: "#f59e0b" },
      },
      rightPriceScale: {
        borderColor: "#1f2937",
        scaleMargins: { top: 0.08, bottom: 0.24 },
      },
      timeScale: {
        borderColor: "#1f2937",
        timeVisible: true,
        secondsVisible: false,
      },
    });

    // Lightweight Charts v5 API: chart.addSeries(LightweightCharts.<SeriesType>, options)
    candleSeries = chart.addSeries(LightweightCharts.CandlestickSeries, {
      upColor: "#10b981",
      downColor: "#ef4444",
      borderUpColor: "#10b981",
      borderDownColor: "#ef4444",
      wickUpColor: "#10b981",
      wickDownColor: "#ef4444",
    });

    volumeSeries = chart.addSeries(LightweightCharts.HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "volume",
    });

    chart.priceScale("volume").applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    });

    sma20Series = chart.addSeries(LightweightCharts.LineSeries, {
      color: "#f59e0b",
      lineWidth: 1.5,
      priceLineVisible: false,
      lastValueVisible: false,
      visible: state.sma20Enabled,
    });

    sma50Series = chart.addSeries(LightweightCharts.LineSeries, {
      color: "#38bdf8",
      lineWidth: 1.5,
      priceLineVisible: false,
      lastValueVisible: false,
      visible: state.sma50Enabled,
    });

    chart.subscribeCrosshairMove((param) => {
      if (!param || !param.time) {
        updateOhlcReadout(state.bars[state.bars.length - 1]);
        return;
      }
      const candle = param.seriesData ? param.seriesData.get(candleSeries) : null;
      const vol = param.seriesData ? param.seriesData.get(volumeSeries) : null;
      if (candle) {
        updateOhlcReadout({
          open: candle.open,
          high: candle.high,
          low: candle.low,
          close: candle.close,
          volume: vol ? vol.value : undefined,
        });
      }
    });

    chartResizeObserver = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        if (width > 0 && height > 0 && chart) {
          chart.applyOptions({ width: Math.floor(width), height: Math.floor(height) });
        }
      }
    });
    chartResizeObserver.observe(container);
  }

  function toUnixSeconds(val) {
    if (typeof val === "number") {
      if (!Number.isFinite(val)) return NaN;
      return val > 1e12 ? Math.floor(val / 1000) : Math.floor(val);
    }
    if (typeof val === "string") {
      const asNum = Number(val);
      if (Number.isFinite(asNum)) {
        return asNum > 1e12 ? Math.floor(asNum / 1000) : Math.floor(asNum);
      }
      const parsed = Date.parse(val);
      if (Number.isFinite(parsed)) return Math.floor(parsed / 1000);
    }
    return NaN;
  }

  function normalizeBars(rawBars) {
    const byTime = new Map();
    for (const b of rawBars || []) {
      const t = toUnixSeconds(b.time);
      const o = Number(b.open);
      const h = Number(b.high);
      const l = Number(b.low);
      const c = Number(b.close);
      const v = Number(b.volume || 0);
      if (
        !Number.isFinite(t) ||
        !Number.isFinite(o) ||
        !Number.isFinite(h) ||
        !Number.isFinite(l) ||
        !Number.isFinite(c)
      ) {
        continue;
      }
      byTime.set(t, {
        time: t,
        open: o,
        high: h,
        low: l,
        close: c,
        volume: Number.isFinite(v) ? v : 0,
      });
    }
    return Array.from(byTime.values()).sort((a, b) => a.time - b.time);
  }

  function computeSMA(bars, period) {
    const result = [];
    if (!bars || bars.length < period) return result;
    let sum = 0;
    for (let i = 0; i < bars.length; i += 1) {
      sum += bars[i].close;
      if (i >= period) {
        sum -= bars[i - period].close;
      }
      if (i >= period - 1) {
        result.push({
          time: bars[i].time,
          value: Number((sum / period).toFixed(4)),
        });
      }
    }
    return result;
  }

  function updateOhlcReadout(bar) {
    const el = $("gp-ohlc-readout");
    if (!el) return;
    if (!bar) {
      el.textContent = "O: --  H: --  L: --  C: --  V: --";
      return;
    }
    const sym = state.activeSymbol;
    el.innerHTML =
      `O: <span>${formatPrice(bar.open, sym)}</span> &nbsp; ` +
      `H: <span class="pos">${formatPrice(bar.high, sym)}</span> &nbsp; ` +
      `L: <span class="neg">${formatPrice(bar.low, sym)}</span> &nbsp; ` +
      `C: <span class="${bar.close >= bar.open ? "pos" : "neg"}">${formatPrice(bar.close, sym)}</span> &nbsp; ` +
      `V: <span class="amber">${formatVolume(bar.volume)}</span>`;
  }

  function clearPriceLines() {
    if (!candleSeries) return;
    for (const line of activePriceLines) {
      try {
        candleSeries.removePriceLine(line);
      } catch (_err) {
        // ignore already removed
      }
    }
    activePriceLines = [];
  }

  function buildOverlaysForSymbol(symbol, backendOverlays = []) {
    const overlays = [];
    const seenKeys = new Set();

    const pushOverlay = (item) => {
      const price = Number(item.price);
      if (!Number.isFinite(price) || price <= 0) return;
      const key = `${item.kind || item.label}:${price.toFixed(4)}`;
      if (seenKeys.has(key)) return;
      seenKeys.add(key);
      overlays.push({
        price,
        label: item.label || String(item.kind || "LEVEL").toUpperCase(),
        kind: item.kind || "entry",
        color:
          item.color ||
          (item.kind === "stop_loss"
            ? "#ef4444"
            : item.kind === "take_profit"
            ? "#10b981"
            : "#f59e0b"),
      });
    };

    for (const ov of backendOverlays || []) {
      pushOverlay(ov);
    }

    // Also inspect /api/desk/state positions for matching symbol
    const normSym = String(symbol || "").toUpperCase();
    const positions = (state.deskState && state.deskState.positions) || [];
    for (const pos of positions) {
      if (!pos || String(pos.symbol || "").toUpperCase() !== normSym) continue;
      const side = String(pos.side || "LONG").toUpperCase();
      if (pos.entry_price) {
        pushOverlay({
          price: pos.entry_price,
          label: `ENTRY (${side})`,
          kind: "entry",
          color: "#f59e0b",
        });
      }
      if (pos.stop_loss) {
        pushOverlay({
          price: pos.stop_loss,
          label: "STOP LOSS",
          kind: "stop_loss",
          color: "#ef4444",
        });
      }
      if (pos.take_profit) {
        pushOverlay({
          price: pos.take_profit,
          label: "TAKE PROFIT",
          kind: "take_profit",
          color: "#10b981",
        });
      }
    }

    return overlays;
  }

  function renderPriceLineOverlays(symbol, backendOverlays = []) {
    clearPriceLines();
    const strip = $("gp-overlays-strip");
    if (!candleSeries) return;

    const overlays = buildOverlaysForSymbol(symbol, backendOverlays);
    if (!overlays.length) {
      if (strip) {
        strip.classList.add("hidden");
        strip.innerHTML = "";
      }
      return;
    }

    const lineStyleSolid = LightweightCharts.LineStyle ? LightweightCharts.LineStyle.Solid : 0;
    const lineStyleDashed = LightweightCharts.LineStyle ? LightweightCharts.LineStyle.Dashed : 2;

    for (const ov of overlays) {
      const pl = candleSeries.createPriceLine({
        price: ov.price,
        color: ov.color,
        lineWidth: ov.kind === "entry" ? 2 : 1,
        lineStyle: ov.kind === "entry" ? lineStyleSolid : lineStyleDashed,
        axisLabelVisible: true,
        title: ov.label,
      });
      activePriceLines.push(pl);
    }

    if (strip) {
      strip.classList.remove("hidden");
      strip.innerHTML =
        `<span class="muted">DESK OVERLAYS:</span>` +
        overlays
          .map(
            (ov) =>
              `<span class="overlay-pill" style="border-color:${escapeHtml(ov.color)};color:${escapeHtml(
                ov.color
              )}">${escapeHtml(ov.label)}: ${formatPrice(ov.price, symbol)}</span>`
          )
          .join("");
    }
  }

  function applyLiveBarUpdate(rawBar) {
    if (!candleSeries || !volumeSeries || !rawBar) return;
    const t = toUnixSeconds(rawBar.time);
    const o = Number(rawBar.open);
    const h = Number(rawBar.high);
    const l = Number(rawBar.low);
    const c = Number(rawBar.close);
    const v = Number(rawBar.volume || 0);
    if (!Number.isFinite(t) || !Number.isFinite(c)) return;

    const bar = { time: t, open: o, high: h, low: l, close: c, volume: Number.isFinite(v) ? v : 0 };
    const last = state.bars[state.bars.length - 1];
    if (last && bar.time < last.time) {
      return; // Ignore out-of-order historical frame
    }

    if (last && bar.time === last.time) {
      state.bars[state.bars.length - 1] = bar;
    } else {
      state.bars.push(bar);
    }

    candleSeries.update({
      time: bar.time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    });

    volumeSeries.update({
      time: bar.time,
      value: bar.volume,
      color: bar.close >= bar.open ? "rgba(16, 185, 129, 0.35)" : "rgba(239, 68, 68, 0.35)",
    });

    if (state.sma20Enabled && state.bars.length >= 20 && sma20Series) {
      const slice20 = state.bars.slice(-20);
      const val20 = slice20.reduce((acc, b) => acc + b.close, 0) / 20;
      sma20Series.update({ time: bar.time, value: Number(val20.toFixed(4)) });
    }
    if (state.sma50Enabled && state.bars.length >= 50 && sma50Series) {
      const slice50 = state.bars.slice(-50);
      const val50 = slice50.reduce((acc, b) => acc + b.close, 0) / 50;
      sma50Series.update({ time: bar.time, value: Number(val50.toFixed(4)) });
    }

    updateOhlcReadout(bar);
    const emptyEl = $("gp-empty-overlay");
    if (emptyEl) emptyEl.classList.add("hidden");
  }

  async function loadGP() {
    initChart();
    const container = $("gp-chart-container");
    if (chart && container && container.clientWidth > 0 && container.clientHeight > 0) {
      chart.applyOptions({
        width: Math.floor(container.clientWidth),
        height: Math.floor(container.clientHeight),
      });
    }
    const sym = state.activeSymbol;
    const tf = state.timeframe;
    const simParam = state.simMode ? "&sim=1" : "";
    const url = `/api/bars/${encodeSymbolPath(sym)}?timeframe=${encodeURIComponent(tf)}&limit=300${simParam}`;

    setStatus(`LOADING ${sym} ${tf}...`);
    try {
      const data = await apiGet(url);
      showWarnings("gp-warning-banner", data.warnings);

      const srcEl = $("active-source-tag");
      if (srcEl) srcEl.textContent = data.source || (state.simMode ? "SIM" : "API");

      const bars = normalizeBars(data.bars || []);
      state.bars = bars;

      const emptyEl = $("gp-empty-overlay");
      if (bars.length === 0) {
        if (emptyEl) emptyEl.classList.remove("hidden");
        if (candleSeries) candleSeries.setData([]);
        if (volumeSeries) volumeSeries.setData([]);
        if (sma20Series) sma20Series.setData([]);
        if (sma50Series) sma50Series.setData([]);
        updateOhlcReadout(null);
      } else {
        if (emptyEl) emptyEl.classList.add("hidden");
        candleSeries.setData(
          bars.map((b) => ({
            time: b.time,
            open: b.open,
            high: b.high,
            low: b.low,
            close: b.close,
          }))
        );
        volumeSeries.setData(
          bars.map((b) => ({
            time: b.time,
            value: b.volume,
            color: b.close >= b.open ? "rgba(16, 185, 129, 0.35)" : "rgba(239, 68, 68, 0.35)",
          }))
        );

        sma20Series.setData(computeSMA(bars, 20));
        sma20Series.applyOptions({ visible: state.sma20Enabled });

        sma50Series.setData(computeSMA(bars, 50));
        sma50Series.applyOptions({ visible: state.sma50Enabled });

        chart.timeScale().fitContent();

        const firstBar = bars[0];
        const lastBar = bars[bars.length - 1];
        updateQuote(sym, lastBar.close, firstBar.open);
        updateOhlcReadout(lastBar);
      }

      renderPriceLineOverlays(sym, data.overlays || []);
      sendWsSubscribe();
      setStatus(`${sym} GP (${tf}) — ${bars.length} BARS`);
    } catch (err) {
      showWarnings("gp-warning-banner", [`Failed to load bars for ${sym}: ${err.message}`]);
      setStatus(`ERR: ${sym} GP`);
    }
  }

  // =========================================================================
  // PANEL 2: FA (FINANCIAL ANALYSIS)
  // =========================================================================
  async function loadFA() {
    const sym = state.activeSymbol;
    const label = $("fa-symbol-label");
    if (label) label.textContent = sym;

    const content = $("fa-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching SEC EDGAR financials for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/financials/${encodeSymbolPath(sym)}`);
      state.faData = data;
      showWarnings("fa-warnings", data.warnings);
      renderFA(data);
      setStatus(`${sym} FA LOADED`);
    } catch (err) {
      showWarnings("fa-warnings", [`Failed to load financials: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to load financial statements for ${escapeHtml(sym)}.</div>`;
    }
  }

  function extractStatement(data, keys) {
    if (!data) return null;
    for (const k of keys) {
      if (data[k] && typeof data[k] === "object") return data[k];
    }
    if (data.statements && typeof data.statements === "object" && !Array.isArray(data.statements)) {
      for (const k of keys) {
        if (data.statements[k] && typeof data.statements[k] === "object") {
          return data.statements[k];
        }
      }
    }
    if (Array.isArray(data.statements)) {
      return data.statements.find((s) =>
        keys.some((k) => String(s.statement_type || "").toLowerCase().includes(k.replace("_statement", "")))
      );
    }
    return null;
  }

  function renderStatementTable(title, stmt) {
    if (!stmt || !Array.isArray(stmt.rows) || stmt.rows.length === 0) {
      return `
        <div class="card">
          <div class="card-header"><span>${escapeHtml(title)}</span><span class="muted">NO DATA</span></div>
          <div class="card-body muted">No rows available for this statement.</div>
        </div>
      `;
    }

    const columns =
      Array.isArray(stmt.columns) && stmt.columns.length > 0
        ? stmt.columns
        : Object.keys(stmt.rows[0]).filter(
            (k) => !["label", "metric", "concept", "name", "unit", "item", "line_item", "values"].includes(k)
          );

    const headerCells = columns.map((c) => `<th class="num">${escapeHtml(c)}</th>`).join("");
    const bodyRows = stmt.rows
      .map((row) => {
        const label = row.label || row.line_item || row.item || row.metric || row.name || row.concept || "Line Item";
        const vals = columns
          .map((col) => {
            const raw = row.values && row.values[col] !== undefined ? row.values[col] : row[col];
            return `<td class="num">${escapeHtml(formatCompactNumber(raw))}</td>`;
          })
          .join("");
        return `<tr><td>${escapeHtml(label)}</td>${vals}</tr>`;
      })
      .join("");

    return `
      <div class="card">
        <div class="card-header">
          <span>${escapeHtml(title)}</span>
          <span class="muted">${escapeHtml(stmt.source || "EDGAR")}</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr><th>LINE ITEM</th>${headerCells}</tr>
            </thead>
            <tbody>${bodyRows}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  function renderFA(data) {
    const content = $("fa-content");
    if (!content) return;

    const margins = data.margins || {};
    const growth = data.yoy_growth || data.growth || {};

    const kpis = [];
    const pushPctKpi = (label, val, sub = "") => {
      if (val === null || val === undefined || Number.isNaN(Number(val))) return;
      const num = Number(val);
      const cls = num >= 0 ? "pos" : "neg";
      kpis.push({ label, formatted: `${num.toFixed(2)}%`, cls, sub });
    };

    const marginPeriods = Object.keys(margins).sort().reverse();
    if (marginPeriods.length && typeof margins[marginPeriods[0]] === "object" && margins[marginPeriods[0]] !== null) {
      const latestPeriod = marginPeriods[0];
      const latestMargins = margins[latestPeriod];
      pushPctKpi("GROSS MARGIN", latestMargins.gross_margin_pct, latestPeriod);
      pushPctKpi("OPERATING MARGIN", latestMargins.operating_margin_pct, latestPeriod);
      pushPctKpi("NET MARGIN", latestMargins.net_margin_pct, latestPeriod);
    } else {
      for (const [k, v] of Object.entries(margins)) {
        if (typeof v !== "object") pushPctKpi(k.replace(/_/g, " ").toUpperCase(), v);
      }
    }

    const growthPeriods = Object.keys(growth).sort().reverse();
    if (growthPeriods.length && typeof growth[growthPeriods[0]] === "object" && growth[growthPeriods[0]] !== null) {
      const latestGPeriod = growthPeriods[0];
      const latestGrowth = growth[latestGPeriod];
      pushPctKpi("REVENUE YoY", latestGrowth.revenue_yoy_pct, latestGPeriod);
      pushPctKpi("OP INCOME YoY", latestGrowth.operating_income_yoy_pct, latestGPeriod);
      pushPctKpi("NET INCOME YoY", latestGrowth.net_income_yoy_pct, latestGPeriod);
    } else {
      for (const [k, v] of Object.entries(growth)) {
        if (typeof v !== "object") pushPctKpi(k.replace(/_/g, " ").toUpperCase(), v);
      }
    }

    const kpiHtml = kpis.length
      ? `<div class="kpi-grid">${kpis
          .slice(0, 8)
          .map(
            (k) => `
          <div class="kpi-card">
            <div class="kpi-label">${escapeHtml(k.label)}</div>
            <div class="kpi-value ${k.cls}">${escapeHtml(k.formatted)}</div>
            ${k.sub ? `<div class="kpi-sub">${escapeHtml(k.sub)}</div>` : ""}
          </div>`
          )
          .join("")}</div>`
      : "";

    const inc = extractStatement(data, ["income_statement", "income"]);
    const bal = extractStatement(data, ["balance_sheet", "balance"]);
    const cf = extractStatement(data, ["cash_flow", "cashflow", "cash_flow_statement"]);

    const f = state.faStatementFilter;
    let tablesHtml = "";
    if (f === "all" || f === "income") tablesHtml += renderStatementTable("INCOME STATEMENT", inc);
    if (f === "all" || f === "balance") tablesHtml += renderStatementTable("BALANCE SHEET", bal);
    if (f === "all" || f === "cashflow") tablesHtml += renderStatementTable("CASH FLOW STATEMENT", cf);

    content.innerHTML = kpiHtml + tablesHtml;
  }

  // =========================================================================
  // PANEL 3: FILINGS (SEC EDGAR)
  // =========================================================================
  async function loadFilings() {
    const sym = state.activeSymbol;
    const label = $("filings-symbol-label");
    if (label) label.textContent = sym;

    const content = $("filings-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching SEC EDGAR filings for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/filings/${encodeSymbolPath(sym)}`);
      state.filingsData = data;
      showWarnings("filings-warnings", data.warnings);
      renderFilings(data);
      setStatus(`${sym} FILINGS LOADED`);
    } catch (err) {
      showWarnings("filings-warnings", [`Failed to load filings: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch SEC filings for ${escapeHtml(sym)}.</div>`;
    }
  }

  function renderFilings(data) {
    const content = $("filings-content");
    if (!content) return;

    const allFilings = Array.isArray(data) ? data : data.filings || [];
    const filtered =
      state.filingsFilter === "ALL"
        ? allFilings
        : allFilings.filter((f) => String(f.form || "").toUpperCase() === state.filingsFilter);

    if (!filtered.length) {
      content.innerHTML = `<div class="placeholder-box">No filings found matching filter "${escapeHtml(state.filingsFilter)}".</div>`;
      return;
    }

    content.innerHTML = filtered
      .map((f, idx) => {
        const has1a = Boolean(f.item_1a && String(f.item_1a).trim());
        const has7 = Boolean(f.item_7 && String(f.item_7).trim());
        const extLink = f.url
          ? `<a class="action-btn-sm" href="${escapeHtml(f.url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">SEC.GOV</a>`
          : "";
        return `
          <div class="filing-item" data-filing-idx="${idx}">
            <div class="filing-summary-row" data-toggle-filing="${idx}">
              <span class="form-badge">${escapeHtml(f.form || "FILING")}</span>
              <span class="mono">${escapeHtml(f.filing_date || "--")}</span>
              <span class="mono muted">${escapeHtml(f.accession_no || "--")}</span>
              <span>${escapeHtml(f.description || "SEC Filing")} ${
          has1a || has7 ? '<span class="amber-chip">ITEM 1A / 7</span>' : ""
        }</span>
              <div class="toolbar-group">${extLink}</div>
            </div>
            <div class="filing-detail hidden" id="filing-detail-${idx}">
              <div class="filing-section-tabs">
                <button class="action-btn-sm filing-sec-btn active" data-fidx="${idx}" data-sec="1a" type="button">
                  ITEM 1A: RISK FACTORS ${has1a ? "" : "(N/A)"}
                </button>
                <button class="action-btn-sm filing-sec-btn" data-fidx="${idx}" data-sec="7" type="button">
                  ITEM 7: MD&amp;A ${has7 ? "" : "(N/A)"}
                </button>
              </div>
              <div class="filing-text-box" id="filing-text-${idx}">${escapeHtml(
          has1a ? f.item_1a : "Item 1A (Risk Factors) not extracted for this filing."
        )}</div>
            </div>
          </div>
        `;
      })
      .join("");

    // Bind expand & Item 1A / Item 7 tab switches
    content.querySelectorAll("[data-toggle-filing]").forEach((row) => {
      row.addEventListener("click", () => {
        const idx = row.getAttribute("data-toggle-filing");
        const detail = $(`filing-detail-${idx}`);
        if (detail) detail.classList.toggle("hidden");
      });
    });

    content.querySelectorAll(".filing-sec-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.getAttribute("data-fidx"));
        const sec = btn.getAttribute("data-sec");
        const filing = filtered[idx];
        const box = $(`filing-text-${idx}`);
        const parent = btn.parentElement;
        if (parent) {
          parent.querySelectorAll(".filing-sec-btn").forEach((b) => b.classList.remove("active"));
        }
        btn.classList.add("active");
        if (box && filing) {
          box.textContent =
            sec === "1a"
              ? filing.item_1a || "Item 1A (Risk Factors) not extracted for this filing."
              : filing.item_7 || "Item 7 (MD&A) not extracted for this filing.";
        }
      });
    });
  }

  // =========================================================================
  // PANEL 4: NEWS + FINNHUB ANALYTICS
  // =========================================================================
  async function loadNews() {
    const sym = state.activeSymbol;
    const label = $("news-symbol-label");
    if (label) label.textContent = sym;

    const content = $("news-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching headlines &amp; Finnhub analytics for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/news/${encodeSymbolPath(sym)}`);
      const warnings = [...(data.warnings || [])];
      const finnhub = data.finnhub || {};
      const finnhubEnabled =
        data.finnhub_enabled !== undefined
          ? Boolean(data.finnhub_enabled)
          : finnhub.enabled !== undefined
          ? Boolean(finnhub.enabled)
          : !warnings.some((w) => String(w).toLowerCase().includes("finnhub"));

      const badge = $("finnhub-status-badge");
      if (badge) {
        badge.textContent = finnhubEnabled ? "FINNHUB: ACTIVE" : "FINNHUB: DISABLED";
        badge.className = `status-chip ${finnhubEnabled ? "ok" : "warn"}`;
      }

      if (!finnhubEnabled && !warnings.some((w) => String(w).toLowerCase().includes("finnhub"))) {
        warnings.push("Finnhub API key not configured — insider transactions, EPS surprises, and analyst trends are disabled.");
      }

      showWarnings("news-warnings", warnings);
      renderNews(data, finnhubEnabled);
      setStatus(`${sym} NEWS LOADED`);
    } catch (err) {
      showWarnings("news-warnings", [`Failed to load news: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch news for ${escapeHtml(sym)}.</div>`;
    }
  }

  function renderNews(data, finnhubEnabled) {
    const content = $("news-content");
    if (!content) return;

    const headlines =
      data.news ||
      data.headlines ||
      data.articles ||
      [...(data.alpaca_news || []), ...(data.finnhub_news || [])];
    const finnhub = data.finnhub || {};
    const recommendations = data.recommendations || finnhub.recommendations || [];
    const earnings = data.earnings_surprises || data.eps_surprises || finnhub.earnings_surprises || finnhub.earnings || [];
    const insiders = data.insider_transactions || finnhub.insider_transactions || finnhub.insiders || [];

    const newsHtml = headlines.length
      ? headlines
          .map((item) => {
            const tags = (item.symbols || [])
              .slice(0, 6)
              .map((t) => `<span class="ticker-tag">${escapeHtml(t)}</span>`)
              .join("");
            const titleEl = item.url
              ? `<a class="news-headline" href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(
                  item.headline || item.title || "Untitled"
                )}</a>`
              : `<div class="news-headline">${escapeHtml(item.headline || item.title || "Untitled")}</div>`;
            return `
              <div class="news-item">
                <div class="news-meta">
                  <span class="news-source">${escapeHtml(item.source || "NEWS")}</span>
                  <span>${escapeHtml(item.published_at || item.datetime || "")}</span>
                  ${tags}
                </div>
                ${titleEl}
                ${item.summary ? `<p class="news-summary">${escapeHtml(item.summary)}</p>` : ""}
              </div>
            `;
          })
          .join("")
      : `<div class="card-body muted">No live headlines returned for ${escapeHtml(state.activeSymbol)}.</div>`;

    // Analyst recommendations
    let recHtml = `<div class="card-body muted">${
      finnhubEnabled ? "No analyst recommendation data." : "Finnhub disabled (set FINNHUB_API_KEY to enable)."
    }</div>`;
    if (recommendations.length) {
      const latest = recommendations[0];
      const sb = Number(latest.strong_buy ?? latest.strongBuy ?? 0);
      const b = Number(latest.buy ?? 0);
      const h = Number(latest.hold ?? 0);
      const s = Number(latest.sell ?? 0);
      const ss = Number(latest.strong_sell ?? latest.strongSell ?? 0);
      const total = Math.max(1, sb + b + h + s + ss);
      recHtml = `
        <div class="card-body">
          <div class="mono muted" style="font-size:11px">PERIOD: ${escapeHtml(latest.period || "LATEST")}</div>
          <div class="rec-bar">
            <div style="width:${(sb / total) * 100}%;background:#059669" title="Strong Buy: ${sb}"></div>
            <div style="width:${(b / total) * 100}%;background:#10b981" title="Buy: ${b}"></div>
            <div style="width:${(h / total) * 100}%;background:#f59e0b" title="Hold: ${h}"></div>
            <div style="width:${(s / total) * 100}%;background:#f87171" title="Sell: ${s}"></div>
            <div style="width:${(ss / total) * 100}%;background:#dc2626" title="Strong Sell: ${ss}"></div>
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>PERIOD</th><th class="num">SB</th><th class="num">BUY</th><th class="num">HOLD</th><th class="num">SELL</th><th class="num">SS</th></tr></thead>
              <tbody>
                ${recommendations
                  .slice(0, 4)
                  .map(
                    (r) =>
                      `<tr><td>${escapeHtml(r.period || "--")}</td><td class="num pos">${
                        r.strong_buy ?? r.strongBuy ?? 0
                      }</td><td class="num pos">${r.buy ?? 0}</td><td class="num amber">${
                        r.hold ?? 0
                      }</td><td class="num neg">${r.sell ?? 0}</td><td class="num neg">${
                        r.strong_sell ?? r.strongSell ?? 0
                      }</td></tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    }

    // 4Q EPS Surprises
    let epsHtml = `<div class="card-body muted">${
      finnhubEnabled ? "No EPS surprise data." : "Finnhub disabled."
    }</div>`;
    if (earnings.length) {
      epsHtml = `
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>PERIOD</th><th class="num">ACTUAL</th><th class="num">EST</th><th class="num">SURP %</th></tr></thead>
            <tbody>
              ${earnings
                .slice(0, 4)
                .map((e) => {
                  const sp = Number(e.surprise_percent ?? e.surprisePercent ?? e.surprise_pct);
                  const cls = Number.isFinite(sp) ? (sp >= 0 ? "pos" : "neg") : "muted";
                  return `<tr>
                    <td>${escapeHtml(e.period || e.quarter || "--")}</td>
                    <td class="num">${e.actual !== undefined && e.actual !== null ? Number(e.actual).toFixed(2) : "--"}</td>
                    <td class="num">${e.estimate !== undefined && e.estimate !== null ? Number(e.estimate).toFixed(2) : "--"}</td>
                    <td class="num ${cls}">${Number.isFinite(sp) ? formatPct(sp, true) : "--"}</td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      `;
    }

    // Insider transactions
    let insiderHtml = `<div class="card-body muted">${
      finnhubEnabled ? "No recent insider transactions." : "Finnhub disabled."
    }</div>`;
    if (insiders.length) {
      insiderHtml = `
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>INSIDER</th><th>DATE</th><th class="num">CHG</th><th class="num">PRICE</th></tr></thead>
            <tbody>
              ${insiders
                .slice(0, 10)
                .map((t) => {
                  const chg = Number(t.change ?? 0);
                  const cls = chg > 0 ? "pos" : chg < 0 ? "neg" : "muted";
                  const txDate = t.transaction_date || t.filing_date || t.transactionDate || t.filingDate || "--";
                  const txPrice = t.transaction_price ?? t.transactionPrice;
                  return `<tr>
                    <td>${escapeHtml(t.name || "Insider")}</td>
                    <td>${escapeHtml(txDate)}</td>
                    <td class="num ${cls}">${chg > 0 ? "+" : ""}${formatCompactNumber(chg)}</td>
                    <td class="num">${txPrice ? formatPrice(txPrice) : "--"}</td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      `;
    }

    content.innerHTML = `
      <div class="card">
        <div class="card-header"><span>LIVE TICKER HEADLINES</span><span>${headlines.length} ITEMS</span></div>
        <div>${newsHtml}</div>
      </div>
      <div>
        <div class="card">
          <div class="card-header"><span>ANALYST RECOMMENDATION TRENDS</span><span>FINNHUB</span></div>
          ${recHtml}
        </div>
        <div class="card">
          <div class="card-header"><span>4Q EPS SURPRISES</span><span>FINNHUB</span></div>
          ${epsHtml}
        </div>
        <div class="card">
          <div class="card-header"><span>INSIDER TRANSACTIONS</span><span>FINNHUB</span></div>
          ${insiderHtml}
        </div>
      </div>
    `;
  }

  // =========================================================================
  // PANEL 5: AI (COLD-PATH RESEARCH SIGNAL TEAR SHEET)
  // =========================================================================
  async function loadAI() {
    const sym = state.activeSymbol;
    const label = $("ai-symbol-label");
    if (label) label.textContent = sym;

    const content = $("ai-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Loading PIT ResearchSignal history for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/research/${encodeSymbolPath(sym)}`);
      state.aiData = data;
      state.aiSelectedIndex = 0;
      showWarnings("ai-warnings", data.warnings);
      renderAI();
      setStatus(`${sym} AI PIT LOADED`);
    } catch (err) {
      showWarnings("ai-warnings", [`Failed to load AI research: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch AI research signals for ${escapeHtml(sym)}.</div>`;
    }
  }

  async function runColdPathBrief() {
    const sym = state.activeSymbol;
    const btn = $("ai-run-btn");
    const offlineEl = $("ai-offline-toggle");
    const offline = Boolean(offlineEl && offlineEl.checked);

    if (btn) {
      btn.disabled = true;
      btn.textContent = "Running Cold-Path Brief...";
    }
    setStatus(`RUNNING COLD-PATH AI BRIEF FOR ${sym}...`);

    try {
      const url = `/api/research/${encodeSymbolPath(sym)}/run${offline ? "?offline=true" : ""}`;
      await apiPost(url, { offline });
      await loadAI();
      setStatus(`COLD-PATH BRIEF COMMITTED FOR ${sym}`);
    } catch (err) {
      showWarnings("ai-warnings", [`Cold-Path brief execution failed: ${err.message}`]);
      setStatus(`ERR: AI BRIEF ${sym}`);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Run Cold-Path Brief";
      }
    }
  }

  function renderAI() {
    const content = $("ai-content");
    if (!content) return;

    const data = state.aiData || {};
    const history = Array.isArray(data.history) ? data.history : [];
    const allSignals = history.length ? history : data.latest ? [data.latest] : [];
    const active = allSignals[state.aiSelectedIndex] || data.latest || null;

    if (!active) {
      content.innerHTML = `
        <div class="placeholder-box">
          No PIT ResearchSignal logged yet for <strong>${escapeHtml(state.activeSymbol)}</strong>.<br /><br />
          Click <strong>Run Cold-Path Brief</strong> above to synthesize and append an immutable PIT signal.
        </div>
      `;
      return;
    }

    const score = Number(active.conviction_score ?? 0);
    const scoreCls = score > 0.15 ? "pos" : score < -0.15 ? "neg" : "amber";
    const pctPos = Math.max(0, Math.min(100, ((score + 1) / 2) * 100));
    const fillLeft = score >= 0 ? 50 : pctPos;
    const fillWidth = Math.abs(pctPos - 50);
    const fillColor = score >= 0 ? "#10b981" : "#ef4444";

    const bullItems = (active.bull_case || []).map((b) => `<li>${escapeHtml(b)}</li>`).join("") || "<li class='muted'>None</li>";
    const bearItems = (active.bear_case || []).map((b) => `<li>${escapeHtml(b)}</li>`).join("") || "<li class='muted'>None</li>";
    const sourcesHtml = (active.sources || [])
      .map((s) => `<span class="ticker-tag">${escapeHtml(s)}</span>`)
      .join(" ");

    const historyRows = allSignals
      .map((sig, idx) => {
        const sc = Number(sig.conviction_score ?? 0);
        const cls = sc > 0.15 ? "pos" : sc < -0.15 ? "neg" : "amber";
        const isSel = idx === state.aiSelectedIndex;
        return `
          <tr class="clickable-row${isSel ? " active" : ""}" data-ai-idx="${idx}">
            <td>${escapeHtml(sig.as_of_utc || "--")}</td>
            <td class="num ${cls}">${sc >= 0 ? "+" : ""}${sc.toFixed(2)}</td>
            <td>${sig.risk_veto ? '<span class="neg">VETO</span>' : '<span class="pos">CLEAR</span>'}</td>
            <td>${escapeHtml(sig.catalyst_window || "--")}</td>
            <td>${escapeHtml(sig.model_version || "--")}</td>
            <td class="muted">${escapeHtml(String(sig.ledger_hash || "--").slice(0, 14))}</td>
          </tr>
        `;
      })
      .join("");

    content.innerHTML = `
      <div class="ai-tearsheet-top">
        <div class="conviction-box">
          <div class="kpi-label">CONVICTION SCORE [-1, +1]</div>
          <div class="conviction-score ${scoreCls}">${score >= 0 ? "+" : ""}${score.toFixed(2)}</div>
          <div class="conviction-meter">
            <div class="conviction-fill" style="left:${fillLeft}%;width:${Math.max(2, fillWidth)}%;background:${fillColor}"></div>
          </div>
          <div>
            <span class="veto-pill ${active.risk_veto ? "veto-active" : "veto-clear"}">
              ${active.risk_veto ? "RISK VETO: ACTIVE" : "RISK VETO: CLEAR"}
            </span>
          </div>
        </div>

        <div class="card" style="margin-bottom:0">
          <div class="card-header">
            <span>RESEARCH SIGNAL TEAR SHEET // ${escapeHtml(active.ticker || state.activeSymbol)}</span>
            <span class="muted">SHA-256: ${escapeHtml(String(active.ledger_hash || "--").slice(0, 16))}</span>
          </div>
          <div class="card-body">
            <div class="kpi-grid" style="margin-bottom:10px">
              <div class="kpi-card"><div class="kpi-label">CATALYST WINDOW</div><div class="mono">${escapeHtml(active.catalyst_window || "--")}</div></div>
              <div class="kpi-card"><div class="kpi-label">MODEL VERSION</div><div class="mono">${escapeHtml(active.model_version || "--")}</div></div>
              <div class="kpi-card"><div class="kpi-label">AS OF (UTC)</div><div class="mono">${escapeHtml(active.as_of_utc || "--")}</div></div>
            </div>
            <p style="margin:0 0 8px;color:#e5e7eb">${escapeHtml(active.summary || "No executive summary provided.")}</p>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
              <span class="muted mono" style="font-size:10px">SOURCES:</span>
              ${sourcesHtml || '<span class="muted mono" style="font-size:11px">--</span>'}
            </div>
          </div>
        </div>
      </div>

      <div class="bull-bear-grid">
        <div class="card">
          <div class="card-header"><span class="pos">BULL CASE THESIS</span></div>
          <div class="card-body"><ul class="bullet-list">${bullItems}</ul></div>
        </div>
        <div class="card">
          <div class="card-header"><span class="neg">BEAR CASE &amp; RISKS</span></div>
          <div class="card-body"><ul class="bullet-list">${bearItems}</ul></div>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><span>IMMUTABLE PIT SIGNAL HISTORY</span><span>${allSignals.length} RECORDS</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr><th>AS OF UTC</th><th class="num">CONVICTION</th><th>RISK GATE</th><th>CATALYST</th><th>MODEL</th><th>LEDGER HASH</th></tr>
            </thead>
            <tbody>${historyRows}</tbody>
          </table>
        </div>
      </div>
    `;

    content.querySelectorAll("[data-ai-idx]").forEach((row) => {
      row.addEventListener("click", () => {
        state.aiSelectedIndex = Number(row.getAttribute("data-ai-idx"));
        renderAI();
      });
    });
  }

  // =========================================================================
  // PANEL 6: MACRO (TREASURY YIELD CURVE + REGIME CARDS)
  // =========================================================================
  async function loadMacro() {
    const content = $("macro-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching US Treasury curve &amp; macro snapshot...</div>`;

    try {
      const data = await apiGet("/api/macro");
      showWarnings("macro-warnings", data.warnings);
      const asofEl = $("macro-asof");
      if (asofEl) asofEl.textContent = `AS OF: ${data.as_of || "--"}`;
      renderMacro(data);
      setStatus("MACRO TELEMETRY LOADED");
    } catch (err) {
      showWarnings("macro-warnings", [`Failed to load macro data: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch macro telemetry.</div>`;
    }
  }

  function buildYieldCurveSvg(points) {
    const normalized = (points || [])
      .map((p) => {
        if (!p || typeof p !== "object") return null;
        const raw = p.yield ?? p.rate ?? p.value;
        if (raw === null || raw === undefined || raw === "") return null;
        const num = Number(raw);
        if (!Number.isFinite(num)) return null;
        return {
          tenor: p.tenor || p.label || p.series || p.maturity || "--",
          val: num,
        };
      })
      .filter(Boolean);

    if (!normalized.length) {
      return `<div class="placeholder-box">No Treasury yield curve tenors available.</div>`;
    }

    const W = 820;
    const H = 260;
    const pad = { top: 24, right: 28, bottom: 38, left: 52 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const vals = normalized.map((d) => d.val);
    const minY = Math.max(0, Math.floor((Math.min(...vals) - 0.35) * 4) / 4);
    const maxY = Math.ceil((Math.max(...vals) + 0.35) * 4) / 4;
    const spanY = Math.max(0.5, maxY - minY);

    const xOf = (idx) =>
      normalized.length === 1 ? pad.left + plotW / 2 : pad.left + (idx / (normalized.length - 1)) * plotW;
    const yOf = (v) => pad.top + plotH - ((v - minY) / spanY) * plotH;

    const gridLines = [];
    for (let i = 0; i <= 4; i += 1) {
      const yVal = minY + (spanY * i) / 4;
      const yPos = yOf(yVal);
      gridLines.push(
        `<line x1="${pad.left}" y1="${yPos}" x2="${W - pad.right}" y2="${yPos}" stroke="#1f2937" stroke-dasharray="3,3" />` +
          `<text x="${pad.left - 8}" y="${yPos + 4}" fill="#94a3b8" font-size="11" font-family="monospace" text-anchor="end">${yVal.toFixed(
            2
          )}%</text>`
      );
    }

    const coords = normalized.map((d, i) => ({ x: xOf(i), y: yOf(d.val), ...d }));
    const pathD = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
    const areaD = `${pathD} L${coords[coords.length - 1].x.toFixed(1)},${(pad.top + plotH).toFixed(1)} L${coords[0].x.toFixed(
      1
    )},${(pad.top + plotH).toFixed(1)} Z`;

    const dotsAndLabels = coords
      .map(
        (c) => `
      <circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4.5" fill="#f59e0b" stroke="#0b0e14" stroke-width="1.5" />
      <text x="${c.x.toFixed(1)}" y="${(c.y - 10).toFixed(1)}" fill="#e5e7eb" font-size="11" font-family="monospace" text-anchor="middle">${c.val.toFixed(
          2
        )}%</text>
      <text x="${c.x.toFixed(1)}" y="${H - 12}" fill="#94a3b8" font-size="11" font-family="monospace" text-anchor="middle">${escapeHtml(
          c.tenor
        )}</text>
    `
      )
      .join("");

    return `
      <div class="yield-curve-box">
        <svg class="yield-curve-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
          <defs>
            <linearGradient id="ycGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.28" />
              <stop offset="100%" stop-color="#f59e0b" stop-opacity="0.01" />
            </linearGradient>
          </defs>
          ${gridLines.join("")}
          <path d="${areaD}" fill="url(#ycGrad)" />
          <path d="${pathD}" fill="none" stroke="#f59e0b" stroke-width="2.5" />
          ${dotsAndLabels}
        </svg>
      </div>
    `;
  }

  function renderMacro(data) {
    const content = $("macro-content");
    if (!content) return;

    const t10y2y = data.t10y2y;
    const vix = data.vix;
    const dgs3mo = data.dgs3mo;
    const fedFunds = data.fed_funds;
    const inverted = t10y2y !== null && t10y2y !== undefined && Number(t10y2y) < 0;

    const curve = data.yield_curve || [];
    const history = data.history || [];

    const historyHtml = history.length
      ? `
        <div class="card">
          <div class="card-header"><span>RECENT MACRO HISTORY</span><span>${history.length} OBS</span></div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>DATE</th><th class="num">DGS3MO</th><th class="num">T10Y2Y</th><th class="num">VIXCLS</th></tr></thead>
              <tbody>
                ${history
                  .slice(-15)
                  .reverse()
                  .map((r) => {
                    const r3m = r.dgs3mo ?? r.DGS3MO;
                    const r102 = r.t10y2y ?? r.T10Y2Y;
                    const rVix = r.vix ?? r.VIXCLS;
                    return `<tr>
                    <td>${escapeHtml(r.date || r.as_of || "--")}</td>
                    <td class="num">${r3m !== undefined && r3m !== null ? `${Number(r3m).toFixed(2)}%` : "--"}</td>
                    <td class="num ${Number(r102) < 0 ? "neg" : "pos"}">${
                      r102 !== undefined && r102 !== null ? `${Number(r102).toFixed(2)}%` : "--"
                    }</td>
                    <td class="num">${rVix !== undefined && rVix !== null ? Number(rVix).toFixed(2) : "--"}</td>
                  </tr>`;
                  })
                  .join("")}
              </tbody>
            </table>
          </div>
        </div>
      `
      : "";

    content.innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">T10Y2Y SPREAD (2s10s)</div>
          <div class="kpi-value ${inverted ? "neg" : "pos"}">${
      t10y2y !== null && t10y2y !== undefined ? `${Number(t10y2y) >= 0 ? "+" : ""}${Number(t10y2y).toFixed(2)}%` : "--"
    }</div>
          <div class="kpi-sub">${inverted ? "CURVE INVERTED" : "NORMAL SLOPE"}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">CBOE VIX (VIXCLS)</div>
          <div class="kpi-value ${Number(vix) >= 25 ? "neg" : Number(vix) >= 18 ? "amber" : "pos"}">${
      vix !== null && vix !== undefined ? Number(vix).toFixed(2) : "--"
    }</div>
          <div class="kpi-sub">${Number(vix) >= 25 ? "ELEVATED STRESS" : Number(vix) >= 18 ? "MODERATE VOL" : "CALM REGIME"}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">3M T-BILL (DGS3MO)</div>
          <div class="kpi-value amber">${dgs3mo !== null && dgs3mo !== undefined ? `${Number(dgs3mo).toFixed(2)}%` : "--"}</div>
          <div class="kpi-sub">RISK-FREE SHORT RATE</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">FED FUNDS EFFECTIVE</div>
          <div class="kpi-value">${fedFunds !== null && fedFunds !== undefined ? `${Number(fedFunds).toFixed(2)}%` : "--"}</div>
          <div class="kpi-sub">POLICY BENCHMARK</div>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><span>US TREASURY YIELD CURVE (DGS1MO &ndash; DGS30)</span><span>${curve.length} TENORS</span></div>
        <div class="card-body">${buildYieldCurveSvg(curve)}</div>
      </div>

      ${historyHtml}
    `;
  }

  // =========================================================================
  // PANEL 7: DESK (READ-ONLY LIVE PORTFOLIO & RISK BRIDGE)
  // =========================================================================
  async function loadDeskState(renderPanel = false) {
    try {
      const data = await apiGet("/api/desk/state");
      state.deskState = data;

      mergeWatchlist(data.watchlist || []);
      renderWatchlist();

      const cur = data.currency_symbol || "$";
      const eqEl = $("rail-equity");
      const pnlEl = $("rail-pnl");
      if (eqEl) eqEl.textContent = formatMoney(data.equity, cur);
      if (pnlEl) {
        const upnl = Number(data.unrealized_pnl ?? 0);
        pnlEl.textContent = formatSignedMoney(upnl, cur);
        pnlEl.className = `tabular-nums ${upnl > 0 ? "pos" : upnl < 0 ? "neg" : "muted"}`;
      }

      if (state.activeView === "GP") {
        renderPriceLineOverlays(state.activeSymbol);
      }

      if (renderPanel || state.activeView === "DESK") {
        showWarnings("desk-warnings", data.warnings);
        renderDesk(data);
      }
      return data;
    } catch (err) {
      if (renderPanel || state.activeView === "DESK") {
        showWarnings("desk-warnings", [`Failed to load desk state: ${err.message}`]);
      }
      return null;
    }
  }

  function renderDesk(data) {
    const content = $("desk-content");
    if (!content) return;

    const cur = data.currency_symbol || "$";
    const positions = data.positions || [];
    const orders = data.open_orders || [];
    const events = data.recent_events || [];

    const upnl = Number(data.unrealized_pnl ?? 0);
    const rpnl = Number(data.realized_pnl ?? 0);

    const posRows = positions.length
      ? positions
          .map((p) => {
            const pU = Number(p.unrealized_pnl ?? 0);
            const pPct = Number(p.unrealized_pnl_pct ?? 0);
            const cls = pU > 0 ? "pos" : pU < 0 ? "neg" : "muted";
            return `
              <tr class="clickable-row" data-jump-symbol="${escapeHtml(p.symbol)}" title="Click to open ${escapeHtml(p.symbol)} GP chart">
                <td class="amber"><strong>${escapeHtml(p.symbol)}</strong></td>
                <td>${escapeHtml(String(p.side || "LONG").toUpperCase())}</td>
                <td class="num">${formatCompactNumber(p.qty)}</td>
                <td class="num">${formatPrice(p.entry_price, p.symbol)}</td>
                <td class="num">${formatPrice(p.current_price, p.symbol)}</td>
                <td class="num ${cls}">${formatSignedMoney(pU, cur)}</td>
                <td class="num ${cls}">${formatPct(pPct, true)}</td>
                <td class="num neg">${p.stop_loss ? formatPrice(p.stop_loss, p.symbol) : "--"}</td>
                <td class="num pos">${p.take_profit ? formatPrice(p.take_profit, p.symbol) : "--"}</td>
                <td class="muted">${escapeHtml(p.strategy_type || p.asset_class || "--")}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="10" class="muted" style="text-align:center;padding:14px">No open positions in paper portfolio.</td></tr>`;

    const orderRows = orders.length
      ? orders
          .map(
            (o) => `
          <tr>
            <td class="amber">${escapeHtml(o.symbol || "--")}</td>
            <td>${escapeHtml(o.side || "--")}</td>
            <td>${escapeHtml(o.order_type || o.type || "--")}</td>
            <td class="num">${formatCompactNumber(o.qty ?? o.quantity)}</td>
            <td class="num">${o.limit_price || o.price ? formatPrice(o.limit_price || o.price, o.symbol) : "--"}</td>
            <td>${escapeHtml(o.status || "OPEN")}</td>
          </tr>
        `
          )
          .join("")
      : `<tr><td colspan="6" class="muted" style="text-align:center;padding:12px">No working orders.</td></tr>`;

    const eventRows = events.length
      ? events
          .slice(0, 25)
          .map((ev) => {
            const pnl = ev.pnl ?? ev.realized_pnl;
            const pnlCls = Number(pnl) > 0 ? "pos" : Number(pnl) < 0 ? "neg" : "muted";
            return `
              <tr>
                <td>${escapeHtml(ev.timestamp || ev.closed_at || ev.date || "--")}</td>
                <td class="amber">${escapeHtml(ev.symbol || "--")}</td>
                <td>${escapeHtml(ev.event_type || ev.action || ev.reason || ev.side || "EVENT")}</td>
                <td class="num">${ev.price || ev.exit_price ? formatPrice(ev.price || ev.exit_price, ev.symbol) : "--"}</td>
                <td class="num ${pnlCls}">${pnl !== undefined && pnl !== null ? formatSignedMoney(pnl, cur) : "--"}</td>
                <td class="muted">${escapeHtml(ev.note || ev.details || "")}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="6" class="muted" style="text-align:center;padding:12px">No recent lifecycle events recorded.</td></tr>`;

    content.innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">LIVE EQUITY</div>
          <div class="kpi-value amber">${formatMoney(data.equity, cur)}</div>
          <div class="kpi-sub">INITIAL: ${formatMoney(data.initial_cash, cur)}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">AVAILABLE CASH</div>
          <div class="kpi-value">${formatMoney(data.cash, cur)}</div>
          <div class="kpi-sub">${data.portfolio_exists ? "PORTFOLIO SYNCED" : "NO PORTFOLIO FILE"}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">UNREALIZED PNL</div>
          <div class="kpi-value ${upnl > 0 ? "pos" : upnl < 0 ? "neg" : ""}">${formatSignedMoney(upnl, cur)}</div>
          <div class="kpi-sub">${positions.length} OPEN POSITION(S)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">REALIZED PNL</div>
          <div class="kpi-value ${rpnl > 0 ? "pos" : rpnl < 0 ? "neg" : ""}">${formatSignedMoney(rpnl, cur)}</div>
          <div class="kpi-sub">${orders.length} WORKING ORDER(S)</div>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><span>OPEN POSITIONS (CLICK ROW TO OPEN GP CHART)</span><span>${positions.length}</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>SYMBOL</th><th>SIDE</th><th class="num">QTY</th><th class="num">ENTRY</th><th class="num">MARK</th>
                <th class="num">UNREAL PNL</th><th class="num">PNL %</th><th class="num">STOP LOSS</th><th class="num">TAKE PROFIT</th><th>STRATEGY</th>
              </tr>
            </thead>
            <tbody>${posRows}</tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><span>WORKING ORDERS</span><span>${orders.length}</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>SYMBOL</th><th>SIDE</th><th>TYPE</th><th class="num">QTY</th><th class="num">PRICE</th><th>STATUS</th></tr></thead>
            <tbody>${orderRows}</tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><span>RECENT LIFECYCLE EVENTS &amp; CLOSED TRADES</span><span>${events.length}</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>TIMESTAMP</th><th>SYMBOL</th><th>EVENT</th><th class="num">PRICE</th><th class="num">PNL</th><th>NOTES</th></tr></thead>
            <tbody>${eventRows}</tbody>
          </table>
        </div>
      </div>
    `;

    content.querySelectorAll("[data-jump-symbol]").forEach((row) => {
      row.addEventListener("click", () => {
        const sym = row.getAttribute("data-jump-symbol");
        if (sym) {
          executeCommand(`${sym} GP`);
        }
      });
    });
  }

  // =========================================================================
  // ROUTING & NAVIGATION
  // =========================================================================
  function syncSimButtons() {
    const globalBtn = $("global-sim-btn");
    const gpBtn = $("gp-sim-btn");
    if (globalBtn) {
      globalBtn.textContent = state.simMode ? "SIM: ON" : "SIM: OFF";
      globalBtn.classList.toggle("active", state.simMode);
    }
    if (gpBtn) {
      gpBtn.classList.toggle("active", state.simMode);
    }
  }

  function syncTimeframeButtons() {
    document.querySelectorAll(".tf-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-tf") === state.timeframe);
    });
  }

  async function toggleSimMode() {
    state.simMode = !state.simMode;
    syncSimButtons();
    setStatus(state.simMode ? "SIM MODE ENABLED — RECONNECTING WS..." : "SIM MODE DISABLED — RECONNECTING WS...");
    connectWebSocket();
    if (state.activeView === "GP") {
      await loadGP();
    }
    refreshHealth();
  }

  async function navigateTo(view, _opts = {}) {
    if (!VALID_VIEWS.has(view)) return;
    state.activeView = view;

    document.querySelectorAll(".panel-tab").forEach((tab) => {
      const isAct = tab.getAttribute("data-view") === view;
      tab.classList.toggle("active", isAct);
      tab.setAttribute("aria-selected", String(isAct));
    });

    document.querySelectorAll(".panel-view").forEach((panel) => {
      panel.classList.toggle("active", panel.getAttribute("data-view-panel") === view);
    });

    renderWatchlist();
    updateActiveSecurityHeader();

    switch (view) {
      case "GP":
        await loadGP();
        break;
      case "FA":
        await loadFA();
        break;
      case "FILINGS":
        await loadFilings();
        break;
      case "NEWS":
        await loadNews();
        break;
      case "AI":
        await loadAI();
        break;
      case "MACRO":
        await loadMacro();
        break;
      case "DESK":
        await loadDeskState(true);
        break;
      default:
        break;
    }
  }

  // =========================================================================
  // EVENT WIRING & BOOTSTRAP
  // =========================================================================
  function bindEvents() {
    // <GO> Command Bar
    const goForm = $("go-form");
    const goInput = $("go-input");
    if (goForm && goInput) {
      goForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const cmd = goInput.value;
        if (cmd.trim()) {
          executeCommand(cmd);
          goInput.select();
        }
      });
    }

    // Global keyboard shortcuts (Ctrl+K, /, Esc, 1-7 panel hotkeys)
    document.addEventListener("keydown", (e) => {
      const target = e.target;
      const inInput =
        target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable);

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (goInput) {
          goInput.focus();
          goInput.select();
        }
        return;
      }

      if (e.key === "/" && !inInput) {
        e.preventDefault();
        if (goInput) {
          goInput.focus();
          goInput.select();
        }
        return;
      }

      if (e.key === "Escape" && inInput) {
        target.blur();
        return;
      }

      if (!inInput && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const hotkeyMap = {
          "1": "GP",
          "2": "FA",
          "3": "FILINGS",
          "4": "NEWS",
          "5": "AI",
          "6": "MACRO",
          "7": "DESK",
        };
        if (hotkeyMap[e.key]) {
          e.preventDefault();
          navigateTo(hotkeyMap[e.key]);
        }
      }
    });

    // Panel tabs
    document.querySelectorAll(".panel-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        navigateTo(tab.getAttribute("data-view"));
      });
    });

    // Watchlist click delegation
    const watchList = $("watchlist-list");
    if (watchList) {
      watchList.addEventListener("click", (e) => {
        const row = e.target.closest(".watch-row");
        if (!row) return;
        const sym = row.getAttribute("data-symbol");
        if (!sym) return;
        state.activeSymbol = sym;
        const nextView =
          state.activeView === "MACRO" || state.activeView === "DESK" ? "GP" : state.activeView;
        navigateTo(nextView);
      });
    }

    // Timeframe buttons
    document.querySelectorAll(".tf-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tf = btn.getAttribute("data-tf");
        if (!tf || !VALID_TIMEFRAMES.has(tf)) return;
        state.timeframe = tf;
        syncTimeframeButtons();
        loadGP();
      });
    });

    // SMA 20 & SMA 50 toggles
    const sma20Btn = $("toggle-sma20");
    if (sma20Btn) {
      sma20Btn.addEventListener("click", () => {
        state.sma20Enabled = !state.sma20Enabled;
        sma20Btn.classList.toggle("active", state.sma20Enabled);
        if (sma20Series) {
          sma20Series.setData(computeSMA(state.bars, 20));
          sma20Series.applyOptions({ visible: state.sma20Enabled });
        }
      });
    }

    const sma50Btn = $("toggle-sma50");
    if (sma50Btn) {
      sma50Btn.addEventListener("click", () => {
        state.sma50Enabled = !state.sma50Enabled;
        sma50Btn.classList.toggle("active", state.sma50Enabled);
        if (sma50Series) {
          sma50Series.setData(computeSMA(state.bars, 50));
          sma50Series.applyOptions({ visible: state.sma50Enabled });
        }
      });
    }

    // SIM mode toggles (top bar & GP toolbar)
    const globalSimBtn = $("global-sim-btn");
    if (globalSimBtn) globalSimBtn.addEventListener("click", toggleSimMode);
    const gpSimBtn = $("gp-sim-btn");
    if (gpSimBtn) gpSimBtn.addEventListener("click", toggleSimMode);

    // Reload / Refresh buttons
    const gpReload = $("gp-reload-btn");
    if (gpReload) gpReload.addEventListener("click", loadGP);
    const faRefresh = $("fa-refresh-btn");
    if (faRefresh) faRefresh.addEventListener("click", loadFA);
    const filingsRefresh = $("filings-refresh-btn");
    if (filingsRefresh) filingsRefresh.addEventListener("click", loadFilings);
    const newsRefresh = $("news-refresh-btn");
    if (newsRefresh) newsRefresh.addEventListener("click", loadNews);
    const aiRefresh = $("ai-refresh-btn");
    if (aiRefresh) aiRefresh.addEventListener("click", loadAI);
    const aiRunBtn = $("ai-run-btn");
    if (aiRunBtn) aiRunBtn.addEventListener("click", runColdPathBrief);
    const macroRefresh = $("macro-refresh-btn");
    if (macroRefresh) macroRefresh.addEventListener("click", loadMacro);
    const deskRefresh = $("desk-refresh-btn");
    if (deskRefresh) deskRefresh.addEventListener("click", () => loadDeskState(true));

    // FA statement filter subtabs
    document.querySelectorAll(".fa-subtab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.faStatementFilter = btn.getAttribute("data-stmt") || "all";
        document.querySelectorAll(".fa-subtab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        if (state.faData) renderFA(state.faData);
      });
    });

    // Filings form filter buttons
    document.querySelectorAll(".filing-filter").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filingsFilter = btn.getAttribute("data-form") || "ALL";
        document.querySelectorAll(".filing-filter").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        if (state.filingsData) renderFilings(state.filingsData);
      });
    });
  }

  async function boot() {
    startClock();
    bindEvents();
    syncSimButtons();
    syncTimeframeButtons();
    renderWatchlist();
    updateActiveSecurityHeader();

    // Check URL query param (?sim=1)
    const params = new URLSearchParams(window.location.search);
    if (params.get("sim") === "1" || params.get("sim") === "true") {
      state.simMode = true;
      syncSimButtons();
    }

    await refreshHealth();
    await loadDeskState(false);
    connectWebSocket();
    await loadGP();

    // Periodic background refresh for health & read-only desk mirror
    state.healthTimer = setInterval(refreshHealth, 15000);
    state.deskTimer = setInterval(() => loadDeskState(false), 15000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
