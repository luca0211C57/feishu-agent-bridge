"""Deterministic fake agent for tests, demos and `--dry-run`: no network, no CLI, no API key.

options: delay (seconds, default 0), reply (template; {agent} {text} {n}), skip_broadcast (bool: answer [SKIP] to
broadcasts), mention (e.g. "Codex": append "@Codex please take a look." to a reply; only when the message matches
mention_when (regex), else on the first reply), fail (bool),
hang (bool: sleep until killed -> exercises timeouts)."""
import re, time

from .base import Backend, RunResult


class MockBackend(Backend):
    def __init__(self, spec):
        super().__init__(spec); self.n = 0

    def run(self, req):
        o = self.options; self.n += 1
        if o.get("delay"): time.sleep(float(o["delay"]))
        if o.get("hang"):
            end = time.time() + req.timeout + 5
            while time.time() < end: time.sleep(0.2)
        if o.get("fail"):
            return RunResult(False, "mock failure", "error")
        if req.broadcast and o.get("skip_broadcast"):
            return RunResult(True, "[SKIP]")
        m = re.search(r"(?:Message to respond to|需要你回应的消息)[:：]\n(.*)\Z", req.user or req.prompt, re.S)
        raw = (m.group(1) if m else req.prompt).strip()
        sender = (re.match(r"\[([^\]]*)\]", raw) or [None, ""])[1]
        text = re.sub(r"^\[[^\]]*\] (?:\(message #\d+\) |（消息 #\d+）)", "", raw).split("\n")[0][:100]
        text = re.sub(r"<at [^>]*>([^<]*)</at>|@(\w+)", lambda x: x.group(1) or x.group(2), text)   # never echo a mention back
        from .. import settings as S
        if sender in S.AGENTS:      # triggered by another agent's @: acknowledge briefly, never fan out further
            return RunResult(True, f"on it (asked by {sender}).")
        out = o.get("reply", "mock reply #{n} to: {text}").format(agent=req.agent, text=text, n=self.n)
        if o.get("mention") and (re.search(o["mention_when"], text, re.I) if o.get("mention_when") else self.n == 1):
            out += f"\n\n@{o['mention']} please take a look."
        return RunResult(True, out)
