-- PostgreSQL Production Enhancements for Multi-Company Tally Database
-- Executed automatically on Docker Postgres init (or manually on Supabase/Railway/AWS RDS)

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Note: After SQLAlchemy creates tables on first API startup, you can run these optional
-- trigram indexes and read-only views for ultra-fast fuzzy search across 100k+ ledgers & items:

-- CREATE INDEX IF NOT EXISTS ix_ledgers_name_trgm ON ledgers USING gin (name_lower gin_trgm_ops);
-- CREATE INDEX IF NOT EXISTS ix_stock_items_name_trgm ON stock_items USING gin (name_lower gin_trgm_ops);
-- CREATE INDEX IF NOT EXISTS ix_vouchers_narration_trgm ON vouchers USING gin (lower(narration) gin_trgm_ops);

-- Optional dedicated read-only PostgreSQL role for ad-hoc AI SQL queries:
-- DO $$
-- BEGIN
--   IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tally_readonly') THEN
--     CREATE ROLE tally_readonly LOGIN PASSWORD 'change_me_readonly_pass';
--   END IF;
-- END
-- $$;
-- GRANT CONNECT ON DATABASE tally_db TO tally_readonly;
-- GRANT USAGE ON SCHEMA public TO tally_readonly;
-- GRANT SELECT ON ALL TABLES IN SCHEMA public TO tally_readonly;
-- ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO tally_readonly;
