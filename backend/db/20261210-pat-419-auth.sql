-- PAT-419: authentication and authorization
--
-- Adds the refresh-token store and neutralises the plaintext password that
-- 20260115-users.sql left in public.users.
--
-- Apply with:
--   psql -d pattern-factory -f backend/db/20261210-pat-419-auth.sql

-- ===========================================================================
-- Refresh tokens
-- ===========================================================================
-- Sessions are opaque random tokens. Only the SHA-256 hash is stored, so this
-- table doubles as a revocation denylist: revoking a session is a row update,
-- and a leaked table yields no usable tokens.
--
-- Timestamps are deliberately `timestamp without time zone`, matching every
-- other table in this schema (see backend/AGENTS.md), so the naive datetimes
-- written from Python compare correctly.
CREATE TABLE IF NOT EXISTS public.refresh_tokens (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    token_hash text NOT NULL UNIQUE,
    issued_at timestamp without time zone NOT NULL DEFAULT now(),
    expires_at timestamp without time zone NOT NULL,
    revoked_at timestamp without time zone
);

-- Lookups are always by token_hash (UNIQUE, above) or by user_id, for
-- "sign out everywhere".
CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user_id
    ON public.refresh_tokens (user_id);

-- ===========================================================================
-- Remove the plaintext seeded password
-- ===========================================================================
-- 20260115-users.sql inserted the literal string 'password' into
-- users.password_hash - a column that is supposed to hold a hash. The sentinel
-- below can never satisfy argon2 verification, so that password stops working
-- immediately.
--
-- The UPDATE is scoped to the exact literal, so a real hash is never clobbered.
-- Set a real password with:
--   cd backend && python -m services.auth set-password admin@opencro.com
UPDATE public.users
SET password_hash = '!unset!',
    updated_at = now()
WHERE password_hash = 'password';
