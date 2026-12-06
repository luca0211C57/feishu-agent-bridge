"""Backend registry. Config: agents.<Name>.backend = one of REGISTRY's keys, or a dotted path "pkg.module:ClassName"."""
import importlib

from .base import Backend, RunRequest, RunResult
from .cli import AgyCli, ClaudeCli, CodexCli, CommandBackend, DshCli, GrokCli
from .external import ExternalWebhookBackend
from .mock import MockBackend
from .xai import XaiBackend

__all__ = ["Backend", "RunRequest", "RunResult", "REGISTRY", "make_backend"]

REGISTRY = {
    "claude-cli": ClaudeCli,
    "codex-cli": CodexCli,
    "agy-cli": AgyCli,
    "dsh-cli": DshCli,
    "grok-cli": GrokCli,
    "xai-api": XaiBackend,
    "command": CommandBackend,
    "mock": MockBackend,
    "external-webhook": ExternalWebhookBackend,
}


def make_backend(spec):
    name = spec.backend_name
    cls = REGISTRY.get(name)
    if cls is None and ":" in name:
        mod, _, attr = name.partition(":")
        cls = getattr(importlib.import_module(mod), attr)
    if cls is None:
        raise ValueError(f"agent {spec.name!r}: unknown backend {name!r} (known: {', '.join(sorted(REGISTRY))})")
    return cls(spec)
