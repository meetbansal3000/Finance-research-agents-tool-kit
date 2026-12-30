-- =============================================================================
-- Supabase PostgreSQL Schema for Sentiment Cache, Velocity Snapshots, Signals,
-- Trade Ledger & Portfolio Snapshots (Multi-Tenant + Row Level Security)
-- Paste and execute once in the Supabase SQL Editor.
-- =============================================================================

-- 1. Six-hour TTL raw ingestion & serialized ConvictionReport cache
CREATE TABLE IF NOT EXISTS sentiment_cache (
    tenant_id TEXT NOT NULL DEFAULT 'default',
    cache_key TEXT NOT NULL,
    ticker TEXT NOT NULL,
    payload JSONB NOT NULL,
    cached_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, cache_key)
);

CREATE INDEX IF NOT EXISTS idx_sentiment_cache_ticker_cached_at
    ON sentiment_cache (tenant_id, ticker, cached_at DESC);


-- 2. Daily historical sentiment series for 7-day Velocity & Sentiment-vs-Price charts
CREATE TABLE IF NOT EXISTS sentiment_snapshots (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    ticker TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    price DOUBLE PRECISION,
    retail_sentiment DOUBLE PRECISION,
    specialist_sentiment DOUBLE PRECISION,
    post_volume INTEGER DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, ticker, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_sentiment_snapshots_tenant_ticker_date
    ON sentiment_snapshots (tenant_id, ticker, snapshot_date DESC);


-- 3. Persistent append/upsert backtesting ledger across live & demo runs
CREATE TABLE IF NOT EXISTS signal_ledger (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    signal_date DATE NOT NULL,
    run_timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ticker TEXT NOT NULL,
    entry_price DOUBLE PRECISION,
    conviction_score INTEGER NOT NULL,
    stance TEXT NOT NULL,
    retail_sentiment DOUBLE PRECISION,
    specialist_sentiment DOUBLE PRECISION,
    divergence_spread DOUBLE PRECISION,
    divergence_regime TEXT NOT NULL,
    sentiment_velocity_7d DOUBLE PRECISION,
    is_demo BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (tenant_id, ticker, signal_date, is_demo)
);

CREATE INDEX IF NOT EXISTS idx_signal_ledger_demo_date
    ON signal_ledger (tenant_id, is_demo, signal_date DESC);

CREATE INDEX IF NOT EXISTS idx_signal_ledger_ticker_date
    ON signal_ledger (tenant_id, ticker, signal_date DESC);


-- 4. Persistent Trade Execution Ledger (Paper, Live & Backtest)
CREATE TABLE IF NOT EXISTS trade_ledger (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    client_order_id TEXT NOT NULL,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mode TEXT NOT NULL CHECK (mode IN ('paper', 'live', 'backtest')),
    ticker TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity DOUBLE PRECISION NOT NULL,
    entry_price DOUBLE PRECISION,
    stop_loss DOUBLE PRECISION,
    take_profit DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'SUBMITTED',
    strategy_name TEXT,
    rationale TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (tenant_id, client_order_id)
);

CREATE INDEX IF NOT EXISTS idx_trade_ledger_tenant_executed
    ON trade_ledger (tenant_id, executed_at DESC);

CREATE INDEX IF NOT EXISTS idx_trade_ledger_tenant_ticker
    ON trade_ledger (tenant_id, ticker, executed_at DESC);


-- 5. Periodic Portfolio Equity & Position Snapshots
CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    snapshot_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mode TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    equity DOUBLE PRECISION NOT NULL,
    cash DOUBLE PRECISION NOT NULL,
    buying_power DOUBLE PRECISION,
    positions JSONB NOT NULL DEFAULT '[]'::jsonb,
    UNIQUE (tenant_id, mode, snapshot_at)
);

CREATE INDEX IF NOT EXISTS idx_portfolio_snapshots_tenant_at
    ON portfolio_snapshots (tenant_id, snapshot_at DESC);


-- 6. Chart Engine Analysis Audit & Learning Loop
CREATE TABLE IF NOT EXISTS chart_analyses (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    ticker TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    lookback TEXT NOT NULL,
    regime TEXT NOT NULL,
    patterns_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    sr_zones_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    forecast_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    vision_review_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    provider_used TEXT,
    strategy_selected TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    realized_price_horizon DOUBLE PRECISION,
    direction_hit BOOLEAN,
    UNIQUE (tenant_id, ticker, timeframe, created_at)
);

CREATE INDEX IF NOT EXISTS idx_chart_analyses_tenant_ticker_created
    ON chart_analyses (tenant_id, ticker, created_at DESC);


-- 7. Semi-Auto & Auto-Paper Pending Trade Setups Queue
CREATE TABLE IF NOT EXISTS pending_trade_setups (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    entry DOUBLE PRECISION NOT NULL,
    stop_loss DOUBLE PRECISION NOT NULL,
    take_profit DOUBLE PRECISION NOT NULL,
    qty DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL' CHECK (
        status IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'EXECUTED', 'EXPIRED')
    ),
    client_order_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    UNIQUE (tenant_id, symbol, timeframe, strategy_id, created_at)
);

CREATE INDEX IF NOT EXISTS idx_pending_trade_setups_tenant_status
    ON pending_trade_setups (tenant_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_pending_trade_setups_tenant_symbol
    ON pending_trade_setups (tenant_id, symbol, created_at DESC);


-- =============================================================================
-- Row Level Security (RLS)
-- Enabled on all five tables so anonymous browser/client tokens have zero
-- direct table access. Authenticated users are strictly isolated to their own
-- tenant_id = auth.uid()::text. The server-side SUPABASE_SERVICE_ROLE_KEY
-- safely bypasses RLS on the backend and is never exposed to the browser.
-- =============================================================================
ALTER TABLE sentiment_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE sentiment_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE signal_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE trade_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE portfolio_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE chart_analyses ENABLE ROW LEVEL SECURITY;
ALTER TABLE pending_trade_setups ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS sentiment_cache_tenant_select ON sentiment_cache;
CREATE POLICY sentiment_cache_tenant_select ON sentiment_cache
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS sentiment_cache_tenant_all ON sentiment_cache;
CREATE POLICY sentiment_cache_tenant_all ON sentiment_cache
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS sentiment_snapshots_tenant_select ON sentiment_snapshots;
CREATE POLICY sentiment_snapshots_tenant_select ON sentiment_snapshots
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS sentiment_snapshots_tenant_all ON sentiment_snapshots;
CREATE POLICY sentiment_snapshots_tenant_all ON sentiment_snapshots
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS signal_ledger_tenant_select ON signal_ledger;
CREATE POLICY signal_ledger_tenant_select ON signal_ledger
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS signal_ledger_tenant_all ON signal_ledger;
CREATE POLICY signal_ledger_tenant_all ON signal_ledger
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS trade_ledger_tenant_select ON trade_ledger;
CREATE POLICY trade_ledger_tenant_select ON trade_ledger
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS trade_ledger_tenant_all ON trade_ledger;
CREATE POLICY trade_ledger_tenant_all ON trade_ledger
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS portfolio_snapshots_tenant_select ON portfolio_snapshots;
CREATE POLICY portfolio_snapshots_tenant_select ON portfolio_snapshots
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS portfolio_snapshots_tenant_all ON portfolio_snapshots;
CREATE POLICY portfolio_snapshots_tenant_all ON portfolio_snapshots
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS chart_analyses_tenant_select ON chart_analyses;
CREATE POLICY chart_analyses_tenant_select ON chart_analyses
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS chart_analyses_tenant_all ON chart_analyses;
CREATE POLICY chart_analyses_tenant_all ON chart_analyses
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS pending_trade_setups_tenant_select ON pending_trade_setups;
CREATE POLICY pending_trade_setups_tenant_select ON pending_trade_setups
    FOR SELECT TO authenticated
    USING (tenant_id = auth.uid()::text);

DROP POLICY IF EXISTS pending_trade_setups_tenant_all ON pending_trade_setups;
CREATE POLICY pending_trade_setups_tenant_all ON pending_trade_setups
    FOR ALL TO authenticated
    USING (tenant_id = auth.uid()::text)
    WITH CHECK (tenant_id = auth.uid()::text);

-- 8. Per-User Encrypted BYOK API Key Vault (ciphertext only; decrypted in-app per username)
CREATE TABLE IF NOT EXISTS user_api_vault (
    username TEXT PRIMARY KEY,
    encrypted_keys TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE user_api_vault ENABLE ROW LEVEL SECURITY;

-- Grant backend service_role privileges on public tables and sequences
GRANT USAGE ON SCHEMA public TO service_role;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
  public.sentiment_cache,
  public.sentiment_snapshots,
  public.signal_ledger,
  public.trade_ledger,
  public.portfolio_snapshots,
  public.chart_analyses,
  public.pending_trade_setups,
  public.user_api_vault
TO service_role;

GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO service_role;
