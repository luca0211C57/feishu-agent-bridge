# Architecture

![architecture](docs/architecture.png)

```mermaid
flowchart LR
  subgraph Feishu["Feishu / Lark group"]
    H["human"]
    B1["bot app: Claude"]; B2["bot app: Codex"]; B3["bot app: Grok"]
  end
  H -->|"@Codex ... / broadcast / DM"| B2
  subgraph Bridge["bridge process"]
    WS["WS child per app"]
    POLL["catch-up poller (REST)"]
    ING["ingest: dedupe, ack, route"]
    DB[("SQLite: messages, jobs, chats")]
    W["workers + prompt builder"]
    WD["wall-clock watchdog"]
  end
  B1 & B2 & B3 -.events.-> WS --> ING
  POLL --> ING
  ING --> DB --> W --> WD
  WD --> CLI["CLI backends: claude / codex / agy / dsh / grok"]
  W --> API["xai-api (Grok)"]
  W --> EXT["external-webhook agent"]
  CLI & API --> W
  W -->|"reply as that agent's own bot"| Feishu
  W -->|"reply contains @Other -> new job (hops+1)"| ING
```

## Why one bot app per agent

A Feishu bot never receives messages sent by other bots, and the group only shows who an `@` points at. To make
`@Codex` actually mean something, every agent gets its own bot identity, and the bridge does the routing itself:
`ingest` parses mentions **by agent name** from the message text, so any single app's copy of an event can fan out to
every agent mentioned. When an agent's reply contains `@Other`, the bridge enqueues a job for `Other` (relay), capped by
`hop_cap` so two agents cannot talk to each other forever.

## Message flow

1. **Receive.** One `lark-oapi` WebSocket client per app, each in its own process (the SDK keeps a module-global
   event loop). A parent supervisor restarts dead children. Children also report up/down, which speeds up polling.
2. **Catch-up poll.** WebSocket connections drop (keepalive ping timeouts, proxies). Events pushed during a gap are lost,
   so a poller lists the latest messages of every known chat through the REST API (interval `poll_sec`, `poll_fast_sec`
   while a connection is down, and immediately on every drop/reconnect). It has its own hard HTTP timeout, falls back
   across apps, and is restarted by a heartbeat watchdog if its loop goes stale.
3. **Ingest.** `message_id` is the idempotency key (WS and poller race freely). The message gets an instant ack
   reaction, attachments are downloaded into `<workdir>/inbox/`, then routing: `@Name` → that agent, `@all` → everyone,
   no mention → *broadcast* to everyone (each agent may answer exactly `[SKIP]` to stay silent), DM → that app's agent.
4. **Queue.** Jobs live in SQLite (`jobs` table) per agent. Queued jobs of one agent in one chat are *coalesced* into the
   newest one (the prompt lists the earlier triggers); a broadcast already superseded by a newer human message is dropped
   without running anything. On restart, a job that never produced a reply is re-queued, one that did is closed.
5. **Run.** A worker per local agent takes a slot (`max_parallel`, plus a free-memory guard), builds the prompt
   (`prompts.py`: role, team, routing rules, recent history), picks the model (`models.task` or `models.broadcast`) and
   timeout, and calls `backend.run_with_diff(req)`.
6. **Deliver.** The reply is chunked, `@Name` is turned into a real Feishu mention using ids learned from earlier
   events, and sent **as that agent's own bot** (falling back to the receiving app). For backends that touch the
   workspace, a before/after snapshot decides which new images/documents are uploaded to the chat.

## The backend contract

```python
class Backend:
    kind = "local"            # "local": run() blocks in a worker | "external": woken by webhook, replies later
    touches_workdir = False   # True: bridge diffs the workspace and posts new files
    def run(self, req: RunRequest) -> RunResult: ...   # MUST honour req.timeout as a wall-clock deadline
    def available(self) -> tuple[bool, str]: ...       # used by `python -m agent_bridge.doctor`
```

`RunRequest` carries `prompt` (everything, for CLIs), `system` and `user` (the same text split, for APIs), `model`,
`timeout`, `workdir` and a `broadcast` flag. `RunResult` is `(ok, text, status in {ok, timeout, error}, seconds, files)`.
Built-ins: `claude-cli`, `codex-cli`, `agy-cli`, `dsh-cli`, `grok-cli`, `xai-api`, `command`, `mock`,
`external-webhook`. A config value like `"backend": "mypkg.mymod:MyBackend"` loads your own class.

## External manager + deputy

An *external* agent (e.g. a hosted bot behind a webhook) can be the group manager. The bridge POSTs the job to it and the
agent answers later with `python -m agent_bridge.reply`. Because a webhook can return 200 and then never answer, a
deputy watchdog (every 15 s, state in SQLite) escalates a manager job that is still waiting after
`deputy_timeout_sec` (or whose webhook failed twice): it inserts a system note and queues the deputy with a
"you are taking over" prompt. Escalation happens at most once per job.

## Timeouts: the wall-clock watchdog

See `agent_bridge/procs.py`. `subprocess.communicate(timeout=…)` and `time.sleep()` count `CLOCK_MONOTONIC`, which does
not advance while the machine is frozen or throttled (cgroup freezer, VM pause, a sandbox that suspends idle boxes). In
production the "600 s" cap on one job ran for 3523 s, because the host was frozen for most of an hour and the timer
only saw the awake time. The fix has three parts:

1. an independent watchdog thread compares **`time.time()`** (wall clock) *and* `time.monotonic()` against the deadline
   every 0.5 s and fires on whichever passes first;
2. the kill is a real tree kill: SIGTERM to the process group, every descendant, and every process carrying the run's
   `FAB_JOB=<token>` environment variable (catches grandchildren that called `setsid()` and were re-parented), a 3 s
   grace, then SIGKILL of a re-scan;
3. the caller never blocks on pipes (reader threads, capped joins), so a stray grandchild holding stdout open cannot hang
   a job.

`tests/timeout_test.py` reproduces all of it, including a simulated 400 s freeze and a tree that ignores SIGTERM.
`xai-api` applies the same rule to HTTP (worker thread + wall-clock wait).

## State on disk

`FAB_DATA` (default `./data`): `config.json`, `apps.json`, `bridge.db` (WAL), `bridge.log`, `status.json` (rewritten
every 5 s for `python -m agent_bridge.health`). `FAB_WORKDIR` (default `./workspace`): the agents' shared working
directory. On start the bridge kills processes still carrying a `FAB_JOB` token (leftovers of a crashed run): run one
bridge per machine/user, or give each its own user.
