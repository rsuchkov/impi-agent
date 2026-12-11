-- People's connected accounts and the connects they started, and what the MCP
-- gateway's authorization server issues and the turns its clients open.
-- Same shape as 0001: the columns queries read, and `body` for the rest.

-- One per person and provider. lease_until is '' while nobody refreshes: ''
-- sorts before every timestamp, so a lapsed lease and none read alike. It is
-- the store's, not the record's: a column beside it.
CREATE TABLE IF NOT EXISTS connections (
  owner        TEXT NOT NULL,
  provider     TEXT NOT NULL,
  connect_id   TEXT NOT NULL,
  version      BIGINT NOT NULL DEFAULT 0,
  connected_at TEXT NOT NULL DEFAULT '',
  body         JSONB NOT NULL,
  lease_until  TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (owner, provider)
);
-- The application lists a provider's connections, oldest connect first.
CREATE INDEX IF NOT EXISTS connections_provider ON connections (provider, connected_at);

-- migration:split

-- Single use, short-lived; keyed by a digest of the state, never the state.
CREATE TABLE IF NOT EXISTS connection_links (
  state_digest TEXT PRIMARY KEY,
  expires_at   TEXT NOT NULL,
  body         JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS connection_links_expires_at ON connection_links (expires_at);

-- migration:split

CREATE TABLE IF NOT EXISTS mcp_auth_requests (
  id         TEXT PRIMARY KEY,
  code_hash  TEXT NOT NULL DEFAULT '',
  expires_at TEXT NOT NULL,
  body       JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_auth_requests_code ON mcp_auth_requests (code_hash);

-- migration:split

CREATE TABLE IF NOT EXISTS mcp_grants (
  id                    TEXT PRIMARY KEY,
  subject               TEXT NOT NULL,
  signed_in_at          TEXT NOT NULL,
  expires_at            TEXT NOT NULL,
  -- The token presented is looked up on its own: unique by construction.
  access_hash           TEXT NOT NULL UNIQUE,
  refresh_hash          TEXT NOT NULL,
  previous_refresh_hash TEXT NOT NULL DEFAULT '',
  body                  JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_grants_subject ON mcp_grants (subject, signed_in_at);
CREATE INDEX IF NOT EXISTS mcp_grants_refresh ON mcp_grants (refresh_hash);
CREATE INDEX IF NOT EXISTS mcp_grants_previous ON mcp_grants (previous_refresh_hash);

-- migration:split

CREATE TABLE IF NOT EXISTS mcp_turns (
  turn_id          TEXT PRIMARY KEY,
  conversation     TEXT NOT NULL,
  subject          TEXT NOT NULL,
  client           TEXT NOT NULL,
  replica          TEXT NOT NULL DEFAULT '',
  state            TEXT NOT NULL,
  started_at       TEXT NOT NULL,
  expires_at       TEXT NOT NULL,
  request_digest   TEXT NOT NULL DEFAULT '',
  -- Set by another replica while a save may be on its way: a save keeps it.
  cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
  body             JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_turns_conversation ON mcp_turns (conversation, started_at);
CREATE INDEX IF NOT EXISTS mcp_turns_request ON mcp_turns (subject, client, request_digest, started_at);
CREATE INDEX IF NOT EXISTS mcp_turns_expires_at ON mcp_turns (expires_at);
