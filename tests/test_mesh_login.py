"""The companion's admin login and console command (W-45b-1), against a stand-in for meshcore's
MeshCore object: the real Companion code runs, only the radio is faked."""
import asyncio
import logging
from types import SimpleNamespace

from mccontrol import mesh

KEY = "a1b2c3d4" + "5e" * 28
OTHER = "9e8f7a6b" + "11" * 28
PASSWORD = "hunter2-secret"


class E:
    MSG_SENT, ERROR = "message_sent", "error"
    LOGIN_SUCCESS, LOGIN_FAILED = "login_success", "login_failed"
    CONTACT_MSG_RECV, CHANNEL_MSG_RECV = "contact_message", "channel_message"
    MESSAGES_WAITING, NO_MORE_MSGS = "messages_waiting", "no_more_messages"


class FakeMC:
    """Records frames; `script` is what the 'radio' does after a frame: a list of (event type,
    payload) fired at once, or queued for get_msg when `queued` is set."""

    def __init__(self, after_send=(), queued=(), sent_type=1, timeout_ms=0):
        self.frames, self.cmds, self.subs = [], [], []
        self.after_send, self.queue = list(after_send), list(queued)
        self.sent_type, self.timeout_ms = sent_type, timeout_ms
        self.fetches = 0
        self.commands = SimpleNamespace(send=self._send, send_cmd=self._send_cmd, get_msg=self._get_msg)

    def subscribe(self, kind, fn):
        s = (kind, fn)
        self.subs.append(s)
        return s

    def unsubscribe(self, s):
        self.subs.remove(s)

    def fire(self, kind, payload):
        for k, fn in list(self.subs):
            if k == kind:
                fn(SimpleNamespace(type=kind, payload=payload))

    def _sent(self):
        for kind, payload in self.after_send:
            self.fire(kind, payload)
        return SimpleNamespace(type=E.MSG_SENT, payload={"type": self.sent_type, "suggested_timeout": self.timeout_ms})

    async def _send(self, data, kinds):
        logging.getLogger("meshcore").debug("raw frame %s", data.hex())   # as tcp_cx does
        self.frames.append(data)
        return self._sent()

    async def _send_cmd(self, dst, text):
        self.cmds.append((dst, text))
        return self._sent()

    async def _get_msg(self):
        self.fetches += 1
        if not self.queue:
            return SimpleNamespace(type=E.NO_MORE_MSGS, payload={})
        kind, payload = self.queue.pop(0)
        self.fire(kind, payload)
        return SimpleNamespace(type=kind, payload=payload)


def companion(mc, monkeypatch):
    monkeypatch.setattr(mesh, "MIN_WAIT_SECS", 0.3)
    monkeypatch.setattr(mesh, "FETCH_EVERY_SECS", 0.1)
    c = mesh.Companion("tcp:127.0.0.1:5000")
    c.mc, c._events = mc, E
    return c


def run(coro):
    return asyncio.run(coro)


def ok(prefix, admin=True):
    return (E.LOGIN_SUCCESS, {"pubkey_prefix": prefix, "is_admin": admin})


def test_the_login_frame_is_0x1a_the_whole_key_and_the_password(monkeypatch):
    mc = FakeMC([ok(KEY[:12])])
    out = run(companion(mc, monkeypatch).login(KEY, PASSWORD))
    assert mc.frames == [b"\x1a" + bytes.fromhex(KEY) + PASSWORD.encode()]
    assert out == {"result": "admin", "flood": True, "timeout": 0.0}
    assert mc.subs == []                                    # nothing left subscribed


def test_guest_failed_and_silence_are_told_apart(monkeypatch):
    assert run(companion(FakeMC([ok(KEY[:12], admin=False)]), monkeypatch).login(KEY, PASSWORD))["result"] == "guest"
    assert run(companion(FakeMC([(E.LOGIN_FAILED, {"pubkey_prefix": KEY[:12]})]), monkeypatch).login(KEY, PASSWORD))["result"] == "failed"
    assert run(companion(FakeMC([]), monkeypatch).login(KEY, PASSWORD))["result"] == "silent"


def test_a_login_answer_from_another_node_is_not_ours(monkeypatch):
    mc = FakeMC([ok(OTHER[:12]), (E.LOGIN_FAILED, {"pubkey_prefix": OTHER[:12]})])
    assert run(companion(mc, monkeypatch).login(KEY, PASSWORD))["result"] == "silent"


def test_the_password_is_never_logged_even_at_debug(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="meshcore")
    run(companion(FakeMC([ok(KEY[:12])]), monkeypatch).login(KEY, PASSWORD))
    assert PASSWORD not in caplog.text and PASSWORD.encode().hex() not in caplog.text
    assert logging.getLogger("meshcore").level == logging.DEBUG      # restored afterwards


def test_the_reply_is_found_among_other_messages_which_are_returned(monkeypatch):
    queued = [(E.CONTACT_MSG_RECV, {"pubkey_prefix": "beefbeefbeef", "txt_type": 0, "text": "hej"}),
              (E.CHANNEL_MSG_RECV, {"channel_idx": 0, "text": "public chatter"}),
              (E.CONTACT_MSG_RECV, {"pubkey_prefix": KEY[:12], "txt_type": 1, "text": "OK - reboot to apply"})]
    mc = FakeMC(queued=queued)
    out = run(companion(mc, monkeypatch).cli(KEY, "set cmd on"))
    assert mc.cmds == [({"public_key": KEY, "type": 2}, "set cmd on")]
    assert out["reply"] == "OK - reboot to apply"
    assert [m["text"] for m in out["others"]] == ["hej", "public chatter"]
    assert mc.subs == []


def test_a_plain_message_from_the_node_is_not_its_console_answer(monkeypatch):
    mc = FakeMC(queued=[(E.CONTACT_MSG_RECV, {"pubkey_prefix": KEY[:12], "txt_type": 0, "text": "a chat line"})])
    out = run(companion(mc, monkeypatch).cli(KEY, "ver"))
    assert out["reply"] is None and out["others"][0]["text"] == "a chat line"


def test_messages_waiting_triggers_a_fetch(monkeypatch):
    mc = FakeMC(after_send=[(E.MESSAGES_WAITING, {})],
                queued=[(E.CONTACT_MSG_RECV, {"pubkey_prefix": KEY[:12], "txt_type": 1, "text": "v1.18.0"})])
    monkeypatch.setattr(mesh, "FETCH_EVERY_SECS", 60)                  # only the push can fetch
    c = companion(mc, monkeypatch)
    monkeypatch.setattr(mesh, "FETCH_EVERY_SECS", 60)
    assert run(c.cli(KEY, "ver"))["reply"] == "v1.18.0" and mc.fetches >= 1
