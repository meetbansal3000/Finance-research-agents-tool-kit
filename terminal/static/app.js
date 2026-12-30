/* MERIDIAN TERMINAL — Pure Vanilla JS + TradingView Lightweight Charts v5 */
(() => {
  "use strict";

  const CORE_WATCHLIST = ["BTC/USD", "SPY", "QQQ", "NVDA", "AAPL", "MSFT"];
  const INDIA_DEFAULT_LIST = [
    "NSE:RELIANCE",
    "NSE:TCS",
    "NSE:INFY",
    "NSE:HDFCBANK",
    "NSE:ICICIBANK",
    "NSE:SBIN",
    "NSE:BHARTIARTL",
    "NSE:LT",
    "NSE:ITC",
    "NSE:NIFTY 50",
    "NSE:NIFTY BANK",
  ];
  const VALID_VIEWS = new Set([
    "GP",
    "FA",
    "FILINGS",
    "NEWS",
    "AI",
    "MACRO",
    "DESK",
    "IMBAL",
    "NET",
    "IN_DEPTH",
    "IN_CHAIN",
    "IN_WATCH",
    "IN_ORDER",
  ]);
  const VIEW_ALIASES = {
    CHART: "GP",
    PRICE: "GP",
    GRAPH: "NET",
    NETWORK: "NET",
    PEERS: "NET",
    RELATED: "NET",
    TRADING: "GP",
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
    IMBALANCE: "IMBAL",
    NOI: "IMBAL",
    AUCTION: "IMBAL",
    MOC: "IMBAL",
    MOO: "IMBAL",
    DEPTH: "IN_DEPTH",
    LADDER: "IN_DEPTH",
    QUOTE: "IN_DEPTH",
    CHAIN: "IN_CHAIN",
    OC: "IN_CHAIN",
    OPTIONCHAIN: "IN_CHAIN",
    OPTIONS: "IN_CHAIN",
    INWATCH: "IN_WATCH",
    INDIAWATCH: "IN_WATCH",
    ORDER: "IN_ORDER",
    TICKET: "IN_ORDER",
    DRYRUN: "IN_ORDER",
  };
  const VALID_TIMEFRAMES = new Set(["1m", "5m", "15m", "1h", "1D", "1W", "1M", "3M", "6M", "ALL"]);
  const INTRADAY_TIMEFRAMES = new Set(["1m", "5m", "15m", "1h"]);
  const DAILY_BAR_TIMEFRAMES = new Set(["1D", "1M", "3M", "6M"]);
  const TIMEFRAME_LIMITS = {
    "1m": 300,
    "5m": 300,
    "15m": 300,
    "1h": 300,
    "1D": 300,
    "1W": 260,
    "1M": 31,
    "3M": 92,
    "6M": 185,
    "ALL": 240,
  };
  const STATEMENT_META_COLS = new Set([
    "label",
    "metric",
    "concept",
    "name",
    "unit",
    "item",
    "line_item",
    "values",
    "standard_concept",
    "level",
    "depth",
    "abstract",
    "is_abstract",
    "is_total",
    "section",
    "confidence",
    "dimension",
    "dimension_metadata",
    "point_in_time",
    "balance",
    "weight",
    "preferred_sign",
    "parent_concept",
    "parent_abstract_concept",
  ]);

  const state = {
    region: "US", // "US" | "IN"
    activeSymbol: "SPY",
    lastUsSymbol: "SPY",
    lastIndiaSymbol: "NSE:RELIANCE",
    activeView: "GP",
    timeframe: "1D",
    simMode: false,
    sma20Enabled: false,
    sma50Enabled: false,
    watchlist: [...CORE_WATCHLIST],
    indiaWatchlist: [...INDIA_DEFAULT_LIST],
    quotes: new Map(), // symbol -> { price, openPrice, dailyPrevClose, prevPrice, changePct, lastTs }
    indiaQuotes: new Map(), // kite_symbol -> full quote payload
    indiaStatus: null,
    ocUnderlying: "NIFTY",
    ocStrikes: 10,
    ocOiLots: false,
    ocData: null,
    orderSide: "BUY",
    paletteItems: [],
    paletteIndex: -1,
    paletteTimer: null,
    bars: [], // current chart OHLCVBar[]
    deskState: null,
    imbalAuctionType: "CLOSE",
    imbalSimOverride: null, // null -> follow global state.simMode; true/false -> panel-local override
    imbalSelectedSymbol: null,
    imbalSnapshot: null,
    imbalHistory: null,
    imbalClock: null,
    netDepth: 1,
    netMaxPeers: 10,
    netLayout: "forceAtlas2Based",
    netEnrich: false,
    netPhysics: true,
    netData: null,
    netSelectedId: null,
    netRequestSeq: 0,
    faStatementFilter: "all",
    faData: null,
    filingsFilter: "ALL",
    filingsData: null,
    aiData: null,
    aiSelectedIndex: 0,
    aiAutoAttempted: new Set(),
    aiRunning: false,
    newsRequestSeq: 0,
    newsData: null,
    newsSourceFilter: "ALL",
    ws: null,
    wsReconnectTimer: null,
    wsReconnectAttempt: 0,
    healthTimer: null,
    deskTimer: null,
    indiaTimer: null,
  };

  function isIndiaSymbol(symbol) {
    const s = String(symbol || "").trim().toUpperCase();
    if (!s) return false;
    if (
      s.startsWith("NSE:") ||
      s.startsWith("BSE:") ||
      s.startsWith("NFO:") ||
      s.startsWith("BFO:") ||
      s.startsWith("MCX:") ||
      s.startsWith("CDS:") ||
      s.startsWith("BCD:") ||
      s.startsWith("NCO:")
    ) {
      return true;
    }
    if (s.endsWith(".NS") || s.endsWith(".BO")) return true;
    if (s === "^NSEI" || s === "^NSEBANK" || s === "^BSESN" || s === "^INDIAVIX") return true;
    return state.indiaWatchlist.includes(s);
  }

  function formatInrPrice(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const num = Number(val);
    return `\u20B9${num.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function formatIndianQty(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    return Math.round(Number(val)).toLocaleString("en-IN");
  }

  function computeIstMarketClock() {
    const now = new Date();
    const utcMs = now.getTime() + now.getTimezoneOffset() * 60000;
    const ist = new Date(utcMs + 5.5 * 3600 * 1000);
    const hh = String(ist.getHours()).padStart(2, "0");
    const mm = String(ist.getMinutes()).padStart(2, "0");
    const ss = String(ist.getSeconds()).padStart(2, "0");
    const day = ist.getDay(); // 0=Sun, 6=Sat
    const mins = ist.getHours() * 60 + ist.getMinutes();
    let session = "CLOSED";
    if (day >= 1 && day <= 5) {
      if (mins >= 540 && mins < 555) session = "PRE_OPEN";
      else if (mins >= 555 && mins <= 930) session = "REGULAR";
      else if (mins > 930 && mins <= 945) session = "F&O_CLOSE";
    }
    return { istTime: `${hh}:${mm}:${ss}`, session };
  }

  // Lightweight Charts v5 references
  let chart = null;
  let candleSeries = null;
  let volumeSeries = null;
  let sma20Series = null;
  let sma50Series = null;
  let activePriceLines = [];
  let chartResizeObserver = null;
  let visNetwork = null;
  let visNodesDs = null;
  let visEdgesDs = null;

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

  function safeUrl(raw) {
    if (!raw) return "";
    const str = String(raw).trim();
    if (!str) return "";
    try {
      const parsed = new URL(str, window.location.origin);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
      return "";
    } catch (_err) {
      return "";
    }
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
      const istEl = $("india-status-text");
      if (istEl) {
        const clk = computeIstMarketClock();
        const modeTag = state.indiaStatus && state.indiaStatus.session_active ? "KITE LIVE" : "24/7 FALLBACK";
        istEl.textContent = `IST ${clk.istTime} · ${clk.session} · ${modeTag}`;
      }
    };
    update();
    setInterval(update, 1000);
  }

  async function refreshIndiaStatus() {
    try {
      const st = await apiGet("/api/india/status");
      state.indiaStatus = st;
      if (Array.isArray(st.default_watchlist) && st.default_watchlist.length) {
        const seen = new Set(state.indiaWatchlist);
        for (const sym of st.default_watchlist) {
          const clean = String(sym || "").trim().toUpperCase();
          if (clean && !seen.has(clean)) {
            seen.add(clean);
            state.indiaWatchlist.push(clean);
          }
        }
      }
      const pill = $("india-status-pill");
      if (pill) {
        pill.classList.remove("status-india-live", "status-india-fallback");
        pill.classList.add(st.session_active ? "status-india-live" : "status-india-fallback");
      }
      const modeEl = $("rail-kite-mode");
      if (modeEl) modeEl.textContent = st.mode || (st.session_active ? "Kite Live" : "24/7 Fallback");
      const phaseEl = $("rail-ist-phase");
      if (phaseEl) {
        const mkt = st.market || st.ist_market || {};
        phaseEl.textContent = mkt.session || computeIstMarketClock().session;
      }
    } catch (_err) {
      // Keep client-side IST clock active if endpoint is unreachable
    }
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
  function normalizeTimeframeToken(rawTok) {
    const trimmed = String(rawTok || "").trim();
    if (!trimmed) return null;
    if (VALID_TIMEFRAMES.has(trimmed)) return trimmed;
    const lower = trimmed.toLowerCase();
    const aliases = {
      "1min": "1m",
      "5m": "5m",
      "5min": "5m",
      "15m": "15m",
      "15min": "15m",
      "1h": "1h",
      "1hour": "1h",
      "1d": "1D",
      "1day": "1D",
      d: "1D",
      "1w": "1W",
      "1wk": "1W",
      "1week": "1W",
      w: "1W",
      "1mo": "1M",
      "1month": "1M",
      "3m": "3M",
      "3mo": "3M",
      "3month": "3M",
      "6m": "6M",
      "6mo": "6M",
      "6month": "6M",
      all: "ALL",
      max: "ALL",
    };
    return aliases[lower] || null;
  }

  function parseCommand(raw) {
    const rawParts = String(raw || "")
      .trim()
      .replace(/\s+/g, " ")
      .split(" ")
      .filter(Boolean);
    if (!rawParts.length) return null;

    const parts = rawParts.map((p) => p.toUpperCase());
    const first = parts[0];
    const resolvedFirst = VIEW_ALIASES[first] || first;

    // Single token command
    if (parts.length === 1) {
      if (VALID_VIEWS.has(resolvedFirst)) {
        return { symbol: state.activeSymbol, view: resolvedFirst };
      }
      const tfOnly = normalizeTimeframeToken(rawParts[0]);
      if (tfOnly) {
        return { symbol: state.activeSymbol, view: "GP", timeframe: tfOnly };
      }
      // Treat single token as a ticker -> GP (or keep current ticker-scoped view)
      const targetView =
        state.activeView === "MACRO" || state.activeView === "DESK" ? "GP" : state.activeView;
      return { symbol: first, view: targetView };
    }

    // Check <TICKER> <TIMEFRAME>
    const secondTf = normalizeTimeframeToken(rawParts[1]);
    if (secondTf && parts.length === 2) {
      return { symbol: first, view: "GP", timeframe: secondTf };
    }

    // Two+ tokens: <TICKER> <VIEW> [optional timeframe]
    const second = VIEW_ALIASES[parts[1]] || parts[1];
    if (VALID_VIEWS.has(second)) {
      const result = { symbol: first, view: second };
      const thirdTf = normalizeTimeframeToken(rawParts[2]);
      if (thirdTf) {
        result.timeframe = thirdTf;
      }
      return result;
    }

    // Fallback: maybe <VIEW> <TICKER>
    if (VALID_VIEWS.has(resolvedFirst)) {
      return { symbol: parts[1], view: resolvedFirst };
    }

    return { symbol: first, view: "GP" };
  }

  function setRegion(nextRegion, opts = {}) {
    const region = nextRegion === "IN" ? "IN" : "US";
    const changed = state.region !== region;
    if (isIndiaSymbol(state.activeSymbol)) {
      state.lastIndiaSymbol = state.activeSymbol;
    } else if (state.activeSymbol) {
      state.lastUsSymbol = state.activeSymbol;
    }
    state.region = region;

    const btn = $("region-toggle-btn");
    if (btn) {
      btn.textContent = region === "IN" ? "IN / KITE" : "US / ALPACA";
      btn.classList.toggle("region-in", region === "IN");
    }

    const usTabs = $("us-panel-tabs");
    const inTabs = $("india-panel-tabs");
    if (usTabs) usTabs.classList.toggle("hidden", region === "IN");
    if (inTabs) inTabs.classList.toggle("hidden", region !== "IN");

    const railTitle = $("rail-title");
    if (railTitle) railTitle.textContent = region === "IN" ? "INDIA WATCHLIST" : "WATCHLIST TAPE";
    const railUs = $("rail-us-meta");
    const railIn = $("rail-in-meta");
    if (railUs) railUs.classList.toggle("hidden", region === "IN");
    if (railIn) railIn.classList.toggle("hidden", region !== "IN");

    const kbdHint = $("kbd-panels-hint");
    if (kbdHint) {
      kbdHint.innerHTML =
        region === "IN"
          ? "<kbd>1</kbd>-<kbd>5</kbd> Kite Workspaces"
          : "<kbd>1</kbd>-<kbd>9</kbd> Panels";
    }

    if (changed && !opts.keepSymbol) {
      if (region === "IN" && !isIndiaSymbol(state.activeSymbol)) {
        state.activeSymbol = state.lastIndiaSymbol || state.indiaWatchlist[0] || "NSE:RELIANCE";
      } else if (region === "US" && isIndiaSymbol(state.activeSymbol)) {
        state.activeSymbol = state.lastUsSymbol || "SPY";
      }
    }

    renderWatchlist();
    updateActiveSecurityHeader();
  }

  async function toggleRegion() {
    const next = state.region === "IN" ? "US" : "IN";
    setRegion(next);
    if (next === "IN") {
      refreshIndiaWatchlistQuotes();
      const targetView = state.activeView.startsWith("IN_") || state.activeView === "GP" ? state.activeView : "GP";
      await navigateTo(targetView);
    } else {
      const targetView = state.activeView.startsWith("IN_") ? "GP" : state.activeView;
      await navigateTo(targetView);
    }
  }

  async function executeCommand(raw) {
    const cleaned = String(raw || "").trim().toUpperCase();
    if (cleaned === "REGION IN" || cleaned === ":IN" || cleaned === "KITE") {
      setRegion("IN");
      refreshIndiaWatchlistQuotes();
      await navigateTo("GP");
      return;
    }
    if (cleaned === "REGION US" || cleaned === ":US" || cleaned === "ALPACA") {
      setRegion("US");
      await navigateTo("GP");
      return;
    }

    const parsed = parseCommand(raw);
    if (!parsed) return;

    const symbolChanged = parsed.symbol && parsed.symbol !== state.activeSymbol;
    if (parsed.symbol && parsed.view !== "MACRO" && parsed.view !== "DESK") {
      if (parsed.view === "IMBAL") {
        state.imbalSelectedSymbol = parsed.symbol;
      }
      state.activeSymbol = parsed.symbol;
      if (isIndiaSymbol(parsed.symbol)) {
        state.lastIndiaSymbol = parsed.symbol;
        if (state.region !== "IN") setRegion("IN", { keepSymbol: true });
      }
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
    if (isIndiaSymbol(norm)) {
      if (!state.indiaWatchlist.includes(norm)) {
        state.indiaWatchlist.unshift(norm);
        renderWatchlist();
      }
      return;
    }
    if (!state.watchlist.includes(norm)) {
      state.watchlist.unshift(norm);
      renderWatchlist();
      syncAiTickerSelect();
      sendWsSubscribe();
      seedSymbolQuote1D(norm);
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
    syncAiTickerSelect();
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

    const list = state.region === "IN" ? state.indiaWatchlist : state.watchlist;
    if (countEl) countEl.textContent = String(list.length);
    const held = getHeldSymbolsSet();

    container.innerHTML = list
      .map((sym) => {
        const iq = state.indiaQuotes.get(sym);
        const q = state.quotes.get(sym) || {};
        const isIn = isIndiaSymbol(sym);
        const priceVal = iq && iq.last_price > 0 ? iq.last_price : q.price;
        const chg = iq && iq.change_pct !== undefined ? iq.change_pct : q.changePct;
        const isActive = sym === state.activeSymbol;
        const priceStr =
          priceVal !== undefined && priceVal !== null
            ? isIn
              ? formatInrPrice(priceVal)
              : formatPrice(priceVal, sym)
            : "--";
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

  function updateQuote(symbol, price, explicitPrevClose = null, isDailyRef = false) {
    const sym = String(symbol || "").trim().toUpperCase();
    const numPrice = Number(price);
    if (!sym || Number.isNaN(numPrice) || numPrice <= 0) return;

    const existing = state.quotes.get(sym) || {};
    const prevPrice = existing.price;
    const hasExplicit = explicitPrevClose !== null && Number(explicitPrevClose) > 0;
    let dailyPrevClose = existing.dailyPrevClose || null;
    if (isDailyRef && hasExplicit) {
      dailyPrevClose = Number(explicitPrevClose);
    }

    const openPrice = isDailyRef && hasExplicit
      ? Number(explicitPrevClose)
      : dailyPrevClose || (hasExplicit ? Number(explicitPrevClose) : existing.openPrice || numPrice);
    const changePct = openPrice > 0 ? ((numPrice - openPrice) / openPrice) * 100 : 0;

    state.quotes.set(sym, {
      price: numPrice,
      openPrice,
      dailyPrevClose,
      prevPrice,
      changePct,
      lastTs: Date.now(),
    });

    // Update watchlist row in-place with flash animation
    const row = document.querySelector(`.watch-row[data-symbol="${CSS.escape(sym)}"]`);
    if (row) {
      const priceEl = row.querySelector(".watch-price");
      const chgEl = row.querySelector(".watch-chg");
      if (priceEl) {
        priceEl.textContent = isIndiaSymbol(sym) ? formatInrPrice(numPrice) : formatPrice(numPrice, sym);
      }
      if (chgEl) {
        chgEl.textContent = formatPct(changePct, true);
        chgEl.className = `watch-chg tabular-nums ${changePct > 0 ? "pos" : changePct < 0 ? "neg" : "muted"}`;
        chgEl.title = "1-Day % change vs. previous session close";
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

  async function seedSymbolQuote1D(symbol) {
    const sym = String(symbol || "").trim().toUpperCase();
    if (!sym) return;
    try {
      const simParam = state.simMode ? "&sim=1" : "";
      const data = await apiGet(`/api/bars/${encodeSymbolPath(sym)}?timeframe=1D&limit=2${simParam}`);
      const bars = normalizeBars(data.bars || []);
      if (!bars.length) return;
      const lastBar = bars[bars.length - 1];
      const prevClose = bars.length >= 2 ? bars[bars.length - 2].close : lastBar.open;
      updateQuote(sym, lastBar.close, prevClose, true);
    } catch (_err) {
      // Ignore background quote seed errors cleanly
    }
  }

  async function seedWatchlistQuotes() {
    const symbols = Array.from(new Set([...state.watchlist, state.activeSymbol]));
    await Promise.allSettled(symbols.map((sym) => seedSymbolQuote1D(sym)));
  }

  function updateActiveSecurityHeader() {
    const symEl = $("active-symbol-badge");
    const priceEl = $("active-price");
    const chgEl = $("active-change");
    if (symEl) symEl.textContent = state.activeSymbol;

    const isIn = isIndiaSymbol(state.activeSymbol);
    const iq = state.indiaQuotes.get(state.activeSymbol);
    const q = state.quotes.get(state.activeSymbol);
    const priceVal = iq && iq.last_price > 0 ? iq.last_price : q ? q.price : undefined;
    const chgPct = iq && iq.change_pct !== undefined ? iq.change_pct : q ? q.changePct : undefined;

    if (priceEl) {
      priceEl.textContent =
        priceVal !== undefined
          ? isIn
            ? formatInrPrice(priceVal)
            : formatPrice(priceVal, state.activeSymbol)
          : "--";
    }
    if (chgEl) {
      if (chgPct !== undefined) {
        const diff =
          iq && iq.change !== undefined
            ? Number(iq.change)
            : q && q.openPrice
            ? q.price - q.openPrice
            : 0;
        const sign = diff > 0 ? "+" : "";
        chgEl.textContent = `${sign}${formatPrice(diff, state.activeSymbol)} (${formatPct(chgPct, true)}) 1D`;
        chgEl.className = `active-change tabular-nums ${chgPct > 0 ? "pos" : chgPct < 0 ? "neg" : "muted"}`;
        chgEl.title = "1-Day change vs. previous session close";
      } else {
        chgEl.textContent = "--";
        chgEl.className = "active-change tabular-nums muted";
        chgEl.title = "";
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
        checkPriceMoveAlert(sym, Number(price));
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
    const sym = state.activeSymbol;
    const isIndia = isIndiaSymbol(sym);
    const drawer = $("gp-india-drawer");
    if (drawer) {
      drawer.classList.toggle("hidden", !isIndia);
    }

    const container = $("gp-chart-container");
    if (chart && container && container.clientWidth > 0 && container.clientHeight > 0) {
      chart.applyOptions({
        width: Math.floor(container.clientWidth),
        height: Math.floor(container.clientHeight),
      });
    }
    const tf = state.timeframe;
    const limit = TIMEFRAME_LIMITS[tf] || 300;
    const simParam = state.simMode ? "&sim=1" : "";
    const url = isIndia
      ? `/api/india/bars/${encodeSymbolPath(sym)}?timeframe=${encodeURIComponent(tf)}&days=180`
      : `/api/bars/${encodeSymbolPath(sym)}?timeframe=${encodeURIComponent(tf)}&limit=${limit}${simParam}`;

    if (chart) {
      chart.timeScale().applyOptions({
        timeVisible: INTRADAY_TIMEFRAMES.has(tf),
        secondsVisible: false,
      });
    }

    setStatus(`LOADING ${sym} ${tf}...`);
    try {
      const [data, quoteData] = await Promise.all([
        apiGet(url),
        isIndia ? apiGet(`/api/india/quote/${encodeSymbolPath(sym)}`).catch(() => null) : Promise.resolve(null),
      ]);
      showWarnings("gp-warning-banner", data.warnings);

      if (quoteData && quoteData.last_price > 0) {
        state.indiaQuotes.set(sym, quoteData);
        if (quoteData.kite_symbol) state.indiaQuotes.set(quoteData.kite_symbol, quoteData);
        updateQuote(sym, quoteData.last_price, quoteData.prev_close || quoteData.open);
      }
      if (isIndia) {
        renderGpIndiaDrawer(sym, quoteData);
      }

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

        const lastBar = bars[bars.length - 1];
        if (!quoteData || !quoteData.last_price) {
          if (DAILY_BAR_TIMEFRAMES.has(tf)) {
            const prevClose = bars.length >= 2 ? bars[bars.length - 2].close : lastBar.open;
            updateQuote(sym, lastBar.close, prevClose, true);
          } else {
            const existing = state.quotes.get(sym);
            if (existing && existing.dailyPrevClose) {
              updateQuote(sym, lastBar.close);
            } else {
              const fallbackPrev = bars.length >= 2 ? bars[bars.length - 2].close : lastBar.open;
              updateQuote(sym, lastBar.close, fallbackPrev, false);
              if (!isIndia) {
                seedSymbolQuote1D(sym);
              }
            }
          }
        }
        updateOhlcReadout(lastBar);
      }

      renderPriceLineOverlays(sym, data.overlays || []);
      if (!isIndia) {
        sendWsSubscribe();
      }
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

    const rawColumns =
      Array.isArray(stmt.columns) && stmt.columns.length > 0
        ? stmt.columns
        : Object.keys(stmt.rows[0]);
    const columns = rawColumns.filter((k) => !STATEMENT_META_COLS.has(String(k || "").toLowerCase()));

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

    const hasAnyRows = [inc, bal, cf].some((s) => s && Array.isArray(s.rows) && s.rows.length > 0);
    if (!hasAnyRows) {
      const sym = String(data.symbol || state.activeSymbol || "").toUpperCase();
      const isCrypto = sym.includes("/") || sym.endsWith("-USD");
      const emptyMsg = isCrypto
        ? `SEC EDGAR financial statements apply to corporate equity filers only (not crypto/FX pair ${escapeHtml(sym)}). Try <strong>NVDA FA</strong>, <strong>AAPL FA</strong>, or <strong>MSFT FA</strong>.`
        : `No SEC EDGAR XBRL financial statements found for <strong>${escapeHtml(sym)}</strong>. ETFs, trusts, and funds typically do not file corporate 10-K/10-Q XBRL statements. Try a corporate equity such as <strong>NVDA FA</strong>, <strong>AAPL FA</strong>, or <strong>MSFT FA</strong>.`;
      content.innerHTML = `<div class="placeholder-box">${emptyMsg}</div>`;
      return;
    }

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
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching SEC EDGAR filings metadata for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/filings/${encodeSymbolPath(sym)}`);
      if (state.activeSymbol !== sym) return;
      state.filingsData = data;
      showWarnings("filings-warnings", data.warnings);
      renderFilings(data);
      setStatus(`${sym} FILINGS LOADED`);
    } catch (err) {
      showWarnings("filings-warnings", [`Failed to load filings: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch SEC filings for ${escapeHtml(sym)}.</div>`;
    }
  }

  async function loadFilingItems(sym, filing, idx) {
    if (!filing || !filing.accession_no || filing._itemsLoading || filing._itemsLoaded) return;
    filing._itemsLoading = true;
    const box = $(`filing-text-${idx}`);
    if (box) {
      box.textContent = `Extracting Item 1A & Item 7 from SEC EDGAR for ${filing.form} (${filing.accession_no})...`;
    }
    try {
      const res = await apiGet(
        `/api/filings/${encodeSymbolPath(sym)}/items?accession_no=${encodeURIComponent(filing.accession_no)}`
      );
      filing.item_1a = res.item_1a || null;
      filing.item_7 = res.item_7 || null;
      filing._itemsLoaded = true;
      if (res.warnings && res.warnings.length) {
        showWarnings("filings-warnings", res.warnings);
      }
    } catch (err) {
      filing._itemsError = err.message;
    } finally {
      filing._itemsLoading = false;
    }

    const detail = $(`filing-detail-${idx}`);
    if (detail) {
      const btn1a = detail.querySelector('.filing-sec-btn[data-sec="1a"]');
      const btn7 = detail.querySelector('.filing-sec-btn[data-sec="7"]');
      if (btn1a) btn1a.textContent = `ITEM 1A: RISK FACTORS ${filing.item_1a ? "" : "(N/A)"}`;
      if (btn7) btn7.textContent = `ITEM 7: MD&A ${filing.item_7 ? "" : "(N/A)"}`;
      const activeBtn = detail.querySelector(".filing-sec-btn.active");
      const activeSec = activeBtn ? activeBtn.getAttribute("data-sec") : "1a";
      const curBox = $(`filing-text-${idx}`);
      if (curBox) {
        if (filing._itemsError) {
          curBox.textContent = `Failed to extract filing items: ${filing._itemsError}`;
        } else {
          curBox.textContent =
            activeSec === "1a"
              ? filing.item_1a || "Item 1A (Risk Factors) not available for this filing."
              : filing.item_7 || "Item 7 (MD&A) not available for this filing.";
        }
      }
    }
  }

  function renderFilings(data) {
    const content = $("filings-content");
    if (!content) return;

    const sym = String((data && data.symbol) || state.activeSymbol || "").toUpperCase();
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
        const baseForm = String(f.form || "").replace("/A", "").trim().toUpperCase();
        const supportsItems = baseForm === "10-K" || baseForm === "10-Q";
        const safeFilingUrl = safeUrl(f.url);
        const extLink = safeFilingUrl
          ? `<a class="action-btn-sm" href="${escapeHtml(safeFilingUrl)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">SEC.GOV</a>`
          : "";
        const itemChip =
          has1a || has7
            ? '<span class="amber-chip">ITEM 1A / 7 LOADED</span>'
            : supportsItems
            ? '<span class="status-chip">CLICK TO LOAD 1A / 7</span>'
            : "";
        const initialText = has1a
          ? f.item_1a
          : supportsItems
          ? "Click 'LOAD ITEM 1A / 7' or expand to extract risk factors and MD&A on demand."
          : "Item 1A / Item 7 narrative sections apply to 10-K / 10-Q reports. Open SEC.GOV for full filing.";

        return `
          <div class="filing-item" data-filing-idx="${idx}">
            <div class="filing-summary-row" data-toggle-filing="${idx}">
              <span class="form-badge">${escapeHtml(f.form || "FILING")}</span>
              <span class="mono">${escapeHtml(f.filing_date || "--")}</span>
              <span class="mono muted">${escapeHtml(f.accession_no || "--")}</span>
              <span>${escapeHtml(f.description || "SEC Filing")} ${itemChip}</span>
              <div class="toolbar-group">${extLink}</div>
            </div>
            <div class="filing-detail hidden" id="filing-detail-${idx}">
              <div class="filing-section-tabs">
                <button class="action-btn-sm filing-sec-btn active" data-fidx="${idx}" data-sec="1a" type="button">
                  ITEM 1A: RISK FACTORS ${has1a ? "" : supportsItems ? "(ON-DEMAND)" : "(N/A)"}
                </button>
                <button class="action-btn-sm filing-sec-btn" data-fidx="${idx}" data-sec="7" type="button">
                  ITEM 7: MD&amp;A ${has7 ? "" : supportsItems ? "(ON-DEMAND)" : "(N/A)"}
                </button>
                ${
                  supportsItems && !has1a && !has7
                    ? `<button class="action-btn-sm filing-load-btn" data-fidx="${idx}" type="button">LOAD ITEM 1A / 7</button>`
                    : ""
                }
              </div>
              <div class="filing-text-box" id="filing-text-${idx}">${escapeHtml(initialText)}</div>
            </div>
          </div>
        `;
      })
      .join("");

    // Bind expand & on-demand Item 1A / Item 7 extraction
    content.querySelectorAll("[data-toggle-filing]").forEach((row) => {
      row.addEventListener("click", () => {
        const idx = Number(row.getAttribute("data-toggle-filing"));
        const detail = $(`filing-detail-${idx}`);
        if (!detail) return;
        const willOpen = detail.classList.contains("hidden");
        detail.classList.toggle("hidden");
        const filing = filtered[idx];
        const baseForm = String((filing && filing.form) || "").replace("/A", "").trim().toUpperCase();
        if (willOpen && filing && (baseForm === "10-K" || baseForm === "10-Q") && !filing.item_1a && !filing.item_7) {
          loadFilingItems(sym, filing, idx);
        }
      });
    });

    content.querySelectorAll(".filing-load-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.getAttribute("data-fidx"));
        const filing = filtered[idx];
        if (filing) loadFilingItems(sym, filing, idx);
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
          const baseForm = String(filing.form || "").replace("/A", "").trim().toUpperCase();
          if ((baseForm === "10-K" || baseForm === "10-Q") && !filing.item_1a && !filing.item_7 && !filing._itemsLoaded) {
            loadFilingItems(sym, filing, idx);
            return;
          }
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
    const reqSeq = ++state.newsRequestSeq;
    state.newsSourceFilter = "ALL";

    const label = $("news-symbol-label");
    if (label) label.textContent = sym;

    const content = $("news-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Fetching company-specific headlines for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/news/${encodeSymbolPath(sym)}`);
      // Guard against stale async responses if user clicked another ticker quickly
      if (reqSeq !== state.newsRequestSeq || state.activeSymbol !== sym) return;

      state.newsData = data;
      const warnings = [...(data.warnings || [])];
      const finnhub = data.finnhub || {};
      const providers = data.providers || {};
      const finnhubEnabled =
        data.finnhub_enabled !== undefined
          ? Boolean(data.finnhub_enabled)
          : finnhub.enabled !== undefined
          ? Boolean(finnhub.enabled)
          : !warnings.some((w) => String(w).toLowerCase().includes("finnhub"));
      const alpacaEnabled =
        data.alpaca_enabled !== undefined
          ? Boolean(data.alpaca_enabled)
          : Boolean(providers.alpaca);

      const alpacaBadge = $("alpaca-news-badge");
      if (alpacaBadge) {
        alpacaBadge.textContent = alpacaEnabled ? "ALPACA NEWS: ACTIVE" : "ALPACA NEWS: STANDBY";
        alpacaBadge.className = `status-chip ${alpacaEnabled ? "ok" : "warn"}`;
      }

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
      setStatus(`${sym} NEWS LOADED (${(data.sources_used || []).join(", ") || "READY"})`);
    } catch (err) {
      if (reqSeq !== state.newsRequestSeq || state.activeSymbol !== sym) return;
      showWarnings("news-warnings", [`Failed to load news: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch news for ${escapeHtml(sym)}.</div>`;
    }
  }

  function renderNews(data, finnhubEnabled) {
    const content = $("news-content");
    if (!content) return;

    const sym = String((data && data.symbol) || state.activeSymbol || "").toUpperCase();
    const allHeadlines =
      data.news ||
      data.headlines ||
      data.articles ||
      [...(data.alpaca_news || []), ...(data.finnhub_news || [])];

    const availableProviders = Array.from(
      new Set(
        allHeadlines
          .map((it) => String((it && (it.provider || it.source)) || "").trim())
          .filter(Boolean)
      )
    );
    const headlines =
      state.newsSourceFilter === "ALL"
        ? allHeadlines
        : allHeadlines.filter(
            (it) => String((it && (it.provider || it.source)) || "").trim() === state.newsSourceFilter
          );

    const finnhub = data.finnhub || {};
    const recommendations = data.recommendations || finnhub.recommendations || [];
    const earnings = data.earnings_surprises || data.eps_surprises || finnhub.earnings_surprises || finnhub.earnings || [];
    const insiders = data.insider_transactions || finnhub.insider_transactions || finnhub.insiders || [];

    const filterBtnsHtml = [
      `<button class="action-btn-sm news-src-filter ${state.newsSourceFilter === "ALL" ? "active" : ""}" data-news-src="ALL" type="button">ALL (${allHeadlines.length})</button>`,
      ...availableProviders.map((prov) => {
        const cnt = allHeadlines.filter(
          (it) => String((it && (it.provider || it.source)) || "").trim() === prov
        ).length;
        return `<button class="action-btn-sm news-src-filter ${
          state.newsSourceFilter === prov ? "active" : ""
        }" data-news-src="${escapeHtml(prov)}" type="button">${escapeHtml(prov.toUpperCase())} (${cnt})</button>`;
      }),
    ].join("");

    const newsHtml = headlines.length
      ? headlines
          .map((item) => {
            const tags = (item.symbols || [])
              .slice(0, 6)
              .map((t) => `<span class="ticker-tag">${escapeHtml(t)}</span>`)
              .join("");
            const providerLabel = item.provider || item.source || "NEWS";
            const pubLabel = item.source && item.source !== providerLabel ? item.source : "";
            const safeItemUrl = safeUrl(item.url);
            const titleEl = safeItemUrl
              ? `<a class="news-headline" href="${escapeHtml(safeItemUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(
                  item.headline || item.title || "Untitled"
                )}</a>`
              : `<div class="news-headline">${escapeHtml(item.headline || item.title || "Untitled")}</div>`;
            return `
              <div class="news-item">
                <div class="news-meta">
                  <span class="provider-badge">${escapeHtml(providerLabel)}</span>
                  ${pubLabel ? `<span class="news-source">${escapeHtml(pubLabel)}</span>` : ""}
                  <span>${escapeHtml(item.published_at || item.datetime || "")}</span>
                  ${tags}
                </div>
                ${titleEl}
                ${item.summary ? `<p class="news-summary">${escapeHtml(item.summary)}</p>` : ""}
              </div>
            `;
          })
          .join("")
      : `<div class="card-body muted">No live headlines returned for ${escapeHtml(sym)}.</div>`;

    // Analyst recommendations
    let recHtml = `<div class="card-body muted">${
      finnhubEnabled ? "No analyst recommendation data." : "Finnhub disabled (set FINNHUB_API_KEY to enable)."
    }</div>`;
    if (recommendations.length) {
      const latest = recommendations[0];
      const sb = Number(latest.strong_buy ?? latest.strongBuy ?? 0) || 0;
      const b = Number(latest.buy ?? 0) || 0;
      const h = Number(latest.hold ?? 0) || 0;
      const s = Number(latest.sell ?? 0) || 0;
      const ss = Number(latest.strong_sell ?? latest.strongSell ?? 0) || 0;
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
                        escapeHtml(Number(r.strong_buy ?? r.strongBuy ?? 0) || 0)
                      }</td><td class="num pos">${escapeHtml(Number(r.buy ?? 0) || 0)}</td><td class="num amber">${
                        escapeHtml(Number(r.hold ?? 0) || 0)
                      }</td><td class="num neg">${escapeHtml(Number(r.sell ?? 0) || 0)}</td><td class="num neg">${
                        escapeHtml(Number(r.strong_sell ?? r.strongSell ?? 0) || 0)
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

    const sourcesSummary = (data.sources_used && data.sources_used.length
      ? data.sources_used
      : availableProviders
    ).join(" · ") || "NO ACTIVE FEED";

    content.innerHTML = `
      <div class="card">
        <div class="card-header">
          <span>${escapeHtml(sym)} HEADLINES // ${escapeHtml(sourcesSummary)}</span>
          <span>${headlines.length} ITEMS</span>
        </div>
        <div class="overlays-strip">${filterBtnsHtml}</div>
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

    content.querySelectorAll(".news-src-filter").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.newsSourceFilter = btn.getAttribute("data-news-src") || "ALL";
        renderNews(data, finnhubEnabled);
      });
    });
  }

  // =========================================================================
  // PANEL 5: AI (COLD-PATH RESEARCH SIGNAL TEAR SHEET)
  // =========================================================================
  function syncAiTickerSelect() {
    const sel = $("ai-ticker-select");
    if (!sel) return;
    const tickers = Array.from(new Set([state.activeSymbol, ...state.watchlist])).filter(Boolean);
    sel.innerHTML = tickers
      .map(
        (t) =>
          `<option value="${escapeHtml(t)}"${t === state.activeSymbol ? " selected" : ""}>${escapeHtml(t)}</option>`
      )
      .join("");
  }

  function setAiLoading(isLoading, message = "") {
    state.aiRunning = isLoading;
    const banner = $("ai-loading-banner");
    const liveBtn = $("ai-run-live-btn");
    const offBtn = $("ai-run-offline-btn");
    if (liveBtn) liveBtn.disabled = isLoading;
    if (offBtn) offBtn.disabled = isLoading;
    if (banner) {
      if (isLoading && message) {
        banner.textContent = message;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
        banner.textContent = "";
      }
    }
  }

  async function loadAI() {
    const sym = state.activeSymbol;
    const label = $("ai-symbol-label");
    if (label) label.textContent = sym;
    syncAiTickerSelect();

    const content = $("ai-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Loading PIT ResearchSignal history for ${escapeHtml(sym)}...</div>`;

    try {
      const data = await apiGet(`/api/research/${encodeSymbolPath(sym)}`);
      if (state.activeSymbol !== sym) return;
      state.aiData = data;
      state.aiSelectedIndex = 0;
      showWarnings("ai-warnings", data.warnings);

      const history = Array.isArray(data.history) ? data.history : [];
      if (!history.length && !data.latest && !state.aiAutoAttempted.has(sym)) {
        state.aiAutoAttempted.add(sym);
        await runColdPathBrief({ offline: true, auto: true });
        return;
      }

      renderAI();
      setStatus(`${sym} AI PIT LOADED`);
    } catch (err) {
      showWarnings("ai-warnings", [`Failed to load AI research: ${err.message}`]);
      if (content) {
        content.innerHTML = `
          <div class="placeholder-box">
            Unable to fetch AI research signals for <strong>${escapeHtml(sym)}</strong>.
            <div class="ai-action-row">
              <button class="primary-amber-btn ai-inline-live" type="button">Run AI Research (Live)</button>
              <button class="action-btn-sm ai-inline-offline" type="button">Run Instant Quant Brief (Offline)</button>
            </div>
          </div>`;
        bindAiInlineButtons();
      }
    }
  }

  async function runColdPathBrief(opts = {}) {
    const offline = Boolean(opts && opts.offline);
    const auto = Boolean(opts && opts.auto);
    const sym = state.activeSymbol;
    const liveBtn = $("ai-run-live-btn");
    const offBtn = $("ai-run-offline-btn");

    if (liveBtn && !offline) liveBtn.textContent = "Running Live AI...";
    if (offBtn && offline) offBtn.textContent = auto ? "Synthesizing Brief..." : "Synthesizing...";
    setAiLoading(
      true,
      offline
        ? `Synthesizing deterministic Instant Quant Brief from cached SEC & news data for ${sym}...`
        : `Running Cold-Path Live AI Research (DeepResearcher / NVIDIA NIM) for ${sym}...`
    );
    setStatus(`RUNNING ${offline ? "OFFLINE QUANT" : "LIVE AI"} BRIEF FOR ${sym}...`);

    try {
      const url = `/api/research/${encodeSymbolPath(sym)}/run${offline ? "?offline=true" : ""}`;
      await apiPost(url, { offline });
      const data = await apiGet(`/api/research/${encodeSymbolPath(sym)}`);
      if (state.activeSymbol === sym) {
        state.aiData = data;
        state.aiSelectedIndex = 0;
        showWarnings("ai-warnings", data.warnings);
        renderAI();
      }
      setStatus(`${offline ? "QUANT" : "AI"} BRIEF COMMITTED FOR ${sym}`);
    } catch (err) {
      showWarnings("ai-warnings", [`Cold-Path brief execution failed: ${err.message}`]);
      renderAI();
      setStatus(`ERR: AI BRIEF ${sym}`);
    } finally {
      setAiLoading(false);
      if (liveBtn) liveBtn.textContent = "Run AI Research (Live)";
      if (offBtn) offBtn.textContent = "Run Instant Quant Brief (Offline)";
    }
  }

  function bindAiInlineButtons() {
    const content = $("ai-content");
    if (!content) return;
    content.querySelectorAll(".ai-inline-live").forEach((b) => {
      b.addEventListener("click", () => runColdPathBrief({ offline: false }));
    });
    content.querySelectorAll(".ai-inline-offline").forEach((b) => {
      b.addEventListener("click", () => runColdPathBrief({ offline: true }));
    });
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
          Run a live LLM synthesis (DeepResearcher / NVIDIA NIM) or an instant deterministic Quant Brief from cached SEC &amp; news data:
          <div class="ai-action-row">
            <button class="primary-amber-btn ai-inline-live" type="button">Run AI Research (Live)</button>
            <button class="action-btn-sm ai-inline-offline" type="button">Run Instant Quant Brief (Offline)</button>
          </div>
        </div>
      `;
      bindAiInlineButtons();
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
      checkDeskEventAlerts(data);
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
    syncImbalSimButton();
  }

  function isImbalSim() {
    return state.imbalSimOverride !== null ? state.imbalSimOverride : state.simMode;
  }

  function syncImbalSimButton() {
    const btn = $("imbal-sim-btn");
    if (!btn) return;
    const sim = isImbalSim();
    btn.textContent = sim ? "SYNTHETIC SIM" : "LIVE / UPLOADED";
    btn.classList.toggle("active", sim);
  }

  function syncTimeframeButtons() {
    document.querySelectorAll(".tf-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-tf") === state.timeframe);
    });
  }

  async function toggleSimMode() {
    state.simMode = !state.simMode;
    state.imbalSimOverride = null;
    syncSimButtons();
    setStatus(state.simMode ? "SIM MODE ENABLED — RECONNECTING WS..." : "SIM MODE DISABLED — RECONNECTING WS...");
    connectWebSocket();
    if (state.activeView === "GP") {
      await loadGP();
    } else if (state.activeView === "IMBAL") {
      await loadImbal();
    }
    seedWatchlistQuotes();
    refreshHealth();
  }

  // =========================================================================
  // PANEL 8: IMBAL (NYSE ORDER IMBALANCE TRACKER)
  // =========================================================================
  function formatCountdown(secs) {
    const total = Math.max(0, Math.round(Number(secs) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m ${String(s).padStart(2, "0")}s`;
    return `${String(m).padStart(2, "0")}m ${String(s).padStart(2, "0")}s`;
  }

  function renderImbalClock(clock) {
    if (!clock) return;
    state.imbalClock = clock;
    const pill = $("nyse-clock-pill");
    const txt = $("nyse-clock-text");
    if (pill) {
      pill.classList.toggle("frozen", Boolean(clock.moc_freeze_active));
    }
    if (txt) {
      const liveMkt =
        clock.live_massive_status && clock.live_massive_status.nyse_exchange
          ? ` · MSV:${String(clock.live_massive_status.nyse_exchange).toUpperCase()}`
          : "";
      const freezeTag = clock.moc_freeze_active ? " · MOC FROZEN" : "";
      txt.textContent = `${clock.phase || "--"} · ${clock.active_auction_type || "CLOSE"} T-${formatCountdown(
        clock.seconds_to_next_auction
      )}${freezeTag}${liveMkt}`;
    }
  }

  function updateImbalSourceBanner(isSynthetic, dataSource, count) {
    const banner = $("nyse-source-banner");
    if (!banner) return;
    if (isSynthetic) {
      banner.className = "imbal-banner-sim";
      banner.textContent = `SYNTHETIC SIM ACTIVE (${dataSource || "synthetic_sim"}) — Simulated NYSE auction imbalance data for exploration/testing only. Do NOT treat as live market flow.`;
    } else if (count > 0) {
      banner.className = "imbal-banner-live";
      banner.textContent = `LIVE / INGESTED (${dataSource || "user_upload"}) — Showing ${count} verified NYSE auction imbalance snapshot(s). Zero fabrication enforced.`;
    } else {
      banner.className = "imbal-banner-live";
      banner.textContent =
        "LIVE / INGESTED (EMPTY) — Zero-fabrication mode active. Ingest a NYSE Pillar / NOI CSV via POST /api/nyse/imbalance/ingest or toggle SYNTHETIC SIM for exploration.";
    }
  }

  function renderPressureBarHtml(buyPct, sellPct) {
    const b = Math.max(0, Math.min(100, Number(buyPct ?? 50)));
    const s = Math.max(0, Math.min(100, Number(sellPct ?? 100 - b)));
    return `
      <div class="imbal-pressure-bar" title="Buy ${b.toFixed(1)}% / Sell ${s.toFixed(1)}%">
        <div class="imbal-pressure-buy" style="width:${b.toFixed(1)}%"></div>
        <div class="imbal-pressure-sell" style="width:${s.toFixed(1)}%"></div>
      </div>
    `;
  }

  function prefillImbalSimFromSnap(snap) {
    if (!snap) return;
    const refEl = $("imbal-sim-ref");
    const lowEl = $("imbal-sim-low");
    const highEl = $("imbal-sim-high");
    const baseSideEl = $("imbal-sim-base-side");
    const baseQtyEl = $("imbal-sim-base-qty");
    const dqSideEl = $("imbal-sim-dq-side");
    const dqLimitEl = $("imbal-sim-dq-limit");

    if (refEl && snap.reference_price) refEl.value = Number(snap.reference_price).toFixed(2);
    if (lowEl) lowEl.value = snap.lower_collar ? Number(snap.lower_collar).toFixed(2) : "";
    if (highEl) highEl.value = snap.upper_collar ? Number(snap.upper_collar).toFixed(2) : "";
    const side = snap.imbalance_side === "SELL" ? "SELL" : "BUY";
    if (baseSideEl) baseSideEl.value = side;
    if (baseQtyEl && Number(snap.total_imbalance_shares) > 0) {
      baseQtyEl.value = String(Math.round(Number(snap.total_imbalance_shares)));
    }
    if (dqSideEl) dqSideEl.value = side === "BUY" ? "SELL" : "BUY";
    if (dqLimitEl && snap.indicative_match_price) {
      dqLimitEl.value = Number(snap.indicative_match_price).toFixed(2);
    }
  }

  function renderImbalDashboard(payload) {
    const kpiStrip = $("imbal-kpi-strip");
    const lbBody = $("imbal-leaderboard-body");
    const countBadge = $("imbal-count-badge");
    const snaps = Array.isArray(payload.snapshots) ? payload.snapshots : [];
    const summary = payload.summary || {};

    if (payload.clock) renderImbalClock(payload.clock);
    updateImbalSourceBanner(Boolean(payload.is_synthetic), payload.data_source, snaps.length);
    showWarnings("imbal-warnings", payload.warnings || []);

    if (countBadge) countBadge.textContent = `${snaps.length} SYMBOL${snaps.length === 1 ? "" : "S"}`;

    const netNotional = Number(summary.net_imbalance_notional || 0);
    const netCls = netNotional > 0 ? "pos" : netNotional < 0 ? "neg" : "muted";
    const buyPct = Number(summary.buy_pressure_pct ?? 50);
    const sellPct = Number(summary.sell_pressure_pct ?? 50);
    const avgDisloc = Number(summary.avg_dislocation_bps || 0);
    const dislocCls = avgDisloc > 0 ? "pos" : avgDisloc < 0 ? "neg" : "muted";
    const collarRisk = Number(summary.collar_risk_count || 0);

    if (kpiStrip) {
      kpiStrip.innerHTML = `
        <div class="kpi-card">
          <div class="kpi-label">NET MARKET IMBALANCE ($)</div>
          <div class="kpi-value ${netCls}">${formatSignedMoney(netNotional)}</div>
          <div class="kpi-sub">BUY: ${Number(summary.buy_count || 0)} · SELL: ${Number(summary.sell_count || 0)} · BAL: ${Number(summary.balanced_count || 0)}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">TOTAL PAIRED NOTIONAL ($)</div>
          <div class="kpi-value amber">${formatMoney(summary.total_paired_notional || 0)}</div>
          <div class="kpi-sub">GROSS IMB: ${formatMoney(summary.gross_imbalance_notional || 0)}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">BUY VS. SELL PRESSURE</div>
          <div class="kpi-value" style="font-size:14px;display:flex;justify-content:space-between;margin-bottom:4px">
            <span class="pos">${buyPct.toFixed(1)}%</span>
            <span class="neg">${sellPct.toFixed(1)}%</span>
          </div>
          ${renderPressureBarHtml(buyPct, sellPct)}
        </div>
        <div class="kpi-card">
          <div class="kpi-label">AVG CLEARING DISLOCATION</div>
          <div class="kpi-value ${dislocCls}">${avgDisloc > 0 ? "+" : ""}${avgDisloc.toFixed(1)} bps</div>
          <div class="kpi-sub">${escapeHtml(payload.auction_type || state.imbalAuctionType)} AUCTION</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">COLLAR BREACH RISK</div>
          <div class="kpi-value ${collarRisk > 0 ? "neg" : "pos"}">${collarRisk}</div>
          <div class="kpi-sub">&ge; 85% collar utilization</div>
        </div>
      `;
    }

    if (!lbBody) return;
    if (!snaps.length) {
      lbBody.innerHTML = `
        <div class="placeholder-box" style="margin:12px">
          No live NYSE imbalance snapshots available for <strong>${escapeHtml(payload.auction_type || state.imbalAuctionType)}</strong>.<br />
          <span class="muted">Ingest a real NYSE Pillar / NOI feed via <code>POST /api/nyse/imbalance/ingest</code> or click <strong>LIVE / UPLOADED</strong> to toggle opt-in <strong>SYNTHETIC SIM</strong>.</span>
        </div>
      `;
      const detailSym = $("imbal-detail-sym");
      const detailBody = $("imbal-detail-body");
      if (detailSym) detailSym.textContent = "--";
      if (detailBody) {
        detailBody.innerHTML = `<div class="placeholder-box">No snapshot loaded to inspect.</div>`;
      }
      return;
    }

    const rowsHtml = snaps
      .map((s) => {
        const side = String(s.imbalance_side || "BALANCED").toUpperCase();
        const sideCls = side === "BUY" ? "imbal-buy" : side === "SELL" ? "imbal-sell" : "imbal-balanced";
        const disloc = Number(s.clearing_dislocation_bps || 0);
        const dislocRowCls = disloc > 0 ? "pos" : disloc < 0 ? "neg" : "muted";
        const selectedCls = s.symbol === state.imbalSelectedSymbol ? "imbal-row-selected" : "";
        const riskMark = s.collar_breach_risk ? ' <span class="neg" title="Collar breach risk">&bull;</span>' : "";
        return `
          <tr class="clickable-row ${selectedCls}" data-imbal-sym="${escapeHtml(s.symbol)}" title="Inspect ${escapeHtml(s.symbol)} auction history">
            <td class="amber"><strong>${escapeHtml(s.symbol)}</strong>${riskMark}</td>
            <td class="${sideCls}">${escapeHtml(side)}</td>
            <td class="num ${sideCls}">${formatVolume(s.signed_imbalance_shares ?? s.total_imbalance_shares)}</td>
            <td class="num ${sideCls}">${formatSignedMoney(s.imbalance_notional || 0)}</td>
            <td class="num">${formatVolume(s.paired_shares)}</td>
            <td class="num">${formatPrice(s.reference_price, s.symbol)}</td>
            <td class="num">${formatPrice(s.indicative_match_price, s.symbol)}</td>
            <td class="num ${dislocRowCls}">${disloc > 0 ? "+" : ""}${disloc.toFixed(1)}</td>
            <td>${renderPressureBarHtml(s.buy_pressure_pct, s.sell_pressure_pct)}</td>
          </tr>
        `;
      })
      .join("");

    lbBody.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>SYMBOL</th>
            <th>SIDE</th>
            <th class="num">IMB SHS</th>
            <th class="num">IMB $</th>
            <th class="num">PAIRED SHS</th>
            <th class="num">REF PX</th>
            <th class="num">CLEAR PX</th>
            <th class="num">DISLOC BPS</th>
            <th>BUY / SELL</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;

    lbBody.querySelectorAll("[data-imbal-sym]").forEach((row) => {
      row.addEventListener("click", async () => {
        const sym = row.getAttribute("data-imbal-sym");
        if (!sym) return;
        state.imbalSelectedSymbol = sym;
        lbBody.querySelectorAll("[data-imbal-sym]").forEach((r) => {
          r.classList.toggle("imbal-row-selected", r.getAttribute("data-imbal-sym") === sym);
        });
        const pickedSnap = snaps.find((item) => item.symbol === sym);
        if (pickedSnap) prefillImbalSimFromSnap(pickedSnap);
        await loadImbalHistory(sym, pickedSnap || null);
      });
    });
  }

  function renderImbalDetail(symbol, snap, historyPayload) {
    const symEl = $("imbal-detail-sym");
    const body = $("imbal-detail-body");
    if (symEl) symEl.textContent = symbol || "--";
    if (!body) return;

    const history = (historyPayload && Array.isArray(historyPayload.history)) ? historyPayload.history : [];
    const analytics = (historyPayload && historyPayload.analytics) || {};
    const activeSnap = snap || analytics.latest || (history.length ? history[history.length - 1] : null);

    if (!activeSnap && !history.length) {
      body.innerHTML = `<div class="placeholder-box">No detail or history available for ${escapeHtml(symbol || "--")}.</div>`;
      return;
    }

    const s = activeSnap || {};
    const side = String(s.imbalance_side || "BALANCED").toUpperCase();
    const sideCls = side === "BUY" ? "imbal-buy" : side === "SELL" ? "imbal-sell" : "imbal-balanced";
    const util = s.collar_utilization_pct;
    const utilText = util !== null && util !== undefined ? `${Number(util).toFixed(1)}%` : "N/A";
    const utilCls = s.collar_breach_risk ? "neg" : "amber";
    const flipTag = analytics.side_flipped
      ? `<span class="imbal-flip-tag">FLIPPED (${Number(analytics.flip_count || 1)}x)</span>`
      : `<span class="muted">NO FLIP</span>`;

    const summaryHtml = `
      <div class="imbal-mini-grid">
        <div><span class="muted">SIDE:</span> <span class="${sideCls}">${escapeHtml(side)}</span></div>
        <div><span class="muted">FREEZE:</span> <span class="${s.freeze_status === "FROZEN" ? "neg" : "pos"}">${escapeHtml(s.freeze_status || "OPEN")}</span></div>
        <div><span class="muted">PAIRED SHS:</span> <span>${formatVolume(s.paired_shares)}</span></div>
        <div><span class="muted">IMB SHS:</span> <span class="${sideCls}">${formatVolume(s.total_imbalance_shares)}</span></div>
        <div><span class="muted">MKT IMB SHS:</span> <span>${formatVolume(s.market_imbalance_shares)}</span></div>
        <div><span class="muted">IMB RATIO:</span> <span>${Number(s.imbalance_ratio_pct || 0).toFixed(1)}%</span></div>
        <div><span class="muted">REF PRICE:</span> <span>${formatPrice(s.reference_price, symbol)}</span></div>
        <div><span class="muted">CLEARING PX:</span> <span class="amber">${formatPrice(s.indicative_match_price, symbol)}</span></div>
        <div><span class="muted">LOWER COLLAR:</span> <span>${s.lower_collar ? formatPrice(s.lower_collar, symbol) : "--"}</span></div>
        <div><span class="muted">UPPER COLLAR:</span> <span>${s.upper_collar ? formatPrice(s.upper_collar, symbol) : "--"}</span></div>
        <div><span class="muted">COLLAR UTIL:</span> <span class="${utilCls}">${escapeHtml(utilText)}</span></div>
        <div><span class="muted">SIDE FLIPS:</span> ${flipTag}</div>
      </div>
      ${renderPressureBarHtml(s.buy_pressure_pct, s.sell_pressure_pct)}
    `;

    let prevSigned = null;
    let prevSide = null;
    const timelineRows = history
      .slice()
      .map((pt) => {
        const curSigned = Number(pt.signed_imbalance_shares || 0);
        const delta = prevSigned === null ? null : curSigned - prevSigned;
        const ptSide = String(pt.imbalance_side || "BALANCED").toUpperCase();
        const isFlip = prevSide !== null && ptSide !== "BALANCED" && ptSide !== prevSide;
        if (ptSide === "BUY" || ptSide === "SELL") prevSide = ptSide;
        prevSigned = curSigned;

        const sideClass = ptSide === "BUY" ? "imbal-buy" : ptSide === "SELL" ? "imbal-sell" : "imbal-balanced";
        const deltaCls = delta === null ? "muted" : delta > 0 ? "pos" : delta < 0 ? "neg" : "muted";
        const tsShort = pt.timestamp_et ? String(pt.timestamp_et).slice(11, 19) : String(pt.timestamp_utc || "").slice(11, 19);
        return `
          <tr>
            <td>${escapeHtml(tsShort || "--")}</td>
            <td class="${sideClass}">${escapeHtml(ptSide)}${isFlip ? ' <span class="imbal-flip-tag">FLIP</span>' : ""}</td>
            <td class="num ${sideClass}">${formatVolume(curSigned)}</td>
            <td class="num ${deltaCls}">${delta === null ? "--" : `${delta > 0 ? "+" : ""}${formatVolume(delta)}`}</td>
            <td class="num">${formatVolume(pt.paired_shares)}</td>
            <td class="num">${formatPrice(pt.indicative_match_price, symbol)}</td>
          </tr>
        `;
      })
      .reverse()
      .slice(0, 14)
      .join("");

    const timelineHtml = history.length
      ? `
        <div class="table-wrap" style="margin-top:10px;max-height:240px;overflow-y:auto">
          <table class="data-table">
            <thead>
              <tr>
                <th>ET TIME</th>
                <th>SIDE</th>
                <th class="num">IMB SHS</th>
                <th class="num">DELTA</th>
                <th class="num">PAIRED</th>
                <th class="num">CLEAR PX</th>
              </tr>
            </thead>
            <tbody>${timelineRows}</tbody>
          </table>
        </div>
      `
      : `<div class="muted mono" style="margin-top:10px">No intraday history ticks stored for ${escapeHtml(symbol)}.</div>`;

    body.innerHTML = summaryHtml + timelineHtml;
  }

  async function loadImbalHistory(symbol, snap = null) {
    if (!symbol) return;
    const body = $("imbal-detail-body");
    const symEl = $("imbal-detail-sym");
    if (symEl) symEl.textContent = symbol;
    if (body) body.innerHTML = `<div class="placeholder-box">Loading intraday timeline for ${escapeHtml(symbol)}...</div>`;
    try {
      const simFlag = isImbalSim() ? "true" : "false";
      const data = await apiGet(
        `/api/nyse/imbalance/history/${encodeURIComponent(symbol)}?auction_type=${encodeURIComponent(
          state.imbalAuctionType
        )}&sim=${simFlag}&limit=60`
      );
      state.imbalHistory = data;
      renderImbalDetail(symbol, snap, data);
    } catch (err) {
      if (body) body.innerHTML = `<div class="placeholder-box">Failed to load history: ${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadImbalClock() {
    try {
      const clk = await apiGet("/api/nyse/imbalance/clock");
      renderImbalClock(clk);
    } catch (_err) {
      // Keep previous clock display on transient error
    }
  }

  async function loadImbal() {
    syncImbalSimButton();
    const sel = $("imbal-auction-select");
    if (sel) sel.value = state.imbalAuctionType;

    const simFlag = isImbalSim() ? "true" : "false";
    setStatus(`LOADING NYSE IMBAL (${state.imbalAuctionType}${isImbalSim() ? " / SIM" : ""})...`);
    try {
      const [clockRes, snapRes] = await Promise.allSettled([
        apiGet("/api/nyse/imbalance/clock"),
        apiGet(
          `/api/nyse/imbalance/snapshot?auction_type=${encodeURIComponent(
            state.imbalAuctionType
          )}&sim=${simFlag}&limit=50`
        ),
      ]);

      if (clockRes.status === "fulfilled") {
        renderImbalClock(clockRes.value);
      }

      if (snapRes.status === "rejected") {
        showWarnings("imbal-warnings", [`Failed to load imbalance snapshot: ${snapRes.reason.message}`]);
        setStatus("ERR: NYSE IMBAL");
        return;
      }

      const payload = snapRes.value;
      state.imbalSnapshot = payload;
      const snaps = Array.isArray(payload.snapshots) ? payload.snapshots : [];

      if (snaps.length) {
        const hasSelected = state.imbalSelectedSymbol && snaps.some((s) => s.symbol === state.imbalSelectedSymbol);
        if (!hasSelected) {
          state.imbalSelectedSymbol = snaps[0].symbol;
        }
      } else {
        state.imbalSelectedSymbol = null;
      }

      renderImbalDashboard(payload);

      if (state.imbalSelectedSymbol) {
        const activeSnap = snaps.find((s) => s.symbol === state.imbalSelectedSymbol) || null;
        if (activeSnap) prefillImbalSimFromSnap(activeSnap);
        await loadImbalHistory(state.imbalSelectedSymbol, activeSnap);
      }
      setStatus(`NYSE IMBAL LOADED (${snaps.length} SYMS)`);
    } catch (err) {
      showWarnings("imbal-warnings", [`Error loading NYSE imbalance panel: ${err.message}`]);
      setStatus("ERR: NYSE IMBAL");
    }
  }

  async function submitImbalClearingSim(e) {
    if (e) e.preventDefault();
    const resEl = $("imbal-sim-result");
    const refPx = Number(($("imbal-sim-ref") && $("imbal-sim-ref").value) || 0);
    const lowRaw = $("imbal-sim-low") ? $("imbal-sim-low").value.trim() : "";
    const highRaw = $("imbal-sim-high") ? $("imbal-sim-high").value.trim() : "";
    const baseSide = ($("imbal-sim-base-side") && $("imbal-sim-base-side").value) || "BUY";
    const baseQty = Math.round(Number(($("imbal-sim-base-qty") && $("imbal-sim-base-qty").value) || 0));
    const dqSide = ($("imbal-sim-dq-side") && $("imbal-sim-dq-side").value) || "SELL";
    const dqQty = Math.round(Number(($("imbal-sim-dq-qty") && $("imbal-sim-dq-qty").value) || 0));
    const dqLimit = Number(($("imbal-sim-dq-limit") && $("imbal-sim-dq-limit").value) || 0);

    if (resEl) resEl.textContent = "Computing Rule 7.35P clearing price...";

    const payload = {
      reference_price: refPx,
      lower_collar: lowRaw ? Number(lowRaw) : null,
      upper_collar: highRaw ? Number(highRaw) : null,
      orders: [
        { side: baseSide, order_type: "MOC", quantity: baseQty },
        { side: dqSide, order_type: "DQUOTE", quantity: dqQty, limit_price: dqLimit },
      ],
    };

    try {
      const data = await apiPost("/api/nyse/imbalance/simulate-clearing", payload);
      const sideCls = data.imbalance_side === "BUY" ? "imbal-buy" : data.imbalance_side === "SELL" ? "imbal-sell" : "imbal-balanced";
      const disloc = Number(data.dislocation_bps || 0);
      const dislocCls = disloc > 0 ? "pos" : disloc < 0 ? "neg" : "muted";
      const clampBadge = data.collar_clamped
        ? `<span class="imbal-flip-tag">COLLAR CLAMPED</span>`
        : `<span class="pos">WITHIN COLLARS</span>`;
      if (resEl) {
        resEl.innerHTML = `
          <div class="imbal-mini-grid" style="margin-bottom:0">
            <div><span class="muted">CLEAR PX:</span> <strong class="amber">${formatPrice(data.clearing_price)}</strong></div>
            <div><span class="muted">DISLOC:</span> <span class="${dislocCls}">${disloc > 0 ? "+" : ""}${disloc.toFixed(1)} bps</span></div>
            <div><span class="muted">PAIRED:</span> <span>${formatVolume(data.paired_shares)}</span></div>
            <div><span class="muted">RESIDUAL:</span> <span class="${sideCls}">${escapeHtml(data.imbalance_side)} ${formatVolume(data.imbalance_shares)}</span></div>
            <div style="grid-column:1 / -1"><span class="muted">COLLAR STATUS:</span> ${clampBadge}</div>
          </div>
        `;
      }
      setStatus(`CLEARING SIM: ${formatPrice(data.clearing_price)} (${disloc.toFixed(1)} bps)`);
    } catch (err) {
      if (resEl) {
        resEl.innerHTML = `<span class="neg">Simulation error: ${escapeHtml(err.message)}</span>`;
      }
    }
  }

  // =========================================================================
  // INDIA KITE TUI WORKSPACES: DEPTH, OPTION CHAIN, WATCHLIST, DRY-RUN ORDER
  // =========================================================================
  function renderDepthLadderHtml(quote, compact = false) {
    const depth = (quote && quote.depth) || {};
    const buys = Array.isArray(depth.buy) ? depth.buy.slice(0, 5) : [];
    const sells = Array.isArray(depth.sell) ? depth.sell.slice(0, 5) : [];
    if (!buys.length && !sells.length) {
      return `
        <div class="placeholder-box" style="padding:14px;font-size:11px">
          5-level bid/ask depth requires an active <strong>Zerodha Kite</strong> session.<br />
          <span class="muted">Run <code>kite auth login</code> in your terminal; OHLC &amp; bars remain active 24/7 via yfinance fallback.</span>
        </div>
      `;
    }

    let maxQty = 1;
    for (const r of [...buys, ...sells]) {
      const q = Number(r && r.quantity ? r.quantity : 0);
      if (q > maxQty) maxQty = q;
    }

    const rowsHtml = [];
    for (let i = 0; i < 5; i += 1) {
      const b = buys[i] || {};
      const s = sells[i] || {};
      const bQty = Number(b.quantity || 0);
      const sQty = Number(s.quantity || 0);
      const bPct = Math.round((bQty / maxQty) * 100);
      const sPct = Math.round((sQty / maxQty) * 100);
      rowsHtml.push(`
        <tr>
          ${compact ? "" : `<td class="num muted">${escapeHtml(b.orders ?? "--")}</td>`}
          <td class="num">
            <span class="depth-fill-bid" style="width:${bPct}%"></span>
            ${bQty > 0 ? formatIndianQty(bQty) : "--"}
          </td>
          <td class="num pos">${b.price ? formatInrPrice(b.price) : "--"}</td>
          <td class="num neg">${s.price ? formatInrPrice(s.price) : "--"}</td>
          <td class="num">
            ${sQty > 0 ? formatIndianQty(sQty) : "--"}
            <span class="depth-fill-ask" style="width:${sPct}%"></span>
          </td>
          ${compact ? "" : `<td class="num muted">${escapeHtml(s.orders ?? "--")}</td>`}
        </tr>
      `);
    }

    const buyTotal = buys.reduce((acc, r) => acc + Number(r.quantity || 0), 0);
    const sellTotal = sells.reduce((acc, r) => acc + Number(r.quantity || 0), 0);

    return `
      <table class="depth-ladder">
        <thead>
          <tr>
            ${compact ? "" : `<th class="num">ORD</th>`}
            <th class="num">BID QTY</th>
            <th class="num">BID</th>
            <th class="num">ASK</th>
            <th class="num">ASK QTY</th>
            ${compact ? "" : `<th class="num">ORD</th>`}
          </tr>
        </thead>
        <tbody>
          ${rowsHtml.join("")}
          <tr>
            ${compact ? "" : "<td></td>"}
            <td class="num pos"><strong>${formatIndianQty(buyTotal)}</strong></td>
            <td class="num muted">TOTAL</td>
            <td class="num muted">TOTAL</td>
            <td class="num neg"><strong>${formatIndianQty(sellTotal)}</strong></td>
            ${compact ? "" : "<td></td>"}
          </tr>
        </tbody>
      </table>
    `;
  }

  function renderGpIndiaDrawer(sym, quote) {
    const qBox = $("gp-india-quote-box");
    const dBox = $("gp-india-depth-box");
    if (!qBox || !dBox) return;

    if (!quote) {
      qBox.innerHTML = `<div class="muted mono">Quote unavailable for ${escapeHtml(sym)}.</div>`;
      dBox.innerHTML = renderDepthLadderHtml(null, true);
      return;
    }

    const chgCls = quote.change > 0 ? "pos" : quote.change < 0 ? "neg" : "muted";
    qBox.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px">
        <strong class="amber">${escapeHtml(quote.kite_symbol || sym)}</strong>
        <span class="status-chip">${escapeHtml(quote.source || "--")}</span>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px">
        <span style="font-size:16px;font-weight:800">${formatInrPrice(quote.last_price)}</span>
        <span class="${chgCls}">${quote.change >= 0 ? "+" : ""}${formatPrice(quote.change, sym)} (${formatPct(quote.change_pct, true)})</span>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:3px 10px;font-size:10.5px;color:#94a3b8">
        <div>O: <span class="mono">${formatInrPrice(quote.open)}</span></div>
        <div>H: <span class="pos">${formatInrPrice(quote.high)}</span></div>
        <div>L: <span class="neg">${formatInrPrice(quote.low)}</span></div>
        <div>PC: <span class="mono">${formatInrPrice(quote.prev_close)}</span></div>
        <div>VOL: <span class="amber">${formatIndianQty(quote.volume)}</span></div>
        <div>CCY: <span class="mono">${escapeHtml(quote.currency || "INR")}</span></div>
      </div>
    `;
    dBox.innerHTML = renderDepthLadderHtml(quote, true);
  }

  function buildRangeBarHtml(label, low, value, high) {
    const l = Number(low);
    const h = Number(high);
    const v = Number(value);
    if (!Number.isFinite(l) || !Number.isFinite(h) || h <= l) return "";
    const pct = Math.max(0, Math.min(100, ((v - l) / (h - l)) * 100));
    return `
      <div class="range-bar-row">
        <span class="muted">${escapeHtml(label)}</span>
        <span>${formatInrPrice(l)}</span>
        <div class="range-track"><div class="range-dot" style="left:${pct}%"></div></div>
        <span class="align-right">${formatInrPrice(h)}</span>
      </div>
    `;
  }

  async function loadIndiaDepth() {
    const sym = isIndiaSymbol(state.activeSymbol) ? state.activeSymbol : state.lastIndiaSymbol || "NSE:RELIANCE";
    const label = $("depth-symbol-label");
    if (label) label.textContent = sym;
    const content = $("depth-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Loading 5-level depth &amp; quote for ${escapeHtml(sym)}...</div>`;

    try {
      const q = await apiGet(`/api/india/quote/${encodeSymbolPath(sym)}`);
      state.indiaQuotes.set(sym, q);
      if (q.kite_symbol) state.indiaQuotes.set(q.kite_symbol, q);
      if (q.last_price > 0) updateQuote(sym, q.last_price, q.prev_close || q.open);

      const chip = $("depth-source-chip");
      if (chip) {
        chip.textContent = q.source === "kite" ? "KITE LIVE" : "24/7 YFINANCE FALLBACK";
        chip.className = `status-chip ${q.source === "kite" ? "ok" : "warn"}`;
      }
      showWarnings("depth-warnings", q.source === "kite" ? [] : ["Kite session inactive — 5-level depth ladder populates once logged in via `kite auth login`. OHLC & LTP are live via 24/7 fallback."]);

      const chgCls = q.change > 0 ? "pos" : q.change < 0 ? "neg" : "muted";
      const lc = q.lower_circuit_limit;
      const uc = q.upper_circuit_limit;
      const rangeHtml = [
        buildRangeBarHtml("DAY", q.low, q.last_price, q.high),
        lc && uc ? buildRangeBarHtml("LC/UC", lc, q.last_price, uc) : "",
      ].join("");

      if (content) {
        content.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi-card">
              <div class="kpi-label">LAST TRADED PRICE</div>
              <div class="kpi-value amber">${formatInrPrice(q.last_price)}</div>
              <div class="kpi-sub ${chgCls}">${q.change >= 0 ? "+" : ""}${formatPrice(q.change, sym)} (${formatPct(q.change_pct, true)})</div>
            </div>
            <div class="kpi-card"><div class="kpi-label">OPEN / PREV CLOSE</div><div class="kpi-value">${formatInrPrice(q.open)}</div><div class="kpi-sub">PC: ${formatInrPrice(q.prev_close)}</div></div>
            <div class="kpi-card"><div class="kpi-label">DAY HIGH / LOW</div><div class="kpi-value pos">${formatInrPrice(q.high)}</div><div class="kpi-sub neg">LOW: ${formatInrPrice(q.low)}</div></div>
            <div class="kpi-card"><div class="kpi-label">VOLUME</div><div class="kpi-value">${formatIndianQty(q.volume)}</div><div class="kpi-sub">${escapeHtml(q.yf_symbol || "--")}</div></div>
          </div>
          <div class="depth-full-grid">
            <div class="card">
              <div class="card-header"><span>5-LEVEL BID / ASK MARKET DEPTH</span><span>${escapeHtml(q.kite_symbol || sym)}</span></div>
              <div class="card-body">${renderDepthLadderHtml(q, false)}</div>
            </div>
            <div class="card">
              <div class="card-header"><span>INTRADAY RANGE &amp; CIRCUIT BANDS</span><span>INR</span></div>
              <div class="card-body">
                ${rangeHtml || '<div class="muted mono">Range bands unavailable for current snapshot.</div>'}
                <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
                  <button class="action-btn-sm" id="depth-to-chart-btn" type="button">[1] OPEN TRADING CHART</button>
                  <button class="action-btn-sm" id="depth-to-chain-btn" type="button">[3] OPTION CHAIN</button>
                </div>
              </div>
            </div>
          </div>
        `;
        const cBtn = $("depth-to-chart-btn");
        if (cBtn) cBtn.addEventListener("click", () => navigateTo("GP"));
        const ocBtn = $("depth-to-chain-btn");
        if (ocBtn) ocBtn.addEventListener("click", () => navigateTo("IN_CHAIN"));
      }
      setStatus(`${sym} DEPTH LOADED`);
    } catch (err) {
      showWarnings("depth-warnings", [`Failed to load depth for ${sym}: ${err.message}`]);
      if (content) content.innerHTML = `<div class="placeholder-box">Unable to fetch quote/depth for ${escapeHtml(sym)}.</div>`;
    }
  }

  async function loadOptionChain() {
    const content = $("oc-content");
    if (content) {
      content.innerHTML = `<div class="placeholder-box">Loading NFO/BFO Option Chain for ${escapeHtml(state.ocUnderlying)}...</div>`;
    }

    document.querySelectorAll(".oc-under-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-underlying") === state.ocUnderlying);
    });

    try {
      const data = await apiGet(
        `/api/india/option-chain/${encodeURIComponent(state.ocUnderlying)}?strikes=${state.ocStrikes}`
      );
      state.ocData = data;
      if (!data.ok && data.needs_login) {
        showWarnings("oc-warnings", [data.hint || "Run `kite auth login` in your terminal for live NFO/BFO option chains."]);
        if (content) {
          content.innerHTML = `
            <div class="placeholder-box">
              <strong>Live Zerodha Kite Session Required for NFO / BFO Option Chains</strong><br /><br />
              ${escapeHtml(data.hint || "Run `kite auth login` in your terminal, then click REFRESH.")}<br /><br />
              <span class="muted">Spot equity/index charts, 24/7 watchlists, instrument search, and dry-run charge estimation work without login.</span>
            </div>
          `;
        }
        return;
      }

      if (!data.ok) {
        showWarnings("oc-warnings", [data.error || "Option chain unavailable."]);
        if (content) content.innerHTML = `<div class="placeholder-box">${escapeHtml(data.error || "No option chain data.")}</div>`;
        return;
      }

      showWarnings("oc-warnings", []);
      const rows = Array.isArray(data.strikes) ? data.strikes : Array.isArray(data.chain) ? data.chain : Array.isArray(data.rows) ? data.rows : [];
      const spot = data.spot_price ?? data.spot ?? data.underlying_value;
      const pcr = data.pcr ?? data.put_call_ratio;
      const totalCallOi = rows.reduce((acc, r) => acc + Number((r.ce && r.ce.oi) ?? r.call_oi ?? 0), 0);
      const totalPutOi = rows.reduce((acc, r) => acc + Number((r.pe && r.pe.oi) ?? r.put_oi ?? 0), 0);
      const computedPcr = pcr !== undefined && pcr !== null ? Number(pcr) : totalCallOi > 0 ? totalPutOi / totalCallOi : null;
      const atmStrike = data.atm_strike;

      const bodyRows = rows.length
        ? rows
            .map((r) => {
              const strike = r.strike ?? r.strike_price;
              const ce = r.ce || {};
              const pe = r.pe || {};
              const ceSym = ce.tradingsymbol || `${state.ocUnderlying}${strike}CE`;
              const peSym = pe.tradingsymbol || `${state.ocUnderlying}${strike}PE`;
              const isAtm = atmStrike !== undefined && Number(strike) === Number(atmStrike);
              const ceOi = ce.oi ?? r.call_oi ?? 0;
              const peOi = pe.oi ?? r.put_oi ?? 0;
              const ceLtp = ce.last_price ?? ce.ltp ?? r.call_ltp;
              const peLtp = pe.last_price ?? pe.ltp ?? r.put_ltp;
              const ceChg = ce.change_pct ?? ce.chg_pct;
              const peChg = pe.change_pct ?? pe.chg_pct;
              return `
                <tr class="${isAtm ? "oc-atm-row" : ""}">
                  <td class="num">${formatIndianQty(ceOi)}</td>
                  <td class="num pos oc-leg-btn" data-oc-leg="${escapeHtml(ceSym)}" data-oc-ltp="${escapeHtml(ceLtp ?? "")}" title="Preview BUY/SELL ${escapeHtml(ceSym)}">${ceLtp !== undefined && ceLtp !== null ? formatInrPrice(ceLtp) : "--"}</td>
                  <td class="num ${Number(ceChg) >= 0 ? "pos" : "neg"}">${ceChg !== undefined && ceChg !== null ? formatPct(ceChg, true) : "--"}</td>
                  <td class="oc-strike-cell">${formatIndianQty(strike)}${isAtm ? " ATM" : ""}</td>
                  <td class="num ${Number(peChg) >= 0 ? "pos" : "neg"}">${peChg !== undefined && peChg !== null ? formatPct(peChg, true) : "--"}</td>
                  <td class="num neg oc-leg-btn" data-oc-leg="${escapeHtml(peSym)}" data-oc-ltp="${escapeHtml(peLtp ?? "")}" title="Preview BUY/SELL ${escapeHtml(peSym)}">${peLtp !== undefined && peLtp !== null ? formatInrPrice(peLtp) : "--"}</td>
                  <td class="num">${formatIndianQty(peOi)}</td>
                </tr>
              `;
            })
            .join("")
        : `<tr><td colspan="7" class="muted" style="text-align:center;padding:14px">No strike rows returned.</td></tr>`;

      if (content) {
        content.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi-card"><div class="kpi-label">UNDERLYING SPOT</div><div class="kpi-value amber">${spot ? formatInrPrice(spot) : "--"}</div><div class="kpi-sub">${escapeHtml(data.underlying || state.ocUnderlying)}</div></div>
            <div class="kpi-card"><div class="kpi-label">EXPIRY</div><div class="kpi-value">${escapeHtml(data.expiry || "--")}</div><div class="kpi-sub">${rows.length} STRIKES</div></div>
            <div class="kpi-card"><div class="kpi-label">PUT-CALL RATIO (PCR)</div><div class="kpi-value ${computedPcr && computedPcr >= 1 ? "pos" : "amber"}">${computedPcr !== null ? computedPcr.toFixed(2) : "--"}</div><div class="kpi-sub">WINDOW OI RATIO</div></div>
            <div class="kpi-card"><div class="kpi-label">TOTAL CALL / PUT OI</div><div class="kpi-value">${formatCompactNumber(totalCallOi)} / ${formatCompactNumber(totalPutOi)}</div><div class="kpi-sub">CLICK LTP TO DRY-RUN LEG</div></div>
          </div>
          <div class="card">
            <div class="card-header"><span>${escapeHtml(state.ocUnderlying)} OPTION CHAIN LADDER</span><span>EXP: ${escapeHtml(data.expiry || "--")}</span></div>
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th class="num">${state.ocOiLots ? "CALL OI LOTS" : "CALL OI"}</th>
                    <th class="num">CALL LTP</th>
                    <th class="num">CHG %</th>
                    <th style="text-align:center">STRIKE</th>
                    <th class="num">CHG %</th>
                    <th class="num">PUT LTP</th>
                    <th class="num">${state.ocOiLots ? "PUT OI LOTS" : "PUT OI"}</th>
                  </tr>
                </thead>
                <tbody>${bodyRows}</tbody>
              </table>
            </div>
          </div>
        `;

        content.querySelectorAll("[data-oc-leg]").forEach((cell) => {
          cell.addEventListener("click", () => {
            const legSym = cell.getAttribute("data-oc-leg");
            const legLtp = cell.getAttribute("data-oc-ltp");
            const exch = state.ocUnderlying === "SENSEX" || state.ocUnderlying === "BANKEX" ? "BFO" : "NFO";
            openDryRunOrder(`${exch}:${legSym}`, "BUY", {
              price: legLtp ? Number(legLtp) : undefined,
              product: "NRML",
            });
          });
        });
      }
      setStatus(`${state.ocUnderlying} OPTION CHAIN LOADED`);
    } catch (err) {
      showWarnings("oc-warnings", [`Option chain error: ${err.message}`]);
    }
  }

  async function refreshIndiaWatchlistQuotes() {
    const syms = state.indiaWatchlist.slice(0, 12);
    await Promise.all(
      syms.map(async (sym) => {
        try {
          const q = await apiGet(`/api/india/quote/${encodeSymbolPath(sym)}`);
          if (q && q.last_price > 0) {
            state.indiaQuotes.set(sym, q);
            if (q.kite_symbol) state.indiaQuotes.set(q.kite_symbol, q);
            updateQuote(sym, q.last_price, q.prev_close || q.open);
          }
        } catch (_err) {
          // ignore individual failure
        }
      })
    );
    renderWatchlist();
  }

  async function loadIndiaWatchlist() {
    const content = $("inwatch-content");
    if (content) content.innerHTML = `<div class="placeholder-box">Refreshing Indian Market Watchlist...</div>`;

    await refreshIndiaWatchlistQuotes();
    const chip = $("inwatch-mode-chip");
    if (chip) {
      const live = Boolean(state.indiaStatus && state.indiaStatus.session_active);
      chip.textContent = live ? "KITE LIVE" : "24/7 YFINANCE FALLBACK";
      chip.className = `status-chip ${live ? "ok" : "warn"}`;
    }
    renderIndiaWatchlistTable();
  }

  function renderIndiaWatchlistTable(searchResults = null, searchQuery = "") {
    const content = $("inwatch-content");
    if (!content) return;

    const watchRows = state.indiaWatchlist
      .map((sym) => {
        const q = state.indiaQuotes.get(sym) || {};
        const chg = q.change_pct;
        const chgCls = chg > 0 ? "pos" : chg < 0 ? "neg" : "muted";
        return `
          <tr>
            <td class="amber"><strong>${escapeHtml(sym)}</strong></td>
            <td class="num">${q.last_price ? formatInrPrice(q.last_price) : "--"}</td>
            <td class="num ${chgCls}">${q.change !== undefined ? `${q.change >= 0 ? "+" : ""}${formatPrice(q.change, sym)}` : "--"}</td>
            <td class="num ${chgCls}">${chg !== undefined ? formatPct(chg, true) : "--"}</td>
            <td class="num">${q.high ? formatInrPrice(q.high) : "--"}</td>
            <td class="num">${q.low ? formatInrPrice(q.low) : "--"}</td>
            <td class="num">${q.volume ? formatIndianQty(q.volume) : "--"}</td>
            <td class="muted">${escapeHtml(q.source || "--")}</td>
            <td>
              <button class="action-btn-sm" data-in-act="chart" data-sym="${escapeHtml(sym)}" type="button">CHART</button>
              <button class="action-btn-sm" data-in-act="depth" data-sym="${escapeHtml(sym)}" type="button">DEPTH</button>
              <button class="btn-buy-sm" data-in-act="buy" data-sym="${escapeHtml(sym)}" type="button">B</button>
              <button class="btn-sell-sm" data-in-act="sell" data-sym="${escapeHtml(sym)}" type="button">S</button>
            </td>
          </tr>
        `;
      })
      .join("");

    let searchCardHtml = "";
    if (Array.isArray(searchResults)) {
      const sRows = searchResults.length
        ? searchResults
            .map((item) => {
              const exch = item.exchange || "NSE";
              const tsym = item.tradingsymbol || item.symbol || "";
              const fullSym = tsym.includes(":") ? tsym : `${exch}:${tsym}`;
              return `
                <tr>
                  <td class="amber"><strong>${escapeHtml(fullSym)}</strong></td>
                  <td>${escapeHtml(item.name || "--")}</td>
                  <td>${escapeHtml(item.instrument_type || item.segment || "--")}</td>
                  <td class="num">${escapeHtml(String(item.lot_size ?? 1))}</td>
                  <td class="num">${escapeHtml(String(item.tick_size ?? 0.05))}</td>
                  <td>
                    <button class="action-btn-sm" data-in-act="chart" data-sym="${escapeHtml(fullSym)}" type="button">ADD &amp; CHART</button>
                    <button class="btn-buy-sm" data-in-act="buy" data-sym="${escapeHtml(fullSym)}" type="button">DRY-RUN B</button>
                  </td>
                </tr>
              `;
            })
            .join("")
        : `<tr><td colspan="6" class="muted" style="text-align:center;padding:12px">No instruments matched "${escapeHtml(searchQuery)}".</td></tr>`;

      searchCardHtml = `
        <div class="card">
          <div class="card-header"><span>INSTRUMENT SEARCH RESULTS: "${escapeHtml(searchQuery)}"</span><span>${searchResults.length} MATCHES</span></div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>SYMBOL</th><th>NAME</th><th>TYPE</th><th class="num">LOT</th><th class="num">TICK</th><th>ACTIONS</th></tr></thead>
              <tbody>${sRows}</tbody>
            </table>
          </div>
        </div>
      `;
    }

    content.innerHTML = `
      ${searchCardHtml}
      <div class="card">
        <div class="card-header"><span>INDIA DEFAULT &amp; ACTIVE WATCHLIST (INR)</span><span>${state.indiaWatchlist.length} SYMBOLS</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>SYMBOL</th><th class="num">LTP</th><th class="num">CHG</th><th class="num">CHG %</th>
                <th class="num">HIGH</th><th class="num">LOW</th><th class="num">VOLUME</th><th>SOURCE</th><th>ACTIONS</th>
              </tr>
            </thead>
            <tbody>${watchRows}</tbody>
          </table>
        </div>
      </div>
    `;

    content.querySelectorAll("[data-in-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.getAttribute("data-in-act");
        const sym = btn.getAttribute("data-sym");
        if (!sym) return;
        state.activeSymbol = sym;
        state.lastIndiaSymbol = sym;
        if (state.region !== "IN") setRegion("IN", { keepSymbol: true });
        ensureSymbolInWatchlist(sym);
        if (act === "chart") navigateTo("GP");
        else if (act === "depth") navigateTo("IN_DEPTH");
        else if (act === "buy") openDryRunOrder(sym, "BUY");
        else if (act === "sell") openDryRunOrder(sym, "SELL");
      });
    });
  }

  async function searchIndiaInstruments() {
    const input = $("inwatch-search-input");
    const exchEl = $("inwatch-exch-select");
    const q = input ? input.value.trim() : "";
    const exchange = exchEl ? exchEl.value : "NSE";
    try {
      const data = await apiGet(
        `/api/india/search?q=${encodeURIComponent(q)}&exchange=${encodeURIComponent(exchange)}`
      );
      renderIndiaWatchlistTable(data.results || [], q || "*");
      setStatus(`INDIA SEARCH: ${(data.results || []).length} MATCHES`);
    } catch (err) {
      showWarnings("inwatch-warnings", [`Search failed: ${err.message}`]);
    }
  }

  function openDryRunOrder(symbol, side = "BUY", opts = {}) {
    const cleanSym = String(symbol || state.activeSymbol || "NSE:RELIANCE").trim().toUpperCase();
    let exchange = "NSE";
    let tsym = cleanSym;
    if (cleanSym.includes(":")) {
      const parts = cleanSym.split(":", 2);
      exchange = parts[0] || "NSE";
      tsym = parts[1] || "RELIANCE";
    } else if (cleanSym.endsWith(".BO")) {
      exchange = "BSE";
      tsym = cleanSym.slice(0, -3);
    } else if (cleanSym.endsWith(".NS")) {
      exchange = "NSE";
      tsym = cleanSym.slice(0, -3);
    }

    state.activeSymbol = `${exchange}:${tsym}`;
    state.lastIndiaSymbol = state.activeSymbol;
    if (state.region !== "IN") setRegion("IN", { keepSymbol: true });
    state.orderSide = String(side || "BUY").toUpperCase() === "SELL" ? "SELL" : "BUY";

    const exchInput = $("ord-exchange");
    const symInput = $("ord-symbol");
    const priceInput = $("ord-price");
    const prodInput = $("ord-product");
    const lbl = $("order-symbol-label");

    if (exchInput) exchInput.value = exchange;
    if (symInput) symInput.value = tsym;
    if (lbl) lbl.textContent = `${exchange}:${tsym}`;
    if (prodInput && opts.product) prodInput.value = opts.product;

    const q = state.indiaQuotes.get(`${exchange}:${tsym}`) || state.indiaQuotes.get(cleanSym);
    const seedPrice = opts.price ?? (q && q.last_price ? q.last_price : null);
    if (priceInput && seedPrice) priceInput.value = Number(seedPrice).toFixed(2);

    syncOrderSideButtons();
    navigateTo("IN_ORDER");
  }

  function syncOrderSideButtons() {
    document.querySelectorAll("[data-ord-side]").forEach((btn) => {
      const s = btn.getAttribute("data-ord-side");
      btn.classList.remove("active-buy", "active-sell");
      if (s === state.orderSide) {
        btn.classList.add(s === "BUY" ? "active-buy" : "active-sell");
      }
    });
  }

  async function submitIndiaOrderPreview(e) {
    if (e) e.preventDefault();
    const exchange = ($("ord-exchange") && $("ord-exchange").value) || "NSE";
    const tradingsymbol = (($("ord-symbol") && $("ord-symbol").value) || "").trim().toUpperCase();
    const order_type = ($("ord-type") && $("ord-type").value) || "LIMIT";
    const quantity = Number(($("ord-qty") && $("ord-qty").value) || 1);
    const priceRaw = $("ord-price") ? $("ord-price").value.trim() : "";
    const triggerRaw = $("ord-trigger") ? $("ord-trigger").value.trim() : "";
    const product = ($("ord-product") && $("ord-product").value) || "CNC";
    const validity = ($("ord-validity") && $("ord-validity").value) || "DAY";
    const variety = ($("ord-variety") && $("ord-variety").value) || "regular";

    const reviewBody = $("india-order-review-body");
    if (reviewBody) reviewBody.innerHTML = `<div class="placeholder-box">Computing dry-run preview &amp; Indian statutory charges...</div>`;

    try {
      const resp = await apiPost("/api/india/order-preview", {
        exchange,
        tradingsymbol,
        transaction_type: state.orderSide,
        order_type,
        quantity,
        price: priceRaw ? Number(priceRaw) : null,
        trigger_price: triggerRaw ? Number(triggerRaw) : null,
        product,
        validity,
        variety,
      });

      showWarnings("order-warnings", resp.warnings || []);
      const chg = resp.charges || {};
      const mgn = resp.margin || {};
      const sideCls = resp.transaction_type === "SELL" ? "neg" : "pos";

      if (reviewBody) {
        reviewBody.innerHTML = `
          <div class="kpi-grid" style="margin-bottom:10px">
            <div class="kpi-card">
              <div class="kpi-label">EST. ORDER VALUE</div>
              <div class="kpi-value amber">${formatInrPrice(resp.estimated_value_inr)}</div>
              <div class="kpi-sub ${sideCls}">${escapeHtml(resp.transaction_type)} ${formatIndianQty(resp.quantity)} ${escapeHtml(resp.symbol)}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">EST. MARGIN REQUIRED</div>
              <div class="kpi-value">${mgn.total !== undefined ? formatInrPrice(mgn.total) : formatInrPrice(resp.estimated_value_inr)}</div>
              <div class="kpi-sub">${escapeHtml(resp.mode || "dry_run")}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">TOTAL STATUTORY CHARGES</div>
              <div class="kpi-value">${chg.total !== undefined ? formatInrPrice(chg.total) : "--"}</div>
              <div class="kpi-sub">SUBMITTED: ${resp.submitted ? "YES" : "NO (DRY-RUN)"}</div>
            </div>
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>CHARGE / PARAMETER</th><th class="num">AMOUNT / VALUE</th></tr></thead>
              <tbody>
                <tr><td>Order Type / Product / Validity</td><td class="num">${escapeHtml(resp.order_type)} / ${escapeHtml(resp.product)} / ${escapeHtml(resp.validity)}</td></tr>
                <tr><td>Brokerage</td><td class="num">${chg.brokerage !== undefined ? formatInrPrice(chg.brokerage) : "--"}</td></tr>
                <tr><td>STT / CTT</td><td class="num">${chg.stt !== undefined ? formatInrPrice(chg.stt) : "--"}</td></tr>
                <tr><td>Exchange Transaction Charge</td><td class="num">${chg.exchange_txn !== undefined ? formatInrPrice(chg.exchange_txn) : "--"}</td></tr>
                <tr><td>SEBI Turnover Fee</td><td class="num">${chg.sebi !== undefined ? formatInrPrice(chg.sebi) : "--"}</td></tr>
                <tr><td>Stamp Duty</td><td class="num">${chg.stamp_duty !== undefined ? formatInrPrice(chg.stamp_duty) : "--"}</td></tr>
                <tr><td>GST (18%)</td><td class="num">${chg.gst !== undefined ? formatInrPrice(chg.gst) : "--"}</td></tr>
              </tbody>
            </table>
          </div>
        `;
      }
      setStatus(`DRY-RUN PREVIEW READY: ${resp.symbol}`);
    } catch (err) {
      showWarnings("order-warnings", [`Order preview failed: ${err.message}`]);
      if (reviewBody) reviewBody.innerHTML = `<div class="placeholder-box">Dry-run preview error: ${escapeHtml(err.message)}</div>`;
    }
  }

  // =========================================================================
  // VIEW 9: RELATED COMPANIES NETWORK (VIS.JS)
  // =========================================================================
  function syncNetControls() {
    const depthSel = $("net-depth-select");
    if (depthSel) depthSel.value = String(state.netDepth);
    const maxSel = $("net-max-peers-select");
    if (maxSel) maxSel.value = String(state.netMaxPeers);
    const layoutSel = $("net-layout-select");
    if (layoutSel) layoutSel.value = state.netLayout;
    const enrichBtn = $("net-enrich-btn");
    if (enrichBtn) {
      enrichBtn.classList.toggle("active", state.netEnrich);
      enrichBtn.textContent = state.netEnrich ? "ENRICH: ON" : "ENRICH: OFF";
    }
    const physBtn = $("net-physics-btn");
    if (physBtn) {
      physBtn.classList.toggle("active", state.netPhysics);
      physBtn.textContent = state.netPhysics ? "PHYSICS: ON" : "PHYSICS: OFF";
    }
  }

  function buildVisOptions(layoutMode, physicsEnabled) {
    const base = {
      autoResize: true,
      interaction: {
        hover: true,
        tooltipDelay: 120,
        navigationButtons: false,
        keyboard: false,
        zoomView: true,
        dragView: true,
      },
      nodes: {
        shape: "dot",
        borderWidth: 2,
        borderWidthSelected: 3,
        scaling: {
          min: 14,
          max: 42,
          label: { enabled: true, min: 11, max: 18 },
        },
        font: {
          color: "#e2e8f0",
          face: "Inter, system-ui, sans-serif",
        },
      },
      edges: {
        smooth: {
          enabled: true,
          type: layoutMode === "hierarchical" ? "cubicBezier" : "dynamic",
          roundness: 0.25,
        },
        arrows: {
          to: { enabled: true, scaleFactor: 0.65 },
        },
      },
    };

    if (layoutMode === "hierarchical") {
      return {
        ...base,
        layout: {
          hierarchical: {
            enabled: true,
            direction: "UD",
            sortMethod: "directed",
            levelSeparation: 115,
            nodeSpacing: 130,
            treeSpacing: 170,
          },
        },
        physics: {
          enabled: Boolean(physicsEnabled),
          hierarchicalRepulsion: {
            nodeDistance: 135,
            springLength: 110,
            damping: 0.2,
          },
        },
      };
    }

    if (layoutMode === "barnesHut") {
      return {
        ...base,
        layout: { hierarchical: { enabled: false } },
        physics: {
          enabled: Boolean(physicsEnabled),
          solver: "barnesHut",
          barnesHut: {
            gravitationalConstant: -4200,
            centralGravity: 0.25,
            springLength: 140,
            springConstant: 0.04,
            damping: 0.12,
            avoidOverlap: 0.35,
          },
          stabilization: { iterations: 150, fit: true },
        },
      };
    }

    return {
      ...base,
      layout: { hierarchical: { enabled: false } },
      physics: {
        enabled: Boolean(physicsEnabled),
        solver: "forceAtlas2Based",
        forceAtlas2Based: {
          gravitationalConstant: -65,
          centralGravity: 0.012,
          springLength: 135,
          springConstant: 0.06,
          damping: 0.4,
          avoidOverlap: 0.55,
        },
        stabilization: { iterations: 150, fit: true },
      },
    };
  }

  function renderNetBanner(data) {
    const banner = $("net-status-banner");
    if (!banner) return;
    const src = String((data && data.source) || "none").toUpperCase();
    const warnings = (data && Array.isArray(data.warnings)) ? data.warnings.filter(Boolean) : [];
    banner.className = "net-status-banner";
    if (src === "MASSIVE") banner.classList.add("net-source-massive");
    else if (src === "FINNHUB") banner.classList.add("net-source-finnhub");
    else banner.classList.add("net-source-none");

    const warnHtml = warnings.length
      ? ` &middot; <span class="net-banner-warn">${warnings.map((w) => escapeHtml(w)).join(" | ")}</span>`
      : "";
    const tsShort = data && data.timestamp_utc ? String(data.timestamp_utc).slice(11, 19) + " UTC" : "--";
    banner.innerHTML = `<strong>SOURCE: ${escapeHtml(src)}</strong> &middot; ROOT: <strong>${escapeHtml((data && data.root_ticker) || "--")}</strong> &middot; DEPTH: ${escapeHtml(String((data && data.depth) || state.netDepth))} &middot; UPDATED: ${escapeHtml(tsShort)}${warnHtml}`;
  }

  function renderNetKpis(data) {
    const strip = $("net-kpi-strip");
    if (!strip) return;
    const m = (data && data.metrics) || {};
    const hubs = Array.isArray(m.top_hubs) ? m.top_hubs : [];
    const topHub = hubs.length ? hubs[0] : null;
    const densityPct = m.density !== undefined && m.density !== null ? Number(m.density).toFixed(3) : "0.000";

    strip.innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">NODES</div>
        <div class="kpi-value amber tabular-nums">${escapeHtml(String(m.node_count ?? 0))}</div>
        <div class="kpi-sub">${escapeHtml(String(m.direct_peer_count ?? 0))} 1-Hop &middot; ${escapeHtml(String(m.second_hop_count ?? 0))} 2-Hop</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">EDGES</div>
        <div class="kpi-value tabular-nums">${escapeHtml(String(m.edge_count ?? 0))}</div>
        <div class="kpi-sub">Deduplicated relationships</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">MUTUAL LINKS</div>
        <div class="kpi-value pos tabular-nums">${escapeHtml(String(m.mutual_edge_count ?? 0))}</div>
        <div class="kpi-sub">Reciprocal peer pairs</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">GRAPH DENSITY</div>
        <div class="kpi-value tabular-nums">${escapeHtml(densityPct)}</div>
        <div class="kpi-sub">2E / N(N-1)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">TOP HUB</div>
        <div class="kpi-value" style="color:#38bdf8">${topHub ? escapeHtml(topHub.ticker) : "--"}</div>
        <div class="kpi-sub">${topHub ? `${escapeHtml(String(topHub.degree))} links` : "No peer hubs yet"}</div>
      </div>
    `;
  }

  function getConnectedPeerSummary(nodeId, edges) {
    const connected = [];
    for (const e of edges || []) {
      if (e.source === nodeId) {
        connected.push({ ticker: e.target, mutual: Boolean(e.mutual) });
      } else if (e.target === nodeId) {
        connected.push({ ticker: e.source, mutual: Boolean(e.mutual) });
      }
    }
    connected.sort((a, b) => (a.mutual === b.mutual ? a.ticker.localeCompare(b.ticker) : a.mutual ? -1 : 1));
    return connected;
  }

  function renderNetInspector(nodeId) {
    const symEl = $("net-inspector-sym");
    const body = $("net-inspector-body");
    if (!body) return;

    const data = state.netData;
    const nodes = (data && Array.isArray(data.nodes)) ? data.nodes : [];
    const edges = (data && Array.isArray(data.edges)) ? data.edges : [];
    const node = nodes.find((n) => n.id === nodeId || n.ticker === nodeId) || null;

    if (!node) {
      if (symEl) symEl.textContent = "--";
      body.innerHTML = `<div class="placeholder-box">Select a node in the graph or peer list to inspect details.</div>`;
      return;
    }

    if (symEl) symEl.textContent = node.ticker;
    const connected = getConnectedPeerSummary(node.ticker, edges);
    const mcapStr = node.market_cap ? formatMoney(node.market_cap, "$") : "N/A (Enable ENRICH)";
    const sicStr = node.sic_description
      ? `${node.sic_code ? `${node.sic_code} — ` : ""}${node.sic_description}`
      : "N/A";
    const roleLabel = node.is_root ? "ROOT" : `${node.hop}-HOP PEER`;
    const roleCls = node.is_root ? "amber" : node.hop === 1 ? "net-hop1-txt" : "net-hop2-txt";

    const peerChips = connected.length
      ? connected
          .map(
            (p) =>
              `<button type="button" class="net-peer-chip${p.mutual ? " mutual" : ""}" data-net-chip="${escapeHtml(p.ticker)}" title="${p.mutual ? "Mutual peer" : "Direct/cross link"}">${escapeHtml(p.ticker)}${p.mutual ? " &harr;" : ""}</button>`
          )
          .join("")
      : `<span class="muted">None</span>`;

    body.innerHTML = `
      <div class="net-inspector-grid">
        <div><span class="muted">TICKER:</span> <strong class="amber">${escapeHtml(node.ticker)}</strong></div>
        <div><span class="muted">ROLE:</span> <span class="${roleCls}">${escapeHtml(roleLabel)}</span></div>
        <div style="grid-column:1 / -1"><span class="muted">NAME:</span> <span>${escapeHtml(node.name || "N/A")}</span></div>
        <div><span class="muted">EXCHANGE:</span> <span>${escapeHtml(node.primary_exchange || "N/A")}</span></div>
        <div><span class="muted">MARKET CAP:</span> <span class="tabular-nums">${escapeHtml(mcapStr)}</span></div>
        <div style="grid-column:1 / -1"><span class="muted">SIC INDUSTRY:</span> <span>${escapeHtml(sicStr)}</span></div>
        <div><span class="muted">DEGREE:</span> <span class="tabular-nums">${escapeHtml(String(node.degree ?? connected.length))}</span></div>
        <div><span class="muted">SOURCE:</span> <span>${escapeHtml(String(node.data_source || "none").toUpperCase())}</span></div>
      </div>
      <div class="net-connected-wrap">
        <div class="muted" style="font-size:10px;margin-bottom:4px;font-family:var(--font-mono)">CONNECTED PEERS (${connected.length})</div>
        <div class="net-chip-list">${peerChips}</div>
      </div>
      <div class="net-inspector-actions">
        <button id="net-recenter-btn" class="primary-amber-btn" type="button">Re-Center Graph on Ticker</button>
        <button id="net-open-gp-btn" class="action-btn-sm" type="button">Open GP Chart</button>
      </div>
    `;

    body.querySelectorAll("[data-net-chip]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sym = btn.getAttribute("data-net-chip");
        if (sym) selectNetNode(sym, true);
      });
    });

    const recenterBtn = $("net-recenter-btn");
    if (recenterBtn) {
      recenterBtn.addEventListener("click", () => recenterNetGraph(node.ticker));
    }

    const gpBtn = $("net-open-gp-btn");
    if (gpBtn) {
      gpBtn.addEventListener("click", () => {
        state.activeSymbol = node.ticker;
        ensureSymbolInWatchlist(node.ticker);
        navigateTo("GP");
      });
    }
  }

  function renderNetPeerList(data) {
    const body = $("net-peer-table-body");
    const countEl = $("net-peer-count");
    if (!body) return;

    const nodes = (data && Array.isArray(data.nodes)) ? data.nodes : [];
    const ranked = nodes
      .slice()
      .sort((a, b) => {
        if (a.is_root !== b.is_root) return a.is_root ? -1 : 1;
        if ((b.degree || 0) !== (a.degree || 0)) return (b.degree || 0) - (a.degree || 0);
        if ((b.market_cap || 0) !== (a.market_cap || 0)) return (b.market_cap || 0) - (a.market_cap || 0);
        return String(a.ticker).localeCompare(String(b.ticker));
      });

    if (countEl) countEl.textContent = `${ranked.filter((n) => !n.is_root).length} PEERS`;

    if (!ranked.length) {
      body.innerHTML = `<div class="placeholder-box">No nodes returned for this symbol.</div>`;
      return;
    }

    const rowsHtml = ranked
      .map((n) => {
        const isSel = state.netSelectedId === n.ticker;
        const hopBadge = n.is_root
          ? `<span class="net-badge-root">ROOT</span>`
          : n.hop === 1
            ? `<span class="net-badge-hop1">1H</span>`
            : `<span class="net-badge-hop2">2H</span>`;
        const mcap = n.market_cap ? formatMoney(n.market_cap, "$") : "--";
        return `
          <tr class="${isSel ? "net-row-selected" : ""}" data-net-row="${escapeHtml(n.ticker)}" style="cursor:pointer">
            <td><strong>${escapeHtml(n.ticker)}</strong></td>
            <td>${hopBadge}</td>
            <td class="num tabular-nums">${escapeHtml(String(n.degree ?? 0))}</td>
            <td class="num tabular-nums">${escapeHtml(mcap)}</td>
            <td class="muted" style="max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(n.name || n.sic_description || "")}">${escapeHtml(n.name || n.sic_description || "--")}</td>
          </tr>
        `;
      })
      .join("");

    body.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>TICKER</th>
            <th>HOP</th>
            <th class="num">DEG</th>
            <th class="num">MCAP</th>
            <th>NAME / SIC</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;

    body.querySelectorAll("[data-net-row]").forEach((row) => {
      row.addEventListener("click", () => {
        const sym = row.getAttribute("data-net-row");
        if (sym) selectNetNode(sym, true);
      });
      row.addEventListener("dblclick", () => {
        const sym = row.getAttribute("data-net-row");
        if (sym) recenterNetGraph(sym);
      });
    });
  }

  function selectNetNode(nodeId, focusGraph = false) {
    state.netSelectedId = nodeId;
    renderNetInspector(nodeId);
    const body = $("net-peer-table-body");
    if (body) {
      body.querySelectorAll("[data-net-row]").forEach((r) => {
        r.classList.toggle("net-row-selected", r.getAttribute("data-net-row") === nodeId);
      });
    }
    if (focusGraph && visNetwork && nodeId) {
      try {
        visNetwork.selectNodes([nodeId]);
        visNetwork.focus(nodeId, { scale: 1.05, animation: { duration: 280, easingFunction: "easeInOutQuad" } });
      } catch (_err) {
        // ignore if node not present in canvas
      }
    }
  }

  function renderVisNetwork(data) {
    const container = $("vis-network-canvas");
    if (!container) return;

    const visNodes = (data && Array.isArray(data.vis_nodes)) ? data.vis_nodes : [];
    const visEdges = (data && Array.isArray(data.vis_edges)) ? data.vis_edges : [];

    if (!window.vis || !window.vis.Network || !window.vis.DataSet) {
      if (visNetwork) {
        try {
          visNetwork.destroy();
        } catch (_err) {
          // ignore
        }
        visNetwork = null;
      }
      container.innerHTML = `
        <div class="net-offline-fallback">
          <strong>Interactive graph library (vis-network) unavailable offline.</strong><br />
          <span class="muted">The peer list, KPIs, and node inspector on the right remain fully interactive.</span>
        </div>
      `;
      return;
    }

    if (!visNodes.length) {
      if (visNetwork) {
        try {
          visNetwork.destroy();
        } catch (_err) {
          // ignore
        }
        visNetwork = null;
        visNodesDs = null;
        visEdgesDs = null;
      }
      container.innerHTML = `
        <div class="net-offline-fallback">
          <strong>No related companies returned.</strong><br />
          <span class="muted">Check MASSIVE_API_KEY / FINNHUB_API_KEY or try another US equity ticker.</span>
        </div>
      `;
      return;
    }

    container.innerHTML = "";
    visNodesDs = new window.vis.DataSet(visNodes);
    visEdgesDs = new window.vis.DataSet(visEdges);
    const options = buildVisOptions(state.netLayout, state.netPhysics);

    if (visNetwork) {
      try {
        visNetwork.destroy();
      } catch (_err) {
        // ignore
      }
      visNetwork = null;
    }

    visNetwork = new window.vis.Network(
      container,
      { nodes: visNodesDs, edges: visEdgesDs },
      options
    );

    visNetwork.on("click", (params) => {
      if (params.nodes && params.nodes.length) {
        selectNetNode(String(params.nodes[0]), false);
      }
    });

    visNetwork.on("doubleClick", (params) => {
      if (params.nodes && params.nodes.length) {
        recenterNetGraph(String(params.nodes[0]));
      }
    });

    visNetwork.once("stabilizationIterationsDone", () => {
      try {
        visNetwork.fit({ animation: { duration: 240, easingFunction: "easeOutQuad" } });
      } catch (_err) {
        // ignore
      }
    });
  }

  function applyNetLayoutAndPhysics() {
    if (!visNetwork) return;
    visNetwork.setOptions(buildVisOptions(state.netLayout, state.netPhysics));
    try {
      visNetwork.fit({ animation: { duration: 240, easingFunction: "easeOutQuad" } });
    } catch (_err) {
      // ignore
    }
  }

  async function recenterNetGraph(ticker) {
    const clean = String(ticker || "").trim().toUpperCase();
    if (!clean) return;
    state.activeSymbol = clean;
    ensureSymbolInWatchlist(clean);
    updateActiveSecurityHeader();
    const inp = $("net-symbol-input");
    if (inp) inp.value = clean;
    await loadNetwork(clean);
  }

  async function loadNetwork(symbolOverride) {
    syncNetControls();
    const inp = $("net-symbol-input");
    let rawSym = symbolOverride || (inp && inp.value.trim()) || state.activeSymbol || "NVDA";
    // Avoid sending invalid slashes to /api/network/related/{symbol}
    if (rawSym.includes("/") && !symbolOverride) {
      rawSym = "NVDA";
    }
    const sym = String(rawSym).trim().toUpperCase();
    if (!sym) return;
    if (inp) inp.value = sym;

    const reqSeq = ++state.netRequestSeq;
    const banner = $("net-status-banner");
    if (banner) {
      banner.className = "net-status-banner net-source-none";
      banner.innerHTML = `LOADING RELATED NETWORK FOR <strong>${escapeHtml(sym)}</strong> (depth=${state.netDepth}, max_peers=${state.netMaxPeers}, enrich=${state.netEnrich ? "true" : "false"})...`;
    }
    setStatus(`LOADING NET: ${sym}...`);

    try {
      const url = `/api/network/related/${encodeURIComponent(sym)}?depth=${state.netDepth}&max_peers=${state.netMaxPeers}&enrich=${state.netEnrich ? "true" : "false"}&check_mutual=true`;
      const data = await apiGet(url);
      if (reqSeq !== state.netRequestSeq) return;

      state.netData = data;
      const nodes = Array.isArray(data.nodes) ? data.nodes : [];
      state.netSelectedId = nodes.some((n) => n.ticker === data.root_ticker)
        ? data.root_ticker
        : (nodes[0] ? nodes[0].ticker : null);

      renderNetBanner(data);
      renderNetKpis(data);
      renderVisNetwork(data);
      renderNetPeerList(data);
      renderNetInspector(state.netSelectedId);
      setStatus(`NET LOADED: ${data.root_ticker} (${nodes.length} NODES)`);
    } catch (err) {
      if (reqSeq !== state.netRequestSeq) return;
      if (banner) {
        banner.className = "net-status-banner net-source-none";
        banner.innerHTML = `<span class="neg">Failed to load related network for ${escapeHtml(sym)}: ${escapeHtml(err.message)}</span>`;
      }
      setStatus(`ERR: NET ${sym}`);
    }
  }

  // =========================================================================
  // INSTRUMENT COMMAND PALETTE (Ctrl+K or /)
  // =========================================================================
  function closeCommandPalette() {
    const pal = $("cmd-palette");
    if (pal) {
      pal.classList.add("hidden");
      pal.innerHTML = "";
    }
    state.paletteItems = [];
    state.paletteIndex = -1;
  }

  function renderCommandPalette() {
    const pal = $("cmd-palette");
    if (!pal) return;
    if (!state.paletteItems.length) {
      pal.classList.add("hidden");
      pal.innerHTML = "";
      return;
    }

    pal.classList.remove("hidden");
    pal.innerHTML = state.paletteItems
      .map((item, idx) => {
        const isSel = idx === state.paletteIndex;
        return `
          <div class="cmd-palette-item${isSel ? " selected" : ""}" data-pal-idx="${idx}" role="option" aria-selected="${isSel}">
            <div style="display:flex;align-items:center;gap:8px;min-width:0">
              <span class="cmd-palette-sym">${escapeHtml(item.label)}</span>
              <span class="cmd-palette-desc">${escapeHtml(item.desc || "")}</span>
            </div>
            <span class="cmd-palette-tag ${item.india ? "india" : ""}">${escapeHtml(item.tag || "")}</span>
          </div>
        `;
      })
      .join("");

    pal.querySelectorAll("[data-pal-idx]").forEach((row) => {
      row.addEventListener("mousedown", (e) => {
        e.preventDefault();
        const idx = Number(row.getAttribute("data-pal-idx"));
        const picked = state.paletteItems[idx];
        if (picked) runPaletteItem(picked);
      });
    });
  }

  async function runPaletteItem(item) {
    closeCommandPalette();
    const goInput = $("go-input");
    if (goInput) {
      goInput.value = item.command;
      goInput.blur();
    }
    await executeCommand(item.command);
  }

  async function refreshPaletteMatches(rawQuery) {
    const q = String(rawQuery || "").trim().toUpperCase();
    const items = [];

    // 1. Matching US & India watchlist symbols
    const allSyms = [...state.watchlist, ...state.indiaWatchlist];
    const seen = new Set();
    for (const sym of allSyms) {
      if (seen.has(sym)) continue;
      seen.add(sym);
      if (!q || sym.includes(q)) {
        const isIn = isIndiaSymbol(sym);
        items.push({
          label: sym,
          desc: isIn ? "Indian Market Chart & 5-Level Depth" : "US / Crypto Chart",
          tag: isIn ? "INDIA" : "US/ALPACA",
          india: isIn,
          command: `${sym} GP`,
        });
      }
      if (items.length >= 6) break;
    }

    // 2. Quick workspace commands
    const cmds = [
      { label: "IMBAL", desc: "NYSE Opening/Closing Auction Order Imbalance Tracker", tag: "US [8]", india: false, command: "IMBAL" },
      { label: "NET", desc: "Related Companies Interactive Network Graph (vis.js)", tag: "US [9]", india: false, command: "NET" },
      { label: "DEPTH", desc: "Kite 5-Level Bid/Ask Market Depth & Quote", tag: "KITE [2]", india: true, command: "DEPTH" },
      { label: "CHAIN", desc: "NFO/BFO Option Chain OI & PCR Ladder", tag: "KITE [3]", india: true, command: "CHAIN" },
      { label: "INWATCH", desc: "India Watchlist & Instrument Search", tag: "KITE [4]", india: true, command: "INWATCH" },
      { label: "ORDER", desc: "Dry-Run Order Ticket & Statutory Charges", tag: "KITE [5]", india: true, command: "ORDER" },
      { label: "REGION IN", desc: "Switch to IN / Zerodha Kite Mode", tag: "MODE", india: true, command: "REGION IN" },
      { label: "REGION US", desc: "Switch to US / Alpaca Mode", tag: "MODE", india: false, command: "REGION US" },
    ];
    for (const c of cmds) {
      if (!q || c.label.includes(q) || c.desc.toUpperCase().includes(q)) {
        items.push(c);
      }
    }

    // 3. Live offline Kite instrument search for non-empty queries
    if (q.length >= 2) {
      let exch = "";
      let searchQ = q;
      if (q.includes(":")) {
        const parts = q.split(":", 2);
        exch = parts[0];
        searchQ = parts[1];
      }
      try {
        const data = await apiGet(
          `/api/india/search?q=${encodeURIComponent(searchQ)}&exchange=${encodeURIComponent(exch)}`
        );
        for (const row of (data.results || []).slice(0, 6)) {
          const full = `${row.exchange || "NSE"}:${row.tradingsymbol || ""}`;
          if (!seen.has(full)) {
            seen.add(full);
            items.unshift({
              label: full,
              desc: row.name || row.instrument_type || "Indian Instrument",
              tag: `${row.exchange || "NSE"}`,
              india: true,
              command: `${full} GP`,
            });
          }
        }
      } catch (_err) {
        // ignore search errors while typing
      }
    }

    state.paletteItems = items.slice(0, 12);
    state.paletteIndex = state.paletteItems.length ? 0 : -1;
    renderCommandPalette();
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
      case "IMBAL":
        await loadImbal();
        break;
      case "NET":
        await loadNetwork(state.activeSymbol);
        break;
      case "IN_DEPTH":
        await loadIndiaDepth();
        break;
      case "IN_CHAIN":
        await loadOptionChain();
        break;
      case "IN_WATCH":
        await loadIndiaWatchlist();
        break;
      case "IN_ORDER":
        if (!$("ord-symbol").value.trim()) {
          openDryRunOrder(state.activeSymbol, state.orderSide);
        }
        break;
      default:
        break;
    }
  }

  // =========================================================================
  // EVENT WIRING & BOOTSTRAP
  // =========================================================================
  function bindEvents() {
    // <GO> Command Bar & Instrument Command Palette
    const goForm = $("go-form");
    const goInput = $("go-input");
    if (goForm && goInput) {
      goForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const cmd = goInput.value;
        closeCommandPalette();
        if (cmd.trim()) {
          executeCommand(cmd);
          goInput.select();
        }
      });

      goInput.addEventListener("focus", () => {
        refreshPaletteMatches(goInput.value);
      });

      goInput.addEventListener("input", () => {
        if (state.paletteTimer) clearTimeout(state.paletteTimer);
        state.paletteTimer = setTimeout(() => {
          refreshPaletteMatches(goInput.value);
        }, 120);
      });

      goInput.addEventListener("blur", () => {
        setTimeout(closeCommandPalette, 150);
      });

      goInput.addEventListener("keydown", (e) => {
        if (!state.paletteItems.length) return;
        if (e.key === "ArrowDown") {
          e.preventDefault();
          state.paletteIndex = (state.paletteIndex + 1) % state.paletteItems.length;
          renderCommandPalette();
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          state.paletteIndex = (state.paletteIndex - 1 + state.paletteItems.length) % state.paletteItems.length;
          renderCommandPalette();
        } else if (e.key === "Enter" && state.paletteIndex >= 0 && !goInput.value.includes(" ")) {
          const picked = state.paletteItems[state.paletteIndex];
          if (picked && goInput.value.trim() === "") {
            e.preventDefault();
            runPaletteItem(picked);
          }
        }
      });
    }

    // Region Toggle (US / Alpaca vs IN / Zerodha Kite)
    const regionBtn = $("region-toggle-btn");
    if (regionBtn) {
      regionBtn.addEventListener("click", toggleRegion);
    }

    // Global keyboard shortcuts (Ctrl+K, /, Esc, 1-7/1-5 workspace hotkeys, b/s dry-run)
    document.addEventListener("keydown", (e) => {
      const target = e.target;
      const inInput =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (goInput) {
          goInput.focus();
          goInput.select();
          refreshPaletteMatches(goInput.value);
        }
        return;
      }

      if (e.key === "/" && !inInput) {
        e.preventDefault();
        if (goInput) {
          goInput.focus();
          goInput.select();
          refreshPaletteMatches(goInput.value);
        }
        return;
      }

      if (e.key === "Escape") {
        closeCommandPalette();
        if (inInput) target.blur();
        return;
      }

      if (!inInput && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (state.region === "IN") {
          const indiaHotkeys = {
            "1": "GP",
            "2": "IN_DEPTH",
            "3": "IN_CHAIN",
            "4": "IN_WATCH",
            "5": "IN_ORDER",
          };
          if (indiaHotkeys[e.key]) {
            e.preventDefault();
            navigateTo(indiaHotkeys[e.key]);
            return;
          }
          if (e.key === "b" || e.key === "B") {
            e.preventDefault();
            openDryRunOrder(state.activeSymbol, "BUY");
            return;
          }
          if (e.key === "s" || e.key === "S") {
            e.preventDefault();
            openDryRunOrder(state.activeSymbol, "SELL");
            return;
          }
        } else {
          const hotkeyMap = {
            "1": "GP",
            "2": "FA",
            "3": "FILINGS",
            "4": "NEWS",
            "5": "AI",
            "6": "MACRO",
            "7": "DESK",
            "8": "IMBAL",
            "9": "NET",
          };
          if (hotkeyMap[e.key]) {
            e.preventDefault();
            navigateTo(hotkeyMap[e.key]);
            return;
          }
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
        if (isIndiaSymbol(sym)) state.lastIndiaSymbol = sym;
        else state.lastUsSymbol = sym;
        const nextView =
          state.activeView === "MACRO" || state.activeView === "DESK" ? "GP" : state.activeView;
        navigateTo(nextView);
      });
    }

    // GP India drawer & Depth workspace quick actions
    const gpExpandBtn = $("gp-depth-expand-btn");
    if (gpExpandBtn) gpExpandBtn.addEventListener("click", () => navigateTo("IN_DEPTH"));
    const gpQuickBuy = $("gp-quick-buy-btn");
    if (gpQuickBuy) gpQuickBuy.addEventListener("click", () => openDryRunOrder(state.activeSymbol, "BUY"));
    const gpQuickSell = $("gp-quick-sell-btn");
    if (gpQuickSell) gpQuickSell.addEventListener("click", () => openDryRunOrder(state.activeSymbol, "SELL"));
    const gpQuickChain = $("gp-quick-chain-btn");
    if (gpQuickChain) gpQuickChain.addEventListener("click", () => navigateTo("IN_CHAIN"));

    const depthBuyBtn = $("depth-buy-btn");
    if (depthBuyBtn) depthBuyBtn.addEventListener("click", () => openDryRunOrder(state.activeSymbol, "BUY"));
    const depthSellBtn = $("depth-sell-btn");
    if (depthSellBtn) depthSellBtn.addEventListener("click", () => openDryRunOrder(state.activeSymbol, "SELL"));
    const depthRefreshBtn = $("depth-refresh-btn");
    if (depthRefreshBtn) depthRefreshBtn.addEventListener("click", loadIndiaDepth);

    // Option chain controls
    document.querySelectorAll(".oc-under-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ocUnderlying = btn.getAttribute("data-underlying") || "NIFTY";
        loadOptionChain();
      });
    });
    const ocStrikes = $("oc-strikes-select");
    if (ocStrikes) {
      ocStrikes.addEventListener("change", () => {
        state.ocStrikes = Number(ocStrikes.value) || 10;
        loadOptionChain();
      });
    }
    const ocLotsBtn = $("oc-oi-lots-btn");
    if (ocLotsBtn) {
      ocLotsBtn.addEventListener("click", () => {
        state.ocOiLots = !state.ocOiLots;
        ocLotsBtn.classList.toggle("active", state.ocOiLots);
        ocLotsBtn.textContent = state.ocOiLots ? "OI: LOTS" : "OI: QTY";
        loadOptionChain();
      });
    }
    const ocRefreshBtn = $("oc-refresh-btn");
    if (ocRefreshBtn) ocRefreshBtn.addEventListener("click", loadOptionChain);

    // India Watchlist & Search controls
    const inWatchSearchBtn = $("inwatch-search-btn");
    if (inWatchSearchBtn) inWatchSearchBtn.addEventListener("click", searchIndiaInstruments);
    const inWatchSearchInput = $("inwatch-search-input");
    if (inWatchSearchInput) {
      inWatchSearchInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          searchIndiaInstruments();
        }
      });
    }
    const inWatchRefreshBtn = $("inwatch-refresh-btn");
    if (inWatchRefreshBtn) inWatchRefreshBtn.addEventListener("click", loadIndiaWatchlist);

    // Dry-run order ticket controls
    document.querySelectorAll("[data-ord-side]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.orderSide = btn.getAttribute("data-ord-side") || "BUY";
        syncOrderSideButtons();
      });
    });
    const indiaOrderForm = $("india-order-form");
    if (indiaOrderForm) {
      indiaOrderForm.addEventListener("submit", submitIndiaOrderPreview);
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
    const aiRunLiveBtn = $("ai-run-live-btn");
    if (aiRunLiveBtn) aiRunLiveBtn.addEventListener("click", () => runColdPathBrief({ offline: false }));
    const aiRunOfflineBtn = $("ai-run-offline-btn");
    if (aiRunOfflineBtn) aiRunOfflineBtn.addEventListener("click", () => runColdPathBrief({ offline: true }));
    const aiTickerSelect = $("ai-ticker-select");
    if (aiTickerSelect) {
      aiTickerSelect.addEventListener("change", () => {
        const chosen = String(aiTickerSelect.value || "").trim().toUpperCase();
        if (!chosen || chosen === state.activeSymbol) return;
        state.activeSymbol = chosen;
        renderWatchlist();
        updateActiveSecurityHeader();
        loadAI();
      });
    }
    const macroRefresh = $("macro-refresh-btn");
    if (macroRefresh) macroRefresh.addEventListener("click", loadMacro);
    const deskRefresh = $("desk-refresh-btn");
    if (deskRefresh) deskRefresh.addEventListener("click", () => loadDeskState(true));

    // NYSE Order Imbalance (Panel 8) controls
    const imbalAuctionSel = $("imbal-auction-select");
    if (imbalAuctionSel) {
      imbalAuctionSel.addEventListener("change", () => {
        state.imbalAuctionType = imbalAuctionSel.value || "CLOSE";
        loadImbal();
      });
    }
    const imbalSimBtn = $("imbal-sim-btn");
    if (imbalSimBtn) {
      imbalSimBtn.addEventListener("click", () => {
        state.imbalSimOverride = !isImbalSim();
        syncImbalSimButton();
        loadImbal();
      });
    }
    const imbalRefreshBtn = $("imbal-refresh-btn");
    if (imbalRefreshBtn) imbalRefreshBtn.addEventListener("click", loadImbal);
    const imbalClearingForm = $("imbal-clearing-form");
    if (imbalClearingForm) {
      imbalClearingForm.addEventListener("submit", submitImbalClearingSim);
    }

    // Related Companies Network (Panel 9) controls
    const netBuildBtn = $("net-build-btn");
    if (netBuildBtn) {
      netBuildBtn.addEventListener("click", () => {
        const inp = $("net-symbol-input");
        const val = inp ? inp.value.trim().toUpperCase() : "";
        if (val) {
          recenterNetGraph(val);
        } else {
          loadNetwork(state.activeSymbol);
        }
      });
    }
    const netSymbolInput = $("net-symbol-input");
    if (netSymbolInput) {
      netSymbolInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          const val = netSymbolInput.value.trim().toUpperCase();
          if (val) recenterNetGraph(val);
        }
      });
    }
    const netDepthSel = $("net-depth-select");
    if (netDepthSel) {
      netDepthSel.addEventListener("change", () => {
        state.netDepth = Number(netDepthSel.value) || 1;
        loadNetwork();
      });
    }
    const netMaxSel = $("net-max-peers-select");
    if (netMaxSel) {
      netMaxSel.addEventListener("change", () => {
        state.netMaxPeers = Number(netMaxSel.value) || 10;
        loadNetwork();
      });
    }
    const netLayoutSel = $("net-layout-select");
    if (netLayoutSel) {
      netLayoutSel.addEventListener("change", () => {
        state.netLayout = netLayoutSel.value || "forceAtlas2Based";
        applyNetLayoutAndPhysics();
      });
    }
    const netEnrichBtn = $("net-enrich-btn");
    if (netEnrichBtn) {
      netEnrichBtn.addEventListener("click", () => {
        state.netEnrich = !state.netEnrich;
        syncNetControls();
        loadNetwork();
      });
    }
    const netPhysicsBtn = $("net-physics-btn");
    if (netPhysicsBtn) {
      netPhysicsBtn.addEventListener("click", () => {
        state.netPhysics = !state.netPhysics;
        syncNetControls();
        applyNetLayoutAndPhysics();
      });
    }
    const netFitBtn = $("net-fit-btn");
    if (netFitBtn) {
      netFitBtn.addEventListener("click", () => {
        if (visNetwork) {
          try {
            visNetwork.fit({ animation: { duration: 240, easingFunction: "easeOutQuad" } });
          } catch (_err) {
            // ignore
          }
        }
      });
    }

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

  // =========================================================================
  // NATIVE CHROME / BROWSER NOTIFICATIONS (ZERO EXTERNAL SERVICES)
  // =========================================================================
  const NOTIFY_STORAGE_KEY = "meridian_browser_alerts_enabled";
  const notifyState = {
    enabled: false,
    lastSent: new Map(),
    seenEvents: new Set(),
    priceBaseline: new Map(),
    seededDesk: false,
  };

  function syncNotifyButton() {
    const btn = $("browser-notify-btn");
    if (!btn) return;
    if (typeof window.Notification === "undefined") {
      btn.textContent = "ALERTS: N/A";
      btn.disabled = true;
      return;
    }
    const active = notifyState.enabled && window.Notification.permission === "granted";
    btn.textContent = active ? "ALERTS: ON" : "ALERTS: OFF";
    btn.classList.toggle("active", active);
  }

  function fireBrowserAlert(key, title, body, cooldownMs = 60000) {
    if (!notifyState.enabled || typeof window.Notification === "undefined") return;
    if (window.Notification.permission !== "granted") return;
    const now = Date.now();
    const prev = notifyState.lastSent.get(key) || 0;
    if (now - prev < cooldownMs) return;
    notifyState.lastSent.set(key, now);
    try {
      const n = new window.Notification(String(title || "Meridian Alert"), {
        body: String(body || "").slice(0, 220),
        tag: String(key),
      });
      n.onclick = () => {
        try { window.focus(); } catch (_err) { /* ignore */ }
      };
    } catch (_err) {
      // Browser blocked or unsupported in iframe context
    }
  }

  function checkPriceMoveAlert(sym, price) {
    if (!Number.isFinite(price) || price <= 0) return;
    if (!notifyState.priceBaseline.has(sym)) {
      notifyState.priceBaseline.set(sym, price);
      return;
    }
    const base = notifyState.priceBaseline.get(sym);
    if (!base || base <= 0) return;
    const pct = ((price - base) / base) * 100;
    if (Math.abs(pct) >= 3.0) {
      const dir = pct > 0 ? "UP" : "DOWN";
      fireBrowserAlert(
        `px:${sym}:${dir}`,
        `Meridian Move: ${sym} ${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`,
        `${sym} reached ${formatPrice(price, sym)} (${dir} vs session baseline ${formatPrice(base, sym)}).`,
        180000
      );
      notifyState.priceBaseline.set(sym, price);
    }
  }

  function checkDeskEventAlerts(data) {
    if (!data || typeof data !== "object") return;
    const events = Array.isArray(data.recent_events) ? data.recent_events : [];
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    const keys = [];
    for (const ev of events.slice(0, 10)) {
      const id = String(ev.id || ev.timestamp || ev.message || JSON.stringify(ev)).slice(0, 120);
      keys.push({ id: `ev:${id}`, title: `Meridian Desk: ${ev.type || ev.symbol || "Update"}`, body: ev.message || ev.detail || id });
    }
    for (const w of warnings.slice(0, 5)) {
      const id = String(w).slice(0, 120);
      keys.push({ id: `warn:${id}`, title: "Meridian Risk Warning", body: id });
    }
    if (!notifyState.seededDesk) {
      keys.forEach((k) => notifyState.seenEvents.add(k.id));
      notifyState.seededDesk = true;
      return;
    }
    for (const item of keys) {
      if (!notifyState.seenEvents.has(item.id)) {
        notifyState.seenEvents.add(item.id);
        fireBrowserAlert(item.id, item.title, item.body, 60000);
      }
    }
  }

  function initBrowserNotifications() {
    try {
      notifyState.enabled = window.localStorage.getItem(NOTIFY_STORAGE_KEY) === "1";
    } catch (_err) {
      notifyState.enabled = false;
    }
    syncNotifyButton();
    const btn = $("browser-notify-btn");
    if (!btn) return;
    btn.addEventListener("click", async () => {
      if (typeof window.Notification === "undefined") return;
      if (notifyState.enabled && window.Notification.permission === "granted") {
        notifyState.enabled = false;
        try { window.localStorage.setItem(NOTIFY_STORAGE_KEY, "0"); } catch (_err) { /* ignore */ }
        syncNotifyButton();
        return;
      }
      let perm = window.Notification.permission;
      if (perm === "default") {
        try {
          perm = await window.Notification.requestPermission();
        } catch (_err) {
          perm = "denied";
        }
      }
      notifyState.enabled = perm === "granted";
      try { window.localStorage.setItem(NOTIFY_STORAGE_KEY, notifyState.enabled ? "1" : "0"); } catch (_err) { /* ignore */ }
      syncNotifyButton();
      if (notifyState.enabled) {
        fireBrowserAlert("meridian:welcome", "Meridian Live Alerts Enabled", "You will receive Chrome alerts for sharp price moves (3%+) and desk risk events.", 5000);
      }
    });
  }

  async function boot() {
    startClock();
    bindEvents();
    initBrowserNotifications();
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
    await refreshIndiaStatus();
    await loadDeskState(false);
    syncAiTickerSelect();
    connectWebSocket();
    await loadGP();
    seedWatchlistQuotes();

    // Periodic background refresh for health, India status & read-only desk mirror
    state.healthTimer = setInterval(refreshHealth, 15000);
    state.indiaTimer = setInterval(refreshIndiaStatus, 30000);
    state.deskTimer = setInterval(() => loadDeskState(false), 15000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
