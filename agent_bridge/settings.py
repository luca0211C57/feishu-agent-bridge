"""Paths, config file handling and the agent registry.

Everything user-specific lives in files under FAB_DATA (config.json, apps.json, bridge.db, bridge.log) or in
environment variables; nothing is hardcoded. See config.example.json / apps.example.json.
"""
import json, os, re
from dataclasses import dataclass, field

DATA = os.path.abspath(os.environ.get("FAB_DATA", "./data"))
WORKDIR = os.path.abspath(os.environ.get("FAB_WORKDIR", "./workspace"))
CONF_PATH = os.path.join(DATA, "config.json")
APPS_PATH = os.path.join(DATA, "apps.json")
DB_PATH = os.path.join(DATA, "bridge.db")
STATUS_PATH = os.path.join(DATA, "status.json")

DEFAULT_CONF = {
    "locale": "en",                  # language of prompts/notices sent to agents and the chat: "en" | "zh"
    "user_name": "User",             # how the human is labelled in history and addressed by agents
    "manager": "",                   # optional: agent that assigns work in group chats
    "deputy": "",                    # optional: takes over when an *external* manager does not answer in time
    "deputy_timeout_sec": 120,
    "hop_cap": 4,                    # max agent -> agent @-relay depth
    "timeout_sec": 600,              # wall-clock cap for a normal job
    "broadcast_timeout_sec": 120,    # cap for un-@'d group messages (triage)
    "context_messages": 20,
    "min_free_mb": 1200,             # workers wait while MemAvailable is below this (0 disables)
    "max_parallel": 4,
    "reply_in_thread": False,
    "reaction": "OnIt",              # "working" reaction while an agent runs
    "ack_reaction": "Get",           # instant "received" reaction
    "max_images": 9,
    "max_chunk_chars": 6000,
    "poll_sec": 8, "poll_fast_sec": 4, "poll_lookback_sec": 3600, "poll_overlap_sec": 180,
    "poll_timeout_sec": 12, "poll_heartbeat_sec": 600, "poller_stale_sec": 90,
    "stall_warn_sec": 5,
    "feishu_base_url": "https://open.feishu.cn",   # use https://open.larksuite.com for Lark (international)
    "agents": {},
}

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
FILE_EXT = (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".csv", ".zip")


def conf():
    """Read config.json fresh on every call (cheap; lets most settings change without a restart)."""
    c = dict(DEFAULT_CONF)
    try:
        with open(CONF_PATH, encoding="utf-8") as f:
            c.update(json.load(f))
    except FileNotFoundError:
        pass
    return c


@dataclass
class AgentSpec:
    name: str
    backend_name: str
    role: str = ""
    models: dict = field(default_factory=dict)    # {"task": "...", "broadcast": "..."}; empty = backend default
    options: dict = field(default_factory=dict)
    backend: object = None

    @property
    def kind(self):
        return self.backend.kind              # "local" (run by a bridge worker) | "external" (woken by webhook)

    @property
    def short_role(self):
        return re.split(r"[.。;；]", self.role.strip(), maxsplit=1)[0] or self.name


AGENTS = {}              # name -> AgentSpec
_MENTION = {"re": None, "names": {}}


def load_agents(c=None):
    """Instantiate the configured backends. Raises ValueError with a readable message on bad config."""
    from .backends import make_backend
    c = c or conf()
    AGENTS.clear()
    for name, d in (c.get("agents") or {}).items():
        if "backend" not in d:
            raise ValueError(f"agent {name!r}: missing 'backend'")
        spec = AgentSpec(name=name, backend_name=d["backend"], role=d.get("role", ""),
                         models=d.get("models") or {}, options=d.get("options") or {})
        spec.backend = make_backend(spec)
        AGENTS[name] = spec
    for key in ("manager", "deputy"):
        if c.get(key) and c[key] not in AGENTS:
            raise ValueError(f"config {key}={c[key]!r} is not a defined agent")
    names = sorted(AGENTS, key=len, reverse=True)
    _MENTION["names"] = {n.lower(): n for n in AGENTS}
    alt = "|".join([re.escape(n) for n in names] + ["all", "everyone", "所有人"])
    _MENTION["re"] = re.compile(r"@(" + alt + r")(?![A-Za-z0-9_])", re.I)
    return AGENTS


def local_agents():
    return [n for n, a in AGENTS.items() if a.kind == "local"]


def mention_re():
    return _MENTION["re"] or re.compile(r"@(all|everyone|所有人)", re.I)


def canon_agent(name):
    return _MENTION["names"].get((name or "").lower())
