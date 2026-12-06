"""python -m agent_bridge.dryrun [--script FILE] [-i]

Runs the REAL ingest -> routing -> queue -> worker -> delivery -> @-relay pipeline against in-memory fake Feishu apps
and `mock` backends. No Feishu credentials, no agent CLIs, no API keys, no network; state lives in a temp dir.
Use it to see how routing, broadcast/[SKIP], parallel workers and agent-to-agent relay behave, or to demo the project.

  --script FILE   one message per line (e.g. "@Codex summarise the data"); default: a built-in sample conversation
  -i              interactive: type messages, Ctrl-D to quit
  --config FILE   use this config.json's agents/roles/manager (backends are replaced by mocks); default config.example.json
"""
import argparse, json, os, sys, tempfile, threading, time

SAMPLE = [
    "Hello team, can someone look at today's results?",
    "@Grok please plan the analysis and split it up",
    "@Gemini review the figure legend",
]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--script"); ap.add_argument("-i", "--interactive", action="store_true")
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    tmp = tempfile.mkdtemp(prefix="fab_dryrun_")
    os.environ["FAB_DATA"] = tmp; os.environ["FAB_WORKDIR"] = os.path.join(tmp, "workspace")
    from . import bridge as M, settings as S, fake as F        # imported only now: they read the env at import time
    import logging
    logging.getLogger("bridge").setLevel(logging.WARNING)

    cfg_path = a.config or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.example.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    cfg["agents"] = {n: dict(d, backend="mock", options={}) for n, d in cfg["agents"].items()}
    names = list(cfg["agents"])
    mgr = cfg.get("manager") or names[0]
    cfg["manager"], cfg["deputy"] = mgr, ""
    cfg["agents"][mgr]["options"] = {"mention": next((n for n in names if n != mgr), None), "mention_when": "plan", "delay": 0.3}
    if len(names) > 2:                                          # one agent that stays quiet on broadcasts, like a reviewer would
        cfg["agents"][names[2]]["options"] = {"skip_broadcast": True}
    for n in names:
        cfg["agents"][n].setdefault("options", {}).setdefault("delay", 0.2)
    json.dump(cfg, open(S.CONF_PATH, "w"), indent=1)

    lock = threading.Lock()
    def show(who, chat, md):
        with lock: print(f"  <- [{who}] " + md.replace("\n\n", "\n").replace("\n", "\n     "), flush=True)
    M.setup(require_apps=False, recover=False)
    for n in names:
        key = n.lower(); M.APPS[key] = F.FakeApp(key, n, on_send=show); M.AGENT_APP[n] = key
    M.start_workers(M.conf())

    def busy():
        with M.db() as con:
            return con.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running','waiting')").fetchone()[0]
    def say(i, text):
        print(f"\n[{cfg.get('user_name', 'User')}] {text}", flush=True)
        me = M.mentions(text)
        mentions = [m for n in me for m in F.mention(n, 1)]
        M.ingest(names[0].lower(), F.ws_payload(f"om_dry_{i}", text, mentions))
        time.sleep(0.3)
        quiet_since = time.time()
        while time.time() - quiet_since < 1.0:
            if busy(): quiet_since = time.time()
            time.sleep(0.1)

    print(f"dry run: agents={names} manager={mgr} (all backends mocked; temp dir {tmp})")
    if a.interactive:
        for i, line in enumerate(sys.stdin, 1):
            if line.strip(): say(i, line.strip())
    else:
        lines = [l.strip() for l in open(a.script, encoding="utf-8")] if a.script else SAMPLE
        for i, line in enumerate(lines, 1):
            if line: say(i, line)
    print("\ndone.")
    sys.stdout.flush(); os._exit(0)


if __name__ == "__main__":
    main()
