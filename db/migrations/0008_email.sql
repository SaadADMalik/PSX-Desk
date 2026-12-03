-- Email: one-time codes (confirm an email, sign in on a new device, reset a password)
-- and an outbox for the emails that are not codes (price alerts, security notices).
--
--   * email_codes: only an HMAC of each code is stored, keyed with the session secret, so
--     a database dump cannot be turned back into codes (six digits are a million guesses
--     for a plain hash, an afternoon's work). A code lives 10 minutes and allows 5 tries.
--   * outbound_emails: written in the same transaction as whatever caused them, then sent
--     by a loop with retries. `dedupe_key` makes enqueueing idempotent and is also sent
--     to Resend as its Idempotency-Key, so a crash between "sent" and "marked sent" does
--     not email anyone twice. Codes never go through it: they are sent while the person
--     waits, and their text must not sit in a table.
--   * notifier_cursors: how far the alert-email notifier has read the broker's activity
--     feed, so a restart resumes instead of skipping or repeating.

ALTER TABLE users
    ADD COLUMN alert_emails        boolean NOT NULL DEFAULT true,
    ADD COLUMN password_changed_at timestamptz;

-- Accounts made before codes existed keep working: their email counts as confirmed.
UPDATE users SET email_verified_at = created_at WHERE email_verified_at IS NULL;

CREATE TABLE email_codes (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL REFERENCES users (id),
    purpose    text NOT NULL CHECK (purpose IN ('verify', 'login', 'reset')),
    code_hash  bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    attempts   int NOT NULL DEFAULT 0,
    used_at    timestamptz            -- also set when a newer code replaces it
);
CREATE INDEX email_codes_user ON email_codes (user_id, purpose, created_at DESC);

CREATE TABLE outbound_emails (
    id              bigserial PRIMARY KEY,
    dedupe_key      text NOT NULL UNIQUE,
    user_id         uuid REFERENCES users (id),
    to_email        text NOT NULL,
    subject         text NOT NULL,
    html            text NOT NULL,
    body_text       text NOT NULL,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        int NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error      text,
    provider_id     text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    sent_at         timestamptz
);
CREATE INDEX outbound_emails_due ON outbound_emails (next_attempt_at) WHERE status = 'pending';

CREATE TABLE notifier_cursors (
    name     text PRIMARY KEY,
    position bigint NOT NULL
);

GRANT UPDATE (alert_emails, password_changed_at) ON users TO dashboard;
GRANT SELECT, INSERT ON email_codes TO dashboard;
GRANT UPDATE (attempts, used_at) ON email_codes TO dashboard;
GRANT SELECT, INSERT ON outbound_emails TO dashboard;
GRANT UPDATE (status, attempts, next_attempt_at, last_error, provider_id, sent_at)
    ON outbound_emails TO dashboard;
GRANT USAGE ON SEQUENCE outbound_emails_id_seq TO dashboard;
GRANT SELECT, INSERT, UPDATE ON notifier_cursors TO dashboard;
