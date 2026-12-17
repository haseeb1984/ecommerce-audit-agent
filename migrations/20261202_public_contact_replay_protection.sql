-- Supabase PostgreSQL: one-time nonce storage for signed public contact requests.
-- Nonces are stored as SHA-256 digests and expire after the request's full
-- five-minute acceptance window (including allowed future clock skew).
CREATE TABLE IF NOT EXISTS public_contact_request_nonces (
    nonce_hash VARCHAR(64) PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_public_contact_request_nonces_expires
    ON public_contact_request_nonces (expires_at);
