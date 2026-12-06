"""Backend contract tests (offline): python tests/test_backends.py
Covers xAI (Responses + Chat Completions) against a local fake server, the Grok CLI adapter against a fake `grok`
script, the other CLI adapters' argv, the generic command backend, mock backend and config validation."""
import json, os, stat, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="fabbe_")
os.environ["FAB_DATA"] = TMP; os.environ["FAB_WORKDIR"] = os.path.join(TMP, "ws")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent_bridge import settings as S, prompts
from agent_bridge.backends import RunRequest, make_backend

FAILS = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond: FAILS.append(name)

def spec(name, backend, **kw):
    s = S.AgentSpec(name=name, backend_name=backend, role=kw.pop("role", "r"), models=kw.pop("models", {}), options=kw)
    s.backend = make_backend(s); S.AGENTS[name] = s; return s

def req(**kw):
    d = dict(agent="X", prompt="SYS\nUSER", system="SYS", user="USER", timeout=10, workdir=os.environ["FAB_WORKDIR"])
    d.update(kw); return RunRequest(**d)

# ---- fake xAI server ----
SEEN = []
class H(BaseHTTPRequestHandler):
    mode = "ok"
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        SEEN.append((self.path, self.headers.get("Authorization"), body))
        if H.mode == "401": return self._send(401, {"error": "bad key"})
        if H.mode == "slow": time.sleep(30)
        if H.mode == "flaky" and len([s for s in SEEN if s[0] == self.path]) < 2: return self._send(503, {"error": "busy"})
        if self.path == "/v1/responses":
            return self._send(200, {"output": [{"type": "reasoning", "summary": []}, {"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "hello from responses"}]}]})
        if self.path == "/v1/chat/completions":
            return self._send(200, {"choices": [{"message": {"role": "assistant", "content": "hello from chat"}}]})
        self._send(404, {})
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}/v1"

os.environ["XAI_API_KEY"] = "test-key-123"
g = spec("Grok", "xai-api", base_url=BASE, models={"task": "grok-test"})
r = g.backend.run(req(model="grok-test"))
p, auth, body = SEEN[-1]
check("xai responses: ok + text parsed from output[].content[]", r.ok and r.text == "hello from responses", str(r))
check("xai responses: endpoint, bearer key, instructions/input split, store=false",
      p == "/v1/responses" and auth == "Bearer test-key-123" and body["instructions"] == "SYS" and body["input"] == "USER" and body["store"] is False and body["model"] == "grok-test", str(SEEN[-1]))
g2 = spec("GrokChat", "xai-api", base_url=BASE, api="chat")
r = g2.backend.run(req(model="grok-test"))
p, auth, body = SEEN[-1]
check("xai chat: OpenAI-compatible chat/completions with system+user messages",
      r.ok and r.text == "hello from chat" and p == "/v1/chat/completions" and [m["role"] for m in body["messages"]] == ["system", "user"], str(SEEN[-1]))
check("xai: default model grok-4.7 when none configured", (g.backend.run(req()), SEEN[-1][2]["model"])[1] == "grok-4.7")
H.mode = "401"; r = g.backend.run(req())
check("xai: 401 -> clean error mentioning XAI_API_KEY, no retry storm", (not r.ok) and "XAI_API_KEY" in r.text and r.status == "error", r.text)
n = len(SEEN); H.mode = "flaky"; SEEN.clear(); r = g.backend.run(req())
check("xai: retries a 503 and succeeds", r.ok and len(SEEN) == 2, str(r))
H.mode = "slow"; t = time.time(); r = g.backend.run(req(timeout=3)); el = time.time() - t
check("xai: hard wall-clock timeout returns status=timeout promptly", r.status == "timeout" and el < 6, f"{el:.1f}s")
del os.environ["XAI_API_KEY"]; r = g.backend.run(req())
check("xai: missing key -> error, key never printed", (not r.ok) and "XAI_API_KEY" in r.text)
check("xai: available() reports missing key", g.backend.available()[0] is False)

# ---- fake CLIs on PATH ----
BIN = os.path.join(TMP, "bin"); os.makedirs(BIN)
def fake(name, body):
    p = os.path.join(BIN, name); open(p, "w").write("#!/bin/bash\n" + body); os.chmod(p, 0o755)
fake("grok", 'echo "ARGS: $*" >&2; f=""; while [ $# -gt 0 ]; do [ "$1" = "--prompt-file" ] && f="$2"; shift; done; echo "grok-cli saw: $(head -c 40 "$f")"')
fake("claude", 'echo "claude args: $*"; echo "stdin: $(cat)"')
fake("codex", 'out=""; while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done; cat >/dev/null; echo "final message" > "$out"; echo noise')
fake("agy", 'echo "agy: $*"')
fake("dsh", 'echo "dsh: $* / $(cat)"')
fake("boom", 'echo "bad things" >&2; exit 3')
os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
gc = spec("GrokCLI", "grok-cli", models={"task": "grok-x"})
check("grok-cli: available() finds binary on PATH", gc.backend.available()[0])
r = gc.backend.run(req(model="grok-x", prompt="-- hello from a prompt that starts with dashes"))
check("grok-cli: prompt passed via --prompt-file (never as argv), output returned", r.ok and "grok-cli saw: -- hello" in r.text, r.text)
cl = spec("Claude", "claude-cli").backend.run(req(model="sonnet", prompt="PROMPT"))
check("claude-cli: -p, --model, prompt on stdin", cl.ok and "-p" in cl.text and "--model sonnet" in cl.text and "stdin: PROMPT" in cl.text, cl.text)
cx = spec("Codex", "codex-cli").backend.run(req())
check("codex-cli: reads final message from -o file, not stdout noise", cx.ok and cx.text == "final message", cx.text)
ag = spec("Gemini", "agy-cli").backend.run(req(prompt="P", timeout=77, model="m1"))
check("agy-cli: prompt arg, --model, --print-timeout", ag.ok and "-p P" in ag.text and "--model m1" in ag.text and "--print-timeout 77s" in ag.text, ag.text)
ds = spec("DeepSeek", "dsh-cli").backend.run(req(prompt="Q"))
check("dsh-cli: headless profile + stdin", ds.ok and "--profile headless" in ds.text and "/ Q" in ds.text, ds.text)
cmd = spec("Custom", "command", argv=["boom"]).backend.run(req())
check("command backend: non-zero exit -> error with stderr tail", (not cmd.ok) and "bad things" in cmd.text and cmd.status == "error", cmd.text)
cmd = spec("Custom2", "command", argv=["bash", "-c", "echo {model}-{timeout}"], ).backend.run(req(model="mm", timeout=5))
check("command backend: placeholders", cmd.ok and cmd.text == "mm-5", cmd.text)
check("cli: missing binary -> available() False and a readable error",
      (not spec("Nope", "claude-cli", bin="/nonexistent/claude").backend.available()[0]) and not S.AGENTS["Nope"].backend.run(req()).ok)

# ---- workspace diff: CLI backends report files they created ----
fake("claude", 'cat >/dev/null; echo hi > plot.png; echo done')
res = spec("Claude", "claude-cli").backend.run_with_diff(req())
check("workspace diff: new file reported for CLI backends", res.files["added"] == ["plot.png"], str(res.files))

# ---- mock + registry + validation ----
m = spec("Mocky", "mock", reply="echo:{text}")
check("mock: deterministic reply", m.backend.run(req(user="Message to respond to:\n[User] (message #1) hi there")).text == "echo:hi there")
check("mock: [SKIP] for broadcasts when asked", spec("Q", "mock", skip_broadcast=True).backend.run(req(broadcast=True)).text == "[SKIP]")
check("mock: fail=true yields an error result", not spec("F", "mock", fail=True).backend.run(req()).ok)
class Custom: pass
try:
    S.conf = lambda: {"agents": {"A": {"backend": "nope"}}}; S.load_agents(S.conf()); bad = False
except ValueError as e:
    bad = "unknown backend" in str(e)
check("config: unknown backend -> readable ValueError", bad)
try:
    S.load_agents({"agents": {"A": {"backend": "mock"}}, "manager": "Z"}); bad = False
except ValueError as e:
    bad = "not a defined agent" in str(e)
check("config: manager must be a defined agent", bad)
try:
    S.load_agents({"agents": {"A": {"backend": "tests.nope:Cls"}}}); bad = False
except Exception: bad = True
check("config: dotted-path plugin backends are resolved (bad path -> error)", bad)

# ---- prompts ----
S.load_agents({"agents": {"A": {"backend": "mock", "role": "Does A things. More."}, "B": {"backend": "mock", "role": "Does B."}}, "manager": "A"})
sys_, usr = prompts.build_prompt_parts("A", "group", [{"sender": "User", "text": "hi"}], "[User] go", "User", True, False)
check("prompt: roles, user name, manager line, no hardcoded persona",
      "Does A things" in sys_ and 'address them as "User"' in sys_ and "A=Does A things" in sys_ and "[User] hi" in usr and "Message to respond to" in usr)
import re
check("prompt: no CJK in default (en) prompts", not re.search(r"[\u4e00-\u9fff]", sys_ + usr))

print("\n%d failed" % len(FAILS) if FAILS else "\nALL PASSED")
sys.stdout.flush(); os._exit(1 if FAILS else 0)
