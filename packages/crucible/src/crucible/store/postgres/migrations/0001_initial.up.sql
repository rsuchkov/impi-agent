-- The inventory as the PostgreSQL backend first shipped it: every facet's
-- tables. Timestamps are ISO8601 text, as on SQLite — the port hands strings in
-- and compares them as strings.
--
-- Every table has one shape: a column for each field SQL reads — finds,
-- orders, claims, sums or counts on — and `body`, one JSONB object holding the
-- rest of the record by field name, written and read back whole (RecordTable in
-- base.py). A field a record gains goes in the body and needs no migration; a
-- field a query starts to read becomes a column, in a migration of its own.

CREATE TABLE IF NOT EXISTS sessions (
  agent               TEXT NOT NULL,
  conversation_id     TEXT NOT NULL,   -- thread root post id, or channel id (dm/channel)
  -- Looked up on its own by every tool call, so two conversations must never
  -- share one.
  runtime_session_id  TEXT NOT NULL UNIQUE,
  last_active         TEXT NOT NULL,   -- ISO8601 UTC
  last_engine_turn_at TEXT NOT NULL DEFAULT '',
  body                JSONB NOT NULL,
  PRIMARY KEY (agent, conversation_id)
);
CREATE INDEX IF NOT EXISTS sessions_last_active ON sessions (last_active DESC);
-- `recent_engine_turns`: a program polls it for a badge.
CREATE INDEX IF NOT EXISTS sessions_engine_turns ON sessions (agent, last_engine_turn_at DESC);

-- migration:split

CREATE TABLE IF NOT EXISTS agents (
  name       TEXT PRIMARY KEY,
  body       JSONB NOT NULL,
  updated_at TEXT NOT NULL
);

-- migration:split

-- Nothing but keys: there is no rest to keep.
CREATE TABLE IF NOT EXISTS processed_posts (
  agent   TEXT NOT NULL,
  post_id TEXT NOT NULL,
  seen_at TEXT NOT NULL,           -- when first seen; what pruning goes by
  PRIMARY KEY (agent, post_id)
);
CREATE INDEX IF NOT EXISTS processed_posts_seen_at ON processed_posts (seen_at);

-- migration:split

CREATE TABLE IF NOT EXISTS pending_interactions (
  token           TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  body            JSONB NOT NULL
);

-- migration:split

CREATE TABLE IF NOT EXISTS pending_forms (
  token           TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  post_id         TEXT NOT NULL DEFAULT '',
  body            JSONB NOT NULL
);

-- migration:split

-- Scheduled work. Timestamps are UTC ISO8601 (seconds), so string order is time
-- order. next_run_at/due_at are NULL — not '' — when there is no further
-- occurrence: '' compares <= every timestamp and would make a finished task
-- permanently due. The counters are columns: they are counted on in place.
CREATE TABLE IF NOT EXISTS tasks (
  id                   TEXT PRIMARY KEY,
  agent                TEXT NOT NULL,
  name                 TEXT NOT NULL,
  conversation_id      TEXT NOT NULL,
  state                TEXT NOT NULL,
  next_run_at          TEXT,
  due_at               TEXT,
  created_by           TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL,
  run_count            BIGINT NOT NULL DEFAULT 0,
  miss_count           BIGINT NOT NULL DEFAULT 0,
  consecutive_failures BIGINT NOT NULL DEFAULT 0,
  body                 JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_due ON tasks (state, due_at);
CREATE INDEX IF NOT EXISTS tasks_next ON tasks (state, next_run_at);
CREATE INDEX IF NOT EXISTS tasks_created_by ON tasks (agent, created_by);
-- A name is held while the task is: a finished one leaves it for the next.
CREATE UNIQUE INDEX IF NOT EXISTS tasks_name_held
  ON tasks (agent, conversation_id, name) WHERE state <> 'done';

-- migration:split

-- One row per occurrence, ever. UNIQUE (task_id, scheduled_at) is the hard
-- idempotence guarantee behind the compare-and-swap claim: even with the CAS
-- lost, the second insert raises and the second firing is refused.
CREATE TABLE IF NOT EXISTS task_runs (
  run_id       TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  finished_at  TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL,
  notified     BIGINT NOT NULL DEFAULT 0,
  body         JSONB NOT NULL,
  UNIQUE (task_id, scheduled_at)
);
CREATE INDEX IF NOT EXISTS task_runs_pending_notice ON task_runs (notified, status, finished_at);

-- migration:split

-- Exactly one row: the scheduler's own state, so a reader can tell "nothing was
-- due" from "the timer is dead".
CREATE TABLE IF NOT EXISTS scheduler_heartbeat (
  id   INTEGER PRIMARY KEY CHECK (id = 1),
  body JSONB NOT NULL
);

-- migration:split

-- A window, not a capability. revoked_at is '' while live: '' sorts before
-- every timestamp, so "revoked" is a non-empty test rather than a NULL check.
CREATE TABLE IF NOT EXISTS approval_grants (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  principal  TEXT NOT NULL,
  scope      TEXT NOT NULL,
  granted_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked_at TEXT NOT NULL DEFAULT '',
  body       JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS approval_grants_live
  ON approval_grants (kind, principal, scope, expires_at);

-- migration:split

-- Append-only. Every request lands here, including the refused ones and the
-- ones naming something that does not exist — the caller is told the same thing
-- either way, so probing is only visible from this table.
CREATE TABLE IF NOT EXISTS approval_audit (
  id        TEXT PRIMARY KEY,
  -- Insertion order, to break ties: `at` has second resolution, a request and
  -- the approval answering it land inside one second routinely, and the id is
  -- a random token.
  seq       BIGINT GENERATED ALWAYS AS IDENTITY,
  at        TEXT NOT NULL,
  kind      TEXT NOT NULL,
  principal TEXT NOT NULL,
  scope     TEXT NOT NULL,
  body      JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS approval_audit_at ON approval_audit (at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS approval_audit_scope ON approval_audit (kind, scope, at DESC);

-- migration:split

CREATE TABLE IF NOT EXISTS tool_traces (
  token           TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  post_id         TEXT NOT NULL DEFAULT '',
  finished_at     TEXT NOT NULL,
  body            JSONB NOT NULL
);
-- Pruning is by age.
CREATE INDEX IF NOT EXISTS tool_traces_finished_at ON tool_traces (finished_at);
-- What a trace belongs to: its conversation, and the message its widget is drawn in.
CREATE INDEX IF NOT EXISTS tool_traces_conversation ON tool_traces (conversation_id, post_id);

-- migration:split

-- Nothing but keys: there is no rest to keep.
CREATE TABLE IF NOT EXISTS leases (
  name  TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  until TEXT NOT NULL      -- ISO8601 UTC; lapsed when in the past
);

-- migration:split

-- Nothing but keys: there is no rest to keep.
CREATE TABLE IF NOT EXISTS conversation_owners (
  agent        TEXT NOT NULL,
  conversation TEXT NOT NULL,
  replica      TEXT NOT NULL,
  PRIMARY KEY (agent, conversation)
);

-- migration:split

CREATE TABLE IF NOT EXISTS held_cards (
  post_id      TEXT PRIMARY KEY,
  gateway      TEXT NOT NULL,
  conversation TEXT NOT NULL,   -- the gateway's own key for the conversation
  held_at      TEXT NOT NULL,
  body         JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS held_cards_conversation ON held_cards (gateway, conversation, held_at);

-- migration:split

CREATE TABLE IF NOT EXISTS owed_notices (
  -- Notices owed at the same moment are said in the order they were owed.
  id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  conversation TEXT NOT NULL,   -- the gateway's own key for the conversation
  owner        TEXT NOT NULL,   -- whom it is shown to; '' = whoever comes back
  owed_at      TEXT NOT NULL,
  body         JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS owed_notices_conversation ON owed_notices (conversation, owed_at);
CREATE INDEX IF NOT EXISTS owed_notices_owed_at ON owed_notices (owed_at);

-- migration:split

CREATE TABLE IF NOT EXISTS delegations (
  id              TEXT PRIMARY KEY,
  agent           TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  status          TEXT NOT NULL,
  started_at      TEXT NOT NULL,
  body            JSONB NOT NULL
);
-- A restart asks for every task still running; a conversation asks for its own.
CREATE INDEX IF NOT EXISTS delegations_status ON delegations (status);
CREATE INDEX IF NOT EXISTS delegations_from ON delegations (agent, conversation_id, started_at);

-- migration:split

-- Summed by agent (and person) since a moment: what is summed is a column.
CREATE TABLE IF NOT EXISTS usage (
  agent    TEXT NOT NULL,
  user_id  TEXT NOT NULL DEFAULT '',
  at       TEXT NOT NULL,
  total    BIGINT NOT NULL DEFAULT 0,
  cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  body     JSONB NOT NULL
);
-- Summed by agent since a moment, and pruned by age.
CREATE INDEX IF NOT EXISTS usage_agent_at ON usage (agent, at);
