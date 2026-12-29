.PHONY: install lint test test-serial extension-test test-mongo test-postgres test-mysql

# --inexact: inside a workspace the environment is shared with the packages
# beside this one, and an exact sync from here would take them out of it.
install:
	uv sync --all-extras --inexact

# In parallel, one worker per core (pytest-xdist): a test that binds a server
# asks the system for a port (port 0, then .port), so workers never collide —
# `make lint` refuses a fixed one. worksteal: a worker that runs dry takes tests
# queued on a busy one, since the slow tests sit together in a few files. -q
# because -v lines from many workers interleave into noise; a failure still
# prints in full.
test: extension-test
	uv run pytest -n auto --dist worksteal -q

# The same suite in one process, in file order, with every test named: for
# chasing a failure, or a test that passes alone and fails beside another.
test-serial: extension-test
	uv run pytest -v

# The runtime extensions' own tests (TypeScript, run by Node's type stripping).
extension-test:
	node --test src/crucible/runtimes/pi/extension/*.test.ts

# The store conformance suite against a real Mongo. `make test` covers SQLite
# only, on purpose: the tests here are offline, and the claim protocol rests on
# atomicity a fake would agree with for the wrong reason. Needs the `mongo`
# extra installed (`make install` brings every extra). These suites run in one process,
# unlike `make test`: every test shares the one server.
MONGO_TEST_PORT ?= 27077
CONTAINER_RUNTIME ?= $(shell command -v podman >/dev/null 2>&1 && echo podman || echo docker)
test-mongo:
	@$(CONTAINER_RUNTIME) rm -f crucible-test-mongo >/dev/null 2>&1 || true
	$(CONTAINER_RUNTIME) run -d --rm --name crucible-test-mongo \
		-p $(MONGO_TEST_PORT):27017 docker.io/library/mongo:7
	@for i in $$(seq 1 60); do \
		$(CONTAINER_RUNTIME) exec crucible-test-mongo \
			mongosh --quiet --eval 'db.runCommand({ping:1})' >/dev/null 2>&1 && break; \
		[ $$i = 60 ] && { echo "mongo did not come up"; \
			$(CONTAINER_RUNTIME) rm -f crucible-test-mongo; exit 1; }; \
		sleep 1; \
	done
	@MONGO_TEST_URL=mongodb://localhost:$(MONGO_TEST_PORT) \
		uv run pytest tests/test_session_store.py tests/test_scheduler_store.py \
		tests/test_approval_store.py tests/test_trace_store.py tests/test_store_prefix.py \
		tests/test_connection_store.py tests/test_lease_store.py tests/test_replica_store.py \
		tests/test_delegation_store.py tests/test_mcp_grant_store.py tests/test_mcp_turn_store.py tests/test_budget.py -v; \
		status=$$?; $(CONTAINER_RUNTIME) rm -f crucible-test-mongo >/dev/null; exit $$status

# The relational store's suite on a real server — every test that runs once
# per backend, plus the mechanism (revisions, adoption). Like test-mongo, the
# server is a throwaway container, removed by name when the tests end.
SQL_STORE_TESTS = tests/test_session_store.py tests/test_scheduler_store.py \
	tests/test_approval_store.py tests/test_trace_store.py tests/test_store_prefix.py \
	tests/test_connection_store.py tests/test_lease_store.py tests/test_replica_store.py \
	tests/test_delegation_store.py tests/test_mcp_grant_store.py tests/test_mcp_turn_store.py \
	tests/test_owed_notice_store.py tests/test_budget.py tests/test_sql_store.py
POSTGRES_TEST_PORT ?= 25432
MYSQL_TEST_PORT ?= 23306

test-postgres:
	@$(CONTAINER_RUNTIME) rm -f crucible-test-postgres >/dev/null 2>&1 || true
	$(CONTAINER_RUNTIME) run -d --rm --name crucible-test-postgres -e POSTGRES_PASSWORD=test \
		-p 127.0.0.1:$(POSTGRES_TEST_PORT):5432 docker.io/library/postgres:17-alpine
	@for i in $$(seq 1 60); do \
		$(CONTAINER_RUNTIME) exec crucible-test-postgres pg_isready -U postgres >/dev/null 2>&1 && break; \
		[ $$i = 60 ] && { echo "postgres did not come up"; \
			$(CONTAINER_RUNTIME) rm -f crucible-test-postgres; exit 1; }; \
		sleep 1; \
	done
	@POSTGRES_TEST_URL=postgresql+asyncpg://postgres:test@127.0.0.1:$(POSTGRES_TEST_PORT)/postgres \
		uv run pytest $(SQL_STORE_TESTS) -k 'not sqlite' -v; \
		status=$$?; $(CONTAINER_RUNTIME) rm -f crucible-test-postgres >/dev/null; exit $$status

test-mysql:
	@$(CONTAINER_RUNTIME) rm -f crucible-test-mysql >/dev/null 2>&1 || true
	$(CONTAINER_RUNTIME) run -d --rm --name crucible-test-mysql -e MYSQL_ROOT_PASSWORD=test \
		-p 127.0.0.1:$(MYSQL_TEST_PORT):3306 docker.io/library/mysql:8.4
	@for i in $$(seq 1 90); do \
		$(CONTAINER_RUNTIME) exec crucible-test-mysql mysql -uroot -ptest -h127.0.0.1 -e 'SELECT 1' >/dev/null 2>&1 && break; \
		[ $$i = 90 ] && { echo "mysql did not come up"; \
			$(CONTAINER_RUNTIME) rm -f crucible-test-mysql; exit 1; }; \
		sleep 1; \
	done
	@MYSQL_TEST_URL='mysql+asyncmy://root:test@127.0.0.1:$(MYSQL_TEST_PORT)/mysql?allow_public_key_retrieval=true' \
		uv run pytest $(SQL_STORE_TESTS) -k 'not sqlite' -v; \
		status=$$?; $(CONTAINER_RUNTIME) rm -f crucible-test-mysql >/dev/null; exit $$status

lint:
	uv run ruff check .
	uv run lint-imports
	uv run python scripts/check_names.py
	uv run python scripts/check_runtimes.py
	uv run python scripts/check_facades.py
	uv run python scripts/check_test_ports.py
	uv run python scripts/check_license_notice.py
	uv run pyright
