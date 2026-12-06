#!/usr/bin/env python3
"""Reply as an *external* (webhook) agent: send into Feishu as that agent's own bot, record the reply in bridge.db,
close the agent's waiting job and its "working" reaction, and relay any @mentions to the running bridge (its workers
poll the DB).

  python -m agent_bridge.reply --agent NAME --chat oc_xxx [--reply-to om_xxx] (--text '...' | --text-file f.md)
                               [--image figures/a.png ...] [--file report.pdf ...] [--no-relay] [--skip]
Paths for --image/--file may be absolute or relative to the workspace ($FAB_WORKDIR).
"""
import argparse, json, os, sys, time

from . import bridge as M, settings as S


def resolve(p):
    return p if os.path.isabs(p) else os.path.join(S.WORKDIR, p)


def close_jobs(agent, chat, reply_to):
    with M.db() as con:
        trig_local = None
        if reply_to:
            r = con.execute("SELECT id FROM messages WHERE fs_msg_id=?", (reply_to,)).fetchone()
            trig_local = r["id"] if r else None
        jobs = [dict(r) for r in con.execute(
            "SELECT * FROM jobs WHERE agent=? AND chat_id=? AND status='waiting' ORDER BY id", (agent, chat))]
        con.execute("UPDATE jobs SET status='done', finished=? WHERE agent=? AND chat_id=? AND status='waiting'",
                    (time.time(), agent, chat))
    for j in jobs:
        if j.get("reaction"):
            key, rid = j["reaction"].split(":", 1)
            trig = M._get_msg(j["trigger_id"])
            try: M.APPS[key].unreact(trig["fs_msg_id"], rid)
            except Exception: pass
    return jobs, trig_local


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", required=True, help="name of the external agent replying")
    ap.add_argument("--chat", required=True)
    ap.add_argument("--reply-to", default=None, help="Feishu message_id (om_...) to quote-reply")
    ap.add_argument("--text"); ap.add_argument("--text-file")
    ap.add_argument("--image", action="append", default=[]); ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--no-relay", action="store_true")
    ap.add_argument("--skip", action="store_true", help="send nothing; just close the agent's waiting job(s) in this chat")
    a = ap.parse_args(argv)
    text = a.text if a.text is not None else (open(a.text_file, encoding="utf-8").read() if a.text_file else "")
    text = text.strip()
    if a.skip:
        text, a.image, a.file = "", [], []
    elif not text and not a.image and not a.file:
        sys.exit("nothing to send")
    M.setup(recover=False)   # never touch the running bridge's jobs or processes
    key = M.AGENT_APP.get(a.agent)
    app = M.APPS.get(key) if key else None
    if not app:
        sys.exit(f"no Feishu app configured for agent {a.agent!r} in apps.json")
    c = M.conf()
    first = None
    if text:
        for i, ch in enumerate(M._chunks(M._with_at(key, text), c["max_chunk_chars"])):
            mid = app.send_markdown(a.chat, ch, reply_to=a.reply_to if i == 0 else None, in_thread=c["reply_in_thread"])
            first = first or mid
    sent = []
    for p in a.image:
        mid = app.send(a.chat, "image", {"image_key": app.upload_image(resolve(p))}, reply_to=None if first else a.reply_to)
        first = first or mid; sent.append(p)
    for p in a.file:
        mid = app.send(a.chat, "file", {"file_key": app.upload_file(resolve(p))}, reply_to=None if first else a.reply_to)
        first = first or mid; sent.append(p)
    if a.skip:
        close_jobs(a.agent, a.chat, a.reply_to); print(json.dumps({"ok": True, "skipped": True})); return
    record = text + "".join(f"\n[attachment: {p}]" for p in sent)
    local_id, _ = M.insert_msg(a.chat, a.agent, record, first, {"app": key, "attachments": sent})
    jobs, trig_local = close_jobs(a.agent, a.chat, a.reply_to)
    main_job = next((j for j in jobs if j["trigger_id"] == trig_local), jobs[-1] if jobs else None)
    relayed, note = [], None
    is_dm = bool(main_job["is_dm"]) if main_job else False
    if not a.no_relay and text and not is_dm:
        targets = [x for x in M.mentions(text) if x != a.agent and M.available(x)]
        hops = main_job["hops"] if main_job else 0
        if targets and hops >= c["hop_cap"]:
            note = M.t("hop_cap", cap=c["hop_cap"], targets=", ".join(targets))
            app.send_markdown(a.chat, note); M.insert_msg(a.chat, "system", note)
        else:
            relayed = [x for x in targets if M.enqueue(x, a.chat, False, local_id, hops + 1, key, from_agent=True)]
    print(json.dumps({"ok": True, "message_id": first, "local_id": local_id, "closed_jobs": [j["id"] for j in jobs],
                      "relayed_to": relayed, "note": note}, ensure_ascii=False))


if __name__ == "__main__":
    main()
