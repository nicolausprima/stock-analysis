-- =====================================================================
-- AKSA Stock Analysis — Supabase (PostgreSQL) Schema
-- Jalankan seluruh file ini di: Supabase Dashboard -> SQL Editor -> Run
-- =====================================================================

-- 1. Tabel riwayat sinyal & audit backtest (sinkron dengan dashboard/backend/routes/audit.py)
CREATE TABLE IF NOT EXISTS public.signals (
    id                 BIGSERIAL PRIMARY KEY,
    ticker             TEXT NOT NULL,
    entry_price        DOUBLE PRECISION,
    target_price       DOUBLE PRECISION,
    stop_loss          DOUBLE PRECISION,
    exit_price         DOUBLE PRECISION,
    probability        DOUBLE PRECISION,
    probability_raw    DOUBLE PRECISION,
    is_high_conviction INTEGER NOT NULL DEFAULT 1,
    status             TEXT NOT NULL DEFAULT 'PENDING',
    realized_return    DOUBLE PRECISION,
    source             TEXT NOT NULL DEFAULT 'scan',
    score_kind         TEXT NOT NULL DEFAULT 'model',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Index untuk query rekap bulanan, filter sumber, dan cek duplikasi harian
CREATE INDEX IF NOT EXISTS idx_signals_created_at
    ON public.signals (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_signals_source_status
    ON public.signals (source, status);

CREATE INDEX IF NOT EXISTS idx_signals_ticker_created
    ON public.signals (ticker, created_at DESC);

-- Cegah duplikasi ticker scan pada hari WIB yang sama (UTC+7)
CREATE UNIQUE INDEX IF NOT EXISTS uq_signals_scan_ticker_day_wib
    ON public.signals (ticker, source, ((created_at AT TIME ZONE 'Asia/Jakarta')::date))
    WHERE source = 'scan';

-- 2. Tabel snapshot rekomendasi harian (pengganti commit JSON ke Git)
CREATE TABLE IF NOT EXISTS public.recommendation_snapshots (
    slot           TEXT PRIMARY KEY CHECK (slot IN ('latest', 'prev')),
    schema_version INTEGER NOT NULL DEFAULT 2,
    data_date      DATE,
    generated_at   TIMESTAMPTZ,
    payload        JSONB NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 3. Trigger otomatis updated_at
CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_signals_updated_at ON public.signals;
CREATE TRIGGER trg_signals_updated_at
    BEFORE UPDATE ON public.signals
    FOR EACH ROW
    EXECUTE FUNCTION public.set_updated_at();

DROP TRIGGER IF EXISTS trg_snapshots_updated_at ON public.recommendation_snapshots;
CREATE TRIGGER trg_snapshots_updated_at
    BEFORE UPDATE ON public.recommendation_snapshots
    FOR EACH ROW
    EXECUTE FUNCTION public.set_updated_at();

-- 4. Row Level Security (RLS):
--    - Publik / anon boleh SELECT (baca dashboard)
--    - Hanya service_role (backend & GitHub Actions) yang boleh INSERT/UPDATE/DELETE
ALTER TABLE public.signals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.recommendation_snapshots ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow public read signals" ON public.signals;
CREATE POLICY "Allow public read signals"
    ON public.signals
    FOR SELECT
    TO anon, authenticated
    USING (true);

DROP POLICY IF EXISTS "Allow public read snapshots" ON public.recommendation_snapshots;
CREATE POLICY "Allow public read snapshots"
    ON public.recommendation_snapshots
    FOR SELECT
    TO anon, authenticated
    USING (true);

-- 5. Explicit table & sequence grants (dibutuhkan pada sebagian project Supabase baru)
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT SELECT ON public.signals, public.recommendation_snapshots TO anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.signals, public.recommendation_snapshots TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.signals_id_seq TO service_role;

-- Catatan: role `service_role` secara default bypass RLS, jadi backend
-- & GitHub Actions yang memakai SUPABASE_SERVICE_ROLE_KEY bisa write penuh.
