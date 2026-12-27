"""A command that restarts the node (W-73, W-74): after `reboot` or `ota update` the tool watches
the node's own alive for its boot message instead of calling silence a failure, and after an
update sends `ver` and holds it against the build the node announced. A FAKE broker plays a lou-20
node on a FAKE clock: what it publishes, and when, is the test's script. Nothing opens a broker."""
from types import SimpleNamespace
import types

import pytest

from mccontrol import actions, envelope, mcc3, plane, store as _store, transport

OWNER_SEED = bytes(0x11 + i for i in range(32)).hex()
NODE_SEED = bytes(0xA0 + i for i in range(32)).hex()
NODE = envelope.public_key_hex(NODE_SEED)
OWNER = envelope.public_key_hex(OWNER_SEED)


def alive(**over):
    fields = {"boot": 3, "sequence": 1, "uptime": 3600, "clock": 1795000000, "last_counter": 7, "interval": 900,
              "flags": 0x0A, "mesh": 2, "fingerprint": OWNER[:8], "via": 0, "version": "lou-22", "region": "se-jkp",
              "name": "SE-JKG-MAST"}
    fields.update(over)
    return mcc3.seal_alive(mcc3.node_keys(NODE_SEED, OWNER), fields).encode()


class Clock:
    """Seconds that pass only when the code under test sleeps; each sleep delivers what is due."""

    def __init__(self):
        self.t = 0.0
        self.due = []           # (at, deliver)

    def __call__(self):
        return self.t

    def sleep(self, secs):
        self.t += max(secs, 0.01)
        ready = [d for d in self.due if d[0] <= self.t]
        self.due = [d for d in self.due if d[0] > self.t]
        for _at, deliver in sorted(ready, key=lambda d: d[0]):
            deliver()


class Node:
    """The script: the retained alive, and per command what the node does `after` seconds:
    ("answer", code, reply) or ("alive", payload bytes)."""

    def __init__(self, clock, retained=None, plan=None):
        self.clock, self.retained, self.plan = clock, retained, plan or {}
        self.published = []


def fake_client(node):
    class Client:
        def __init__(self, config, seed_hex=None):
            self.on_connect = self.on_message = self.on_subscribe = None

        def username_pw_set(self, *_a):
            pass

        def connect(self, *_a, **_k):
            pass

        def loop_start(self):
            self.on_connect(self, None, None, types.SimpleNamespace(is_failure=False))

        def _deliver(self, topic, payload):
            self.on_message(self, None, types.SimpleNamespace(topic=topic, payload=payload))

        def subscribe(self, topic, qos=0):
            if topic == mcc3.alive_topic(NODE) and node.retained is not None:
                node.clock.due.append((node.clock.t + 0.05, lambda: self._deliver(topic, node.retained)))

        def publish(self, topic, payload, qos=0, retain=False):
            node.published.append(topic)
            if topic == mcc3.command_topic(NODE):
                cmd = mcc3.open_command(NODE_SEED, OWNER, payload)
                keys = mcc3.node_keys(NODE_SEED, OWNER)
                for after, *what in node.plan.get(cmd["command"], []):
                    if what[0] == "answer":
                        body = mcc3.seal_result(keys, cmd["counter"], what[1], 1795000005, cmd["command"], what[2]).encode()
                        at, deliver = after, (lambda b=body: self._deliver(mcc3.reply_topic(cmd["rid"]), b))
                    else:
                        at, deliver = after, (lambda b=what[1]: self._deliver(mcc3.alive_topic(NODE), b))
                    node.clock.due.append((node.clock.t + at, deliver))
            return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    return Client


CONFIG = {"broker": "broker.invalid", "port": 8883, "tls": True}


def watch(node, command="reboot", before=None, progress=None, wait_secs=None):
    plane.new_session()
    return plane.send_restart(CONFIG, OWNER_SEED, NODE, command, 100, {}, before=before, client_factory=fake_client(node),
                              clock=node.clock, sleep=node.clock.sleep, progress=progress, wait_secs=wait_secs)


# -- the watch (plane.send_restart) -----------------------------------------------------------

def test_reboot_without_an_answer_is_back_when_the_boot_alive_comes():
    """The bench of 2026-12-20: the node restarts before it answers. Gone, then a new boot."""
    c = Clock()
    node = Node(c, retained=alive(boot=3), plan={"reboot": [(2, "alive", b""), (41, "alive", alive(boot=4, uptime=12))]})
    _t, _p, answers, w = watch(node)
    assert answers == {}
    assert w["state"] == "back" and w["after"] == 41 and w["gone"] is True and w["fields"]["boot"] == 4
    assert c.t < 60                                     # it stops at the alive, not at the end of the wait


def test_a_replay_of_the_alive_before_is_not_back_and_the_wait_ends_not_back():
    c = Clock()
    node = Node(c, retained=alive(boot=3), plan={"reboot": [(1, "answer", 0, "OK - rebooting"),
                                                           (30, "alive", alive(boot=3, sequence=2, uptime=5))]})
    _t, _p, answers, w = watch(node)
    assert answers[NODE[:8]].reply == "OK - rebooting"
    assert w["state"] == "not-back" and w["waited"] == 180      # boot 3 again is the same boot, whatever its uptime


def test_with_no_retained_alive_the_kept_one_is_the_alive_before():
    c = Clock()
    node = Node(c, retained=None, plan={"reboot": [(20, "alive", alive(boot=4, uptime=15, sequence=2)),
                                                  (50, "alive", alive(boot=5, uptime=10))]})
    _t, _p, _a, w = watch(node, before={"boot": 4, "sequence": 1})
    assert w["state"] == "back" and w["after"] == 50      # boot 4 is the boot it had, however young


def test_with_no_alive_before_at_all_a_young_uptime_counts():
    c = Clock()
    node = Node(c, retained=None, plan={"reboot": [(20, "alive", alive(boot=7, uptime=999)),
                                                  (45, "alive", alive(boot=8, uptime=15))]})
    _t, _p, _a, w = watch(node)
    assert w["state"] == "back" and w["after"] == 45         # uptime 999 s at 20 s cannot be this boot


def test_a_refusal_ends_the_watch_at_once():
    c = Clock()
    node = Node(c, retained=alive(), plan={"reboot": [(1, "answer", 6, "")]})
    _t, _p, _a, w = watch(node)
    assert w["state"] == "no-restart" and c.t < 5


def test_an_update_that_does_not_start_ends_the_watch():
    c = Clock()
    node = Node(c, retained=alive(), plan={"ota update": [(1, "answer", 0, "> up to date: v1.19.0-lou-22 (24b0b17)")]})
    _t, _p, _a, w = watch(node, "ota update")
    assert w["state"] == "no-restart" and c.t < 5


def test_ota_update_waits_ten_minutes():
    c = Clock()
    node = Node(c, retained=alive(), plan={"ota update": [(1, "answer", 0, "> Updating to v1.19.0-lou-23 (c435adc): "
                                                                         "rebooting into update mode (~1 min offline).")]})
    _t, _p, _a, w = watch(node, "ota update")
    assert w["state"] == "not-back" and w["waited"] == 600
    assert plane.restart_wait("OTA  Update") == 600 and plane.restart_wait("reboot") == 180
    assert plane.restart_wait("ver") is None and plane.restart_wait("ota check") is None


def test_esc_stops_the_watch():
    c = Clock()
    node = Node(c, retained=alive(), plan={})
    _t, _p, _a, w = watch(node, progress=lambda elapsed, total, answered: elapsed > 10)
    assert w["state"] == "stopped" and 10 <= c.t < 15


def test_the_version_after_an_update_is_kept_without_control_characters(monkeypatch):
    kept = {}
    store = SimpleNamespace(device=lambda _n: None, update_device=lambda _n, **c: kept.update(c))
    answer = SimpleNamespace(ok=True, reply="> v1\x1b\x00x (Build: 1)")
    monkeypatch.setattr(actions, "_send_mcc3", lambda *_a, **_k: (0, 0, {"N": answer}, 0))
    lines = actions._verify_update(store, {}, {"node": "N"}, None, None, None)
    assert kept == {"ver": "v1x (Build: 1)"} and "now on v1x " in lines[0]


def test_update_target_and_runs_build():
    reply = "> Updating to v1.19.0-lou-23 (c435adc): rebooting into update mode (~1 min offline). Check 'get ota' and 'ver' after."
    assert plane.update_target(reply) == "v1.19.0-lou-23 (c435adc)"
    assert plane.update_target("Beginning update... (node will reboot if successful)") is None
    target = "v1.19.0-lou-23 (c435adc)"
    assert plane.runs_build(target, "v1.19.0-lou-23-arrc-observer-c435adc4 (Build: 20-Dec-2026)")
    assert not plane.runs_build(target, "v1.19.0-lou-22-arrc-observer-24b0b17a (Build: 10-Dec-2026)")
    assert plane.runs_build("c435adc", "v1.19.0-lou-23-arrc-c435adc (Build: x)")
    assert plane.runs_build("v1.19.0-lou-23", "v1.19.0-lou-23-arrc (Build: x)")
    assert not plane.runs_build("v1.19.0-lou-23", "v1.19.0-lou-22-arrc (Build: x)")


# -- what the tool shows (actions) ------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    s = _store.Store(tmp_path / "home")
    s.import_key(OWNER_SEED)
    s.save_config(broker="broker.invalid", tls=True, port=8883)
    s.add_device("Mast", NODE, "", key=NODE)
    s.update_device(NODE[:8], alive={"state": "online", "boot": 3, "sequence": 1, "version": "lou-22"}, ver="v1.19.0-lou-22")
    plane.new_session()
    yield s
    plane.new_session()


def run_send(home, monkeypatch, node, command):
    monkeypatch.setattr(transport, "_client", fake_client(node))
    real = plane.send_restart
    monkeypatch.setattr(plane, "send_restart", lambda *a, **k: real(*a, **dict(k, clock=node.clock, sleep=node.clock.sleep)))
    # the `ver` and `get ota` after an update go through plane.send: answered at once, no clock
    monkeypatch.setattr(transport, "_wait", lambda total, done, answered, progress: node.clock.sleep(1))
    return actions.send(home, command, device=home.device("mast"))


def test_reboot_shows_back_after_n_seconds_not_no_answer(home, monkeypatch):
    c = Clock()
    node = Node(c, retained=alive(boot=3), plan={"reboot": [(38, "alive", alive(boot=4, uptime=8))]})
    _t, _p, _a, lines = run_send(home, monkeypatch, node, "reboot")
    text = "\n".join(lines)
    assert "no answer" not in text and "restarting" in text and "back after 38 s (boot 4, lou-22)" in text
    assert home.device("mast")["alive"]["boot"] == 4


def test_a_reboot_not_back_is_said_plainly_not_as_an_error(home, monkeypatch):
    c = Clock()
    node = Node(c, retained=alive(boot=3), plan={"reboot": [(1, "answer", 0, "OK - rebooting")]})
    _t, _p, _a, lines = run_send(home, monkeypatch, node, "reboot")
    assert lines[0].split(None, 1)[1].startswith("OK - rebooting")
    assert "not back yet after 3 min: not an error" in lines[1]


def update_plan(ver_reply, ota_reply="> channel stable, last: failed (HTTP 404)"):
    return {"ota update": [(1, "answer", 0, "> Updating to v1.19.0-lou-23 (c435adc): rebooting into update mode "
                                            "(~1 min offline). Check 'get ota' and 'ver' after."),
                           (3, "alive", b""), (95, "alive", alive(boot=5, uptime=20, version="lou-23"))],
            "ver": [(0.2, "answer", 0, ver_reply)],
            "get ota": [(0.2, "answer", 0, ota_reply)]}


def test_ota_update_back_on_the_announced_build_says_updated(home, monkeypatch):
    c = Clock()
    node = Node(c, retained=alive(boot=4), plan=update_plan("> v1.19.0-lou-23-arrc-observer-c435adc4 (Build: 20-Dec-2026)"))
    _t, _p, _a, lines = run_send(home, monkeypatch, node, "ota update")
    text = "\n".join(lines)
    assert "back after 95 s" in text and "updated to v1.19.0-lou-23-arrc-observer-c435adc4\n" in text + "\n"
    assert "get ota:" not in text
    assert home.device("mast")["ver"].startswith("v1.19.0-lou-23")
    # the update went once: one ota update, one ver, nothing else
    assert node.published.count(mcc3.command_topic(NODE)) == 2


def test_ota_update_back_on_the_old_build_says_still_on_and_why(home, monkeypatch):
    c = Clock()
    node = Node(c, retained=alive(boot=4), plan=update_plan("> v1.19.0-lou-22-arrc-observer-24b0b17a (Build: 10-Dec-2026)"))
    _t, _p, _a, lines = run_send(home, monkeypatch, node, "ota update")
    text = "\n".join(lines)
    assert "still on v1.19.0-lou-22-arrc-observer-24b0b17a, not v1.19.0-lou-23 (c435adc)" in text
    assert "get ota: > channel stable, last: failed (HTTP 404)" in text
    assert node.published.count(mcc3.command_topic(NODE)) == 3      # ota update, ver, get ota: never a second update


def test_ota_update_not_back_sends_no_ver(home, monkeypatch):
    c = Clock()
    plan = update_plan("> x")
    plan["ota update"] = plan["ota update"][:1]
    node = Node(c, retained=alive(boot=4), plan=plan)
    _t, _p, _a, lines = run_send(home, monkeypatch, node, "ota update")
    assert "not back yet after 10 min" in "\n".join(lines)
    assert node.published.count(mcc3.command_topic(NODE)) == 1


def test_a_reboot_over_the_mesh_without_an_answer_says_it_is_expected(home):
    d = home.device("mast")
    args = dict(topic="t", body=b"", info={"path": "flood"}, head="over the mesh", spec="tcp:x", why="",
                fallback=False, wait_secs=None, progress=None, script=None)
    _t, _b, _a, lines = actions._mesh_done(home, home.config(), "reboot", d, result=None, **args)
    assert "expected: the node restarts before it answers" in lines[1]
    _t, _b, _a, lines = actions._mesh_done(home, home.config(), "ver", d, result=None, **args)
    assert "not a refusal" in lines[1]
