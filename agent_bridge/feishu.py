"""Minimal Feishu OpenAPI REST client (tenant token cached). One instance per app."""
import json, logging, mimetypes, os, threading, time
import requests

DEFAULT_BASE = "https://open.feishu.cn"   # Lark (international): https://open.larksuite.com
log = logging.getLogger("feishu")


class FeishuError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}"); self.code = code


class App:
    def __init__(self, key, agent, app_id, app_secret, base_url=DEFAULT_BASE):
        self.key, self.agent, self.app_id, self._secret = key, agent, app_id, app_secret
        self.base = base_url.rstrip("/") + "/open-apis"
        self._tok, self._exp, self._lock = None, 0, threading.Lock()
        self.bot_open_id, self.bot_name = None, None
        self.http = None  # created lazily; dropped on timeout (stale keep-alive connections through some proxies hang)

    def _session(self):
        if self.http is None:
            self.http = requests.Session()
        return self.http

    def _reset_session(self):
        if self.http is not None:
            try: self.http.close()
            except Exception: pass
            self.http = None

    def token(self, timeout=10):
        with self._lock:
            if not self._tok or time.time() > self._exp - 120:
                last = None
                for _ in (1, 2):
                    try:
                        r = self._session().post(f"{self.base}/auth/v3/tenant_access_token/internal",
                                                 json={"app_id": self.app_id, "app_secret": self._secret},
                                                 timeout=timeout).json()
                        if r.get("code") != 0:
                            raise FeishuError(r.get("code"), r.get("msg"))
                        self._tok, self._exp = r["tenant_access_token"], time.time() + r.get("expire", 7200)
                        last = None; break
                    except (requests.Timeout, requests.ConnectionError) as e:
                        last = e; self._reset_session()
                if last: raise last
            return self._tok

    def call(self, method, path, params=None, body=None, files=None, data=None, raw=False, timeout=12):
        last = None
        for attempt in (1, 2):
            try:
                h = {"Authorization": f"Bearer {self.token()}"}
                r = self._session().request(method, self.base + path, params=params, json=body, files=files, data=data,
                                            headers=h, timeout=timeout)
                if raw:
                    if r.status_code != 200:
                        raise FeishuError(r.status_code, r.text[:300])
                    return r
                try:
                    j = r.json()
                except ValueError:
                    raise FeishuError(r.status_code, r.text[:300])
                if j.get("code") != 0:
                    raise FeishuError(j.get("code"), j.get("msg"))
                return j.get("data") or {}
            except (requests.Timeout, requests.ConnectionError) as e:
                last = e
                log.warning("http %s %s via %s: %s (try %s)", method, path, self.key, e, attempt)
                self._reset_session()
        raise last

    def bot_info(self):
        j = self.call("GET", "/bot/v3/info", raw=True).json()
        if j.get("code") != 0: raise FeishuError(j.get("code"), j.get("msg"))
        return j.get("bot") or {}

    # ---- messages ----
    def send(self, chat_id, msg_type, content, reply_to=None, in_thread=False):
        c = json.dumps(content, ensure_ascii=False)
        d = None
        if reply_to:
            try:
                d = self.call("POST", f"/im/v1/messages/{reply_to}/reply",
                              body={"msg_type": msg_type, "content": c, "reply_in_thread": in_thread})
            except FeishuError as e:
                if e.code not in (230011, 231003):  # the user withdrew/deleted the message: post normally instead of failing
                    raise
                log.warning("reply target %s gone (%s); sending without reply", reply_to, e.code)
        if d is None:
            d = self.call("POST", "/im/v1/messages", params={"receive_id_type": "chat_id"},
                          body={"receive_id": chat_id, "msg_type": msg_type, "content": c})
        return d.get("message_id")

    def send_markdown(self, chat_id, md, reply_to=None, in_thread=False):
        try:
            return self.send(chat_id, "post", {"zh_cn": {"content": [[{"tag": "md", "text": md}]]}}, reply_to, in_thread)
        except FeishuError as e:
            if e.code in (230002, 230001, 99991672, 99991663, 99991668):  # not in chat / perms / token: don't mask
                raise
            log.warning("post/md failed (%s), falling back to text", e)
            return self.send(chat_id, "text", {"text": md}, reply_to, in_thread)

    def upload_image(self, path):
        with open(path, "rb") as f:
            d = self.call("POST", "/im/v1/images", data={"image_type": "message"}, files={"image": f})
        return d["image_key"]

    def upload_file(self, path):
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        ft = {"pdf": "pdf", "doc": "doc", "docx": "doc", "xls": "xls", "xlsx": "xls", "csv": "xls",
              "ppt": "ppt", "pptx": "ppt"}.get(ext, "stream")
        with open(path, "rb") as f:
            d = self.call("POST", "/im/v1/files", data={"file_type": ft, "file_name": os.path.basename(path)},
                          files={"file": (os.path.basename(path), f, mimetypes.guess_type(path)[0] or "application/octet-stream")})
        return d["file_key"]

    def react(self, message_id, emoji="OnIt"):
        d = self.call("POST", f"/im/v1/messages/{message_id}/reactions", body={"reaction_type": {"emoji_type": emoji}})
        return d.get("reaction_id")

    def unreact(self, message_id, reaction_id):
        self.call("DELETE", f"/im/v1/messages/{message_id}/reactions/{reaction_id}")

    def download_resource(self, message_id, file_key, kind, dest):
        r = self.call("GET", f"/im/v1/messages/{message_id}/resources/{file_key}", params={"type": kind}, raw=True)
        with open(dest, "wb") as f:
            f.write(r.content)
        return dest
