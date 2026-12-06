"""Bridge core: one long-connection (WebSocket) process per Feishu app, a shared SQLite history, per-agent job
workers that call pluggable backends (CLIs / APIs / mocks), a catch-up poller for dropped events, and in-bridge
agent-to-agent @ relay (Feishu bots cannot see each other's messages)."""
import json, logging, multiprocessing as mp, os, re, sqlite3, sys, threading, time
from datetime import datetime
from . import procs as P, prompts, settings as S
from .backends import RunRequest
from .feishu import App, FeishuError
from .i18n import set_locale, t

DATA, DB, STATUS_PATH = S.DATA, S.DB_PATH, S.STATUS_PATH
conf = S.conf
SHAREPOINT_RE = re.compile(r"sharepoint\.com|onedrive\.live\.com|1drv\.ms", re.I)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", stream=sys.stderr)
log = logging.getLogger("bridge")

APPS = {}  # key -> App
CREDS = {}  # key -> (app_id, app_secret)
AGENT_APP = {}  # agent name -> app key
_lock = threading.RLock()
_wake = {}
_sem = None
WS = {}  # app key -> {"up": bool, "t": last change}; fed by the ws children via the event queue
_POLL_NOW = threading.Event()  # set on any ws drop/reconnect -> poller runs immediately
_HEALTH = {"started": time.time(), "last_stall": 0, "last_stall_len": 0, "stalls": 0}
STATUS_PREFIX = "\x00status:"





def db():
    con = sqlite3.connect(DB, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db(recover=True):
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, fs_msg_id TEXT UNIQUE,
            sender TEXT, text TEXT, ts REAL, meta TEXT DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, chat_id TEXT, is_dm INTEGER,
            trigger_id INTEGER, hops INTEGER, via_app TEXT, status TEXT, created REAL, started REAL, finished REAL,
            error TEXT, reaction TEXT, UNIQUE(agent, trigger_id));
        CREATE TABLE IF NOT EXISTS chats(chat_id TEXT PRIMARY KEY, chat_type TEXT, app TEXT, last_ts REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS ids(app TEXT, name TEXT, open_id TEXT, PRIMARY KEY(app, name));
        CREATE INDEX IF NOT EXISTS msg_chat ON messages(chat_id, id);
        CREATE INDEX IF NOT EXISTS job_st ON jobs(agent, status, id);
        """)
        cols = [r[1] for r in con.execute("PRAGMA table_info(jobs)")]
        if "reaction" not in cols: con.execute("ALTER TABLE jobs ADD COLUMN reaction TEXT")
        if "escalated" not in cols: con.execute("ALTER TABLE jobs ADD COLUMN escalated INTEGER DEFAULT 0")
        if not recover: return
        P.kill_orphans()
        # Re-queue only work that never produced a reply; otherwise mark done (safe reload mid-run).
        con.execute("""UPDATE jobs SET status='queued', started=NULL WHERE status='running'
                       AND NOT EXISTS (SELECT 1 FROM messages m
                         WHERE m.sender=jobs.agent AND json_extract(m.meta,'$.reply_to')=jobs.trigger_id)""")
        con.execute("UPDATE jobs SET status='done', finished=?, error='interrupted after reply' WHERE status='running'",
                    (time.time(),))


def _secret(v, field):
    """Credential from the file, or from the env var named in "<field>_env"."""
    return v.get(field) or os.environ.get(v.get(field + "_env") or "", "")


def load_apps():
    """apps.json: {"<key>": {"agent": "<agent name>", "app_id": ..., "app_secret": ... | "app_secret_env": "VARNAME"}}.
    Every agent that should speak in Feishu needs its own app (its own bot identity)."""
    try:
        with open(S.APPS_PATH, encoding="utf-8") as f: raw = json.load(f)
    except FileNotFoundError:
        return {}
    for key, v in raw.items():
        agent = v.get("agent")
        app_id, secret = _secret(v, "app_id"), _secret(v, "app_secret")
        if agent not in S.AGENTS or not app_id or not secret:
            log.warning("skip app %s (unknown agent %r or missing credentials)", key, agent); continue
        APPS[key] = App(key, agent, app_id, secret, base_url=conf()["feishu_base_url"]); AGENT_APP[agent] = key
        CREDS[key] = (app_id, secret)
    return raw


def ws_child(key, app_id, app_secret, q, domain="https://open.feishu.cn"):
    import lark_oapi as lark
    ppid = os.getppid()
    def _watch_parent():  # die with the bridge (e.g. ./reload.sh) so no stale connection lingers
        while os.getppid() == ppid: time.sleep(2)
        os._exit(0)
    threading.Thread(target=_watch_parent, daemon=True).start()
    def on_msg(data):
        q.put((key, lark.JSON.marshal(data)))
    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(on_msg)
               .build())
    print(f"{datetime.now():%F %T} [ws:{key}] starting long connection", file=sys.stderr, flush=True)
    lark_log = logging.getLogger("Lark")
    lark_log.propagate = False  # SDK has its own handler; avoid double lines

    class _State(logging.Handler):  # report connection state to the parent (health + immediate catch-up poll)
        def emit(self, rec):
            try:
                t = rec.getMessage(); st = None
                if "disconnected to" in t or "receive message loop exit" in t or "ping failed" in t or "trying to reconnect" in t:
                    st = "down"
                elif "connected to" in t:
                    st = "up"
                if st: q.put((key, STATUS_PREFIX + st))
            except Exception:
                pass
    lark_log.addHandler(_State())
    lark.ws.Client(app_id, app_secret, event_handler=handler, log_level=lark.LogLevel.INFO, domain=domain).start()


def supervise_children(q):
    ctx = mp.get_context("spawn"); procs = {}
    while True:
        for key in APPS:
            p = procs.get(key)
            if p is None or not p.is_alive():
                if p is not None:
                    log.warning("ws child %s exited (%s), restarting", key, p.exitcode)
                    WS[key] = {"up": False, "t": time.time()}; _POLL_NOW.set(); time.sleep(5)
                app_id, secret = CREDS[key]
                p = ctx.Process(target=ws_child, args=(key, app_id, secret, q, conf()["feishu_base_url"]), daemon=True)
                p.start(); procs[key] = p
        time.sleep(5)


# ---------------- ingest ----------------
def canon(name):
    """Feishu display names may carry suffixes, e.g. "Claude (CC)" -> "Claude"."""
    name = (name or "").strip()
    for a in S.AGENTS:
        if name.lower().startswith(a.lower()): return a
    return name


def learn_id(app_key, name, open_id):
    name = canon(name)
    if name and open_id:
        with db() as con:
            con.execute("INSERT OR REPLACE INTO ids(app,name,open_id) VALUES(?,?,?)", (app_key, name, open_id))


def known_id(app_key, name):
    with db() as con:
        r = con.execute("SELECT open_id FROM ids WHERE app=? AND name=?", (app_key, name)).fetchone()
    return r["open_id"] if r else None


def _inbox_dir():
    d = os.path.join(S.WORKDIR, "inbox", "feishu", datetime.now().strftime("%Y-%m-%d"))
    os.makedirs(d, exist_ok=True); return d


def parse_content(app, m):
    """Return plain text for the history/prompt; downloads attached images/files into the vault inbox."""
    mtype = m.get("message_type"); mid = m["message_id"]
    try: c = json.loads(m.get("content") or "{}")
    except ValueError: c = {}
    names = {mm.get("key"): mm.get("name") for mm in (m.get("mentions") or [])}
    def dl(file_key, kind, fname):
        try:
            p = app.download_resource(mid, file_key, kind, os.path.join(_inbox_dir(), fname))
            return os.path.relpath(p, S.WORKDIR)
        except Exception as e:
            log.warning("download %s failed: %s", file_key, e); return None
    parts = []
    if mtype == "text":
        parts.append(c.get("text", ""))
    elif mtype == "post":
        body = c if "content" in c else next(iter(c.values()), {}) if c else {}
        if body.get("title"): parts.append(body["title"] + "\n")
        for line in body.get("content") or []:
            seg = []
            for el in line:
                tag = el.get("tag")
                if tag in ("text", "md"): seg.append(el.get("text", ""))
                elif tag == "a": seg.append(f"[{el.get('text','')}]({el.get('href','')})")
                elif tag == "at": seg.append("@" + (el.get("user_name") or names.get(el.get("user_id"), "")))
                elif tag == "img":
                    p = dl(el["image_key"], "image", f"{mid}_{el['image_key'][-8:]}.png")
                    seg.append(t("img", path=p) if p else t("img_fail"))
                elif tag == "code_block": seg.append(f"\n```\n{el.get('text','')}\n```\n")
            parts.append("".join(seg))
        parts = ["\n".join(parts)]
    elif mtype == "image":
        p = dl(c.get("image_key", ""), "image", f"{mid}.png")
        parts.append(t("img", path=p) if p else t("img_dl_fail"))
    elif mtype in ("file", "media", "audio"):
        key = c.get("file_key") or c.get("image_key") or ""
        fname = c.get("file_name") or (mid + (".mp4" if mtype == "media" else ".ogg" if mtype == "audio" else ""))
        p = dl(key, "file", f"{mid}_{fname}")
        parts.append(t({"media": "media", "audio": "audio"}.get(mtype, "file"), path=p) if p
                     else t("file_fail", name=c.get("file_name", "")))
    elif mtype == "sticker":
        parts.append(t("sticker"))
    elif mtype == "merge_forward":
        parts.append(t("merge"))
    else:
        parts.append(c.get("text") or t("unsupported", type=mtype))
    text = "".join(parts)
    for k, n in names.items():
        if k: text = text.replace(k, "@" + (n or ""))
    if SHAREPOINT_RE.search(text):
        text += "\n" + t("sharepoint")
    return text.strip()


def mentions(text):
    """Agent names @-mentioned in text, in order; @all / @everyone expands to every agent."""
    out = []
    for n in S.mention_re().findall(text):
        for a in (list(S.AGENTS) if n.lower() in ("all", "everyone", "所有人") else [S.canon_agent(n)]):
            if a and a not in out: out.append(a)
    return out


def insert_msg(chat_id, sender, text, fs_msg_id=None, meta=None):
    with _lock, db() as con:
        if fs_msg_id:
            r = con.execute("SELECT id FROM messages WHERE fs_msg_id=?", (fs_msg_id,)).fetchone()
            if r: return r["id"], False
        cur = con.execute("INSERT INTO messages(chat_id,fs_msg_id,sender,text,ts,meta) VALUES(?,?,?,?,?,?)",
                          (chat_id, fs_msg_id, sender, text, time.time(), json.dumps(meta or {}, ensure_ascii=False)))
        return cur.lastrowid, True


def available(agent):
    a = S.AGENTS.get(agent)
    return bool(a) and (a.kind == "local" or agent in AGENT_APP)


def enqueue(agent, chat_id, is_dm, trigger_id, hops, via, from_agent=False):
    if not available(agent):
        return False
    ext = S.AGENTS[agent].kind == "external"
    st = "waiting" if ext else "queued"
    with _lock, db() as con:
        if from_agent and con.execute("SELECT 1 FROM jobs WHERE agent=? AND chat_id=? AND status=?",
                                      (agent, chat_id, st)).fetchone():
            return False  # already pending here; it will see the new message in its context
        cur = con.execute("INSERT OR IGNORE INTO jobs(agent,chat_id,is_dm,trigger_id,hops,via_app,status,created) "
                          "VALUES(?,?,?,?,?,?,?,?)", (agent, chat_id, int(is_dm), trigger_id, hops, via, st, time.time()))
        added = cur.rowcount > 0; job_id = cur.lastrowid
    if added:
        log.info("%s %s for msg #%s in %s (hops=%s via=%s)", st, agent, trigger_id, chat_id, hops, via)
        if ext:
            if _wake:  # only inside the running bridge (not in agent_bridge.reply)
                threading.Thread(target=notify_external, args=(job_id,), daemon=True).start()
        elif agent in _wake:
            _wake[agent].set()
    return added


def notify_external(job_id):
    """Wake an external (webhook) agent; it replies later with `python -m agent_bridge.reply`."""
    with db() as con:
        job = dict(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    c = conf(); trig = _get_msg(job["trigger_id"]); agent = job["agent"]
    if trig.get("fs_msg_id"):
        for key in dict.fromkeys(k for k in (AGENT_APP.get(agent), job["via_app"]) if k in APPS):
            try:
                reaction = APPS[key].react(trig["fs_msg_id"], c["reaction"])
                with db() as con:
                    con.execute("UPDATE jobs SET reaction=? WHERE id=?", (f"{key}:{reaction}", job_id))
                break
            except Exception as e:
                log.debug("react via %s failed: %s", key, e)
    hist = [m for m in _history(job["chat_id"], c["context_messages"] + 1) if m["id"] != trig["id"]][-c["context_messages"]:]
    is_mgr = agent == c["manager"]
    payload = {"event": "mention", "agent": agent, "app": AGENT_APP.get(agent), "chat_id": job["chat_id"],
               "chat_type": "p2p" if job["is_dm"] else "group", "message_id": trig.get("fs_msg_id"),
               "local_message_id": trig["id"], "job_id": job_id, "hops": job["hops"],
               "sender": trig["sender"], "text": trig["text"],
               "context": [{"id": m["id"], "message_id": m["fs_msg_id"], "sender": m["sender"], "text": m["text"],
                            "ts": m["ts"]} for m in hist],
               "workspace": S.WORKDIR,
               "broadcast": is_broadcast(trig, bool(job["is_dm"])),
               "role": "manager" if is_mgr else "member",
               "manager_note": t("manager_note", deputy=c.get("deputy") or "-", sec=c["deputy_timeout_sec"]) if is_mgr else "",
               "note": t("broadcast_note") if is_broadcast(trig, bool(job["is_dm"])) else "",
               "reply_with": f"python -m agent_bridge.reply --agent {agent} --chat {job['chat_id']} "
                             f"--reply-to {trig.get('fs_msg_id') or ''} --text '...'"}
    be = S.AGENTS[agent].backend
    status = be.notify(payload)
    if not (isinstance(status, int) and 200 <= status < 300):
        log.warning("webhook for %s job %s -> %s, retrying once", agent, job_id, status)
        time.sleep(2); status = be.notify(payload)
    log.info("webhook for %s job %s -> %s", agent, job_id, status)
    if not (isinstance(status, int) and 200 <= status < 300):
        escalate(job_id, t("esc_webhook", agent=agent, status=status))


def escalate(job_id, reason):
    """External manager didn't answer in time / can't be woken -> deputy takes over the original human message."""
    c = conf(); dep = c.get("deputy")
    with _lock, db() as con:
        j = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j or j["escalated"] or j["is_dm"] or j["hops"] or j["status"] != "waiting" or j["agent"] != c["manager"]:
            return
        con.execute("UPDATE jobs SET escalated=1 WHERE id=?", (job_id,))
        j = dict(j)
    trig = _get_msg(j["trigger_id"])
    if not dep or not available(dep) or trig["sender"] != c["user_name"]:
        return
    sid, _ = insert_msg(j["chat_id"], "system", t("esc_note", reason=reason, deputy=dep), None, {"takeover_of": trig["id"]})
    log.info("escalating job %s (%s) -> deputy %s", job_id, reason, dep)
    enqueue(dep, j["chat_id"], False, sid, 0, j["via_app"])


def deputy_watchdog():
    while True:
        try:
            c = conf()
            if c.get("deputy") and c.get("manager") in S.AGENTS and S.AGENTS[c["manager"]].kind == "external":
                with db() as con:
                    ids = [r[0] for r in con.execute(
                        "SELECT id FROM jobs WHERE agent=? AND status='waiting' AND is_dm=0 AND hops=0 AND "
                        "COALESCE(escalated,0)=0 AND created < ?", (c["manager"], time.time() - c["deputy_timeout_sec"]))]
                for i in ids:
                    escalate(i, t("esc_timeout", manager=c["manager"], sec=c["deputy_timeout_sec"]))
        except Exception:
            log.exception("deputy watchdog")
        time.sleep(15)





def register_chat(chat, chat_type, app_key):
    with db() as con:
        con.execute("INSERT INTO chats(chat_id,chat_type,app) VALUES(?,?,?) ON CONFLICT(chat_id) DO NOTHING",
                    (chat, chat_type, app_key))


def ingest(app_key, payload):
    ev = json.loads(payload).get("event") or {}
    ingest_msg(app_key, ev.get("message") or {}, ev.get("sender") or {}, "ws")


def ingest_msg(app_key, m, s, source):
    """Shared by the WebSocket path and the catch-up poller; idempotent per Feishu message_id."""
    app = APPS[app_key]
    if s.get("sender_type") not in (None, "user"):
        return
    for mm in m.get("mentions") or []:
        oid = mm.get("id"); oid = oid.get("open_id") if isinstance(oid, dict) else oid
        learn_id(app_key, mm.get("name"), oid)
    chat, is_dm = m["chat_id"], m.get("chat_type") == "p2p"
    register_chat(chat, m.get("chat_type") or "group", app_key)
    with db() as con:
        r = con.execute("SELECT id, text FROM messages WHERE fs_msg_id=?", (m["message_id"],)).fetchone()
    if r:
        return  # already ingested and routed (by ws or an earlier poll); don't re-route on reload / routing changes
    else:
        ack(app_key, m["message_id"])  # instant "received" mark, before any slow attachment download
        text = parse_content(app, m)
        try: ct = int(m.get("create_time") or 0) / 1000
        except (TypeError, ValueError): ct = 0
        local_id, is_new = insert_msg(chat, conf()["user_name"], text, m["message_id"],
                                      {"chat_type": m.get("chat_type"), "app": app_key, "source": source, "ct": ct})
        if not is_new:
            return  # lost a race with the other path (ws vs poll); the winner routes it
        log.info("[%s/%s] %s msg #%s (delay %.1fs): %s", app_key, source, "dm" if is_dm else "group", local_id,
                 (time.time() - ct) if ct else -1, text[:80].replace("\n", " "))
    text = text.replace("@_all", "@all")
    if is_dm:
        targets = [app.agent]
    else:
        targets = mentions(text)  # names, so any single app's receipt fans out to everyone mentioned
        if not targets:
            targets = [a for a in S.AGENTS if available(a)]  # un-@'d human group message -> everyone (may [SKIP])
    for a in targets:
        enqueue(a, chat, is_dm, local_id, 0, app_key)


_ACKED = set()


def ack(app_key, fs_msg_id):
    """React to the human's message the moment it is ingested, so the user sees it arrived (runs in a thread)."""
    with _lock:  # the same event usually arrives on several apps at once: ack once
        if fs_msg_id in _ACKED: return
        _ACKED.add(fs_msg_id)
        if len(_ACKED) > 500: _ACKED.clear(); _ACKED.add(fs_msg_id)
    def go():
        t0 = time.time(); c = conf()
        for key in dict.fromkeys([app_key] + list(APPS)):
            app = APPS.get(key)
            if not app: continue
            for emo in dict.fromkeys((c.get("ack_reaction") or "Get", c["reaction"], "OK")):
                try:
                    app.react(fs_msg_id, emo)
                    log.info("ack %s via %s in %.1fs", emo, key, time.time() - t0); return
                except FeishuError as e:
                    log.debug("ack %s via %s: %s", emo, key, e)
                    if e.code in (231001, 231002, 231003): continue  # bad emoji/args: try next emoji
                    break
                except Exception as e:
                    log.debug("ack via %s failed: %s", key, e); break
        log.warning("ack failed for %s", fs_msg_id)
    threading.Thread(target=go, daemon=True, name="ack").start()


_POLLER = {"gen": 0, "loop_t": 0, "ok": 0, "fail": 0, "ingested": 0, "last_ok": 0, "last_err": "", "hb": 0}


def _msg_ts(it):
    try: return int(it.get("create_time") or 0) / 1000
    except (TypeError, ValueError): return 0


def list_chat_messages(chat_id, timeout=12, prefer=None):
    """Latest messages for a chat; try every app, reset on failure. No start_time filter
    (passing only start_time has been seen to hang/timeout from this box)."""
    params = {"container_id_type": "chat", "container_id": chat_id, "sort_type": "ByCreateTimeDesc", "page_size": 50}
    keys = list(dict.fromkeys(([prefer] if prefer in APPS else []) + list(APPS)))[:3]  # bounded: a network stall must not make one poll take minutes
    last = None
    for key in keys:
        try:
            return APPS[key].call("GET", "/im/v1/messages", params=params, timeout=timeout), key
        except Exception as e:
            last = e
            log.warning("poll %s via %s failed: %s", chat_id, key, e)
    raise last or RuntimeError("no app to poll")


def poll_chat(ch, timeout, overlap, gen=None):
    """One catch-up pass over one chat. Returns number of newly ingested messages."""
    data, key = list_chat_messages(ch["chat_id"], timeout=timeout, prefer=ch.get("app"))
    items = data.get("items", []) if isinstance(data, dict) else (data or [])  # real API: {"items": [...], "has_more": ..}
    _POLLER["ok"] += 1; _POLLER["last_ok"] = time.time(); _POLLER["last_err"] = ""
    last_ts = ch["last_ts"] or 0
    cutoff = last_ts - overlap  # overlap so a slightly-skewed cursor still catches the edge
    newest = last_ts
    ingested = 0
    for it in reversed(items or []):
        if not isinstance(it, dict):
            continue
        ts = _msg_ts(it)
        if ts:
            newest = max(newest, ts)
        if ts and ts < cutoff:
            continue
        if it.get("deleted") or (it.get("sender") or {}).get("sender_type") != "user":
            continue
        if it.get("msg_type") == "system":
            continue
        m = {"message_id": it["message_id"], "chat_id": ch["chat_id"], "chat_type": ch["chat_type"],
             "message_type": it.get("msg_type"), "content": (it.get("body") or {}).get("content", "{}"),
             "mentions": it.get("mentions") or [], "create_time": it.get("create_time")}
        try:
            with db() as con:
                before = con.execute("SELECT 1 FROM messages WHERE fs_msg_id=?", (it["message_id"],)).fetchone()
            ingest_msg(key, m, {"sender_type": "user"}, "poll")
            if not before:
                ingested += 1; _POLLER["ingested"] += 1
        except Exception:
            log.exception("poll ingest failed")
    if newest > last_ts:
        with db() as con:
            con.execute("UPDATE chats SET last_ts=? WHERE chat_id=?", (newest, ch["chat_id"]))
        ch["last_ts"] = newest
    return ingested


def poller(gen):
    """Catch-up: Feishu long connections drop now and then (and events during a gap are lost); list recent
    messages of every known chat and ingest anything missed. Dedup by message_id. Interval: poll_sec while all
    ws connections are up, poll_fast_sec while any is down, and immediately on every ws drop/reconnect."""
    def discover():
        for key, app in APPS.items():
            try:
                for it in app.call("GET", "/im/v1/chats", params={"page_size": 50},
                                   timeout=conf().get("poll_timeout_sec", 12)).get("items", []):
                    register_chat(it["chat_id"], "group", key)
                return  # one app is enough
            except Exception as e:
                log.warning("chat discovery via %s failed: %s", key, e)

    n = 0
    while gen == _POLLER["gen"]:
        _POLLER["loop_t"] = time.time()
        try:
            c = conf(); n += 1
            if n % 40 == 0:
                discover()
            with db() as con:
                chats = [dict(r) for r in con.execute("SELECT * FROM chats")]
            if not chats:
                discover()
                with db() as con:
                    chats = [dict(r) for r in con.execute("SELECT * FROM chats")]
            timeout = c.get("poll_timeout_sec", 12)
            overlap = c.get("poll_overlap_sec", 180)
            for ch in chats:
                if gen != _POLLER["gen"]:
                    return
                try:
                    poll_chat(ch, timeout, overlap, gen)
                except Exception as e:
                    _POLLER["fail"] += 1; _POLLER["last_err"] = f"{type(e).__name__}: {e}"
                    continue
            now = time.time()
            if now - _POLLER["hb"] >= c.get("poll_heartbeat_sec", 600):
                _POLLER["hb"] = now
                log.info("poller heartbeat ok=%s fail=%s ingested=%s last_ok=%s last_err=%s chats=%s ws_up=%s/%s",
                         _POLLER["ok"], _POLLER["fail"], _POLLER["ingested"],
                         time.strftime("%H:%M:%S", time.localtime(_POLLER["last_ok"])) if _POLLER["last_ok"] else "-",
                         (_POLLER["last_err"] or "-")[:80], len(chats),
                         sum(1 for k in APPS if WS.get(k, {}).get("up")), len(APPS))
        except Exception:
            log.exception("poller loop")
            _POLLER["fail"] += 1
        _POLLER["loop_t"] = time.time()
        interval = c.get("poll_sec", 8) if ws_all_up() else c.get("poll_fast_sec", 4)
        end = time.time() + interval
        while time.time() < end:
            if gen != _POLLER["gen"]:
                return
            if _POLL_NOW.wait(0.5):
                _POLL_NOW.clear(); break
            _POLLER["loop_t"] = time.time()


def supervise_poller():
    """Restart the catch-up poller if its loop heartbeat goes stale (stuck HTTP, dead thread)."""
    def start():
        _POLLER["gen"] += 1
        _POLLER["loop_t"] = time.time()
        threading.Thread(target=poller, args=(_POLLER["gen"],), daemon=True, name="poller").start()
        log.info("poller started (gen=%s)", _POLLER["gen"])
    start()
    while True:
        try:
            stale = conf().get("poller_stale_sec", 90)
            lag = time.time() - _POLLER["loop_t"]
            if lag > stale:
                log.warning("poller stale (%.0fs > %ss), restarting", lag, stale)
                start()
        except Exception:
            log.exception("poller watchdog")
        time.sleep(10)


def _ingest_safe(key, payload):
    try: ingest(key, payload)
    except Exception: log.exception("ingest failed")


def ws_status(key, st):
    up = st == "up"
    if WS.get(key, {}).get("up") != up:
        WS[key] = {"up": up, "t": time.time()}
        log.info("ws %s %s", key, "UP" if up else "DOWN")
    _POLL_NOW.set()  # drop or reconnect: catch up right now


def ws_all_up():
    return bool(APPS) and all(WS.get(k, {}).get("up") for k in APPS)


def consumer(q):
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ingest")  # a slow attachment download must not block other events
    while True:
        key, payload = q.get()
        if isinstance(payload, str) and payload.startswith(STATUS_PREFIX):
            ws_status(key, payload[len(STATUS_PREFIX):]); continue
        pool.submit(_ingest_safe, key, payload)


# ---------------- workers ----------------
def _next_job(agent):
    with _lock, db() as con:
        r = con.execute("SELECT * FROM jobs WHERE agent=? AND status='queued' ORDER BY id LIMIT 1", (agent,)).fetchone()
        if r: con.execute("UPDATE jobs SET status='running', started=NULL WHERE id=?", (r["id"],))
        return dict(r) if r else None


def _get_msg(mid):
    with db() as con:
        return dict(con.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())


def _history(chat, limit):
    with db() as con:
        rows = con.execute("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?) ORDER BY id",
                           (chat, limit)).fetchall()
    return [dict(r) for r in rows]


def _chunks(text, n):
    out = []
    while len(text) > n:
        cut = text.rfind("\n\n", 0, n)
        if cut < n // 2: cut = text.rfind("\n", 0, n)
        if cut < n // 2: cut = n
        out.append(text[:cut]); text = text[cut:].lstrip("\n")
    out.append(text); return out


def _with_at(app_key, text):
    def rep(mo):
        oid = known_id(app_key, mo.group(1))
        return f'<at user_id="{oid}">{mo.group(1)}</at>' if oid else mo.group(0)
    return re.sub(r"@(" + "|".join(re.escape(n) for n in sorted(S.AGENTS, key=len, reverse=True)) + r")(?![A-Za-z0-9_])", rep, text)


def _media(files, text):
    seen, imgs, docs = set(), [], []
    touched = (files or {}).get("added", []) + (files or {}).get("changed", [])
    cands = touched + re.findall(r"[\w./\-\u4e00-\u9fff]+\.(?:png|jpe?g|gif|webp|bmp|pdf|docx|xlsx|pptx|csv)", text, re.I)
    for rel in cands:
        rel = rel.lstrip("./") if rel.startswith("./") else rel
        p = os.path.normpath(os.path.join(S.WORKDIR, rel))
        if not p.startswith(S.WORKDIR + "/") or p in seen or not os.path.isfile(p) or "/inbox/feishu/" in p:
            continue
        seen.add(p)
        low = p.lower()
        if low.endswith(S.IMAGE_EXT) and os.path.getsize(p) <= 10 * 2**20: imgs.append(p)
        elif low.endswith(S.FILE_EXT) and os.path.getsize(p) <= 30 * 2**20 and rel in touched:
            docs.append(p)  # documents only when the agent actually created/changed them
    return imgs, docs


def deliver(agent, job, trig, text, files, prefix_ok=True):
    """Send reply; prefer the agent's own app, fall back to the app that received the trigger."""
    c = conf(); own = AGENT_APP.get(agent); order = [k for k in (own, job["via_app"]) if k and k in APPS]
    order = list(dict.fromkeys(order))
    last = None
    for key in order:
        app = APPS[key]; body = text if key == own else f"**【{agent}】**\n{text}"
        try:
            first = None
            for i, ch in enumerate(_chunks(_with_at(key, body), c["max_chunk_chars"])):
                mid = app.send_markdown(job["chat_id"], ch, reply_to=trig["fs_msg_id"] if i == 0 else None,
                                        in_thread=c["reply_in_thread"])
                first = first or mid
            imgs, docs = _media(files, text)
            for p in imgs[: c["max_images"]]:
                try: app.send(job["chat_id"], "image", {"image_key": app.upload_image(p)})
                except Exception as e: log.warning("image %s failed: %s", p, e)
            for p in docs[:5]:
                try: app.send(job["chat_id"], "file", {"file_key": app.upload_file(p)})
                except Exception as e: log.warning("file %s failed: %s", p, e)
            return key, first
        except FeishuError as e:
            log.warning("send via %s failed: %s", key, e); last = e
    raise last or RuntimeError("no app available to send")


SKIP_RE = re.compile(r"\s*\[SKIP\]")


def is_broadcast(trig, is_dm):
    """Human group message with no @ (or @all) -> sent to every agent; each may answer [SKIP]."""
    if is_dm or trig["sender"] != conf()["user_name"]:
        return False
    txt = trig["text"]
    return not mentions(txt.replace("@_all", "@all")) or bool(re.search(r"@(_all|all|everyone|所有人)", txt, re.I))


def _meta(m):
    try: return json.loads(m.get("meta") or "{}")
    except ValueError: return {}


def is_task_job(job, trig=None):
    """Direct @, DM, relay, or deputy takeover — not an un-@'d broadcast."""
    if job.get("hops") or job.get("is_dm"):
        return True
    trig = trig or _get_msg(job["trigger_id"])
    if _meta(trig).get("takeover_of"):
        return True
    return not is_broadcast(trig, bool(job["is_dm"]))


def coalesce(agent, job):
    """Merge queued/running jobs for this agent in the same chat into the latest one.
    Older broadcast jobs superseded by a newer user message are dropped.
    Returns (job_to_run, extra_trigger_texts, had_task, stale_job_or_none).
    job_to_run is None when the (latest) job itself is a stale broadcast."""
    chat = job["chat_id"]
    with _lock, db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM jobs WHERE agent=? AND chat_id=? AND status IN ('queued','running') ORDER BY id",
            (agent, chat))]
    by_id = {r["id"]: r for r in rows}
    by_id[job["id"]] = job
    rows = sorted(by_id.values(), key=lambda r: (r["trigger_id"], r["id"]))
    latest = rows[-1]
    extra, had_task, stale_ids = [], False, []
    for r in rows:
        trig = _get_msg(r["trigger_id"])
        if is_task_job(r, trig):
            had_task = True
        if r["id"] != latest["id"]:
            extra.append(f"[{trig['sender']}] (message #{trig['id']}) {trig['text']}")
            stale_ids.append(r["id"])
    if stale_ids:
        with _lock, db() as con:
            con.executemany(
                "UPDATE jobs SET status='coalesced', finished=?, error=? WHERE id=? AND status IN ('queued','running')",
                [(time.time(), f"merged into job {latest['id']}", i) for i in stale_ids])
        log.info("coalesced %s jobs %s -> job %s (trigger #%s)", agent, stale_ids, latest["id"], latest["trigger_id"])
        if latest["id"] != job["id"]:
            with _lock, db() as con:
                con.execute("UPDATE jobs SET status='running', started=COALESCE(started,?) WHERE id=?",
                            (time.time(), latest["id"]))
            latest["status"] = "running"
            job = latest
    trig = _get_msg(job["trigger_id"])
    if not had_task and not bool(job["is_dm"]) and is_broadcast(trig, bool(job["is_dm"])):
        with db() as con:
            r = con.execute("SELECT MAX(id) FROM messages WHERE chat_id=? AND sender=?",
                            (chat, conf()["user_name"])).fetchone()
        newest_user = r[0] if r and r[0] else 0
        if newest_user > trig["id"]:
            log.info("drop stale broadcast job %s for %s (trigger #%s < user msg #%s)",
                     job["id"], agent, trig["id"], newest_user)
            return None, extra, had_task, job
    return job, extra, had_task, None


def process(agent, job, extra_triggers=None, had_task=False):
    c = conf(); trig = _get_msg(job["trigger_id"]); chat = job["chat_id"]; is_dm = bool(job["is_dm"])
    spec = S.AGENTS[agent]
    takeover = bool(_meta(trig).get("takeover_of"))
    sys_note = None
    if takeover:  # deputy takeover: the trigger is a system note; work on (and reply to) the original message
        sys_note = trig; trig = _get_msg(_meta(trig)["takeover_of"])
    react_app, reaction = None, None
    if trig.get("fs_msg_id"):
        for key in dict.fromkeys(k for k in (AGENT_APP.get(agent), job["via_app"]) if k in APPS):
            for emo in dict.fromkeys((c["reaction"], "Typing", "OK")):
                try:
                    reaction = APPS[key].react(trig["fs_msg_id"], emo); react_app = key; break
                except Exception as e:
                    log.debug("react %s via %s failed: %s", emo, key, e)
            if reaction: break
    hist = [m for m in _history(chat, c["context_messages"] + 2)
            if m["id"] != trig["id"] and (not sys_note or m["id"] != sys_note["id"])][-c["context_messages"]:]
    trig_txt = f"[{trig['sender']}] (message #{trig['id']}) {trig['text']}"
    if hist and hist[-1]["id"] > trig["id"]:
        trig_txt += "\n" + t("later_note")
    label = t("label_dm", agent=agent) if is_dm else t("label_group")
    broadcast = (not had_task) and is_broadcast(trig, is_dm)
    mgr = S.AGENTS.get(c["manager"])
    dep = (c.get("deputy") or "") if (mgr and mgr.kind == "external") else ""   # a deputy only exists to cover an external manager
    system, user = prompts.build_prompt_parts(
        agent, label, hist, trig_txt, c["user_name"], agent == c["manager"], is_dm, broadcast,
        is_deputy=agent == dep, takeover=takeover, manager=c["manager"],
        deputy=dep, deputy_timeout_min=max(1, round(c["deputy_timeout_sec"] / 60)),
        extra_triggers=extra_triggers, light=broadcast)
    timeout = int(spec.options.get("timeout_sec") or c["timeout_sec"])
    if broadcast:
        timeout = int(c.get("broadcast_timeout_sec") or timeout)
    model = spec.models.get("broadcast" if broadcast else "task") or spec.models.get("task") or ""  # fast model for triage
    log.info("running %s (job %s) backend=%s model=%s timeout=%s broadcast=%s", agent, job["id"], spec.backend_name,
             model or "-", timeout, broadcast)
    req = RunRequest(agent=agent, prompt=system + "\n" + user, system=system, user=user, timeout=timeout, model=model,
                     workdir=S.WORKDIR, broadcast=broadcast)
    try:
        res = spec.backend.run_with_diff(req)
        ok, text, files, secs, status = res.ok, res.text, res.files, res.seconds, res.status
    except Exception as e:
        log.exception("backend %s crashed", spec.backend_name)
        ok, text, files, secs, status = False, t("internal_error", err=f"{type(e).__name__}: {e}"), {}, 0, "error"
    log.info("%s finished job %s ok=%s status=%s in %.0fs", agent, job["id"], ok, status, secs)
    if ok and SKIP_RE.match(text or ""):
        log.info("%s chose [SKIP] for msg #%s", agent, trig["id"])
        if reaction:
            try: APPS[react_app].unreact(trig["fs_msg_id"], reaction)
            except Exception: pass
        return True, "[SKIP]"
    if status == "timeout":
        if broadcast:
            log.warning("%s broadcast job %s timed out after %.0fs; not posting to the group", agent, job["id"], secs)
            if reaction:
                try: APPS[react_app].unreact(trig["fs_msg_id"], reaction)
                except Exception: pass
            return False, text
        text = t("timeout_notice", agent=agent)
    sent_via, fs_id = deliver(agent, job, trig, text, files)
    local_id, _ = insert_msg(chat, agent, text, fs_id, {"files": files, "seconds": round(secs, 1), "ok": ok,
                                                        "reply_to": trig["id"], "app": sent_via, "status": status})
    if reaction:
        try: APPS[react_app].unreact(trig["fs_msg_id"], reaction)
        except Exception: pass
    if ok and not is_dm:
        targets = [a for a in mentions(text) if a != agent and available(a)]
        if targets:
            if job["hops"] >= c["hop_cap"]:
                note = t("hop_cap", cap=c["hop_cap"], targets=", ".join(targets))
                try: APPS[sent_via].send_markdown(chat, note)
                except Exception: pass
                insert_msg(chat, "system", note)
            else:
                for a in targets:
                    enqueue(a, chat, False, local_id, job["hops"] + 1, sent_via, from_agent=True)
    return ok, text


def worker(agent):
    while True:
        job = _next_job(agent)
        if not job:
            _wake[agent].wait(5); _wake[agent].clear(); continue
        c = conf()
        while c["min_free_mb"] and P.mem_available_mb() < c["min_free_mb"]:
            log.warning("low memory (<%sMB), %s waiting", c["min_free_mb"], agent); time.sleep(10)
        job, extra, had_task, stale = coalesce(agent, job)
        if job is None:
            with db() as con:
                con.execute("UPDATE jobs SET status='coalesced', finished=?, error=? WHERE id=?",
                            (time.time(), "stale broadcast superseded by a newer user message", stale["id"]))
            _wake[agent].set()
            continue
        with _sem:
            with db() as con:
                con.execute("UPDATE jobs SET started=? WHERE id=?", (time.time(), job["id"]))
            try:
                ok, text = process(agent, job, extra_triggers=extra, had_task=had_task)
                st, err = ("done" if ok else "error"), (None if ok else text[:500])
            except Exception as e:
                log.exception("job %s failed", job["id"]); st, err = "error", f"{type(e).__name__}: {e}"
        with db() as con:
            con.execute("UPDATE jobs SET status=?, finished=?, error=? WHERE id=?", (st, time.time(), err, job["id"]))


def write_status():
    c = conf()
    with db() as con:
        q = {r[0]: r[1] for r in con.execute("SELECT agent, COUNT(*) FROM jobs WHERE status='queued' GROUP BY agent")}
        run = [dict(r) for r in con.execute("SELECT id, agent, started FROM jobs WHERE status='running'")]
        wait = [dict(r) for r in con.execute("SELECT id, created FROM jobs WHERE status='waiting'")]
    st = {"pid": os.getpid(), "t": time.time(), "started": _HEALTH["started"],
          "ws": {k: dict(WS.get(k, {"up": False, "t": 0})) for k in APPS},
          "poller": {k: _POLLER[k] for k in ("gen", "ok", "fail", "ingested", "last_ok", "last_err", "loop_t")},
          "poll_interval": c.get("poll_sec", 8) if ws_all_up() else c.get("poll_fast_sec", 4),
          "queued": q, "running": run, "waiting_external": wait,
          "stalls": _HEALTH["stalls"], "last_stall": _HEALTH["last_stall"], "last_stall_len": _HEALTH["last_stall_len"],
          "mem_available_mb": P.mem_available_mb(), "max_parallel": c["max_parallel"]}
    tmp = STATUS_PATH + ".tmp"
    with open(tmp, "w") as f: json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATUS_PATH)


def monitor():
    """1 s heartbeat: log when this process was frozen/throttled (whole-box stalls look like that) and
    publish status.json for ./health.sh every 5 s."""
    last = time.time(); n = 0
    while True:
        time.sleep(1); now = time.time(); gap = now - last; last = now; n += 1
        if gap > conf().get("stall_warn_sec", 5) + 1:
            _HEALTH["stalls"] += 1; _HEALTH["last_stall"] = now; _HEALTH["last_stall_len"] = round(gap - 1, 1)
            log.warning("process stall: a 1s tick took %.1fs (box paused/throttled?)", gap)
            _POLL_NOW.set()
        if n % 5 == 0:
            try: write_status()
            except Exception: log.exception("status")


def setup(require_apps=True, recover=True):
    """Load config, agents and apps. Raises ValueError on a bad config."""
    os.makedirs(DATA, exist_ok=True); os.makedirs(S.WORKDIR, exist_ok=True)
    c = conf(); set_locale(c.get("locale", "en"))
    S.load_agents(c)
    if not S.AGENTS:
        raise ValueError(f"no agents defined in {S.CONF_PATH} (see config.example.json)")
    init_db(recover); load_apps()
    if require_apps and not APPS:
        raise ValueError(f"no usable Feishu apps in {S.APPS_PATH} (see apps.example.json)")
    return c


def main():
    import signal
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    try:
        c = setup()
    except (ValueError, FileNotFoundError) as e:
        log.error("%s", e); sys.exit(1)
    for key, app in APPS.items():
        try:
            info = app.bot_info(); app.bot_open_id = info.get("open_id")
            log.info("app %s -> agent %s, bot name=%s", key, app.agent, info.get("app_name"))
            learn_id(key, info.get("app_name"), info.get("open_id"))
        except Exception as e:
            log.warning("bot info for %s failed: %s", key, e)
    start_workers(c)
    q = mp.get_context("spawn").Queue()
    threading.Thread(target=consumer, args=(q,), daemon=True).start()
    threading.Thread(target=supervise_poller, daemon=True).start()
    threading.Thread(target=deputy_watchdog, daemon=True).start()
    threading.Thread(target=monitor, daemon=True, name="monitor").start()
    log.info("bridge up: apps=%s manager=%s hop_cap=%s", list(APPS), c["manager"] or "-", c["hop_cap"])
    supervise_children(q)


def start_workers(c):
    global _sem
    _sem = threading.Semaphore(max(1, int(c["max_parallel"])))
    for a in S.local_agents():
        _wake[a] = threading.Event(); threading.Thread(target=worker, args=(a,), daemon=True).start()


if __name__ == "__main__":
    main()
