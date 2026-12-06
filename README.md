# feishu-agent-bridge

**Put several coding agents into one Feishu / Lark group chat and have `@Name` actually route to the right one.**
Claude Code, Codex, Gemini (Antigravity), DeepSeek Harness, **Grok (xAI API or Grok Build CLI)**, any other CLI, or a
hosted agent behind a webhook: all behind one small, pluggable backend interface.

The maintainer runs the production version of this bridge for a multi-agent research team (one human, five agents, one
group chat, shared working directory). This repository is the generalised, config-driven extraction of it: no
hardcoded names, ids, paths or persona prompts; Grok is a first-class backend; the whole pipeline can be exercised
offline.

![architecture](docs/architecture.png)

## The problem

You want a group chat where a human can say "`@Codex` plot this, `@Gemini` review the legend, `@Grok` summarise", and the
agents can hand work to each other. Feishu makes that harder than it looks:

- A bot never receives other bots' messages, so agents cannot see each other. The bridge routes by agent **name** and
  relays `@Other` in a reply itself (with a hop cap so agents cannot loop forever).
- Each agent needs its own bot identity (own name and avatar in the chat), and Feishu's long-connection SDK is one event
  loop per app. The bridge runs one WebSocket child per app and supervises them.
- WebSocket connections drop, and events pushed during a gap are lost. A catch-up poller over the messages API fills
  the gaps; everything is deduplicated by `message_id`.
- Agent CLIs hang, spawn grandchildren, and run on machines that get frozen. A cap that uses the monotonic clock can
  silently stretch from 10 minutes to an hour. See [why the watchdog uses the wall clock](#why-the-watchdog-uses-the-wall-clock).

## Features

- `@Name` routing, `@all`, un-@'d **broadcast** (every agent may answer exactly `[SKIP]` to stay silent), DMs.
- Agent-to-agent relay, `hop_cap`, optional **manager** agent and **deputy fallback** if an external manager goes quiet.
- Per-agent job queue in SQLite, **coalescing** of queued jobs, stale-broadcast dropping, crash-safe re-queue, parallel cap
  and free-memory guard.
- Cheap models for triage (`models.broadcast`) and strong models for assigned work (`models.task`), with separate timeouts.
- Catch-up poller, instant ack reaction, "working" reaction, withdrawn-message fallback, chunked Markdown replies, real
  `@` mentions, image/document upload for files an agent creates in the workspace, inbound attachment download.
- `status.json` + `python -m agent_bridge.health`, `doctor`, an offline **dry run**, and an offline test suite.
- Feishu or Lark (`feishu_base_url`), English or Chinese prompts (`locale`).

## Quickstart

### 1. Try it with no credentials (about 5 seconds)

```bash
git clone <this repo> && cd feishu-agent-bridge
python3 -m venv venv && . venv/bin/activate && pip install -r requirements.txt
python -m agent_bridge.dryrun        # real routing/queue/relay pipeline, mock agents, fake Feishu
scripts/test.sh                      # compile check + selftest + backend tests + timeout test + dry run
```

The dry run prints a short conversation ([`docs/dryrun-transcript.txt`](docs/dryrun-transcript.txt)): a broadcast
(one agent chooses `[SKIP]`), a manager that hands a task to another agent with `@`, and a direct mention.

### 2. Run it for real

1. **Create one Feishu custom app per agent** (open.feishu.cn, or open.larksuite.com for Lark). For each: enable the
   *Bot* capability; scopes `im:message`, `im:message:send_as_bot`, `im:message.group_at_msg:readonly`,
   `im:message.p2p_msg:readonly`, `im:resource`, and `im:message.reactions:write_only` (for the working/ack reactions);
   *Events and callbacks* → *Receive events through long connection* → add `im.message.receive_v1`; publish a version.
   Name each bot exactly like its agent (a suffix like `Claude (CC)` is fine). Add all bots to the group.
2. **Configure.**
   ```bash
   mkdir -p data && cp config.example.json data/config.json && cp apps.example.json data/apps.json
   cp .env.example .env     # fill in secrets; keep it out of git (it is in .gitignore)
   $EDITOR data/config.json data/apps.json
   set -a; . ./.env; set +a
   python -m agent_bridge.doctor        # checks every backend binary / key and every app entry; no network calls
   ```
3. **Start.** `scripts/start.sh` (supervised, logs to `data/bridge.log`), `scripts/reload.sh` after editing config,
   `scripts/stop.sh`, `python -m agent_bridge.health` for a one-screen status.

Secrets can sit in `apps.json` (`app_secret`) or, better, come from the environment (`app_secret_env`).

## Adding Grok

Two ways; both are ordinary backends, usable for any agent slot, including the manager.

**xAI API** (`xai-api`): no CLI to install.

```bash
export XAI_API_KEY=...        # from console.x.ai
```
```json
"Grok": {
  "backend": "xai-api",
  "role": "Group manager: breaks tasks down, assigns with @, summarises.",
  "models": {"task": "grok-4.7", "broadcast": "grok-4.20-0309-non-reasoning"},
  "options": {"api": "responses", "api_key_env": "XAI_API_KEY", "store": false}
}
```

- Defaults to xAI's **Responses API** (`POST https://api.x.ai/v1/responses`, the primary text API); set
  `"api": "chat"` for the OpenAI-compatible Chat Completions endpoint (`/v1/chat/completions`, which xAI now labels
  deprecated). `base_url` or `$XAI_BASE_URL` points it elsewhere (proxy, test server).
- The instruction block is sent as `instructions` / the system message, the channel history as the user input.
  `store: false` asks xAI not to retain the conversation.
- Retries 429/5xx with backoff; clear errors for 401/403; the key is only read from the environment and never logged.
- It is text in, text out: no file tools. Pair it with CLI agents for work that needs the workspace, which is what the
  manager role in the example does (it plans and delegates).

**Grok Build CLI** (`grok-cli`): if the `grok` binary is on `PATH`, `"backend": "grok-cli"` runs it headless
(`grok --prompt-file <tmp> --always-approve [--model M]`), with the full workspace tooling. The prompt goes through a
file so it can never be parsed as an option. If your CLI version differs, override with `options.args` / `options.extra_args`
/ `options.bin`.

Both are covered by offline tests (a local stub xAI server and a fake `grok` executable). Mixing is fine: one `Grok`
manager on the API plus CLI agents is the shipped example.

## Configuration

`data/config.json` (read on every use; agents/apps need `scripts/reload.sh`):

| key | default | meaning |
|---|---|---|
| `user_name` | `User` | label of the human in history; agents address them by it |
| `locale` | `en` | `en` or `zh`: language of prompts and notices |
| `manager` / `deputy` | `""` | manager assigns work in groups; deputy covers an *external* manager that stays silent |
| `deputy_timeout_sec` | 120 | wait before the deputy takes over |
| `timeout_sec` / `broadcast_timeout_sec` | 600 / 120 | wall-clock cap for assigned work / for un-@'d triage |
| `max_parallel` | 4 | concurrent agent runs (`min_free_mb` waits while memory is low; 0 disables) |
| `hop_cap` | 4 | max agent→agent @ chain length |
| `context_messages` | 20 | history lines in each prompt |
| `reaction` / `ack_reaction` | `OnIt` / `Get` | "working" and "received" emoji |
| `poll_sec`, `poll_fast_sec`, `poll_overlap_sec`, `poll_timeout_sec`, `poller_stale_sec` | 8, 4, 180, 12, 90 | catch-up poller tuning |
| `feishu_base_url` | `https://open.feishu.cn` | `https://open.larksuite.com` for Lark |
| `agents` | `{}` | see below |

Per agent: `"<Name>": {"backend": ..., "role": "...", "models": {"task": "", "broadcast": ""}, "options": {...}}`.
`role` goes into every agent's prompt (the text before the first `.` is the short team description). Empty model = the
backend's default. `options.timeout_sec` overrides `timeout_sec` for that agent.

`data/apps.json`: `{"<key>": {"agent": "<Name>", "app_id": "...", "app_secret": "..." | "app_secret_env": "VAR"}}`.

| backend | kind | options |
|---|---|---|
| `claude-cli` | local | `bin`, `args`, `extra_args` (default `-p --permission-mode bypassPermissions`, prompt on stdin) |
| `codex-cli` | local | same (default `exec --dangerously-bypass-approvals-and-sandbox`, answer read from `-o` file) |
| `agy-cli` | local | same (Antigravity/Gemini; also passes `--print-timeout`) |
| `dsh-cli` | local | same (DeepSeek Harness, headless profile) |
| `grok-cli` | local | same (`--prompt-file`, `--always-approve`) |
| `xai-api` | local | `api`, `base_url`, `api_key_env`, `store`, `max_output_tokens`, `temperature`, `system_extra` |
| `command` | local | `argv` with `{prompt} {model} {timeout} {workdir}`, `stdin` |
| `mock` | local | `delay`, `reply`, `skip_broadcast`, `mention`, `mention_when`, `fail`, `hang` |
| `external-webhook` | external | `url_env`, `secret_env` (default `<NAME>_WEBHOOK_URL` / `_SECRET`); replies via `python -m agent_bridge.reply` |
| `"pkg.mod:Class"` | any | your own subclass of `Backend` |

### Writing a backend

```python
from agent_bridge.backends import Backend, RunResult

class Echo(Backend):
    def run(self, req):                       # req.prompt / .system / .user / .model / .timeout (wall-clock!) / .workdir
        return RunResult(True, f"{req.agent} says: {req.user[-80:]}")
```
Config: `"backend": "mypkg.echo:Echo"`. For subprocesses use `procs.run_process`; it already enforces the deadline.

## Why the watchdog uses the wall clock

`subprocess.communicate(timeout=…)`, `Thread.join(timeout)`, `time.sleep` and `requests` timeouts are all driven by
`CLOCK_MONOTONIC` (or per-socket idle timers). On a machine that is frozen or throttled (container freezer, VM pause,
a sandbox that suspends idle boxes, a closed laptop) the monotonic clock stops, so a "600 s" cap only counts the time
the machine was awake. This happened in production: one job ran 3523 s against a 600 s cap after the host stalled for
most of an hour, then others followed. `time.time()` keeps running, so the fix is:

- one independent watchdog thread per run compares the **wall clock** (and, as a backstop, the monotonic clock) with the
  deadline and fires on whichever passes first;
- on expiry it kills the whole tree (SIGTERM to the group, all descendants and every process carrying the run's
  `FAB_JOB` token, 3 s grace, then SIGKILL), including `setsid()` grandchildren;
- the caller never waits on pipes, so a stray grandchild holding stdout cannot hang the job.

`python tests/timeout_test.py` reproduces it deliberately (simulated 400 s freeze, SIGTERM-ignoring trees, setsid
grandchildren). A frozen-box job is killed at the user's wall-clock deadline, which may mean it got less CPU time than
`timeout_sec`; that is the intended trade.

## Security notes

- Local CLI agents run **non-interactively with their permission prompts disabled** (that is the only way to let them
  edit files from a chat). Treat everyone in the group as someone who can run commands as the bridge user: use a
  dedicated OS user/container, keep the group private, and point `FAB_WORKDIR` at a directory you can afford to lose.
- Secrets: `apps.json`, `config.json`, `.env`, `bridge.db` (it stores chat text) and logs are in `.gitignore`. Prefer
  `*_env` fields over secrets in files; files are created with `umask 077` by `scripts/run.sh`.
- Agent output is posted to the chat verbatim; workspace files are only uploaded when the agent created/changed them
  during that run (and not from `inbox/`).

## Testing

`scripts/test.sh` needs no credentials, CLIs or network and checks: Python compile; the full ingest/route/queue/worker/
deliver/relay pipeline against fake Feishu apps using the real WebSocket-payload and messages-API response shapes
(dedupe, poller regression, ack, routing, per-agent models, parallelism, deputy fallback, withdrawn-message fallback,
status/health); the xAI backend (both APIs, auth error, retry, wall-clock timeout) against a local stub server; each CLI
adapter's argv/stdin handling with fake executables; config validation; and the timeout/tree-kill tests.

## Project layout

```
agent_bridge/  bridge.py (core) · backends/ (base, cli, xai, mock, external) · procs.py (watchdog) · prompts.py
               feishu.py (REST) · settings.py · i18n.py · reply.py · health.py · doctor.py · dryrun.py · fake.py
tests/         selftest.py · test_backends.py · timeout_test.py
scripts/       start / stop / reload / run / test            docs/  diagram + dry-run transcript
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for the message flow and design decisions, and [CONTRIBUTING.md](CONTRIBUTING.md).

## Status

Alpha (0.1). Python 3.10+ (developed on 3.13), Linux (the process-tree kill reads `/proc`; on other systems the bridge runs but orphan
cleanup is best-effort). The Feishu event/REST layer, poller, queue, deputy fallback and watchdog are the code that has
run in production; the backend interface, config-driven agents, xAI/Grok adapters, locale support and dry-run are new in
this extraction and covered by the offline tests above.

## License

MIT, see [LICENSE](LICENSE).
