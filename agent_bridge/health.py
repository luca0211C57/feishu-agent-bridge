"""python -m agent_bridge.health : one-screen status of the bridge (reads status.json, bridge.db, bridge.log; read-only)."""
import json, os, re, sqlite3, statistics, sys, time
from . import settings as S
DATA = S.DATA
CONF = S.conf()
USER = CONF["user_name"]
AGENT_NAMES = list(CONF.get("agents", {}))
EXT = [n for n, a in CONF.get("agents", {}).items() if a.get("backend") == "external-webhook"]
now = time.time()
hm = lambda t: time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"
ago = lambda t: f"{now - t:.0f}s ago" if t else "never"
bad = []

try:
    st = json.load(open(os.path.join(DATA, "status.json")))
except Exception as e:
    print("BRIDGE: status.json missing/unreadable (", e, ") -> is it running? scripts/start.sh"); sys.exit(2)
age = now - st["t"]
alive = os.path.exists(f"/proc/{st['pid']}") and age < 20
print(f"BRIDGE  pid {st['pid']}  up {int((now - st['started']) // 60)} min  status age {age:.0f}s  -> {'OK' if alive else 'NOT RESPONDING'}")
if not alive: bad.append("bridge not responding")

ws = st["ws"]; up = [k for k, v in ws.items() if v["up"]]
print(f"WS      {len(up)}/{len(ws)} connected: " + "  ".join(f"{k}={'up' if v['up'] else 'DOWN'}({ago(v['t'])})" for k, v in ws.items()))
if len(up) < len(ws): bad.append("ws not fully connected (poller covers: 4s interval)")

p = st["poller"]
print(f"POLLER  interval {st['poll_interval']}s  last ok {ago(p['last_ok'])}  ok={p['ok']} fail={p['fail']} caught-by-poll={p['ingested']}  loop {ago(p['loop_t'])}  err={p['last_err'] or '-'}")
if p["last_ok"] and now - p["last_ok"] > 60: bad.append("poller has no successful poll for >60s")

print("QUEUE   queued: " + (", ".join(f"{a}={n}" for a, n in st["queued"].items()) or "none")
      + " | running: " + (", ".join(f"{r['agent']}#{r['id']}({now - r['started']:.0f}s)" if r['started'] else f"{r['agent']}#{r['id']}(slot-wait)" for r in st["running"]) or "none")
      + " | external waiting: " + (", ".join(f"#{w['id']}({now - w['created']:.0f}s)" for w in st["waiting_external"]) or "none")
      + f" | parallel cap {st['max_parallel']}  free mem {st['mem_available_mb']} MB")
print(f"STALLS  {st['stalls']} since start" + (f"; last {ago(st['last_stall'])} ({st['last_stall_len']}s frozen)" if st["stalls"] else ""))

con = sqlite3.connect(f"file:{os.path.join(DATA, 'bridge.db')}?mode=ro", uri=True); con.row_factory = sqlite3.Row
hum = [r for r in con.execute("SELECT * FROM messages WHERE sender=? AND ts>? ORDER BY id", (USER, now - 3 * 3600,))]
rows = []
for m in hum:
    meta = json.loads(m["meta"] or "{}")
    ct = meta.get("ct") or 0
    ph = ",".join("?" * len(AGENT_NAMES)); ext = ",".join("?" * len(EXT)) or "''"
    r = con.execute(f"SELECT ts, sender FROM messages WHERE chat_id=? AND id>? AND sender IN ({ph}) "
                    f"AND (json_extract(meta,'$.reply_to')=? OR sender IN ({ext})) ORDER BY id LIMIT 1",
                    (m["chat_id"], m["id"], *AGENT_NAMES, m["id"], *EXT)).fetchone()
    rows.append((m["id"], m["ts"], (m["ts"] - ct) if ct else None, meta.get("source"), (r["ts"] - m["ts"]) if r else None, r["sender"] if r else None, m["text"][:24].replace("\n", " ")))
print("\nLAST USER MESSAGES (3h): id  time  ingest-delay(source)  first-reply-latency")
for i, t, d, src, lat, who, txt in rows[-6:]:
    print(f"  #{i} {hm(t)}  ingest {('%.1fs' % d) if d is not None else '?'} ({src})  first reply {('%.0fs by %s' % (lat, who)) if lat is not None else 'none yet'}  {txt!r}")
lats = [r[4] for r in rows if r[4] is not None]; dl = [r[2] for r in rows if r[2] is not None]
if lats: print(f"  first-reply latency: median {statistics.median(lats):.0f}s  max {max(lats):.0f}s   ingest delay: " + (f"median {statistics.median(dl):.1f}s  max {max(dl):.1f}s  (n={len(dl)})" if dl else "n/a (no data yet)"))
if dl and max(dl) > 60: bad.append(f"slow ingest seen (max {max(dl):.0f}s) -> ws gap, poller caught it")

js = [r for r in con.execute("SELECT agent, status, created, started, finished FROM jobs WHERE created>?", (now - 3 * 3600,))]
byag = {}
for j in js:
    if j["started"] and j["finished"]:
        byag.setdefault(j["agent"], []).append((j["started"] - j["created"], j["finished"] - j["started"]))
print("\nJOBS (3h): agent  n  queue-wait med/max  run med/max   errors")
for a, v in byag.items():
    errs = sum(1 for j in js if j["agent"] == a and j["status"] == "error")
    w = [x[0] for x in v]; r = [x[1] for x in v]
    print(f"  {a}  n={len(v)}  wait {statistics.median(w):.0f}/{max(w):.0f}s  run {statistics.median(r):.0f}/{max(r):.0f}s  errors={errs}")

tail = ""
try:
    with open(os.path.join(DATA, "bridge.log"), "rb") as f:
        f.seek(max(0, os.path.getsize(f.name) - 400000)); tail = f.read().decode(errors="ignore")
except OSError: pass
cut = time.strftime("%F %T", time.localtime(now - 1800))
lines = [l for l in tail.splitlines() if re.match(r"\d{4}-\d\d-\d\d \d\d:", l) and l[:19] >= cut]
cnt = lambda pat: sum(1 for l in lines if re.search(pat, l))
print(f"\nLOG (30 min): ws drops={cnt('ws \\S+ DOWN')}  poller errors={cnt('poller loop')}  send failures={cnt('send via .* failed')}  stalls={cnt('process stall')}  escalations={cnt('escalating job')}  webhook non-2xx={cnt('webhook non-2xx')}")
print("\nSTATUS: " + ("ALL GOOD" if not bad else "ATTENTION: " + "; ".join(bad)))
