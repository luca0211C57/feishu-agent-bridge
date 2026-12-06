"""In-memory stand-ins for Feishu, used by the self-test and the `--dry-run` demo. No network, nothing is posted."""
import json, time

CHAT = "oc_demo_chat"
USER = "ou_demo_user"


def now_ms():
    return str(int(time.time() * 1000))


class FakeApp:
    """Same surface as feishu.App that the bridge uses. Records everything; optionally calls on_send(chat, md)."""

    def __init__(self, key, agent, on_send=None):
        self.key, self.agent, self.on_send = key, agent, on_send
        self.reactions, self.sent, self.polled, self.fail_poll, self.items = [], [], 0, False, []

    def react(self, mid, emo="OnIt"):
        self.reactions.append((mid, emo, time.time())); return f"r_{len(self.reactions)}"

    def unreact(self, mid, rid): pass

    def send_markdown(self, chat, md, reply_to=None, in_thread=False):
        self.sent.append((chat, md, reply_to))
        if self.on_send: self.on_send(self.agent, chat, md)
        return f"om_out_{len(self.sent)}_{self.key}"

    def send(self, *a, **k): return "om_x"

    def call(self, method, path, params=None, **k):
        if path == "/im/v1/messages":      # real response shape: data = {"has_more", "items", "page_token"}
            self.polled += 1
            if self.fail_poll: raise TimeoutError("fake read timeout")
            return {"has_more": False, "items": list(self.items), "page_token": ""}
        if path == "/im/v1/chats": return {"items": [{"chat_id": CHAT}]}
        return {}

    def download_resource(self, *a, **k): raise RuntimeError("no network")


def ws_payload(mid, text, mentions=None, chat=CHAT, ct=None):
    """What the Feishu long connection delivers for im.message.receive_v1."""
    return json.dumps({"schema": "2.0", "header": {"event_type": "im.message.receive_v1"},
        "event": {"sender": {"sender_id": {"open_id": USER}, "sender_type": "user"},
                  "message": {"message_id": mid, "chat_id": chat, "chat_type": "group", "message_type": "text",
                              "content": json.dumps({"text": text}, ensure_ascii=False), "mentions": mentions or [],
                              "create_time": ct or now_ms()}}})


def api_item(mid, text, sender_type="user", ct=None, deleted=False, chat=CHAT):
    """One item of GET /im/v1/messages (the shape the catch-up poller parses)."""
    return {"body": {"content": json.dumps({"text": text}, ensure_ascii=False)}, "chat_id": chat,
            "create_time": ct or now_ms(), "deleted": deleted, "message_id": mid, "message_position": "1",
            "msg_type": "text", "sender": {"id": USER, "id_type": "open_id", "sender_type": sender_type, "tenant_key": "t"},
            "update_time": now_ms(), "updated": False}


def mention(name, n=1):
    return [{"key": f"@_user_{n}", "id": {"open_id": f"ou_{name.lower()}"}, "name": name}]
