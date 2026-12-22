---
name: agent-containers
description: The axis that gives each agent a container of its own — whether this deployment has it on, what it changes about creating and changing agents, how to give one agent a package or a toolchain the others do not have, and why an agent might be running in the engine anyway. Use whenever the operator asks about agent isolation, per-agent images, a JDK or apt package for one agent, `impi agent sync`, or an agent that has "no memory" or "cannot be reached".
---

# One container per agent

A deployment can run each agent's runtime in a container of its own instead of
as a child of the engine. Reference: `$IMPI_ROOT/docs/agent-containers.md`. Read
it before answering anything detailed; this skill is the operating procedure.

## Is it on here?

Ask before advising — the answer changes what creating an agent involves.

- `AGENT_HOSTS_ENABLED` in the engine's environment is the engine's own answer.
- `grep IMPI_AGENT_CONTAINERS ~/.impi/compose.env` is the deployment's — the
  operator runs it; `1` means on.
- `impi doctor` lists which agents have containers rendered.

## What it changes for you

**Creating an agent no longer finishes in chat.** You write the profile and the
token; a container is something a person on the host brings into being with
`impi agent sync`. Say that plainly and do not promise the agent will start
answering — it will not until they run it. `create_agent` returns the exact
command in its `hint`; pass it on verbatim.

**Editing an agent still reloads.** The profile is mounted, so `impi reload`
covers prompt, tools and skills exactly as before. Only two things need a
rebuild, because they are the agent's image rather than its configuration:
`runtime.packages` and `Dockerfile.include`. Those need `impi agent sync`.

**Engine-owned agents are unaffected.** You are one. `support` ships inside the
engine's image and keeps running there; it has no profile in the agents
directory to mount.

## Giving one agent something the others do not have

This is the reason an operator usually asks about the axis, and it is a real
capability nothing else offers — `pi install` reaches extensions and skills, not
`apt`.

Declared, in that agent's `agent.yaml`, which is what to reach for first:

```yaml
runtime:
  tools: [read, bash]
  packages:
    apt: [ffmpeg]
    npm: [some-cli]
    pip: [pandas]
```

Package names, pinned or not (`some-cli@1.2.0`, `pandas==2.2`); anything shell-like
is refused on purpose — a package list that can carry shell is a Dockerfile
pretending not to be one. npm packages install with their scripts ignored, so
one that downloads a binary in `postinstall` needs `Dockerfile.include` instead.

The container's root is **read-only** (`/tmp`, `~/.cache` and pi's home are
memory). A tool that writes somewhere else at run time fails with `Read-only file
system`; the fix is a tmpfs for that path in a `compose.d/` drop-in — the
installation doc has it.

When that is not enough, a `Dockerfile.include` beside `agent.yaml`:

```dockerfile
RUN curl -fsSL https://example.invalid/install.sh | sh
```

It runs as root, spliced into a generated Dockerfile which then puts the user
back. Tell the operator two things about it: it cannot `COPY` from the agent's
directory (there is no build context, and the directory is mounted at runtime
anyway), and it is theirs to review — you are writing a build step that runs as
root on their machine, so show it and let them confirm.

Either way, finish with `impi agent sync`.

## What to say about the isolation

Say what it does and does not buy, rather than "it is isolated":

- **Each agent holds its own certificate for the secret broker, and only its
  own.** Without the axis, every agent's identity is in one directory that any
  agent with `bash` can read. This is the change that matters most.
- **Session files and files are one volume per agent.** No agent can read
  another's conversation memory — except a directory two agents name in
  `runtime.shared_dirs`, one volume every agent naming any directory mounts. Inside the container each process is confined
  too, as in the engine: one conversation's process cannot read another's
  memory or (at the default level) files, nor the host's environment.
- **Each agent is on a network with only the engine on it** — and the broker and
  the browser where those exist. So an agent cannot reach another agent's host,
  and cannot reach a co-deployed chat server directly either (an external one is
  reachable by URL like any internet host): a skill that called the chat
  API itself was working by accident and stops here. Chat goes through the tools.
- **The model credential is still shared; pi's home is not.** Every agent is
  handed one file, `~/.impi/pi/agent/auth.json`, over a home of its own in
  memory: `settings.json`, `models.json`, `pi install` do not reach the
  container or survive a restart. A custom endpoint goes through `LLM_*`. Do not
  describe agents as fully separated without saying the account is shared. So a
  fallback model (`runtime.fallback_models`) for an agent in a container needs
  its provider's login in `auth.json`; a provider defined only in `models.json`
  is one it cannot switch to (`impi doctor` says so). Its switch lines are in
  `impi agent logs <agent>`.
- **Re-run `impi agent sync`** after upgrading to this layout, and after any
  change to `RUNTIME_EXTENSIONS` (the names are written into each service).

## When something doesn't work

- **"not reachable" in the engine's log** — that agent's container is down.
  `impi agent logs <agent>`, then `impi start`.
- **An agent answers but has forgotten every conversation** — the migration was
  skipped (or, for idle ones only, `SESSION_RETENTION_DAYS` forgot them at
  startup — the engine log says so). `impi agent migrate <agent>` copies its session files into its own
  volume; the originals are still in the engine's data volume, so it is
  recoverable. This is the mistake to warn about BEFORE anyone turns the axis on.
- **An agent runs in the engine even though the axis is on** — it has no token,
  which means it was never synced. The engine names it at boot. `impi agent sync`.
- **Every tool call from one agent fails** — the tool server is still bound to
  loopback. The generated overlay sets it; a drop-in in `compose.d/` that names
  the engine service can override it back.
- **"protocol N, the engine speaks M"** — a half-finished update: the engine is
  on the new release, an agent's container on the old one. `impi update`
  rebuilds and recreates both (it recreates every service it rebuilt
  explicitly — podman-compose would otherwise keep a container whose
  definition did not change on the old image); if an update was interrupted,
  `impi agent sync` finishes the agents' half.
- **A skill will not load** — it is outside the two mounted roots (the agent's
  own directory and the shared library). An absolute path to somewhere else
  cannot work here; install it into the library instead.
- **A file the agent wrote will not send** — it wrote to `/tmp`, which
  `send_file` never sends from, in a container or not.
  `$AGENT_FILES_DIR` is the one to write to (its conversation's directory, at
  the default confinement level).
- **`Permission denied` inside the container** — the process is confined. Paths
  declared with `runtime.confinement_read` / `confinement_write` do not apply in
  a container of its own; give the agent `runtime.confinement: agent` or `off`.
- **"the confinement launcher … is missing"** — the agent image predates
  confinement. `impi agent sync` rebuilds it.
- **"a process may be given only its files to write, not 'shared'"** — the
  agent names `runtime.shared_dirs` but its image predates shared directories.
  `impi agent sync` rebuilds it and mounts the volume.
- **A skill behaves as if something were not configured** — it is reading a
  variable from the engine's environment. A runtime in its own container does
  NOT inherit that; it gets its container's environment plus what the engine
  grants per spawn (model settings, `AGENT_NAME`, `TOOL_URL`, `TOOL_TOKEN`,
  `AGENT_FILES_DIR`, the session id and its `TOOL_SESSION_PROOF`). `impi agent
  sync` writes `BROWSER_CDP_URL` when the browser is on; anything else — a
  variable an operator added to the `impi` service — has to be added to that
  agent's own service. This is the failure mode that announces nothing, so suspect it early.

## What you cannot do

Turn the axis on, run `impi agent sync`, or build anything. Those are the
operator's, on the host, and deliberately: reaching a container runtime from in
here would undo the separation the containers exist to create. You advise, you
write profiles, and you say which command to run.

The one exception is the operator's host, under `impi escape`: the wrapper is
on your PATH there, and `impi agent sync` is yours to run. Say what you are
about to run first — it builds images and restarts containers — then run it
and report what it printed.
