"""A remote agent woken by webhook (e.g. a hosted bot). The bridge POSTs the job; the agent answers later with
`python -m agent_bridge.reply --agent NAME --chat ... --text ...`. Because it can fail silently, a manager of this
kind is covered by the deputy fallback (see ARCHITECTURE.md).

options: url_env / secret_env (names of environment variables; defaults <NAME>_WEBHOOK_URL / <NAME>_WEBHOOK_SECRET)."""
import os, re

import requests

from .base import Backend


class ExternalWebhookBackend(Backend):
    kind = "external"

    def _env(self, which):
        default = re.sub(r"\W", "_", self.spec.name).upper() + f"_WEBHOOK_{which}"
        return os.environ.get(self.options.get(f"{which.lower()}_env", default), "")

    def available(self):
        ok = bool(self._env("URL"))
        return ok, "webhook configured" if ok else "webhook URL env var not set"

    def notify(self, payload):
        url, secret = self._env("URL"), self._env("SECRET")
        if not url:
            return "not configured"
        try:
            r = requests.post(url, json=payload, timeout=20,
                              headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
            return r.status_code
        except Exception as e:  # noqa: BLE001
            return f"error {type(e).__name__}"
