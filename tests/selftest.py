"""Offline self-test of the bridge pipeline: python tests/selftest.py   (no network, temp data dir, nothing is posted).
Feeds fake events through the real ingest path (ws payload shape + real messages-API response shape), the poller,
routing/dedupe/ack, parallel workers, per-agent models, deputy fallback, withdrawn-message fallback, status/health."""
import json, os, subprocess, sys, tempfile, threading, time

TMP = tempfile.mkdtemp(prefix="fabtest_")
os.environ["FAB_DATA"] = TMP; os.environ["FAB_WORKDIR"] = os.path.join(TMP, "workspace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CONFIG = {
    "user_name": "User", "manager": "Grok", "deputy": "Claude", "deputy_timeout_sec": 120,
    "agents": {
        "Claude": {"backend": "mock", "role": "Writing.", "models": {"task": "", "broadcast": "fast-claude"}},
        "Codex": {"backend": "mock", "role": "Data."},
        "Gemini": {"backend": "mock", "role": "Review.", "models": {"task": "deep-gem", "broadcast": "fast-gem"}},
        "DeepSeek": {"backend": "mock", "role": "Stats."},
        "Grok": {"backend": "external-webhook", "role": "Manager."},
    },
}
json.dump(CONFIG, open(os.path.join(TMP, "config.json"), "w"))

import logging
from agent_bridge import bridge as M, feishu as F, settings as S
from agent_bridge.backends import Backend, RunResult
from agent_bridge.fake import FakeApp, CHAT, ws_payload, api_item, mention
logging.getLogger("bridge").setLevel(logging.WARNING); logging.getLogger("feishu").setLevel(logging.ERROR)

FAILS = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond: FAILS.append(name)
def wait(cond, t=8.0):
    e = time.time() + t
    while time.time() < e:
        if cond(): return True
        time.sleep(0.05)
    return False

M.setup(require_apps=False, recover=False)   # never kill unrelated processes from a test
LOCAL = S.local_agents()
check("config: 4 local agents + 1 external", LOCAL == ["Claude", "Codex", "Gemini", "DeepSeek"] and S.AGENTS["Grok"].kind == "external", str(LOCAL))
for n in S.AGENTS:
    M.APPS[n.lower()] = FakeApp(n.lower(), n); M.AGENT_APP[n] = n.lower()
cfg = M.conf()
jobs = lambda trig: {r["agent"]: r["status"] for r in M.db().execute("SELECT agent,status FROM jobs WHERE trigger_id=?", (trig,))}
msg = lambda mid: M.db().execute("SELECT * FROM messages WHERE fs_msg_id=?", (mid,)).fetchone()
claude, codex = M.APPS["claude"], M.APPS["codex"]

# 1. ws path + broadcast routing + ack
t0 = time.time(); M.ingest("claude", ws_payload("om_1", "Hello team, let's look at the data"))
m = msg("om_1"); check("ws: message stored as the human user", m is not None and m["sender"] == "User")
check("ws: un-@'d message -> all 4 local agents queued + external waiting",
      jobs(m["id"]) == {"Claude": "queued", "Codex": "queued", "Gemini": "queued", "DeepSeek": "queued", "Grok": "waiting"}, str(jobs(m["id"])))
check("ack: instant reaction on the human message", wait(lambda: any(r[0] == "om_1" for r in claude.reactions), 2), "no reaction")
if claude.reactions: check("ack: uses configured emoji 'Get'", claude.reactions[0][1] == "Get")
check("ws: ingest->ack under 1s with fake API", (claude.reactions[0][2] - t0) < 1.0 if claude.reactions else False)
check("ws: create_time kept in meta (latency measurable)", json.loads(m["meta"]).get("ct", 0) > 0)

# 2. dedupe ws vs poll
n_jobs = M.db().execute("SELECT COUNT(*) FROM jobs").fetchone()[0]; n_react = len(claude.reactions)
M.ingest("codex", ws_payload("om_1", "Hello team, let's look at the data"))
check("dedupe: same message_id via second app creates nothing", M.db().execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n_jobs)
check("dedupe: no second ack", len(claude.reactions) == n_react)
M._ACKED.discard("om_race"); M.ack("claude", "om_race"); M.ack("codex", "om_race"); time.sleep(0.3)
check("ack: same event seen by two apps is acked once", sum(1 for k in ("claude", "codex") for r in M.APPS[k].reactions if r[0] == "om_race") == 1)

# 3. poller against the REAL messages-API response shape (regression: it once crashed iterating the dict)
claude.items = [api_item("om_1", "Hello team, let's look at the data"), api_item("om_p1", "message caught by the poller"),
                api_item("om_bot", "bot says", sender_type="app"), api_item("om_del", "withdrawn", deleted=True)]
M.register_chat(CHAT, "group", "claude")
ch = dict(M.db().execute("SELECT * FROM chats WHERE chat_id=?", (CHAT,)).fetchone())
try:
    got = M.poll_chat(ch, 5, 180); err = None
except Exception as e:
    got, err = -1, e
check("poller: handles API dict shape without exception", err is None, repr(err))
check("poller: ingests exactly the one missed human message", got == 1 and msg("om_p1") is not None and msg("om_bot") is None and msg("om_del") is None, str(got))
check("poller: source recorded as poll", json.loads(msg("om_p1")["meta"]).get("source") == "poll")
check("poller: second pass is a no-op", M.poll_chat(dict(ch, last_ts=ch["last_ts"]), 5, 180) == 0)
ch2 = dict(M.db().execute("SELECT * FROM chats WHERE chat_id=?", (CHAT,)).fetchone())
check("poller: cursor advanced", (ch2["last_ts"] or 0) > 0)
claude.fail_poll = True; codex.items = [api_item("om_p2", "caught via another app")]
check("poller: falls back to another app when the first fails", M.poll_chat(ch2, 5, 180) == 1 and msg("om_p2") is not None)
claude.fail_poll = False
class Junk(FakeApp):
    def call(self, method, path, **k): return {"items": ["str", None, 5]}
M.APPS["claude"] = Junk("claude", "Claude")
try: M.poll_chat(dict(ch2), 5, 180); ok = True
except Exception: ok = False
check("poller: non-dict items skipped, no crash", ok)
M.APPS["claude"] = claude

# 4. routing: direct @, case-insensitive names, no prefix collisions, @all
M.ingest("claude", ws_payload("om_2", "@Gemini look at this figure", mention("Gemini")))
check("routing: @Gemini only -> only Gemini", jobs(msg("om_2")["id"]) == {"Gemini": "queued"}, str(jobs(msg("om_2")["id"])))
check("routing: names are case-insensitive", M.mentions("ping @codex and @DEEPSEEK") == ["Codex", "DeepSeek"], str(M.mentions("ping @codex and @DEEPSEEK")))
check("routing: @Claudette is not @Claude", M.mentions("hi @Claudette") == [])
M.ingest("claude", ws_payload("om_3", "@_all"))
check("routing: @_all -> everyone", set(jobs(msg("om_3")["id"])) == set(S.AGENTS))

# 5. ws state tracking drives poll interval + immediate poll
M._POLL_NOW.clear(); M.WS.clear()
check("ws: unknown state counts as not-all-up (fast poll)", not M.ws_all_up())
for k in M.APPS: M.ws_status(k, "up")
check("ws: all up -> normal interval", M.ws_all_up())
check("ws: change triggers immediate poll", M._POLL_NOW.is_set())
M._POLL_NOW.clear(); M.ws_status("deepseek", "down")
check("ws: one down -> fast poll + immediate poll", (not M.ws_all_up()) and M._POLL_NOW.is_set())
for k in M.APPS: M.ws_status(k, "up")

# 6. workers: parallel across agents, correct models, instant delivery (backends replaced by a recording fake)
with M.db() as con: con.execute("DELETE FROM jobs")
calls = []; lock = threading.Lock()
class FakeBackend(Backend):
    def run_with_diff(self, req):
        with lock: calls.append((req.agent, req.model, req.timeout, time.time(), req.broadcast))
        time.sleep(1.0); return RunResult(True, f"{req.agent} got it", seconds=1.0)
for n in LOCAL: S.AGENTS[n].backend = FakeBackend(S.AGENTS[n])
M.start_workers(cfg)
posted_hooks = []
S.AGENTS["Grok"].backend.notify = lambda payload: (posted_hooks.append(payload) or 200)
t0 = time.time(); M.ingest("claude", ws_payload("om_4", "anyone there?"))
tid = msg("om_4")["id"]
check("workers: 4 agents answer within ~2s (parallel, cap=%d)" % cfg["max_parallel"],
      wait(lambda: sum(1 for a in LOCAL if any(r["sender"] == a for r in M.db().execute("SELECT sender FROM messages WHERE id>?", (tid,)))) == 4, 6) and time.time() - t0 < 3.0, f"{time.time()-t0:.1f}s")
check("workers: external agent webhook fired once with broadcast=True, role=manager",
      len(posted_hooks) == 1 and posted_hooks[0]["broadcast"] is True and posted_hooks[0]["role"] == "manager", str(len(posted_hooks)))
check("webhook payload tells the agent how to reply", "agent_bridge.reply --agent Grok" in posted_hooks[0]["reply_with"])
mdl = {a: m_ for a, m_, *_ in calls}
check("models: broadcast uses the configured fast models", mdl.get("Claude") == "fast-claude" and mdl.get("Gemini") == "fast-gem", str(mdl))
check("models: agent without a broadcast model falls back to its default (empty)", mdl.get("Codex") == "")
check("models: broadcast timeout capped", all(c[2] == cfg["broadcast_timeout_sec"] for c in calls))
check("workers: replies delivered to the chat", sum(len(M.APPS[k].sent) for k in ("claude", "codex", "gemini", "deepseek")) >= 4)
check("jobs: started recorded after slot acquired", all(r["started"] for r in M.db().execute("SELECT started FROM jobs WHERE status='done' AND agent!='Grok'")))
calls.clear(); M.ingest("claude", ws_payload("om_5", "@Gemini please review", mention("Gemini")))
check("models: assigned task uses the deep model and full timeout", wait(lambda: calls, 4) and calls[0][1] == "deep-gem" and calls[0][2] == cfg["timeout_sec"] and not calls[0][4], str(calls))

# 7. deputy fallback: external manager can't be woken -> deputy takes over; and the watchdog query
S.AGENTS["Grok"].backend.notify = lambda payload: 503
M.time.sleep = lambda s: None  # skip the retry pause
M.ingest("claude", ws_payload("om_6", "please organise today's tasks"))
tid = msg("om_6")["id"]
check("deputy: webhook failure (after retry) escalates to the deputy with a takeover note",
      wait(lambda: any(r["meta"] and "takeover_of" in r["meta"] for r in M.db().execute("SELECT meta FROM messages WHERE sender='system'")), 4))
jid = M.db().execute("SELECT id FROM jobs WHERE agent='Grok' AND trigger_id=?", (tid,)).fetchone()["id"]
check("deputy: escalated flag set exactly once", M.db().execute("SELECT escalated FROM jobs WHERE id=?", (jid,)).fetchone()[0] == 1)
wait(lambda: M.db().execute("SELECT COUNT(*) FROM jobs j JOIN messages m ON m.id=j.trigger_id WHERE j.agent='Claude' AND m.sender='system'").fetchone()[0] >= 1, 3)
n = M.db().execute("SELECT COUNT(*) FROM jobs WHERE agent='Claude'").fetchone()[0]; M.escalate(jid, "again")
check("deputy: second escalate is a no-op", M.db().execute("SELECT COUNT(*) FROM jobs WHERE agent='Claude'").fetchone()[0] == n)
S.AGENTS["Grok"].backend.notify = lambda payload: 200
M.ingest("claude", ws_payload("om_7", "one more"))
jid = M.db().execute("SELECT id FROM jobs WHERE agent='Grok' AND trigger_id=?", (msg("om_7")["id"],)).fetchone()["id"]
time.sleep(0.5)
with M.db() as con: con.execute("UPDATE jobs SET created=? WHERE id=?", (time.time() - cfg["deputy_timeout_sec"] - 5, jid))
with M.db() as con:
    stale = [r[0] for r in con.execute("SELECT id FROM jobs WHERE agent=? AND status='waiting' AND is_dm=0 AND hops=0 AND COALESCE(escalated,0)=0 AND created < ?", (cfg["manager"], time.time() - cfg["deputy_timeout_sec"]))]
check("deputy: watchdog query finds manager jobs older than %ss" % cfg["deputy_timeout_sec"], jid in stale)

# 8. replying to a withdrawn message falls back to a plain send
class W(F.App):
    def __init__(self): super().__init__("w", "Claude", "id", "sec"); self.paths = []
    def call(self, method, path, **k):
        self.paths.append(path)
        if path.endswith("/reply"): raise F.FeishuError(230011, "The message was withdrawn.")
        return {"message_id": "om_new"}
w = W(); r = w.send_markdown(CHAT, "hi", reply_to="om_gone")
check("withdrawn: reply target gone -> falls back to normal send", r == "om_new" and w.paths[-1] == "/im/v1/messages", str(w.paths))
check("feishu: base URL is configurable (Lark)", F.App("k", "a", "i", "s", base_url="https://open.larksuite.com").base == "https://open.larksuite.com/open-apis")

# 9. status file + health command
M.write_status()
st = json.load(open(M.STATUS_PATH))
check("status.json written with ws/poller/queue", {"ws", "poller", "queued", "running", "stalls"} <= set(st))
r = subprocess.run([sys.executable, "-m", "agent_bridge.health"], env=dict(os.environ, FAB_DATA=TMP), cwd=ROOT, capture_output=True, text=True, timeout=30)
check("health: runs and prints a verdict", r.returncode == 0 and "STATUS:" in r.stdout, r.stdout[-300:] + r.stderr[-300:])

print("\n%d failed" % len(FAILS) if FAILS else "\nALL PASSED"); print("temp dir:", TMP)
sys.stdout.flush(); sys.stderr.flush(); os._exit(1 if FAILS else 0)
