"""The backend contract. Every agent (a CLI, an HTTP API, a mock, a remote webhook agent) implements this."""
import os, time
from dataclasses import dataclass, field


@dataclass
class RunRequest:
    agent: str
    prompt: str                 # the full prompt as one string (what CLIs get)
    system: str = ""            # the instruction part only (API backends send it as a system message)
    user: str = ""              # history + the message to answer (API backends send it as the user message)
    timeout: int = 600          # wall-clock seconds; backends MUST NOT exceed it
    model: str = ""             # "" = backend default
    workdir: str = ""
    broadcast: bool = False     # un-@'d group message (triage): keep it cheap


@dataclass
class RunResult:
    ok: bool
    text: str
    status: str = "ok"          # "ok" | "timeout" | "error"
    seconds: float = 0.0
    files: dict = field(default_factory=lambda: {"added": [], "removed": [], "changed": []})


class Backend:
    """Subclass and register in backends/__init__.py::REGISTRY (or put a dotted path in config: "backend": "pkg.mod:Class").

    kind = "local":    run(req) is called from a bridge worker thread and returns the reply (blocking).
    kind = "external": the agent is woken through notify(...) and replies later through `python -m agent_bridge.reply`.
    touches_workdir:   True if the agent can create files in the workspace (CLIs); the bridge then diffs the workspace
                       before/after and posts new images/documents to the chat.
    """
    kind = "local"
    touches_workdir = False

    def __init__(self, spec):
        self.spec = spec
        self.options = spec.options

    def run(self, req: RunRequest) -> RunResult:  # pragma: no cover - interface
        raise NotImplementedError

    def available(self):
        """Cheap readiness check used by `python -m agent_bridge.doctor`: returns (ok, message)."""
        return True, "ok"

    def run_with_diff(self, req: RunRequest) -> RunResult:
        """Template method used by the bridge: wraps run() with a workspace snapshot diff when relevant."""
        from ..procs import snapshot, diff_snap
        os.makedirs(req.workdir, exist_ok=True)
        before = snapshot(req.workdir) if self.touches_workdir else {}
        t0 = time.time()
        res = self.run(req)
        if not res.seconds:
            res.seconds = time.time() - t0
        if self.touches_workdir:
            res.files = diff_snap(before, snapshot(req.workdir))
        return res
