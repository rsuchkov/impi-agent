# gVisor: a sandbox per process

By default an agent's runtime process is held to its own files by Landlock:
rules this machine's kernel applies to the process
([security.md](security.md#one-agent-and-another)). gVisor is the other
mechanism. It does not replace those rules with stricter ones — it replaces
the kernel the process speaks to.

This page says what that buys, what it costs, where it works, and where it
does not.

## What the two mechanisms are

| | Landlock (default) | gVisor |
|---|---|---|
| what it is | rules of this machine's kernel on one process | a kernel of its own, in user space, between the process and this machine's |
| a file the process was not given | is there, and refused | does not exist |
| another process's environment in `/proc` | refused | not there: the process table is the sandbox's own |
| a fault in this machine's kernel | reachable — the process makes every system call directly | mostly out of reach — gVisor serves the calls itself and asks the host for a few dozen |
| the network | TCP ports, at any address | a network stack of its own: the internet, and of this machine only what is named |
| cost | a few tens of milliseconds at start, nothing after | file operations and process starts several times slower, and some tens of MB per process (measured below) |
| needs | Linux 5.13+ | `runsc` on the machine, user namespaces, `passt` for the sandbox's own network |
| inside an unprivileged container | works | does not start |

Landlock answers "what may this process touch". gVisor answers "what if the
process breaks the kernel". An agent with a shell runs commands a model wrote;
under Landlock those commands still reach this machine's kernel directly, and
one privilege-escalation fault in it is the way out. That is the case for
gVisor: a machine where people you do not trust can make an agent run code.

It is not the answer to everything. On a machine where the people talking to
the agents trust each other, Landlock already keeps one conversation from
another and costs nothing.

## Turning it on

It works where the engine runs on a machine or a VM as an ordinary user — not
in the compose install, whose containers hold no capability (below).

1. Install gVisor: unpack a release so that `runsc` and the `gvisor-bin/`
   directory beside it are together, and check the archive's sha512
   ([gvisor.dev](https://gvisor.dev/docs/user_guide/install/)). A release
   older than 2026-11-30 is refused: it lacks the fixes for a sandbox escape
   published that December. Keeping `runsc` current is the operator's job.
2. Install `passt` (the distribution's package), for the sandbox's own
   network.
3. Set, in the engine's configuration:

   ```bash
   RUNTIME_CONFINEMENT_MECHANISM=gvisor
   RUNTIME_GVISOR_BIN=/opt/gvisor/runsc     # or leave it: `runsc` on PATH
   ```

   The engine finds the program once, from its own directory and `PATH`, and
   starts it by its absolute path: a process's working directory is never
   searched for it.

4. Restart, and read the confinement line — at startup, or from `impi health`:

   ```
   confinement: gVisor release 20261228, network: sandbox; assistant=conversation; unconfined: support
   network: a sandboxed process has a network of its own — the internet, and of this machine only these on its loopback: …
   ```

The line is the result of starting a sandbox, not of finding a program: a
`runsc` that is present can still be refused by the machine.

**gVisor is never fallen back from.** Where a sandbox cannot start — `runsc`
missing or too old, no user namespaces, a security module in the way — a
confined agent's process does not start at all, and the line says why:

```
confinement: gVisor cannot hold a process here — runsc (gVisor) is not installed, or not on PATH; no confined agent's process the engine starts will start (RUNTIME_CONFINEMENT_MECHANISM=gvisor never runs one unconfined instead)
```

A process refused this way says the same on its stderr, after
`confinement:`, and ends with status 126. A `runsc` that is found and new
enough and still cannot make a sandbox speaks for itself: its own words on
stderr, its own status.

`impi health` counts that as a failure. An agent in
[a container of its own](agent-containers.md) is started there, not by the
engine: it still starts, and the line names it.

Landlock is different on purpose: it is the default nobody chose, so a kernel
without it warns and runs the process as it is. gVisor is a choice, and a
choice that silently did nothing would be worse than a refusal.

The confinement *level* is unchanged and means what it meant
(`RUNTIME_CONFINEMENT`, `runtime.confinement`): `conversation`, `agent` or
`off` decide which files a process is given; the mechanism decides what holds
it to them. One mechanism for the whole deployment.

The engine keeps each running sandbox's description under
`{DATA_DIR}/sandboxes`, a directory of its own per sandbox, removed when the
process ends; what a killed launcher left there is removed by the next one to
start. A description holds its process's environment, so the directory is the
engine user's alone, and a sandbox whose scope takes in `DATA_DIR` — by that
path or by a link to it — sees it empty. `runsc` itself, and the `passt` it
starts, run outside the sandbox with an environment of their own, not the
process's.

A signal the engine sends a sandboxed process (when it ends a session) is
delivered to the command inside, which ends as it would outside: by its own
handler, or by the signal.

## What a sandboxed process sees

The same paths it is given under Landlock — the system's programs and
libraries, its runtime, its profile and skills, its own conversation's memory
and files, its scratch `TMPDIR` and `HOME` — mounted into an otherwise empty
root. What is not mounted is not refused; it is absent.

A few things differ, and a skill can notice them:

- **It is root inside.** The process is user 0 of its sandbox, with no
  capability and no power over the machine; the files it writes belong, on the
  machine, to the engine's user. A program that behaves differently as root
  does so here. Claude Code refuses its ask-nothing mode to a root that was
  not told it is sandboxed; the engine tells it (`IS_SANDBOX=1`).
- **`/tmp` is the sandbox's own memory**, gone with the process. `TMPDIR` is
  still the scratch directory the engine gave it, on disk.
- **The model credential's directory** (pi's account) is a directory of the
  sandbox's own with the machine's files mounted into it read-only, as they
  were when the process started. Three things follow. The lock pi takes
  beside the credential is made in the sandbox and is private to it: two
  sandboxes do not wait for each other, which costs nothing while neither can
  write the credential. A file added to the machine's directory later is not
  seen until the next process; a file changed in place is. And what the
  directory holds that is not a plain file of its own is left out: an empty
  directory (a lock somebody held that instant), and a link that leads
  anywhere but into what the process may read and nobody's sandbox may write
  — a link into a directory some process writes is not followed, because its
  writer could point it elsewhere between the engine's look and the mount.
- **The kernel names itself `…-gvisor`** (`uname -r`), whatever the machine
  runs. Per gVisor's documentation some newer system calls answer "not
  implemented" (`io_uring` among them; Node falls back by itself).
- **A change made on the machine to a mounted file is seen, but not
  announced**: per gVisor's documentation, file-change notifications
  (`inotify`) fire only for changes made inside.
- **Landlock is not there.** A program that confines itself with Landlock
  inside the sandbox is told the kernel has none.
- **A link leads only where the sandbox goes.** Under Landlock a path may
  pass through any directory; only what it ends at is checked. In a sandbox a
  symbolic link is followed inside it, and one that leads through a directory
  the process was not given leads nowhere. The engine covers the common case:
  the program itself is started where it really is, and a command on `PATH`
  that is a link into what the process was given — a version manager's
  directory of links to `node`, say — keeps its name inside. A link of your
  own into a tree outside the scope (a virtual environment whose interpreter
  is linked from elsewhere) needs that tree declared too
  (`runtime.confinement_read`).
- **Where ports are carried in, the engine's Python installation is readable
  inside**: the forwarder (below) is the engine's own launcher, run by the
  engine's interpreter. It is the standard library, not the engine's packages
  or its configuration.
- **A `PATH` directory under `/tmp` keeps no names**: the links above are
  made in the sandbox's root, and its own `/tmp` lies over them. A path you
  declare under `/tmp` is still mounted there.

## The network

`RUNTIME_GVISOR_NETWORK` chooses.

**`sandbox`** (the default) is gVisor's own network stack, carried out of the
machine by `passt`. The process reaches the internet, on every port — and,
as probed, nothing of this machine directly: not its loopback, not its own
addresses. A database, a hub or another service listening on the machine is
out of reach unless its port is one of those carried in.

What the process was meant to reach on the machine is carried to it, and
nothing else of the machine is:

- the services its environment points it at by a loopback URL — `localhost`,
  `127.0.0.1` or `[::1]` (the tool server, the secret broker, a browser);
- a server named to it over its connection by such a URL;
- `RUNTIME_NETWORK_PORTS` (443 and 80 unless you say otherwise), on the
  loopback;
- the ports its profile names (`runtime.network_ports`) — also where the
  deployment restricts nothing, which is where Landlock ignores them.

A URL that names another machine carries nothing: its port is reached there,
over the internet, and not on this machine's loopback.

For each carried port a forwarder inside the sandbox listens on the
sandbox's loopback and passes the connection over a unix socket to the
launcher outside, which connects to the same port on the machine's loopback.
The URL the process was given still works. One difference shows: a carried
port nothing listens on at the machine accepts the connection and closes it,
where the machine itself would refuse.

Compared with Landlock's port rules this is stricter towards the machine and
looser towards the world: under Landlock a process connects to the named
ports at any address; here it connects to any port on the internet and to
the named ports alone on the machine. A service the process must reach on
the machine has to be addressed by loopback — one addressed by the machine's
own network address is not reachable.

Names: the sandbox is given a `resolv.conf` of its own, listing the machine's
IPv4 resolvers that are not on its loopback (a `systemd-resolved` stub at
`127.0.0.53` cannot be reached from inside; the real ones beside it are
used). Where every resolver is on the loopback, name one:
`RUNTIME_GVISOR_DNS=10.0.0.2`.

**`host`** is the machine's network as it is: its loopback, every port, every
address. No `passt`, no forwarder, nothing restricted — the startup line says
so with a warning. gVisor's own documentation calls this mode weaker, and it
is outside what they treat as a security boundary. Use it where `passt` is
not to be had and the kernel, not the network, is what you are guarding.

A process whose scope names no TCP at all (the `run_python` worker) gets no
network in either mode.

## What it costs

Measured on one machine, a workstation, with the default platform:

| | unconfined | gVisor |
|---|---|---|
| starting the sandbox | — | about 0.2 s (0.4 s with ports carried in) |
| `git status` in a small repository | 5 ms | 65 ms |
| a text search over it | 8–16 ms | 47–139 ms |
| creating 2000 small files | 26 ms | 224 ms |
| starting 300 processes | 167 ms | 513 ms |
| computing (pure Python) | 182 ms | 117 ms (no slower: the difference is noise) |

On that machine computation cost nothing, and file operations and process
starts cost from three to thirteen times more. On a turn it rarely shows —
the time is the model's — but an agent that installs dependencies or searches
a large tree will feel it. Memory: about 55 MB per sandbox beside the process
itself, and the launcher stays as its parent for as long as it runs.

`RUNTIME_GVISOR_PLATFORM` chooses how gVisor intercepts system calls:
`systrap` (its default, works in a VM) or `kvm` (needs `/dev/kvm`, meant for
bare metal). Measure before choosing `kvm`: on the machine above it was the
slower one.

## Where it does not work

**The compose install.** The engine's container, and each agent's, holds no
capability (`cap_drop: ALL`), and a sandbox does not start there. It can be
made to — as probed on podman, with `CAP_SYS_CHROOT` added and, on an SELinux
host, the container type `container_engine_t`; under Docker's default seccomp
profile not even then — but that loosens the box to tighten what is inside
it, and the engine does not ask for it. In the compose install the mechanism stays
Landlock, with [a container per agent](agent-containers.md) where agents must
be kept apart more firmly. With the gVisor mechanism set, an agent in a
container of its own is still held by Landlock there, and the confinement
line names it.

**Inside gVisor.** A sandbox does not start inside a sandbox.

## Kubernetes, and gVisor around the whole pod

On Kubernetes gVisor is usually applied the other way round: not per process,
by the engine, but around a pod, by the cluster — a `RuntimeClass` whose
handler is `runsc`, selected with `runtimeClassName`. That is a different
thing and it is worth being exact about what it does.

**The unit gVisor isolates is the sandbox — on Kubernetes, the pod.** Every
container and every process of one pod shares one gVisor kernel. gVisor
protects the node from the pod. It keeps nothing in the pod from anything
else in the pod.

**And Landlock is not there.** gVisor's kernel answers the Landlock system
calls with "not implemented". So an engine that runs inside a gVisor pod has
lost the thing that kept one conversation's process from another's: every
agent's process runs unconfined in there, whatever its level says, and the
per-process mechanism above does not start either. The engine knows when it
is inside gVisor and says so at startup and in `impi health`:

```
the engine itself runs inside a gVisor sandbox: the machine beneath is protected from it, and nothing keeps one conversation's process from another's in here — …
```

So, for an engine on Kubernetes:

| the agents | what holds |
|---|---|
| have no shell (typed tools only) | the tool allowlist; nothing a model wrote is executed |
| have a shell; the people talking to them trust each other | an ordinary pod: Landlock works there — the default seccomp profiles of containerd and CRI-O allow its calls in current releases — and keeps conversations apart. Check the node's kernel lists `landlock` in `/sys/kernel/security/lsm` |
| have a shell; the node must be protected from them | a gVisor pod — knowing that inside it conversations are not kept apart |
| have a shell, and serve people who must not reach each other | a sandbox per conversation: each conversation's process in a pod of its own. The engine does not do this yet |

The last row is the one a deployment with many users and a shell needs, and
it is not something a setting turns on: the process has to run somewhere
other than the engine's pod. The engine already starts a runtime process in
another container over a small host ([agent-containers.md](agent-containers.md)),
per agent; doing so per conversation, in a pod created for it, is the planned
next step. Until then, on Kubernetes, choose between the second and the third
row with open eyes — and keep credentials out of any pod where a model's code
runs.

## What was not tried

Honestly listed, so that nobody takes it for tested:

- **A whole turn with a real login was run under gVisor on pi only.** The
  `claude`, `codex` and `antigravity` programs start in a sandbox and the
  engine's own tests drive an ACP agent through one, but none of the three
  was taken through a turn with an account.
- **Codex's own read-only mode.** Codex narrows itself with Landlock, and
  inside a sandbox there is none. What the sandbox holds does not depend on
  it — the process still sees only what it was given — but whether Codex
  starts a turn in that mode there, or refuses to, was not tried.
- **Kubernetes.** Everything on this page about pods comes from gVisor's and
  Kubernetes' documentation and from one probe in a container; nothing here
  was run on a cluster.

## What it does not protect

- **What you mount and what you hand over.** A sandboxed process reads
  everything it was given: its files, its environment, the model credential.
  A sandbox does not make a secret inside it safe from the code inside it.
- **The far side of the network.** The process reaches the internet. gVisor
  restricts the machine's side.
- **The machine's resources.** The sandbox is started without control groups:
  nothing bounds its memory or its CPU beyond what bounds the engine's user.
- **gVisor's own faults.** It is software, and in 2026 it had a published
  escape in its default configuration. The version check refuses releases
  known to be affected; it cannot know about the next one.
- **Hardware side channels.** Not gVisor's claim, and not the engine's.

## For an application built on crucible

The mechanism is `crucible.confinement`: `Landlock` and `GVisor`, each turning
a `ProcessScope` and a command into the command line that holds it
(`launcher_command`). `Settings.confinement_mechanism()` builds the one the
settings name; build it once and hand the same one to everything that starts
a process:

- pi: `PiRuntime(mechanism=…)`, or `LocalHost(mechanism=…)` where you pass
  `hosts=` of your own;
- the other runtimes: `AcpRuntime(mechanism=…)`;
- the `run_python` worker: `ToolWiring.build_runner(confinement_mechanism=…)`.

Left out anywhere, processes there run under Landlock.

`ProcessScope` and the `ProcessScopes` port are unchanged but for one field:
`loopback_ports`, the ports of this machine's loopback the process is to
reach. `runtime_scope` adds to what your scopes name there the ports they let
it connect to (`tcp_ports`) and the loopback URLs in the process's
environment. Under Landlock they are among the ports allowed where ports
restrict; under gVisor they are what is carried in.

`mechanism.check_available()` starts a sandbox and raises
`MechanismUnavailable`, saying why, where none starts;
`mechanism.fails_closed` says whether a process is refused rather than run
unconfined; `crucible.confinement.inside_gvisor()` whether this process is
itself in a sandbox. An ACP adapter of your own gains one method,
`environment_as_root()`: what its program must be told to run as the root of
a sandbox — `{}` where being root makes no difference to it.
