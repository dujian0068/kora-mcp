-- Additional outbound authentication methods. The public endpoint stays query-free.
BEGIN;
SET LOCAL search_path TO kora_mcp, pg_catalog;

ALTER TABLE mcp_server
    DROP CONSTRAINT mcp_server_auth_type_check,
    ADD CONSTRAINT mcp_server_auth_methods CHECK (auth_type IN ('bearer','api_key','query_token','oauth2'));

ALTER TABLE mcp_server_secret
    DROP CONSTRAINT mcp_server_secret_ciphertext_check,
    ADD CONSTRAINT mcp_server_secret_size CHECK (octet_length(ciphertext) BETWEEN 17 AND 32784),
    ADD COLUMN refresh_id uuid,
    ADD COLUMN refresh_until timestamptz,
    ADD CONSTRAINT mcp_refresh_lease CHECK ((refresh_id IS NULL) = (refresh_until IS NULL));

-- One-time proof for a public-client PKCE exchange. Only an opaque handle goes to the caller.
CREATE TABLE mcp_oauth_flow (
    flow_key uuid PRIMARY KEY,
    key_id text NOT NULL CHECK (char_length(key_id) BETWEEN 1 AND 128),
    nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 32784),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '10 minutes')
);
CREATE INDEX mcp_oauth_flow_expiry_idx ON mcp_oauth_flow(expires_at);
COMMIT;
