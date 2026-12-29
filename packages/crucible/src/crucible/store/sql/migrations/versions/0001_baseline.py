# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The baseline: the inventory as the relational store first keeps it — every
facet's tables, frozen here as they were written for, apart from the live
``MetaData`` that later revisions move on from.

On an empty database it creates them. On a SQLite file an earlier engine made
by hand — tables, but no version — it adopts the file: every table it knows is
moved aside, made again in the shape below and filled from the old one by the
columns they share, so the file's rows survive and its shape becomes the one
every database has. What an older file lacks is filled the way the old
in-place upgrades did (an empty string, a zero); a table ordered by SQLite's
hidden rowid gets it as its new key. A table it does not know (an
application's own) is left as it was. The engine copies the file aside before
this runs (``crucible.store.sql.migrate.back_up_legacy_sqlite``).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# The column shapes as they were at this revision (crucible.store.sql.schema).
_EXACT = "utf8mb4_0900_bin"
KEY = sa.String(length=191).with_variant(mysql.VARCHAR(collation=_EXACT, length=191), "mysql")
ISO = sa.String(length=40).with_variant(mysql.VARCHAR(collation=_EXACT, length=40), "mysql")
WORD = sa.String(length=32).with_variant(mysql.VARCHAR(collation=_EXACT, length=32), "mysql")
LONG_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(collation=_EXACT), "mysql")

TABLES = (
    "agents", "approval_audit", "approval_grants", "connection_links", "connections",
    "conversation_owners", "delegations", "held_cards", "leases", "mcp_auth_requests", "mcp_grants",
    "mcp_turns", "owed_notices", "pending_forms", "pending_interactions", "processed_posts",
    "scheduler_heartbeat", "sessions", "task_runs", "tasks", "tool_traces", "usage",
)
# Where an older file kept its rows in the order SQLite happened to write them:
# the new key that keeps that order, filled from the old rowid.
_KEY_FROM_ROWID = {"approval_audit": "seq", "owed_notices": "id"}
_LEGACY = "_legacy_"


def _create() -> None:
    op.create_table('agents',
    sa.Column('name', KEY, nullable=False),
    sa.Column('role', LONG_TEXT, nullable=True),
    sa.Column('description', LONG_TEXT, nullable=True),
    sa.Column('user_id', LONG_TEXT, nullable=True),
    sa.Column('username', LONG_TEXT, nullable=True),
    sa.Column('updated_at', LONG_TEXT, nullable=True),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('approval_audit',
    sa.Column('seq', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('id', KEY, nullable=False),
    sa.Column('at', ISO, nullable=False),
    sa.Column('kind', KEY, nullable=False),
    sa.Column('principal', LONG_TEXT, nullable=False),
    sa.Column('scope', KEY, nullable=False),
    sa.Column('reason', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('detail', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('decision', LONG_TEXT, nullable=False),
    sa.Column('approver', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('grant_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('request_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('duration_ms', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('seq')
    )
    op.create_index('idx_approval_audit_id', 'approval_audit', ['id'], unique=True)
    op.create_index('idx_audit_at', 'approval_audit', [sa.literal_column('at DESC')], unique=False)
    op.create_index('idx_audit_scope', 'approval_audit', ['kind', 'scope', sa.literal_column('at DESC')], unique=False)
    op.create_table('approval_grants',
    sa.Column('id', KEY, nullable=False),
    sa.Column('kind', KEY, nullable=False),
    sa.Column('principal', KEY, nullable=False),
    sa.Column('scope', KEY, nullable=False),
    sa.Column('granted_by', LONG_TEXT, nullable=False),
    sa.Column('granted_at', LONG_TEXT, nullable=False),
    sa.Column('expires_at', ISO, nullable=False),
    sa.Column('revoked_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_grants_live', 'approval_grants', ['kind', 'principal', 'scope', 'expires_at'], unique=False)
    op.create_table('connection_links',
    sa.Column('state_digest', KEY, nullable=False),
    sa.Column('owner', LONG_TEXT, nullable=False),
    sa.Column('provider', LONG_TEXT, nullable=False),
    sa.Column('verifier_sealed', LONG_TEXT, nullable=False),
    sa.Column('expires_at', ISO, nullable=False),
    sa.Column('return_to', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('sign_in', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('state_digest')
    )
    op.create_index('idx_connection_links_expires', 'connection_links', ['expires_at'], unique=False)
    op.create_table('connections',
    sa.Column('owner', KEY, nullable=False),
    sa.Column('provider', KEY, nullable=False),
    sa.Column('access_sealed', LONG_TEXT, nullable=False),
    sa.Column('refresh_sealed', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('expires_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('account_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('account_username', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('account_name', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('account_email', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('scope', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('connect_id', LONG_TEXT, nullable=False),
    sa.Column('version', sa.Integer(), server_default='0', nullable=False),
    sa.Column('connected_at', ISO, nullable=False, server_default=sa.text("('')")),
    sa.Column('account_extra', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('renewed_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('lease_until', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('owner', 'provider')
    )
    op.create_index('idx_connections_provider', 'connections', ['provider', 'connected_at'], unique=False)
    op.create_table('conversation_owners',
    sa.Column('agent', KEY, nullable=False),
    sa.Column('conversation', KEY, nullable=False),
    sa.Column('replica', KEY, nullable=False),
    sa.PrimaryKeyConstraint('agent', 'conversation')
    )
    op.create_table('delegations',
    sa.Column('id', KEY, nullable=False),
    sa.Column('agent', KEY, nullable=False),
    sa.Column('to', LONG_TEXT, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', KEY, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('gateway', LONG_TEXT, nullable=False),
    sa.Column('task', LONG_TEXT, nullable=False),
    sa.Column('user_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('status', WORD, nullable=False),
    sa.Column('started_at', ISO, nullable=False),
    sa.Column('files', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('attributes', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('finished_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('answer', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('notice', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('delivered_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('to_conversation_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('trusted', sa.Integer(), server_default='0', nullable=False),
    sa.Column('replica', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_delegations_from', 'delegations', ['agent', 'conversation_id', 'started_at'], unique=False)
    op.create_index('idx_delegations_status', 'delegations', ['status'], unique=False)
    op.create_table('held_cards',
    sa.Column('post_id', KEY, nullable=False),
    sa.Column('gateway', KEY, nullable=False),
    sa.Column('conversation', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False),
    sa.Column('card', LONG_TEXT, nullable=False),
    sa.Column('actions', LONG_TEXT, nullable=False),
    sa.Column('held_at', ISO, nullable=False),
    sa.PrimaryKeyConstraint('post_id')
    )
    op.create_index('held_cards_conversation', 'held_cards', ['gateway', 'conversation', 'held_at'], unique=False)
    op.create_table('leases',
    sa.Column('name', KEY, nullable=False),
    sa.Column('owner', KEY, nullable=False),
    sa.Column('until', ISO, nullable=False),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('mcp_auth_requests',
    sa.Column('id', KEY, nullable=False),
    sa.Column('client', LONG_TEXT, nullable=False),
    sa.Column('redirect_uri', LONG_TEXT, nullable=False),
    sa.Column('code_challenge', LONG_TEXT, nullable=False),
    sa.Column('scope', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('resource', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('state', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('expires_at', LONG_TEXT, nullable=False),
    sa.Column('secret', LONG_TEXT, nullable=False),
    sa.Column('subject', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('username', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('code_hash', KEY, nullable=False, server_default=sa.text("('')")),
    sa.Column('code_expires_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('browser_hash', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_mcp_auth_requests_code', 'mcp_auth_requests', ['code_hash'], unique=False)
    op.create_table('mcp_grants',
    sa.Column('id', KEY, nullable=False),
    sa.Column('subject', KEY, nullable=False),
    sa.Column('username', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('client', LONG_TEXT, nullable=False),
    sa.Column('scope', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('signed_in_at', ISO, nullable=False),
    sa.Column('expires_at', LONG_TEXT, nullable=False),
    sa.Column('access_hash', KEY, nullable=False),
    sa.Column('access_expires_at', LONG_TEXT, nullable=False),
    sa.Column('refresh_hash', KEY, nullable=False),
    sa.Column('previous_refresh_hash', KEY, nullable=False, server_default=sa.text("('')")),
    sa.Column('refreshed_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_mcp_grants_access', 'mcp_grants', ['access_hash'], unique=True)
    op.create_index('idx_mcp_grants_previous', 'mcp_grants', ['previous_refresh_hash'], unique=False)
    op.create_index('idx_mcp_grants_refresh', 'mcp_grants', ['refresh_hash'], unique=False)
    op.create_index('idx_mcp_grants_subject', 'mcp_grants', ['subject', 'signed_in_at'], unique=False)
    op.create_table('mcp_turns',
    sa.Column('turn_id', KEY, nullable=False),
    sa.Column('conversation', KEY, nullable=False),
    sa.Column('handle', LONG_TEXT, nullable=False),
    sa.Column('subject', KEY, nullable=False),
    sa.Column('client', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('replica', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('state', LONG_TEXT, nullable=False),
    sa.Column('started_at', ISO, nullable=False),
    sa.Column('updated_at', LONG_TEXT, nullable=False),
    sa.Column('expires_at', ISO, nullable=False),
    sa.Column('step', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('answer', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('is_error', sa.Integer(), server_default='0', nullable=False),
    sa.Column('request_digest', KEY, nullable=False, server_default=sa.text("('')")),
    sa.Column('cancel_requested', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('turn_id')
    )
    op.create_index('idx_mcp_turns_conversation', 'mcp_turns', ['conversation', 'started_at'], unique=False)
    op.create_index('idx_mcp_turns_expires', 'mcp_turns', ['expires_at'], unique=False)
    op.create_index('idx_mcp_turns_request', 'mcp_turns', ['subject', 'client', 'request_digest', 'started_at'], unique=False)
    op.create_table('owed_notices',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('conversation', KEY, nullable=False),
    sa.Column('owner', LONG_TEXT, nullable=False),
    sa.Column('code', LONG_TEXT, nullable=False),
    sa.Column('text', LONG_TEXT, nullable=False),
    sa.Column('owed_at', ISO, nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('owed_notices_conversation', 'owed_notices', ['conversation', 'owed_at'], unique=False)
    op.create_index('owed_notices_owed_at', 'owed_notices', ['owed_at'], unique=False)
    op.create_table('pending_forms',
    sa.Column('token', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', LONG_TEXT, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('spec', LONG_TEXT, nullable=False),
    sa.Column('created_at', LONG_TEXT, nullable=False),
    sa.Column('post_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('handler', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('gateway', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('thread_root_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('token')
    )
    op.create_table('pending_interactions',
    sa.Column('interaction_id', KEY, nullable=False),
    sa.Column('token', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', LONG_TEXT, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('created_at', LONG_TEXT, nullable=False),
    sa.Column('gateway', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('thread_root_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('interaction_id'),
    sa.UniqueConstraint('token')
    )
    op.create_table('processed_posts',
    sa.Column('agent', KEY, nullable=False),
    sa.Column('post_id', KEY, nullable=False),
    sa.Column('seen_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('agent', 'post_id')
    )
    op.create_table('scheduler_heartbeat',
    sa.Column('id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('scheduler_id', LONG_TEXT, nullable=False),
    sa.Column('pid', sa.Integer(), nullable=False),
    sa.Column('version', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('started_at', LONG_TEXT, nullable=False),
    sa.Column('last_tick_at', LONG_TEXT, nullable=False),
    sa.Column('tick_seq', sa.Integer(), server_default='0', nullable=False),
    sa.Column('interval_s', sa.Float(), nullable=False),
    sa.Column('next_wake_at', LONG_TEXT, nullable=True),
    sa.Column('next_task_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('next_task_name', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('running_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('tasks_total', sa.Integer(), server_default='0', nullable=False),
    sa.Column('last_error', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('last_error_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.CheckConstraint('id = 1', name='ck_scheduler_heartbeat_one_row'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('sessions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('agent', KEY, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', KEY, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('runtime_session_id', KEY, nullable=False),
    sa.Column('created_at', LONG_TEXT, nullable=False),
    sa.Column('last_active', LONG_TEXT, nullable=False),
    sa.Column('last_user_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('last_engine_turn_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('cut_short', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('gateways', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('last_gateway', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('agent', 'conversation_id')
    )
    op.create_index('sessions_runtime_session_id', 'sessions', ['runtime_session_id'], unique=True)
    op.create_table('task_runs',
    sa.Column('run_id', KEY, nullable=False),
    sa.Column('task_id', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False),
    sa.Column('scheduled_at', ISO, nullable=False),
    sa.Column('started_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('finished_at', ISO, nullable=False, server_default=sa.text("('')")),
    sa.Column('status', LONG_TEXT, nullable=False),
    sa.Column('trigger', LONG_TEXT, nullable=False, server_default=sa.text("('schedule')")),
    sa.Column('owner', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('duration_ms', sa.Integer(), server_default='0', nullable=False),
    sa.Column('detail', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('reply_chars', sa.Integer(), server_default='0', nullable=False),
    sa.Column('tool_calls', sa.Integer(), server_default='0', nullable=False),
    sa.Column('coalesced', sa.Integer(), server_default='1', nullable=False),
    sa.Column('notified', sa.Integer(), server_default='0', nullable=False),
    sa.Column('replica', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('run_id')
    )
    op.create_index('idx_runs_occurrence', 'task_runs', ['task_id', 'scheduled_at'], unique=True)
    op.create_index('idx_runs_pending_notice', 'task_runs', ['notified', 'finished_at'], unique=False)
    op.create_index('idx_runs_task', 'task_runs', ['task_id', sa.literal_column('scheduled_at DESC')], unique=False)
    op.create_table('tasks',
    sa.Column('id', KEY, nullable=False),
    sa.Column('agent', KEY, nullable=False),
    sa.Column('name', KEY, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', KEY, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('mode', LONG_TEXT, nullable=False),
    sa.Column('prompt', LONG_TEXT, nullable=False),
    sa.Column('trigger_kind', LONG_TEXT, nullable=False),
    sa.Column('trigger_spec', LONG_TEXT, nullable=False),
    sa.Column('interval_s', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cron_expr', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('timezone', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('anchor_at', LONG_TEXT, nullable=False),
    sa.Column('next_run_at', LONG_TEXT, nullable=True),
    sa.Column('due_at', ISO, nullable=True),
    sa.Column('jitter_s', sa.Integer(), server_default='0', nullable=False),
    sa.Column('state', WORD, nullable=False),
    sa.Column('claim_owner', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('claim_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('lease_until', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('on_missed', LONG_TEXT, nullable=False, server_default=sa.text("('run')")),
    sa.Column('notify', LONG_TEXT, nullable=False, server_default=sa.text("('failures')")),
    sa.Column('deadline_s', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_by', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('created_by_username', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('created_at', LONG_TEXT, nullable=False),
    sa.Column('updated_at', LONG_TEXT, nullable=False),
    sa.Column('last_run_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('last_status', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('run_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('miss_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('consecutive_failures', sa.Integer(), server_default='0', nullable=False),
    sa.Column('watch_key', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('expires_at', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('data', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('busy_since', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('name_held', KEY, sa.Computed("CASE WHEN state <> 'done' THEN name END", persisted=True), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_tasks_due', 'tasks', ['state', 'due_at'], unique=False)
    op.create_index('uq_tasks_name_held', 'tasks', ['agent', 'conversation_id', 'name_held'], unique=True)
    op.create_table('tool_traces',
    sa.Column('token', KEY, nullable=False),
    sa.Column('agent', LONG_TEXT, nullable=False),
    sa.Column('channel_id', LONG_TEXT, nullable=False),
    sa.Column('conversation_id', LONG_TEXT, nullable=False),
    sa.Column('kind', LONG_TEXT, nullable=False),
    sa.Column('created_at', LONG_TEXT, nullable=False),
    sa.Column('finished_at', ISO, nullable=False),
    sa.Column('calls', LONG_TEXT, nullable=False),
    sa.Column('post_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('owner', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.PrimaryKeyConstraint('token')
    )
    op.create_index('idx_traces_finished', 'tool_traces', ['finished_at'], unique=False)
    op.create_table('usage',
    sa.Column('agent', KEY, nullable=False),
    sa.Column('user_id', LONG_TEXT, nullable=False, server_default=sa.text("('')")),
    sa.Column('at', ISO, nullable=False),
    sa.Column('input', sa.Integer(), server_default='0', nullable=False),
    sa.Column('output', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cache_read', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cache_write', sa.Integer(), server_default='0', nullable=False),
    sa.Column('total', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cost_usd', sa.Double(), server_default='0', nullable=False)
    )
    op.create_index('idx_usage_agent_at', 'usage', ['agent', 'at'], unique=False)


def upgrade() -> None:
    bind = op.get_bind()
    present = set(sa.inspect(bind).get_table_names())
    adopting = [name for name in TABLES if name in present]
    if not adopting:
        _create()
        return
    if bind.dialect.name != "sqlite":
        raise RuntimeError(
            f"this database already holds inventory tables ({', '.join(adopting)}) but no schema "
            "version: only a SQLite file an earlier engine made is adopted; give the engine an empty database"
        )
    if "sessions" in adopting:
        _refuse_shared_runtime_keys(bind)
    for name in adopting:
        for (index,) in bind.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", (name,)
        ).fetchall():
            bind.exec_driver_sql(f'DROP INDEX "{index}"')
        bind.exec_driver_sql(f'ALTER TABLE "{name}" RENAME TO "{_LEGACY}{name}"')
    _create()
    for name in adopting:
        _refill(bind, name)
        bind.exec_driver_sql(f'DROP TABLE "{_LEGACY}{name}"')


def _refill(bind: sa.Connection, name: str) -> None:
    """Copy an old table's rows into its new shape by the columns they share."""
    old = {row[1] for row in bind.exec_driver_sql(f'PRAGMA table_info("{_LEGACY}{name}")').fetchall()}
    targets: list[str] = []
    sources: list[str] = []
    for column in sa.inspect(bind).get_columns(name):
        column_name = column["name"]
        if column.get("computed"):
            continue  # the database works it out
        if column_name in old:
            sources.append(f'"{column_name}"')
        elif _KEY_FROM_ROWID.get(name) == column_name:
            sources.append("rowid")
        elif column["nullable"] or column.get("default") is not None:
            continue  # NULL, or the column's own default
        else:
            sources.append("0" if isinstance(column["type"], sa.Integer | sa.Float) else "''")
        targets.append(f'"{column_name}"')
    bind.exec_driver_sql(
        f'INSERT INTO "{name}" ({", ".join(targets)}) '
        f'SELECT {", ".join(sources)} FROM "{_LEGACY}{name}"'
    )


def _refuse_shared_runtime_keys(bind: sa.Connection) -> None:
    """The runtime key is looked up on its own (a tool call names only it), so
    two conversations must never share one. An old file may hold two rows a
    former, lossy derivation collided — named rather than silently kept, since
    letting the engine run on them is what merged two memories."""
    rows = bind.exec_driver_sql(
        "SELECT runtime_session_id, agent, conversation_id FROM sessions "
        "WHERE runtime_session_id IN (SELECT runtime_session_id FROM sessions "
        "GROUP BY runtime_session_id HAVING COUNT(*) > 1) ORDER BY 1, 2, 3"
    ).fetchall()
    if rows:
        listed = "; ".join(f"{key}: {agent}/{conversation}" for key, agent, conversation in rows)
        raise RuntimeError(
            "two conversations share one runtime session key, which this version "
            f"refuses to run with ({listed}). Delete one of each pair with the version "
            "that made this file — `python -m crucible.sessions_cli --db <this file> "
            "delete <agent> <conversation_id>` there — and start again"
        )


def downgrade() -> None:
    for name in reversed(TABLES):
        op.drop_table(name)
