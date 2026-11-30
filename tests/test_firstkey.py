"""The first command key over an admin login (W-45b-2): the job's order, refusals, the login limit
kept on disk across runs, the links the password may cross, and the password kept nowhere."""
import asyncio
import logging

import pytest

from mccontrol import firstkey, store as _store
from mccontrol.firstkey import FirstKey, FirstKeyError

NODE = "a1b2c3d4" + "5e" * 28
OWNER = "C0FFEE42" + "AB" * 28
PASSWORD = "s3cret-admin-pw"


class Comp:
    def __init__(self, result="admin", replies=None):
        self.result, self.replies, self.sent, self.logins = result, dict(replies or {}), [], 0

    async def login(self, key, password):
        self.logins += 1
        return {"result": self.result, "flood": True, "timeout": 0}

    async def cli(self, key, text):
        self.sent.append(text)
        verb = text.split(" ")[0] + (" " + text.split(" ")[1] if text.startswith("set") else "")
        return {"reply": self.replies.get(verb, "OK"), "others": [{"text": "chatter"}]}


@pytest.fixture
def store(tmp_path):
    return _store.Store(tmp_path / "home")


def run(c):
    return asyncio.run(c)


def job(store, comp, spec="serial:/dev/ttyUSB0", now=lambda: 1000.0):
    return FirstKey(store, comp, spec, OWNER, NODE, now=now)


def test_the_whole_flow_on_an_observer_image(store):
    comp = Comp(replies={"set cmd": "OK - reboot to apply"})
    j = job(store, comp)
    assert run(j.login(PASSWORD)) == {"result": "admin", "flood": True, "left": 2}
    k = run(j.set_key())
    assert k["ok"] and k["others"] == [{"text": "chatter"}]
    on = run(j.plane_on())
    assert on["ok"] and on["need_reboot"]
    run(j.reboot())
    assert comp.sent == [f"set cmd.pubkey {OWNER}", "set cmd on", "reboot"]


def test_order_is_enforced(store):
    j = job(store, Comp(result="guest"))
    with pytest.raises(FirstKeyError) as e:
        run(j.set_key())
    assert e.value.code == "order"
    run(j.login(PASSWORD))                          # guest: not admin
    with pytest.raises(FirstKeyError):
        run(j.set_key())
    j2 = job(store, Comp(replies={"set cmd.pubkey": "Err - a key is set"}))
    run(j2.login(PASSWORD))
    assert run(j2.set_key())["reason"] == "keySet"
    for step in (j2.plane_on, j2.reboot):
        with pytest.raises(FirstKeyError):
            run(step())


@pytest.mark.parametrize("reply,reason", [
    ("Err - the admin password is still the default", "defaultPassword"),
    ("Err - the admin password is under 8 characters", "shortPassword"),
    ("Err - the admin password equals the guest password", "guestPassword"),
    ("Err - use: set cmd.pubkey <64 hex>", "badKey"),
    ("Err - no free slot", "noSlot"),
    ("Unknown command", "unknownCommand"),
    ("", "silent"), (None, "silent"), ("what?", "other")])
def test_the_firmwares_refusals_are_named(reply, reason):
    assert firstkey.verdict_of(reply) == {"ok": False, "reason": reason, "need_reboot": False}
    assert reason in firstkey.EXPLAIN


def test_a_plain_ok_needs_no_reboot():
    assert firstkey.verdict_of("OK") == {"ok": True, "reason": None, "need_reboot": False}


def test_three_logins_in_ten_minutes_then_a_stop_across_two_runs(tmp_path):
    t = [1000.0]
    first = _store.Store(tmp_path / "home")
    for _ in range(2):
        run(job(first, Comp(result="silent"), now=lambda: t[0]).login(PASSWORD))
    second = _store.Store(tmp_path / "home")        # a new run of the tool
    run(job(second, Comp(result="silent"), now=lambda: t[0]).login(PASSWORD))
    comp = Comp()
    with pytest.raises(FirstKeyError) as e:
        run(job(second, comp, now=lambda: t[0]).login(PASSWORD))
    assert e.value.code == "tries" and comp.logins == 0
    t[0] += firstkey.WINDOW_SECS + 1
    assert run(job(second, comp, now=lambda: t[0]).login(PASSWORD))["result"] == "admin"


@pytest.mark.parametrize("spec,ok", [
    ("serial:/dev/ttyUSB0", True), ("ble:AA:BB:CC:DD:EE:FF", True), ("tcp:127.0.0.1:5000", True),
    ("tcp:localhost:5000", True), ("tcp:[::1]:5000", True), ("tcp:10.13.110.33:5001", False),
    ("tcp:companion.example:5000", False)])
def test_only_a_link_that_is_not_a_plain_network_one_carries_the_password(store, spec, ok):
    comp = Comp()
    j = job(store, comp, spec=spec)
    if ok:
        run(j.login(PASSWORD))
    else:
        with pytest.raises(FirstKeyError) as e:
            run(j.login(PASSWORD))
        assert e.value.code == "insecure" and comp.logins == 0


def test_bad_passwords_are_refused_before_anything_is_sent(store):
    comp = Comp()
    for pw, word in (("", "type"), ("x" * 16, "15 bytes"), ("ååååååå" + "a" * 2, "15 bytes")):
        with pytest.raises(FirstKeyError, match=word):
            run(job(store, comp).login(pw))
    assert comp.logins == 0


def test_the_password_is_kept_nowhere(store, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    comp = Comp(result="failed")
    run(job(store, comp).login(PASSWORD))
    with pytest.raises(FirstKeyError) as e:
        run(job(store, comp, spec="tcp:10.0.0.5:5000").login(PASSWORD))
    files = "".join(p.read_text(errors="ignore") for p in (tmp_path / "home").rglob("*") if p.is_file())
    out = capsys.readouterr()
    for where in (files, caplog.text, out.out, out.err, str(e.value), repr(e.value)):
        assert PASSWORD not in where
