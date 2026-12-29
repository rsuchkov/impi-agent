# Scheduled and recurring tasks

"Remind me in two hours." "Every weekday at nine, summarize what came in
overnight." A task is a prompt plus a schedule, kept in the engine's database and
run in the conversation it was created in.

## Creating one

**In chat.** Ask the agent; it has `schedule_task` and answers with the next few
fire times, so a misunderstanding surfaces immediately:

> — every weekday at 9, go through my inbox and tell me what needs an answer
>
> — Done. **inbox** runs at 09:00 on weekdays (Europe/Belgrade). Next three:
>   Mon 10 Aug 09:00, Tue 11 Aug 09:00, Wed 12 Aug 09:00.

It also has `list_tasks`, `pause_task` and `cancel_task`. An agent only ever sees
and touches **its own** tasks, and through the tools only **this conversation's**:
a name is unique within a conversation, so two people may each have a "check
the pipeline" in their own direct messages; a conversation holds
`SCHEDULER_MAX_TASKS_PER_CONVERSATION` tasks, an agent `SCHEDULER_MAX_TASKS_PER_AGENT`
in all. The task is the person's whose turn asked for it, not whoever last
wrote in the conversation. A one-off that has run (or was missed, or was
interrupted with the engine) is finished: it holds neither its name nor a place
in the limits — the same name may be asked for again the next day — and stays
listed as history until its row goes, with its runs, `SCHEDULER_TASK_RETENTION_DAYS`
after it finished.

**From a terminal.** `impi task add` needs the conversation named outright — the
CLI takes part in no turn, so it cannot guess which one you mean — and has no
person behind it: its turns run under nobody's id, and an admission rule that
wants a person ends them `not_admitted`. `impi sessions delete` takes a
conversation's tasks with it:

```bash
impi task list                      # everything, with the next run time
impi task add --agent assistant --conversation dm1 \
    --name inbox --prompt "go through my inbox" --schedule "0 9 * * 1-5"
impi task show inbox                # the prompt, the settings, the counters
impi task runs inbox                # what happened, and why
impi task pause inbox               # …and `resume`
impi task run-now inbox             # ask the engine to run it at once
impi task rm inbox                  # the task and its run history go
impi task status                    # is the scheduler alive, what is next
```

**In chat, with buttons.** `/tasks` lists the tasks you set — in every
conversation, of every agent — with pause/resume, run-now and details beside
each one; everyone's is the operator's view, `impi task list`. Register the slash command the same way as
`/skills` (see [commands.md](commands.md)); rename it with `TASKS_COMMAND` if the
word is taken. With `SCHEDULER_ENABLED=false` the command still answers — it says
scheduling is off rather than handing the word to an agent.

## Writing a schedule

| Form | Example | Means |
|---|---|---|
| delay | `in 2h`, `90m`, `1h30m` | once, that far from now |
| moment | `2026-08-09T09:00` | once, then; a bare time is read in the task's zone |
| interval | `every 15m`, `every 1d` | from now on, that often (at least 60s) |
| cron | `0 9 * * 1-5`, `cron: */30 * * * *` | five fields, in the task's zone |

Times belong to a **zone**, not to the server: pass `timezone` (an IANA name like
`Europe/Belgrade`) or set `SCHEDULER_TIMEZONE` once. The container itself runs in
UTC, which is why a default matters.

A cron expression keeps its wall-clock time across a daylight-saving change —
`0 9 * * *` is 09:00 in both halves of the year. An interval is an absolute
duration, so `every 24h` stays 24 hours and its local time shifts. On the day the
clocks go forward, a time that does not exist (02:30, say) runs at the end of the
gap; on the day they go back, a time that happens twice runs once.

## What a run does

Three modes — two a person chooses per task, one a program opens:

- **`turn`** (default) — a turn opens in the task's conversation, with that
  conversation's memory and the agent's tools; the task's text is quoted to the
  model as data — the task's name, who set it and when — not as the person's
  words, since the model wrote it when the task was set. The reply lands
  there, and you can just answer it. Before the turn, the application may be
  asked who the person is now (a hook; [building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md))
  and may refuse. For an agent on the http gateway the
  turn opens on the hub like a posted message would, with a journal the client
  reads (`startedBy: "engine"`) — see [http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md).
- **`prompt`** — a fresh run with no history, whose answer the scheduler posts.
  Cheaper and repeatable; use it for polls and digests that shouldn't drag the
  whole thread into the model. The prompt goes to the runtime as written: on
  an agent on any other runtime one starting with `/` is refused — with
  `runtime.session_control` on as well, since the model may have written it
  and only a person's message runs as the runtime's own command
  ([creating-agents.md](creating-agents.md#what-turning-it-on-costs)).
- **`watch`** — opened by a program, not by a person: the application is
  waiting for something outside the conversation (a pipeline, a review, a
  ticket) and wants the agent back in it when that has happened. Every period
  the scheduler asks the application's hook about the watch's key — a cheap
  check, no model involved, so it may run every 15 seconds — and nothing is
  recorded while the answer is "not yet". When it is "done", the agent gets
  **one** turn in the conversation with the report as an event, and the task
  is finished; when the application says there is nothing left to wait for,
  the task ends with a `gone` row and no turn; when the wait runs out
  (`until`), the agent gets a turn saying nothing happened. The person sees
  it in the list (`impi task show` prints what it watches and until when); see
  "Turns the engine starts" in [building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md) for
  the application side.

Tasks are spread out by a small per-task offset derived from the task's id, so a
dozen tasks written `0 9 * * *` don't all spawn a subprocess on the same second.
The listing shows the honest time, not the offset one.

**A task starts in its own second.** Each pass reads one tick ahead and then
sleeps until the next occurrence rather than on a fixed grid, so `SCHEDULER_TICK_S`
is the longest the ticker ever waits, not the resolution of a schedule. Two
things it does not buy: an interval still cannot be shorter than 60 seconds, and
what the task then costs — starting the runtime and waiting for the model — is
seconds to tens of seconds of its own. The scheduler decides when a run BEGINS.

## When something goes wrong

A failure is never silent, and never said twice. In `turn` mode the agent's own
turn already posts about a timeout or an error, so the scheduler stays quiet
about those; everything else it reports itself:

| The run says | What happened |
|---|---|
| `ok` | the agent answered (or posted a widget — that IS the answer); an answer the model's length limit ended counts, the notice said so |
| `empty` | the turn produced no text and no call that reaches a person (nothing at all, or only lookups) |
| `timeout` | the turn ran past its time limit, the model stalled, or the engine was full; the conversation got a notice saying which |
| `error` | the runtime failed |
| `deadline` | it outlived `SCHEDULER_RUN_DEADLINE_S`; the turn may still finish |
| `interrupted` | the engine running it stopped mid-run — reported when it comes back, or by another replica on its next tick; a one-off is finished by it, a recurring task's occurrence still inside its window runs again once, now (`trying again now`), as a run of its own |
| `no_agent` | the agent is not running: no profile, or no token |
| `no_conversation` | there was nowhere to post the result |
| `missed` | too late to be worth running, or the task said not to catch up — or the conversation stayed busy for the whole window |
| `busy` | the conversation had a turn running when the task came due; tried again a tick later while the task's window — counted from the first attempt — lasts, and not counted as a failure |
| `refused` | the application would not have the turn run (the person who asked is gone, say); the person was told why, in the application's words. Refused for good, the task ended, and it is not a failure; refused for now (a system the check needed did not answer), this occurrence is skipped, the schedule goes on, and the skip counts as a failure — so a task the check never lets through is paused after `SCHEDULER_MAX_FAILURES` of them and says so |
| `overlap` | the previous run was still going when this one came due |
| `cancelled` | shut down, or the task was removed mid-run |
| `stopped` | a person stopped the run's turn (`/stop`, the panel's Stop button); said in the conversation by the turn itself, and not counted as a failure |
| `gone` | a watch ended because there was nothing left to wait for — the application said so (or no hook was wired to ask) |
| `not_admitted` | the application did not let the run's turn happen, or the agent's daily `runtime.budget` is spent (`budget_spent`) (`turn` mode only: the run comes in under the task creator's id with no session of theirs, and the application's rule may want a person signed in; a `prompt`-mode task runs no turn and is not asked); nothing ran, and not counted as a failure |

Per task, `notify` chooses how loud this is: `failures` (default), `always` (also
confirm good runs) or `never`. After **five failures in a row** a task is paused
and says so once — a broken task should stop burning turns.

**Missed runs.** If the engine was down at the due time, the task catches up
**once** — never once per missed interval — and only if the delay is within its
grace window (half the period, between two minutes and two hours; fifteen minutes
for a one-off). Later than that it is recorded as `missed`, with the reason, and
moves on to the next occurrence. A task where a late run is worse than no run can
say `on_missed: skip`: a late occurrence is recorded as missed instead of caught
up, while one seen on time runs as always. Nothing catches up in the first minute
after a restart, so a restart cannot turn into a burst.

## What survives what

- **A restart mid-run.** The run row exists before the work starts, so the next
  start finds it, marks it `interrupted` and tells you. A one-off's occurrence
  is not re-run: a turn may already have sent an email through a tool, and a
  silent repeat is worse than an honest report. A recurring task's occurrence
  still inside its window (half the period, between two minutes and two hours)
  is run again once, now — a weekly report should not wait a week for a
  restart — the notice saying so, and the run marked `retry` in the history;
  a retry lost too is not tried again. With `SCHEDULER_DRAIN_S` a stopping
  engine first lets what is in flight finish for that long, then cancels.
- **Two engines on one database.** A task is claimed with a compare-and-swap and
  the store refuses a second row for the same occurrence, so nothing fires twice;
  a finished run's notice is claimed the same way, so it is said once.
- **Several replicas.** A run names the replica running it, and is lost with
  that replica's lease — not with another replica's restart: another replica
  starting beside a live one closes nothing of its, and finds the run of a dead
  one on its next tick. A due task runs where its conversation lives: a replica
  takes a task whose conversation is free, lapsed or its own, and leaves a live
  replica's to it (`owns`, the application's rule, in
  [building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)); a task nobody owned for three
  ticks runs wherever it is seen, so no rule can starve it.
- **`impi update`.** Tasks and their history live in the same volume as the rest
  of the engine's state.

## Is it running?

An idle scheduler and a dead one look the same from outside, so the ticker
records a heartbeat at the end of every pass:

```bash
impi task status
# ✔ scheduler alive: tick #421 6s ago, 0 run(s) in flight; next inbox at 2026-08-10 07:00 (UTC)
```

`impi doctor` asks the same question, and `/tasks` puts the answer above the
list. `never` means no tick was ever recorded, `stale` that the loop stopped,
`absent` that `SCHEDULER_ENABLED` is off — off on purpose is not a failure.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `SCHEDULER_ENABLED` | `true` | off = no ticker, and no agent gets the scheduling tools |
| `SCHEDULER_TICK_S` | `20` | the LONGEST the ticker waits between passes; it wakes sooner when something falls due sooner |
| `SCHEDULER_TIMEZONE` | `UTC` | the zone a task's schedule is read in unless it names one |
| `SCHEDULER_MAX_CONCURRENT` | `2` | scheduled runs at once (the runtime allows 4 sessions in total) |
| `SCHEDULER_RUN_DEADLINE_S` | `900` | stop waiting on a run after this |
| `SCHEDULER_STARTUP_GRACE_S` | `60` | let the gateways log in before catching anything up |
| `SCHEDULER_MAX_FAILURES` | `5` | failures in a row before a task is paused |
| `SCHEDULER_MAX_TASKS_PER_AGENT` | `50` | a limit on how many an agent may create |
| `SCHEDULER_MAX_TASKS_PER_CONVERSATION` | `20` | a limit on how many one conversation may hold |
| `SCHEDULER_DRAIN_S` | `0` | at shutdown, how long a run in flight may finish before it is cancelled (keep it under the pod's grace period) |
| `SCHEDULER_TASK_RETENTION_DAYS` | `30` | how long a finished task stays listed before it goes with its runs (checked at start and hourly) |
| `TASKS_COMMAND` | `tasks` | the slash command `/tasks` binds to |
