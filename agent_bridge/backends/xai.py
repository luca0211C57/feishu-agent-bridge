"""xAI Grok over HTTPS (no CLI needed). Uses the Responses API (xAI's primary text API) by default; set
options.api = "chat" for the OpenAI-compatible Chat Completions endpoint (still served, but marked deprecated by xAI).

options: model (or config models.task/broadcast), api ("responses"|"chat"), base_url (default https://api.x.ai/v1 or
$XAI_BASE_URL), api_key_env (default XAI_API_KEY), store (default false: do not retain chats server-side),
max_output_tokens, temperature, system_extra.

The request runs in a worker thread and the caller waits against the WALL clock, so a frozen/throttled host cannot
stretch the deadline (a plain `requests` timeout is a per-socket idle timer and is not a total deadline either)."""
import os, threading, time

import requests

from .base import Backend, RunResult
from ..i18n import t

DEFAULT_BASE = "https://api.x.ai/v1"
DEFAULT_MODEL = "grok-4.7"


class XaiError(Exception):
    def __init__(self, msg, retry=False):
        super().__init__(msg); self.retry = retry


def extract_text(api, data):
    if api == "chat":
        return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    parts = []
    for item in data.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") in ("output_text", "text") and c.get("text"):
                    parts.append(c["text"])
    return "".join(parts)


class XaiBackend(Backend):
    touches_workdir = False   # text in, text out: no filesystem tools

    def key(self):
        return os.environ.get(self.options.get("api_key_env", "XAI_API_KEY"), "")

    def base_url(self):
        return (self.options.get("base_url") or os.environ.get("XAI_BASE_URL") or DEFAULT_BASE).rstrip("/")

    def available(self):
        env = self.options.get("api_key_env", "XAI_API_KEY")
        return (bool(self.key()), f"{env} is set" if self.key() else f"{env} is not set")

    def _payload(self, req):
        model = req.model or self.options.get("model") or DEFAULT_MODEL
        system = (req.system or "") + (("\n" + self.options["system_extra"]) if self.options.get("system_extra") else "")
        user = req.user or req.prompt
        if self.options.get("api") == "chat":
            msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
            body = {"model": model, "messages": msgs, "stream": False}
            if self.options.get("max_output_tokens"): body["max_tokens"] = self.options["max_output_tokens"]
            path = "/chat/completions"
        else:
            body = {"model": model, "input": user, "store": bool(self.options.get("store", False))}
            if system: body["instructions"] = system
            if self.options.get("max_output_tokens"): body["max_output_tokens"] = self.options["max_output_tokens"]
            path = "/responses"
        if self.options.get("temperature") is not None:
            body["temperature"] = self.options["temperature"]
        return path, body

    def _call(self, path, body, budget):
        try:
            r = requests.post(self.base_url() + path, json=body, timeout=(min(10, max(1, budget)), max(1, budget)),
                              headers={"Authorization": f"Bearer {self.key()}", "Content-Type": "application/json"})
        except (requests.Timeout, requests.ConnectionError) as e:
            raise XaiError(f"network error: {type(e).__name__}", retry=True)
        if r.status_code in (429, 500, 502, 503, 504):
            raise XaiError(f"xAI API {r.status_code}: {r.text[:200]}", retry=True)
        if r.status_code != 200:
            hint = " (check XAI_API_KEY)" if r.status_code in (401, 403) else ""
            raise XaiError(f"xAI API {r.status_code}{hint}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            raise XaiError("xAI API returned non-JSON")

    def run(self, req):
        if not self.key():
            env = self.options.get("api_key_env", "XAI_API_KEY")
            return RunResult(False, t("internal_error", err=f"{env} is not set"), "error")
        path, body = self._payload(req)
        api = "chat" if path == "/chat/completions" else "responses"
        t0 = time.time(); m0 = time.monotonic()
        box = {}

        def work():
            try:
                last = None
                for attempt in range(3):
                    left = req.timeout - (time.time() - t0)
                    if left < 1:
                        break
                    try:
                        box["data"] = self._call(path, body, left); return
                    except XaiError as e:
                        last = e
                        if not e.retry:
                            break
                        time.sleep(min(2 ** attempt, 5))
                box["err"] = last or XaiError("no time left")
            except Exception as e:  # noqa: BLE001
                box["err"] = e
        th = threading.Thread(target=work, daemon=True, name="xai-call"); th.start()
        while th.is_alive():
            if time.time() - t0 >= req.timeout or time.monotonic() - m0 >= req.timeout:
                return RunResult(False, t("timeout_text", sec=req.timeout), "timeout")   # thread is a daemon: abandoned
            th.join(0.25)
        if "err" in box:
            return RunResult(False, t("internal_error", err=str(box["err"])), "error")
        text = extract_text(api, box["data"]).strip()
        return RunResult(True, text or t("empty"), "ok")
