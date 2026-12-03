-- =============================================================================
-- Supabase PostgreSQL Schema for Sentiment Cache, Velocity Snapshots & Signals
-- Paste and execute once in the Supabase SQL Editor.
-- =============================================================================

-- 1. Six-hour TTL raw ingestion & serialized ConvictionReport cache
CREATE TABLE IF NOT EXISTS sentiment_cache (
    cache_key TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    payload JSONB NOT NULL,
    cached_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sentiment_cache_ticker_cached_at
    ON sentiment_cache (ticker, cached_at DESC);


-- 2. Daily historical sentiment series for 7-day Velocity & Sentiment-vs-Price charts
CREATE TABLE IF NOT EXISTS sentiment_snapshots (
    id BIGSERIAL PRIMARY KEY,
    ticker TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    price DOUBLE PRECISION,
    retail_sentiment DOUBLE PRECISION,
    specialist_sentiment DOUBLE PRECISION,
    post_volume INTEGER DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (ticker, snapshot_date)
);


-- 3. Persistent append/upsert backtesting ledger across live & demo runs
CREATE TABLE IF NOT EXISTS signal_ledger (
    id BIGSERIAL PRIMARY KEY,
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
    UNIQUE (ticker, signal_date, is_demo)
);

CREATE INDEX IF NOT EXISTS idx_signal_ledger_demo_date
    ON signal_ledger (is_demo, signal_date DESC);

CREATE INDEX IF NOT EXISTS idx_signal_ledger_ticker_date
    ON signal_ledger (ticker, signal_date DESC);


-- =============================================================================
-- Row Level Security (RLS)
-- Enabled on all three tables so anonymous browser/client tokens have zero
-- direct table access. The Streamlit / Python backend connects using the
-- server-side SUPABASE_SERVICE_ROLE_KEY, which safely bypasses RLS on the
-- backend and is never exposed to the browser.
-- =============================================================================
ALTER TABLE sentiment_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE sentiment_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE signal_ledger ENABLE ROW LEVEL SECURITY;
