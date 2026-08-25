CREATE TABLE verification_sessions (
    token_hash BYTEA PRIMARY KEY,
    state_hash BYTEA UNIQUE,
    discord_user_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    code_verifier TEXT,
    nonce TEXT,
    expires_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ
);

CREATE INDEX verification_sessions_expires_at_idx
    ON verification_sessions (expires_at);

CREATE TABLE verified_identities (
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    discord_user_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (issuer, subject, guild_id),
    UNIQUE (discord_user_id, guild_id)
);
