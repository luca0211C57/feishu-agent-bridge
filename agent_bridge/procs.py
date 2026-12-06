"""Process supervision shared by all subprocess-based backends.

The important part is `run_process`: the deadline is enforced by an independent watchdog thread against the WALL clock
(time.time) as well as the monotonic clock. On a throttled or frozen machine (cgroup freezes, VM pauses, laptop sleep)
CLOCK_MONOTONIC stops, so `subprocess.communicate(timeout=...)` and `time.sleep()` stop counting too and a "600 s"
cap can run for an hour. The wall clock keeps going, so the watchdog still fires; it then kills the whole process tree
(SIGTERM, short grace, SIGKILL), including grandchildren that called setsid(), found via a per-run env token.
"""
import os, signal, subprocess, threading, time, uuid

TOKEN_VAR = "FAB_JOB"


def snapshot(root):
    snap = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith(".")]
        for f in fns:
            p = os.path.join(dp, f)
            try:
                st = os.stat(p); snap[os.path.relpath(p, root)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    return snap


def diff_snap(a, b):
    return {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
            "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k])}


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for l in f:
                if l.startswith("MemAvailable"):
                    return int(l.split()[1]) // 1024
    except OSError:
        pass
    return 10 ** 9      # unknown platform: never block


def _proc_names():
    try:
        return [n for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return []


def _descendants(pid):
    kids = {}
    for name in _proc_names():
        try:
            with open(f"/proc/{name}/stat") as f:
                st = f.read()
            fields = st[st.rfind(")") + 2:].split()
            kids.setdefault(int(fields[1]), []).append(int(name))
        except (OSError, ValueError, IndexError):
            continue
    out = []
    def walk(p):
        for c in kids.get(p, []):
            out.append(c); walk(c)
    walk(pid)
    return out


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read()
        return st[st.rfind(")") + 2:][0] != "Z"
    except (OSError, IndexError):
        return False


def _marked(token):
    """pids whose environment carries this run's token (catches setsid'd / re-parented grandchildren)."""
    needle = f"{TOKEN_VAR}={token}".encode() + b"\0"
    me = os.getpid(); out = []
    for name in _proc_names():
        if int(name) == me:
            continue
        try:
            with open(f"/proc/{name}/environ", "rb") as f:
                if needle in f.read():
                    out.append(int(name))
        except OSError:
            continue
    return out


def _signal_all(pids, sig, pgid=None):
    if pgid:
        try: os.killpg(pgid, sig)
        except OSError: pass
    for q in pids:
        try: os.kill(q, sig)
        except OSError: pass


def kill_tree(pid):
    tree = [pid] + _descendants(pid)
    _signal_all(tree, signal.SIGKILL, pgid=pid)


def kill_orphans():
    """At startup nothing carrying a run token can be ours: kill leftovers of a crashed bridge."""
    me = os.getpid()
    for name in _proc_names():
        if int(name) == me:
            continue
        try:
            with open(f"/proc/{name}/environ", "rb") as f:
                if f"\0{TOKEN_VAR}=".encode() in b"\0" + f.read():
                    kill_tree(int(name))
        except OSError:
            pass


def terminate_tree(pid, token, grace=3.0):
    """SIGTERM group + descendants + token-marked processes, wait up to `grace` s (wall clock), SIGKILL what is left."""
    def targets():
        return set([pid] + _descendants(pid) + _marked(token))
    seen = targets()
    _signal_all(seen, signal.SIGTERM, pgid=pid)
    end = time.time() + grace
    while time.time() < end and any(_alive(q) for q in seen | targets()):
        time.sleep(0.2)
    seen |= targets()
    _signal_all(seen, signal.SIGKILL, pgid=pid)


def run_process(cmd, stdin=None, cwd=None, timeout=600, env=None):
    """Run argv headlessly. Returns (returncode, stdout, stderr, status) with status "ok" | "timeout".
    Never blocks past the deadline (+ a bounded cleanup); never blocks on pipes held open by stray grandchildren."""
    t0 = time.time(); m0 = time.monotonic()
    token = uuid.uuid4().hex
    full_env = dict(os.environ, NO_COLOR="1", TERM="dumb", **{TOKEN_VAR: token})
    full_env.update(env or {})
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=full_env, start_new_session=True, text=True)
    st = {"expired": False, "at": 0.0}
    finished = threading.Event()

    def watchdog():
        while not finished.wait(0.5):
            try:
                if time.time() - t0 >= timeout or time.monotonic() - m0 >= timeout:
                    st["expired"] = True; st["at"] = time.time()
                    terminate_tree(p.pid, token)
                    return
            except Exception:
                pass
    threading.Thread(target=watchdog, daemon=True, name="deadline").start()

    bufs = {"out": [], "err": []}
    def reader(stream, key):
        try:
            for chunk in iter(lambda: stream.read(4096), ""):
                bufs[key].append(chunk)
        except Exception:
            pass
    readers = [threading.Thread(target=reader, args=(p.stdout, "out"), daemon=True),
               threading.Thread(target=reader, args=(p.stderr, "err"), daemon=True)]
    def feed():
        try:
            if stdin is not None:
                p.stdin.write(stdin)
            p.stdin.close()
        except Exception:
            pass
    if stdin is not None:
        readers.append(threading.Thread(target=feed, daemon=True))
    try:
        for t in readers:
            t.start()
        while p.poll() is None:   # no timeout here on purpose: the watchdog owns the deadline
            if st["expired"] and time.time() - st["at"] > 15:
                break             # even SIGKILL did not reap it (D state?): stop waiting
            time.sleep(0.2)
        finished.set()
        for t in readers:
            t.join(timeout=3)
        for s_ in (p.stdout, p.stderr):
            try: s_.close()
            except Exception: pass
        _signal_all(_marked(token), signal.SIGKILL)   # leave no orphans of this run behind
    finally:
        finished.set()
    out, err = "".join(bufs["out"]), "".join(bufs["err"])
    return p.returncode, out, err, ("timeout" if st["expired"] else "ok")
