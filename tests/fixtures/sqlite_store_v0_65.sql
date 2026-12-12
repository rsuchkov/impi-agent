-- The engine store's schema as the SQLite backend of v0.65.0 left a file:
-- what the relational store's baseline adopts. Frozen; never edited.
CREATE TABLE agents (
  name TEXT PRIMARY KEY, role TEXT, description TEXT,
  user_id TEXT, username TEXT, updated_at TEXT
);
CREATE TABLE approval_audit (
  id          TEXT PRIMARY KEY,
  at          TEXT NOT NULL,
  kind        TEXT NOT NULL,
  principal   TEXT NOT NULL,
  scope       TEXT NOT NULL,
  reason      TEXT NOT NULL DEFAULT '',
  detail      TEXT NOT NULL DEFAULT '',
  decision    TEXT NOT NULL,
  approver    TEXT NOT NULL DEFAULT '',
  grant_id    TEXT NOT NULL DEFAULT '',
  request_id  TEXT NOT NULL DEFAULT '',
  duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE approval_grants (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  principal  TEXT NOT NULL,
  scope      TEXT NOT NULL,
  granted_by TEXT NOT NULL,
  granted_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE connection_links (
  state_digest    TEXT PRIMARY KEY,
  owner           TEXT NOT NULL,
  provider        TEXT NOT NULL,
  verifier_sealed TEXT NOT NULL,
  expires_at      TEXT NOT NULL,
  return_to       TEXT NOT NULL DEFAULT '',
  sign_in         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE connections (
  owner            TEXT NOT NULL,
  provider         TEXT NOT NULL,
  access_sealed    TEXT NOT NULL,
  refresh_sealed   TEXT NOT NULL DEFAULT '',
  expires_at       TEXT NOT NULL DEFAULT '',
  account_id       TEXT NOT NULL DEFAULT '',
  account_username TEXT NOT NULL DEFAULT '',
  account_name     TEXT NOT NULL DEFAULT '',
  account_email    TEXT NOT NULL DEFAULT '',
  scope            TEXT NOT NULL DEFAULT '',
  connect_id       TEXT NOT NULL,
  version          INTEGER NOT NULL DEFAULT 0,
  connected_at     TEXT NOT NULL DEFAULT '',
  account_extra    TEXT NOT NULL DEFAULT '',
  renewed_at       TEXT NOT NULL DEFAULT '',
  lease_until      TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (owner, provider)
);
CREATE TABLE conversation_owners (
  agent TEXT NOT NULL,
  conversation TEXT NOT NULL,
  replica TEXT NOT NULL,
  PRIMARY KEY (agent, conversation)
);
CREATE TABLE delegations (
  id              TEXT PRIMARY KEY,
  agent           TEXT NOT NULL,
  "to"            TEXT NOT NULL,
  channel_id      TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind            TEXT NOT NULL,
  gateway         TEXT NOT NULL,
  task            TEXT NOT NULL,
  user_id         TEXT NOT NULL DEFAULT '',
  status          TEXT NOT NULL,
  started_at      TEXT NOT NULL,
  files           TEXT NOT NULL DEFAULT '',
  attributes      TEXT NOT NULL DEFAULT '',
  finished_at     TEXT NOT NULL DEFAULT '',
  answer          TEXT NOT NULL DEFAULT '',
  notice          TEXT NOT NULL DEFAULT '',
  delivered_at    TEXT NOT NULL DEFAULT '',
  to_conversation_id TEXT NOT NULL DEFAULT '',
  trusted         INTEGER NOT NULL DEFAULT 0,
  replica         TEXT NOT NULL DEFAULT ''
);
CREATE TABLE held_cards (
  post_id TEXT PRIMARY KEY,
  gateway TEXT NOT NULL,
  conversation TEXT NOT NULL,   -- the gateway's own key for the conversation
  agent TEXT NOT NULL,
  card TEXT NOT NULL,           -- the card as JSON
  actions TEXT NOT NULL,        -- its controls as JSON
  held_at TEXT NOT NULL
);
CREATE TABLE leases (
  name TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  until TEXT NOT NULL      -- ISO8601 UTC; lapsed when in the past
);
CREATE TABLE mcp_auth_requests (
  id              TEXT PRIMARY KEY,
  client          TEXT NOT NULL,
  redirect_uri    TEXT NOT NULL,
  code_challenge  TEXT NOT NULL,
  scope           TEXT NOT NULL DEFAULT '',
  resource        TEXT NOT NULL DEFAULT '',
  state           TEXT NOT NULL DEFAULT '',
  expires_at      TEXT NOT NULL,
  secret          TEXT NOT NULL,
  subject         TEXT NOT NULL DEFAULT '',
  username        TEXT NOT NULL DEFAULT '',
  code_hash       TEXT NOT NULL DEFAULT '',
  code_expires_at TEXT NOT NULL DEFAULT '',
  browser_hash    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE mcp_grants (
  id                    TEXT PRIMARY KEY,
  subject               TEXT NOT NULL,
  username              TEXT NOT NULL DEFAULT '',
  client                TEXT NOT NULL,
  scope                 TEXT NOT NULL DEFAULT '',
  signed_in_at          TEXT NOT NULL,
  expires_at            TEXT NOT NULL,
  access_hash           TEXT NOT NULL,
  access_expires_at     TEXT NOT NULL,
  refresh_hash          TEXT NOT NULL,
  previous_refresh_hash TEXT NOT NULL DEFAULT '',
  refreshed_at          TEXT NOT NULL DEFAULT ''
);
CREATE TABLE mcp_turns (
  turn_id          TEXT PRIMARY KEY,
  conversation     TEXT NOT NULL,
  handle           TEXT NOT NULL,
  subject          TEXT NOT NULL,
  client           TEXT NOT NULL,
  agent            TEXT NOT NULL DEFAULT '',
  replica          TEXT NOT NULL DEFAULT '',
  state            TEXT NOT NULL,
  started_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  expires_at       TEXT NOT NULL,
  step             TEXT NOT NULL DEFAULT '',
  answer           TEXT NOT NULL DEFAULT '',
  is_error         INTEGER NOT NULL DEFAULT 0,
  request_digest   TEXT NOT NULL DEFAULT '',
  cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE owed_notices (
  conversation TEXT NOT NULL,   -- the gateway's own key for the conversation
  owner        TEXT NOT NULL,   -- whom it is shown to; '' = whoever comes back
  code         TEXT NOT NULL,
  text         TEXT NOT NULL,
  owed_at      TEXT NOT NULL
);
CREATE TABLE pending_forms (
  token TEXT PRIMARY KEY,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  spec TEXT NOT NULL,
  created_at TEXT NOT NULL,
  post_id TEXT NOT NULL DEFAULT '',
  handler TEXT NOT NULL DEFAULT '',
  gateway TEXT NOT NULL DEFAULT '',
  thread_root_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE pending_interactions (
  interaction_id TEXT PRIMARY KEY,
  token TEXT NOT NULL UNIQUE,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  created_at TEXT NOT NULL,
  gateway TEXT NOT NULL DEFAULT '',
  thread_root_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE processed_posts (
  agent TEXT NOT NULL, post_id TEXT NOT NULL,
  seen_at TEXT NOT NULL DEFAULT '',  -- when first seen; what pruning goes by
  PRIMARY KEY (agent, post_id)
);
CREATE TABLE scheduler_heartbeat (
  id             INTEGER PRIMARY KEY CHECK (id = 1),
  scheduler_id   TEXT NOT NULL,
  pid            INTEGER NOT NULL,
  version        TEXT NOT NULL DEFAULT '',
  started_at     TEXT NOT NULL,
  last_tick_at   TEXT NOT NULL,
  tick_seq       INTEGER NOT NULL DEFAULT 0,
  interval_s     REAL NOT NULL,
  next_wake_at   TEXT,
  next_task_id   TEXT NOT NULL DEFAULT '',
  next_task_name TEXT NOT NULL DEFAULT '',
  running_count  INTEGER NOT NULL DEFAULT 0,
  tasks_total    INTEGER NOT NULL DEFAULT 0,
  last_error     TEXT NOT NULL DEFAULT '',
  last_error_at  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE sessions (
  id INTEGER PRIMARY KEY,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,   -- thread root post id, or channel id (dm/channel)
  kind TEXT NOT NULL,              -- 'thread' | 'dm' | 'channel'
  runtime_session_id TEXT NOT NULL,
  created_at TEXT NOT NULL,        -- ISO8601 UTC
  last_active TEXT NOT NULL,
  last_user_id TEXT NOT NULL DEFAULT '',  -- who last triggered a turn here
  last_engine_turn_at TEXT NOT NULL DEFAULT '',  -- when the engine last started one itself
  cut_short TEXT NOT NULL DEFAULT '',  -- what the engine knows about a turn here that was cut short
  gateways TEXT NOT NULL DEFAULT '',   -- JSON {gateway: address}: where this conversation is live
  last_gateway TEXT NOT NULL DEFAULT '',  -- the gateway the last message came through
  UNIQUE (agent, conversation_id)
);
CREATE TABLE task_runs (
  run_id       TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL,
  agent        TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  started_at   TEXT NOT NULL DEFAULT '',
  finished_at  TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL,
  trigger      TEXT NOT NULL DEFAULT 'schedule',
  owner        TEXT NOT NULL DEFAULT '',
  duration_ms  INTEGER NOT NULL DEFAULT 0,
  detail       TEXT NOT NULL DEFAULT '',
  reply_chars  INTEGER NOT NULL DEFAULT 0,
  tool_calls   INTEGER NOT NULL DEFAULT 0,
  coalesced    INTEGER NOT NULL DEFAULT 1,
  notified     INTEGER NOT NULL DEFAULT 0,
  replica      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE tasks (
  id                   TEXT PRIMARY KEY,
  agent                TEXT NOT NULL,
  name                 TEXT NOT NULL,
  channel_id           TEXT NOT NULL,
  conversation_id      TEXT NOT NULL,
  kind                 TEXT NOT NULL,
  mode                 TEXT NOT NULL,
  prompt               TEXT NOT NULL,
  trigger_kind         TEXT NOT NULL,
  trigger_spec         TEXT NOT NULL,
  interval_s           INTEGER NOT NULL DEFAULT 0,
  cron_expr            TEXT NOT NULL DEFAULT '',
  timezone             TEXT NOT NULL DEFAULT '',
  anchor_at            TEXT NOT NULL,
  next_run_at          TEXT,
  due_at               TEXT,
  jitter_s             INTEGER NOT NULL DEFAULT 0,
  state                TEXT NOT NULL,
  claim_owner          TEXT NOT NULL DEFAULT '',
  claim_at             TEXT NOT NULL DEFAULT '',
  lease_until          TEXT NOT NULL DEFAULT '',
  on_missed            TEXT NOT NULL DEFAULT 'run',
  notify               TEXT NOT NULL DEFAULT 'failures',
  deadline_s           INTEGER NOT NULL DEFAULT 0,
  created_by           TEXT NOT NULL DEFAULT '',
  created_by_username  TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL,
  last_run_at          TEXT NOT NULL DEFAULT '',
  last_status          TEXT NOT NULL DEFAULT '',
  run_count            INTEGER NOT NULL DEFAULT 0,
  miss_count           INTEGER NOT NULL DEFAULT 0,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  watch_key            TEXT NOT NULL DEFAULT '',
  expires_at           TEXT NOT NULL DEFAULT '',
  data                 TEXT NOT NULL DEFAULT '',
  busy_since           TEXT NOT NULL DEFAULT ''
);
CREATE TABLE tool_traces (
  token           TEXT PRIMARY KEY,
  agent           TEXT NOT NULL,
  channel_id      TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind            TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  finished_at     TEXT NOT NULL,
  calls           TEXT NOT NULL,
  post_id         TEXT NOT NULL DEFAULT '',
  owner           TEXT NOT NULL DEFAULT ''
);
CREATE TABLE usage (
  agent       TEXT NOT NULL,
  user_id     TEXT NOT NULL DEFAULT '',
  at          TEXT NOT NULL,
  input       INTEGER NOT NULL DEFAULT 0,
  output      INTEGER NOT NULL DEFAULT 0,
  cache_read  INTEGER NOT NULL DEFAULT 0,
  cache_write INTEGER NOT NULL DEFAULT 0,
  total       INTEGER NOT NULL DEFAULT 0,
  cost_usd    REAL NOT NULL DEFAULT 0
);
CREATE INDEX held_cards_conversation ON held_cards (gateway, conversation, held_at);
CREATE INDEX idx_audit_at ON approval_audit (at DESC);
CREATE INDEX idx_audit_scope ON approval_audit (kind, scope, at DESC);
CREATE INDEX idx_connection_links_expires ON connection_links (expires_at);
CREATE INDEX idx_connections_provider ON connections (provider, connected_at);
CREATE INDEX idx_delegations_from ON delegations (agent, conversation_id, started_at);
CREATE INDEX idx_delegations_status ON delegations (status);
CREATE INDEX idx_grants_live
  ON approval_grants (kind, principal, scope, expires_at);
CREATE INDEX idx_mcp_auth_requests_code ON mcp_auth_requests (code_hash);
CREATE UNIQUE INDEX idx_mcp_grants_access ON mcp_grants (access_hash);
CREATE INDEX idx_mcp_grants_previous ON mcp_grants (previous_refresh_hash);
CREATE INDEX idx_mcp_grants_refresh ON mcp_grants (refresh_hash);
CREATE INDEX idx_mcp_grants_subject ON mcp_grants (subject, signed_in_at);
CREATE INDEX idx_mcp_turns_conversation ON mcp_turns (conversation, started_at);
CREATE INDEX idx_mcp_turns_expires ON mcp_turns (expires_at);
CREATE INDEX idx_mcp_turns_request ON mcp_turns (subject, client, request_digest, started_at);
CREATE UNIQUE INDEX idx_runs_occurrence ON task_runs (task_id, scheduled_at);
CREATE INDEX idx_runs_pending_notice ON task_runs (notified, finished_at);
CREATE INDEX idx_runs_task ON task_runs (task_id, scheduled_at DESC);
CREATE INDEX idx_tasks_due ON tasks (state, due_at);
CREATE UNIQUE INDEX idx_tasks_name_held
  ON tasks (agent, conversation_id, name) WHERE state != 'done';
CREATE INDEX idx_traces_finished ON tool_traces (finished_at);
CREATE INDEX idx_usage_agent_at ON usage (agent, at);
CREATE INDEX owed_notices_conversation ON owed_notices (conversation, owed_at);
CREATE INDEX owed_notices_owed_at ON owed_notices (owed_at);
CREATE UNIQUE INDEX sessions_runtime_session_id ON sessions (runtime_session_id);
