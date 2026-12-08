-- 017_calendar_feed.sql — calendar subscription feed (ICS) for an admin's external calendar / desktop widget.
-- Additive only: one new table with RLS and two indexes. Nothing is dropped, renamed, retyped or deleted,
-- no existing table is touched. Safe to run more than once.
-- Deploy order: this migration first, then the code (the old code does not notice the new table).
--   dev:  python scripts/apply_migration.py 017
--   prod: python scripts/prod_ops.py --prod migrate 017_calendar_feed.sql   (after backup)
--
-- calendar_feed_tokens  secret subscription links of GET /schedule/feed/{token}.ics. Only the SHA-256 of the
--                       token is stored (the token itself is shown once, when issued). A user has at most one
--                       live token: issuing a new one revokes the old (revoked_at), revoking keeps the row.
-- RLS: enabled without policies, like the other security tables: only the server (table owner) reads and writes.

BEGIN;

CREATE TABLE IF NOT EXISTS public.calendar_feed_tokens (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       UUID        NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    token_hash    TEXT        NOT NULL UNIQUE CHECK (char_length(token_hash) = 64),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMPTZ NULL,
    last_used_at  TIMESTAMPTZ NULL
);
ALTER TABLE public.calendar_feed_tokens ENABLE ROW LEVEL SECURITY;
CREATE INDEX IF NOT EXISTS idx_calendar_feed_tokens_user_id ON public.calendar_feed_tokens(user_id);
-- At most one live link per user, even for two parallel "issue" requests.
CREATE UNIQUE INDEX IF NOT EXISTS uq_calendar_feed_tokens_live ON public.calendar_feed_tokens(user_id) WHERE revoked_at IS NULL;

COMMIT;
