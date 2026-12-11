-- Every table 0001 made, and what they held.
DROP TABLE IF EXISTS usage;
DROP TABLE IF EXISTS delegations;
DROP TABLE IF EXISTS owed_notices;
DROP TABLE IF EXISTS held_cards;
DROP TABLE IF EXISTS conversation_owners;
DROP TABLE IF EXISTS leases;
DROP TABLE IF EXISTS tool_traces;

-- migration:split

DROP TABLE IF EXISTS approval_audit;
DROP TABLE IF EXISTS approval_grants;

-- migration:split

DROP TABLE IF EXISTS scheduler_heartbeat;
DROP TABLE IF EXISTS task_runs;
DROP TABLE IF EXISTS tasks;

-- migration:split

DROP TABLE IF EXISTS pending_forms;
DROP TABLE IF EXISTS pending_interactions;
DROP TABLE IF EXISTS processed_posts;
DROP TABLE IF EXISTS agents;
DROP TABLE IF EXISTS sessions;
