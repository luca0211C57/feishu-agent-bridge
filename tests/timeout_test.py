"""Deliberate test of the wall-clock deadline + real tree kill: python tests/timeout_test.py
Fake long-sleeping children (including setsid'd grandchildren), a simulated box freeze, and a SIGTERM-ignoring tree."""
import os, subprocess, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent_bridge import procs as P

CMD = ["bash", "-c", "sleep 311 & (setsid sleep 312 & ) ; (setsid bash -c 'sleep 313' &) ; sleep 314"]
fails = []
def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name, extra)
    if not ok: fails.append(name)
def sleepers():
    out = subprocess.run(["pgrep", "-af", r"sleep 31[1-4]"], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if "pgrep" not in l]

# 1. plain cap
t = time.time(); rc, out, err, status = P.run_process(CMD, timeout=4); el = time.time() - t
check("timeout status", status == "timeout", status)
check("returned promptly (<4+10s)", el < 14, f"{el:.1f}s")
time.sleep(0.5); left = sleepers()
check("no fake child/grandchild left in ps", not left, str(left))

# 2. wall clock jumps (box frozen: monotonic stops, wall goes on) -> still killed
real = time.time; off = [0.0]
P.time = type("T", (), {"time": staticmethod(lambda: real() + off[0]), "sleep": staticmethod(time.sleep),
                         "monotonic": staticmethod(time.monotonic)})
threading.Timer(1.5, lambda: off.__setitem__(0, 400.0)).start()   # simulate a 400 s freeze after 1.5 s
t = real(); rc, out, err, status = P.run_process(CMD, timeout=300); el = real() - t
check("frozen-box (wall +400s) still hits the deadline", status == "timeout", f"real elapsed {el:.1f}s")
P.time = time
time.sleep(0.5); left = sleepers()
check("no fake child left after wall-jump case", not left, str(left))

# 3. normal job still returns
rc, out, err, status = P.run_process(["bash", "-c", "echo hello; sleep 1"], timeout=30)
check("normal run ok", status == "ok" and out.strip() == "hello" and rc == 0, str((rc, out, status)))
# 4. stdin path
rc, out, err, status = P.run_process(["cat"], stdin="ping", timeout=30)
check("stdin run ok", status == "ok" and out == "ping", str((rc, out)))
# 5. child that ignores SIGTERM (needs the SIGKILL after grace)
t = time.time()
rc, out, err, status = P.run_process(["bash", "-c", "trap '' TERM; (trap '' TERM; setsid bash -c \"trap '' TERM; sleep 311\" &) ; sleep 312"], timeout=3)
el = time.time() - t; time.sleep(0.5); left = sleepers()
check("SIGTERM-ignoring tree is SIGKILLed after grace", status == "timeout" and not left and el < 12, f"{el:.1f}s {left}")
print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(1 if fails else 0)
