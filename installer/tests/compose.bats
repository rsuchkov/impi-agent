#!/usr/bin/env bats
# Unit tests for derive_compose_files (installer/lib/compose.sh).

setup() {
    . "$BATS_TEST_DIRNAME/../lib/tui.sh"      # die()
    . "$BATS_TEST_DIRNAME/../lib/compose.sh"
}

@test "codeploy adds the mattermost overlay" {
    COMPOSE_ROOTLESS=0
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml" ]
}

@test "external adds the external-mm overlay" {
    COMPOSE_ROOTLESS=0
    run derive_compose_files external
    [ "$output" = "deploy/compose.yaml deploy/compose.external-mm.yaml" ]
}

@test "slack is the base file only" {
    COMPOSE_ROOTLESS=0
    run derive_compose_files slack
    [ "$output" = "deploy/compose.yaml" ]
}

@test "rootless podman appends the podman overlay" {
    COMPOSE_ROOTLESS=1
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml deploy/compose.podman.yaml" ]
}

@test "the secret store is its own axis, independent of the chat platform" {
    COMPOSE_ROOTLESS=0
    COMPOSE_VAULT=1
    run derive_compose_files slack
    [ "$output" = "deploy/compose.yaml deploy/compose.ward.yaml" ]
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml deploy/compose.ward.yaml" ]
}

@test "both extra axes can apply at once, podman last" {
    COMPOSE_ROOTLESS=1
    COMPOSE_VAULT=1
    run derive_compose_files external
    [ "$output" = "deploy/compose.yaml deploy/compose.external-mm.yaml deploy/compose.ward.yaml deploy/compose.podman.yaml deploy/compose.podman-ward.yaml" ]
}

@test "no secret store means no vault overlay" {
    COMPOSE_ROOTLESS=0
    COMPOSE_VAULT=0
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml" ]
}

@test "the browser is its own axis too" {
    COMPOSE_ROOTLESS=0
    COMPOSE_VAULT=0
    COMPOSE_BROWSER=1
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml deploy/compose.browser.yaml" ]
}

@test "the browser and the secret store are independent of each other" {
    COMPOSE_ROOTLESS=0
    COMPOSE_VAULT=1
    COMPOSE_BROWSER=1
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml deploy/compose.ward.yaml deploy/compose.browser.yaml" ]
}

@test "every axis at once still puts podman last" {
    COMPOSE_ROOTLESS=1
    COMPOSE_VAULT=1
    COMPOSE_BROWSER=1
    run derive_compose_files external
    [ "$output" = "deploy/compose.yaml deploy/compose.external-mm.yaml deploy/compose.ward.yaml deploy/compose.browser.yaml deploy/compose.podman.yaml deploy/compose.podman-ward.yaml" ]
}

@test "no browser means no browser overlay" {
    COMPOSE_ROOTLESS=0
    COMPOSE_BROWSER=0
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml" ]
}

@test "unknown mode dies" {
    COMPOSE_ROOTLESS=0
    run derive_compose_files nonsense
    [ "$status" -ne 0 ]
}

_stub_runtimes() { # creates fake docker/podman honoring "compose version"
    STUBS="$BATS_TEST_TMPDIR/stubs"
    mkdir -p "$STUBS"
    for rt in docker podman; do
        cat > "$STUBS/$rt" <<'EOF'
#!/bin/sh
case "$1 $2" in
    "compose version") exit 0 ;;
    "info --format") echo true ;;
esac
exit 0
EOF
        chmod +x "$STUBS/$rt"
    done
    PATH="$STUBS:$PATH"
}

@test "detect_compose prefers docker when both runtimes exist" {
    _stub_runtimes
    detect_compose
    [ "$COMPOSE_RUNTIME" = docker ]
    [ "$COMPOSE_CMD" = "docker compose" ]
}

@test "detect_compose honors an explicit podman preference" {
    _stub_runtimes
    detect_compose podman
    [ "$COMPOSE_RUNTIME" = podman ]
    [ "$COMPOSE_CMD" = "podman compose" ]
}

@test "detect_compose falls back when the preferred runtime is missing" {
    _stub_runtimes
    rm "$STUBS/podman"
    detect_compose podman   # asked for podman, only docker exists
    [ "$COMPOSE_RUNTIME" = docker ]
}

@test "every derived file exists in the repo" {
    COMPOSE_ROOTLESS=1
    COMPOSE_VAULT=1
    for mode in codeploy external slack; do
        for f in $(derive_compose_files "$mode"); do
            [ -f "$BATS_TEST_DIRNAME/../../$f" ]
        done
    done
}

# --- compose_files: engine files + the deployment's own drop-ins ---------------

setup_home() {
    IMPI_HOME="$BATS_TEST_TMPDIR/home"
    mkdir -p "$IMPI_HOME/repo/deploy" "$IMPI_HOME/$COMPOSE_DROPIN_DIR"
    COMPOSE_ROOTLESS=0
    COMPOSE_VAULT=0
    unset IMPI_COMPOSE_ROOTLESS
    unset IMPI_VAULT
}

@test "compose_files reads the secret store back out of compose.env" {
    setup_home
    IMPI_VAULT=1
    run compose_files slack
    [ "${lines[1]}" = "$IMPI_HOME/repo/deploy/compose.ward.yaml" ]
}

@test "compose_files returns the engine's files as absolute paths" {
    setup_home
    run compose_files codeploy
    [ "${lines[0]}" = "$IMPI_HOME/repo/deploy/compose.yaml" ]
    [ "${lines[1]}" = "$IMPI_HOME/repo/deploy/compose.mattermost.yaml" ]
    [ "${#lines[@]}" -eq 2 ]
}

@test "drop-ins are merged after the engine's files, in alphabetical order" {
    setup_home
    : >"$IMPI_HOME/$COMPOSE_DROPIN_DIR/zebra.yaml"
    : >"$IMPI_HOME/$COMPOSE_DROPIN_DIR/cloudflared.yaml"
    : >"$IMPI_HOME/$COMPOSE_DROPIN_DIR/notes.txt"   # not a compose file
    run compose_files slack
    [ "${lines[0]}" = "$IMPI_HOME/repo/deploy/compose.yaml" ]
    [ "${lines[1]}" = "$IMPI_HOME/$COMPOSE_DROPIN_DIR/cloudflared.yaml" ]
    [ "${lines[2]}" = "$IMPI_HOME/$COMPOSE_DROPIN_DIR/zebra.yaml" ]
    [ "${#lines[@]}" -eq 3 ]
}

@test "an empty or missing drop-in directory is fine" {
    setup_home
    run compose_files slack
    [ "$status" -eq 0 ]
    [ "${#lines[@]}" -eq 1 ]

    rmdir "$IMPI_HOME/$COMPOSE_DROPIN_DIR"
    run compose_files slack
    [ "$status" -eq 0 ]
    [ "${#lines[@]}" -eq 1 ]
}

@test "rootless recorded in compose.env adds the podman overlay" {
    setup_home
    IMPI_COMPOSE_ROOTLESS=1
    run compose_files slack
    [ "${lines[1]}" = "$IMPI_HOME/repo/deploy/compose.podman.yaml" ]
}

# --- reading the mode back out of a legacy list --------------------------------

@test "infer_mode_from_files recognizes each deployment shape" {
    run infer_mode_from_files "deploy/compose.yaml deploy/compose.mattermost.yaml"
    [ "$output" = codeploy ]
    run infer_mode_from_files "deploy/compose.yaml deploy/compose.external-mm.yaml"
    [ "$output" = external ]
    run infer_mode_from_files "deploy/compose.yaml"
    [ "$output" = slack ]
    # A hand-added file must not change what the mode is read as.
    run infer_mode_from_files "deploy/compose.yaml deploy/compose.mattermost.yaml ../compose.cloudflared.yaml"
    [ "$output" = codeploy ]
}

# --- build_services: what an update rebuilds -----------------------------------

@test "without a secret store, only the engine is built" {
    COMPOSE_VAULT=0
    unset IMPI_VAULT
    run build_services
    [ "$output" = "impi" ]
}

@test "with a secret store, the broker is built too — an update must not leave the two on different releases" {
    COMPOSE_VAULT=0
    IMPI_VAULT=1
    run build_services
    [ "$output" = "impi ward" ]
}

@test "the broker's rootless mapping is merged only when both axes are on" {
    COMPOSE_ROOTLESS=1
    COMPOSE_VAULT=1
    run derive_compose_files slack
    [ "$output" = "deploy/compose.yaml deploy/compose.ward.yaml deploy/compose.podman.yaml deploy/compose.podman-ward.yaml" ]
}

@test "rootless without a secret store never names the broker" {
    COMPOSE_ROOTLESS=1
    COMPOSE_VAULT=0
    run derive_compose_files slack
    # A service with a userns_mode and no image is not a service.
    [ "$output" = "deploy/compose.yaml deploy/compose.podman.yaml" ]
}

# --- per-agent containers: the one overlay that is generated -------------------

@test "the generated per-agent overlay is merged after the engine's files and before the drop-ins" {
    setup_home
    mkdir -p "$IMPI_HOME/conf"
    : >"$IMPI_HOME/conf/agents.compose.yaml"
    : >"$IMPI_HOME/$COMPOSE_DROPIN_DIR/zebra.yaml"
    IMPI_AGENT_CONTAINERS=1
    run compose_files slack
    [ "${lines[0]}" = "$IMPI_HOME/repo/deploy/compose.yaml" ]
    [ "${lines[1]}" = "$IMPI_HOME/conf/agents.compose.yaml" ]
    [ "${lines[2]}" = "$IMPI_HOME/$COMPOSE_DROPIN_DIR/zebra.yaml" ]
    [ "${#lines[@]}" -eq 3 ]
}

@test "with the axis off the generated overlay is ignored even when it exists" {
    setup_home
    mkdir -p "$IMPI_HOME/conf"
    : >"$IMPI_HOME/conf/agents.compose.yaml"
    IMPI_AGENT_CONTAINERS=0
    run compose_files slack
    [ "${#lines[@]}" -eq 1 ]
}

@test "the axis on but nothing rendered yet is not an error" {
    setup_home
    IMPI_AGENT_CONTAINERS=1
    run compose_files slack
    [ "$status" -eq 0 ]
    [ "${#lines[@]}" -eq 1 ]
}

@test "an update rebuilds every agent that has an image of its own" {
    IMPI_HOME="$BATS_TEST_TMPDIR/home"
    mkdir -p "$IMPI_HOME/conf/agents/assistant" "$IMPI_HOME/conf/agents/researcher"
    : >"$IMPI_HOME/conf/agents/assistant/Dockerfile"
    : >"$IMPI_HOME/conf/agents/researcher/Dockerfile"
    mkdir -p "$IMPI_HOME/conf/agents/half-written"   # no Dockerfile yet
    COMPOSE_VAULT=0
    unset IMPI_VAULT
    IMPI_AGENT_CONTAINERS=1
    run build_services
    [ "$output" = "impi agent-assistant agent-researcher" ]
}

# --- up_rebuilt: a rebuilt image has to end up running ---------------------------
#
# podman-compose recreates a container only when its service's definition
# changed, which a rebuilt image under the same tag never does; without the
# explicit recreate an update left every built service on the old image.

@test "after a rebuild every built service is recreated, and nothing else is restarted" {
    IMPI_HOME="$BATS_TEST_TMPDIR/home"
    mkdir -p "$IMPI_HOME/conf/agents/assistant"
    : >"$IMPI_HOME/conf/agents/assistant/Dockerfile"
    COMPOSE_VAULT=0
    IMPI_VAULT=1
    IMPI_AGENT_CONTAINERS=1
    compose() { printf 'compose %s\n' "$*"; }
    run up_rebuilt
    [ "$status" -eq 0 ]
    [ "${lines[0]}" = "compose up -d --no-recreate" ]
    [ "${lines[1]}" = "compose up -d --force-recreate --no-deps impi ward agent-assistant" ]
    [ "${#lines[@]}" -eq 2 ]
}

@test "a failed up is not followed by a recreate that would hide it" {
    IMPI_HOME="$BATS_TEST_TMPDIR/home"
    COMPOSE_VAULT=0
    unset IMPI_VAULT IMPI_AGENT_CONTAINERS
    compose() { printf 'compose %s\n' "$*"; return 1; }
    run up_rebuilt
    [ "$status" -ne 0 ]
    [ "${#lines[@]}" -eq 1 ]
}

# --- migrate_volume: the copy has to answer honestly ---------------------------
#
# The version this replaces swallowed stderr, forced the exit code to zero and
# printed "copied" regardless, so four agents were reported migrated while every
# destination volume stayed empty. These stub `compose` and assert the three
# outcomes it has to tell apart.

setup_migrate() {
    ok()  { printf 'OK %s\n' "$*"; }
    bad() { printf 'BAD %s\n' "$*" >&2; }
}

@test "a copy that fails is reported as a failure, not as success" {
    setup_migrate
    compose() { echo "cp: can't create '/app/migrate/x': Permission denied" >&2; return 1; }
    run migrate_volume assistant vol /src "session files"
    [ "$status" -ne 0 ]
    [[ "$output" != *"OK"* ]]
    [[ "$output" == *"did not copy"* ]]
    [[ "$output" == *"originals are still there"* ]]
}

@test "a copy that exits clean but moves nothing is still a failure" {
    setup_migrate
    # The exact shape of the bug on docker: cp says nothing, the volume is empty.
    compose() { echo "MIGRATED=0"; return 0; }
    run migrate_volume assistant vol /src "session files"
    [ "$status" -ne 0 ]
    [[ "$output" == *"copied nothing"* ]]
}

@test "a copy that lands says how much landed" {
    setup_migrate
    compose() { echo "MIGRATED=106"; return 0; }
    run migrate_volume companion vol /src "session files"
    [ "$status" -eq 0 ]
    [[ "$output" == *"OK companion: session files copied (106 item(s))"* ]]
}

@test "noise around the count does not confuse the verdict" {
    setup_migrate
    # podman-compose prints its own lines around the container's output.
    compose() { echo ">>>> Executing external compose provider"; echo "MIGRATED=2"; return 0; }
    run migrate_volume profiler vol /src attachments
    [ "$status" -eq 0 ]
    [[ "$output" == *"(2 item(s))"* ]]
}

# --- what doctor asks the runtime ---------------------------------------------

# A fake docker that answers the three questions doctor asks: its version, the
# project's containers, and what state each is in. Five containers: the engine
# running, the broker refused at creation, a one-off from `compose run`, the
# store created but never started, and the operator's tool — a service with no
# restart policy that `compose up` starts once and that exits at once.
_stub_docker_state() {
    STUBS="$BATS_TEST_TMPDIR/stubs"
    mkdir -p "$STUBS"
    cat > "$STUBS/docker" <<'STUB'
#!/bin/sh
case "$1" in
    version) echo "${STUB_DOCKER_VERSION:-28.3.2}" ;;
    ps) printf 'aaa\nbbb\nccc\nddd\neee\n' ;;
    inspect)
        case "$4" in
            aaa) echo 'impi|False|unless-stopped|running|' ;;
            bbb) echo 'ward|False|unless-stopped|exited|cannot join network namespace of a non running container: container impi-vault-1 is exited' ;;
            ccc) echo 'impi|True|no|exited|' ;;
            ddd) echo 'vault|False|unless-stopped|created|' ;;
            eee) echo 'ward-admin||no|exited|' ;;
        esac ;;
esac
STUB
    chmod +x "$STUBS/docker"
    PATH="$STUBS:$PATH"
    IMPI_COMPOSE_CMD="docker compose"
}

@test "stopped_containers names what exists and is not running, and nothing else" {
    _stub_docker_state
    run stopped_containers
    [ "$status" -eq 0 ]
    [ "${lines[0]}" = "ward|exited|cannot join network namespace of a non running container: container impi-vault-1 is exited" ]
    [ "${lines[1]}" = "vault|created|" ]
    [ "${#lines[@]}" -eq 2 ]          # the engine, the one-off and ward-admin are not news
}

# A docker whose daemon is down: every call fails with nothing on stdout.
_stub_docker_down() {
    STUBS="$BATS_TEST_TMPDIR/stubs"
    mkdir -p "$STUBS"
    printf '#!/bin/sh\necho "Cannot connect to the Docker daemon" >&2\nexit 1\n' > "$STUBS/docker"
    chmod +x "$STUBS/docker"
    PATH="$STUBS:$PATH"
    IMPI_COMPOSE_CMD="docker compose"
}

@test "stopped_containers is quiet when the runtime does not answer" {
    _stub_docker_down
    run stopped_containers
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "a container refused its namespace is explained as the daemon's order, with the fix" {
    run explain_stopped ward exited "cannot join network namespace of a non running container: container impi-vault-1 is exited"
    [[ "$output" == *"ward: exited"* ]]
    [[ "$output" == *"cannot join network namespace"* ]]
    [[ "$output" == *"before the container whose network it lives in"* ]]
    [[ "$output" == *"29.0"* ]]
    [[ "$output" == *"impi start"* ]]
}

@test "any other stopped container gets the plain fix and no story about namespaces" {
    run explain_stopped impi created ""
    [[ "$output" == *"impi: created — not running"* ]]
    [[ "$output" == *"impi start"* ]]
    [[ "$output" != *"namespace"* ]]
}

@test "runtime_version reports the daemon's version under its name" {
    _stub_docker_state
    run runtime_version
    [ "$output" = "docker 28.3.2" ]
}

@test "runtime_version asks podman when podman is the runtime" {
    _stub_docker_state
    cat > "$STUBS/podman" <<'STUB'
#!/bin/sh
[ "$1" = version ] && echo "5.8.2"
STUB
    chmod +x "$STUBS/podman"
    IMPI_COMPOSE_CMD="podman compose"
    run runtime_version
    [ "$output" = "podman 5.8.2" ]
}

@test "runtime_version is empty when the runtime does not answer" {
    _stub_docker_down
    run runtime_version
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# `run` + $status rather than `! …`: under bats' `set -e` a negated command
# never fails a test, so `! restore_is_ordered` would pass whatever it answered.
_not_ordered() { run restore_is_ordered "$1"; [ "$status" -ne 0 ]; }

@test "a Docker daemon before 29.0 restores in no order; 29.0 and podman do" {
    _not_ordered "docker 28.3.2"
    _not_ordered "docker 26.1.5"
    restore_is_ordered "docker 29.0.1"
    restore_is_ordered "docker 30.2.0"
    restore_is_ordered "podman 5.8.2"
    restore_is_ordered ""               # unknown: the container probe has the last word
}

# --- what the overlays hand to the agents' processes ---------------------------------

@test "the browser overlay names BROWSER_CDP_URL for the agents under a RUNTIME_ENV__ key" {
    grep -q '^ *RUNTIME_ENV__BROWSER: BROWSER_CDP_URL' "$BATS_TEST_DIRNAME/../../deploy/compose.browser.yaml"
}

@test "the secret-store overlay names SECRET_BROKER_* for the agents under a RUNTIME_ENV__ key" {
    grep -q '^ *RUNTIME_ENV__SECRETS: "SECRET_BROKER_\*"' "$BATS_TEST_DIRNAME/../../deploy/compose.ward.yaml"
}


# --- the boxes the services run in --------------------------------------------------

hardened() { # FILE SERVICE — the five keys appear under that service
    awk -v svc="  $2:" '
        $0 == svc { on = 1; next }
        /^  [a-z]/ { on = 0 }
        on { print }' "$1" | grep -q "read_only: true" \
    && awk -v svc="  $2:" '$0 == svc { on = 1; next } /^  [a-z]/ { on = 0 } on { print }' "$1" \
        | grep -q 'cap_drop: \["ALL"\]' \
    && awk -v svc="  $2:" '$0 == svc { on = 1; next } /^  [a-z]/ { on = 0 } on { print }' "$1" \
        | grep -q 'no-new-privileges:true' \
    && awk -v svc="  $2:" '$0 == svc { on = 1; next } /^  [a-z]/ { on = 0 } on { print }' "$1" \
        | grep -q 'pids_limit:' \
    && awk -v svc="  $2:" '$0 == svc { on = 1; next } /^  [a-z]/ { on = 0 } on { print }' "$1" \
        | grep -q -- '- /tmp:mode=1777'
}

@test "the engine's service runs in a read-only box without capabilities" {
    hardened "$BATS_TEST_DIRNAME/../../deploy/compose.yaml" impi
}

@test "the broker's service runs in a read-only box without capabilities" {
    hardened "$BATS_TEST_DIRNAME/../../deploy/compose.ward.yaml" ward
}


@test "the engine mounts pi's home from a directory on the host, not a named volume" {
    grep -q '^ *- ${IMPI_HOME}/pi:/home/impi/.pi:z' "$BATS_TEST_DIRNAME/../../deploy/compose.yaml"
    ! grep -q 'pi-auth' "$BATS_TEST_DIRNAME/../../deploy/compose.yaml"
}

# --- migrate_pi_auth ----------------------------------------------------------------

_pi_auth_setup() {
    IMPI_HOME="$BATS_TEST_TMPDIR/home"; mkdir -p "$IMPI_HOME"
    IMPI_PROJECT=impi
    ok() { printf 'ok: %s\n' "$*"; }
    bad() { printf 'bad: %s\n' "$*"; }
}

@test "migrate_pi_auth does nothing when the credential is already on the host" {
    _pi_auth_setup
    mkdir -p "$IMPI_HOME/pi/agent"; printf '{}' > "$IMPI_HOME/pi/agent/auth.json"
    container_runtime() { echo false; }  # would fail if consulted
    compose() { echo "compose must not run" >&2; return 1; }
    run migrate_pi_auth
    [ "$status" -eq 0 ] && [ -z "$output" ]
}

@test "migrate_pi_auth does nothing when there is no old volume" {
    _pi_auth_setup
    container_runtime() { echo "$BATS_TEST_TMPDIR/rt"; }
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/rt"; chmod +x "$BATS_TEST_TMPDIR/rt"
    compose() { echo "compose must not run" >&2; return 1; }
    run migrate_pi_auth
    [ "$status" -eq 0 ] && [ -z "$output" ]
    [ -d "$IMPI_HOME/pi/agent" ]
}

@test "migrate_pi_auth carries the credential alone and names what it left" {
    _pi_auth_setup
    container_runtime() { echo "$BATS_TEST_TMPDIR/rt"; }
    printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/rt"; chmod +x "$BATS_TEST_TMPDIR/rt"
    compose() {
        case "$*" in
            *"-v impi_pi-auth:/app/migrate:ro"*)
                mkdir -p "$IMPI_HOME/pi/agent"; printf '{"t":1}' > "$IMPI_HOME/pi/agent/auth.json"
                printf 'MIGRATED=1\nLEFT=./agent/settings.json\nLEFT=./agent/extensions\n' ;;
            *) return 1 ;;
        esac
    }
    run migrate_pi_auth
    [ "$status" -eq 0 ]
    [[ "$output" == *"credential moved out of the impi_pi-auth volume"* ]]
    [[ "$output" == *"not carried over"* ]]
    [[ "$output" == *"agent/settings.json"* ]]
    [ "$(cat "$IMPI_HOME/pi/agent/auth.json")" = '{"t":1}' ]
    perms=$(stat -c '%a' "$IMPI_HOME/pi/agent/auth.json" 2>/dev/null || stat -f '%Lp' "$IMPI_HOME/pi/agent/auth.json")
    [ "$perms" = 600 ]
}

@test "migrate_pi_auth says nothing when the old volume held no credential" {
    _pi_auth_setup
    container_runtime() { echo "$BATS_TEST_TMPDIR/rt"; }
    printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/rt"; chmod +x "$BATS_TEST_TMPDIR/rt"
    compose() { printf 'MIGRATED=0\n'; }
    run migrate_pi_auth
    [ "$status" -eq 0 ] && [ -z "$output" ]
}

@test "the inventory on a relational server is its own axis" {
    COMPOSE_ROOTLESS=0
    COMPOSE_POSTGRES=1
    run derive_compose_files slack
    [ "$output" = "deploy/compose.yaml deploy/compose.postgres.yaml" ]
    COMPOSE_POSTGRES=0
    COMPOSE_MYSQL=1
    run derive_compose_files codeploy
    [ "$output" = "deploy/compose.yaml deploy/compose.mattermost.yaml deploy/compose.mysql.yaml" ]
}

@test "two inventories at once are refused" {
    COMPOSE_ROOTLESS=0
    COMPOSE_MONGO=1
    COMPOSE_POSTGRES=1
    run derive_compose_files slack
    [ "$status" -ne 0 ]
    [[ "$output" == *"one inventory at a time"* ]]
}
