"""A node just added (W-75): looked up on the command server (its retained alive, then the server's
sealed history), then, if its alive was seen, one `ver` and on a good answer one `get sensors`, over
MQTT only. One try each. A node never seen, or heard only over the mesh, gets no command. A FAKE
broker plays the command server and a lou-22 node; nothing opens a real broker."""
import json
import pathlib
import time
import types

import pytest

from mccontrol import actions, cli, envelope, history, mcc3, plane, store as _store, transport

SPEC = pathlib.Path(__file__).resolve().parents[1] / "spec"
NODE_SEED = bytes(0xA0 + i for i in range(32)).hex()
NODE = envelope.public_key_hex(NODE_SEED)


def sealed_alive(owner, **over):
    fields = {"boot": 3, "sequence": 1, "uptime": 3600, "clock": int(time.time()) - 300, "last_counter": 7,
              "interval": 900, "flags": 0x0A, "mesh": 2, "fingerprint": owner[:8], "via": 0, "version": "lou-22",
              "region": "se-jkp", "name": "SE-JKG-MAST"}
    fields.update(over)
    return mcc3.seal_alive(mcc3.node_keys(NODE_SEED, owner), fields)


class Server:
    """What the fake command server holds for NODE: the retained alive (bytes, b"" for the will, None
    for nothing), its history records, and per command the node's answer (code, reply), or nothing."""

    def __init__(self, owner, retained=None, records=(), answers=None):
        self.owner, self.retained, self.records, self.answers = owner, retained, list(records), answers or {}
        self.commands, self.asked_history = [], 0

    def client(self, _config, seed_hex=None):
        server = self

        class Client:
            def __init__(self):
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
                if topic == mcc3.alive_topic(NODE) and server.retained is not None:
                    self._deliver(topic, server.retained)

            def publish(self, topic, payload, qos=0, retain=False):
                if topic.startswith(history.REQUEST_TOPIC_PREFIX):
                    server.asked_history += 1
                    start, keys = history.decode_request(payload)
                    rid = topic.rsplit("/", 1)[1]
                    for chunk in history.answer(start, keys, {NODE: server.records}):
                        self._deliver(history.REPLY_TOPIC_PREFIX + rid, chunk.encode())
                elif topic == mcc3.command_topic(NODE):
                    cmd = mcc3.open_command(NODE_SEED, server.owner, payload)
                    server.commands.append(cmd["command"])
                    hit = server.answers.get(cmd["command"])
                    if hit is not None:
                        keys = mcc3.node_keys(NODE_SEED, server.owner)
                        body = mcc3.seal_result(keys, cmd["counter"], hit[0], int(time.time()), cmd["command"], hit[1])
                        self._deliver(mcc3.reply_topic(cmd["rid"]), body.encode())
                else:
                    raise AssertionError(f"nothing else may be published: {topic}")
                return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

            def is_connected(self):
                return True

            def loop_stop(self):
                pass

            def disconnect(self):
                pass

        return Client()


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("MCCONTROL_FAKE_RESULTS", raising=False)
    monkeypatch.setattr(plane, "RETAINED_WAIT_SECS", 0.3)
    monkeypatch.setattr(actions, "CHECK_HISTORY_WAIT_SECS", 0.5)
    monkeypatch.setattr(transport, "TICK_SECS", 0.02)
    plane.new_session()
    s = _store.Store(tmp_path / "home")
    s.create_key()
    s.save_config(broker="broker.invalid", port=8883, tls=True, wait_secs=1)
    s.add_device("Mast", NODE, "")
    return s


def owner_of(store):
    return envelope.public_key_hex(store.seed())


def run(store, server, monkeypatch):
    monkeypatch.setattr(transport, "_client", server.client)
    return actions.check_added(store, store.device(NODE[:8]))


VER = "v1.19.0-lou-22 (Build: 16-Dec-2026)"
SENSORS = "temp 4.5 C, humidity 81 %"


# -- the three outcomes ---------------------------------------------------------------------

def test_a_node_never_seen_gets_no_command_only_advice(store, monkeypatch):
    server = Server(owner_of(store), retained=None, records=[], answers={"ver": (0, VER)})
    r = run(store, server, monkeypatch)
    assert r["seen"] == "never" and r["outcome"] == "never" and r["last_seen"] is None
    assert server.commands == [] and r["sent"] == []
    assert server.asked_history == 1
    said = "\n".join(r["lines"])
    assert "never seen" in said and "set cmd on" in said and "set cmd.pubkey" in said and "Wi-Fi" in said


def test_a_node_seen_but_silent_gets_one_ver_and_nothing_more(store, monkeypatch):
    owner = owner_of(store)
    old = int(time.time()) - 3 * 86400
    rec = history.record(old, history.KIND_ALIVE, mcc3.unb64(sealed_alive(owner, clock=old)))
    server = Server(owner, retained=b"", records=[rec], answers={})
    r = run(store, server, monkeypatch)
    assert r["seen"] == "offline" and r["outcome"] == "silent"
    assert "last seen 3 d ago, offline now" in r["lines"][0]
    assert server.commands == ["ver"] and r["sent"] == ["ver"]          # one try, no sensors after silence
    assert r["ver"] is None and r["sensors"] is None
    assert store.device(NODE[:8])["alive"]["state"] == "offline"


def test_the_version_is_kept_without_control_characters(store, monkeypatch):
    server = Server(owner_of(store), retained=sealed_alive(owner_of(store)).encode(),
                    answers={"ver": (0, "> v1\x1b[2J\x00x"), "get sensors": (0, "> " + SENSORS)})
    assert run(store, server, monkeypatch)["ver"].startswith("v1[2Jx") and store.device(NODE[:8])["ver"] == "v1[2Jx"


def test_a_node_that_answers_gets_ver_then_get_sensors_and_its_row_shows_both(store, monkeypatch):
    server = Server(owner_of(store), retained=sealed_alive(owner_of(store)).encode(),
                    answers={"ver": (0, "> " + VER), "get sensors": (0, "> " + SENSORS)})
    r = run(store, server, monkeypatch)
    assert r["seen"] == "online" and r["outcome"] == "answered"
    assert r["lines"][0].startswith("Mast: last seen 5 min ago, online")
    assert server.commands == ["ver", "get sensors"] and server.asked_history == 0    # online: no history asked
    assert r["ver"] == VER and r["sensors"] == SENSORS
    d = store.device(NODE[:8])
    assert d["ver"] == VER and d["alive"]["state"] == "online"
    assert d["reads"]["get sensors"]["reply"] == "> " + SENSORS


# -- the rules around them ----------------------------------------------------------------------

def test_no_sensors_after_a_refused_ver(store, monkeypatch):
    server = Server(owner_of(store), retained=sealed_alive(owner_of(store)).encode(),
                    answers={"ver": (14, ""), "get sensors": (0, SENSORS)})
    r = run(store, server, monkeypatch)
    assert r["outcome"] == "refused" and server.commands == ["ver"]


def test_a_node_heard_only_over_the_mesh_gets_no_command(store, monkeypatch):
    owner = owner_of(store)
    at = int(time.time()) - 7200
    fields = json.loads((SPEC / "vectors" / "malive-vectors.json").read_text(encoding="utf-8"))["announces"][0]["fields"]
    k = mcc3.malive_key(mcc3.shared_secret(NODE_SEED, owner), NODE)
    announce = mcc3.sign_announce(NODE_SEED, mcc3.seal_announce(k, owner, NODE, dict(fields, clock=at)))
    server = Server(owner, records=[history.record(at, history.KIND_ANNOUNCE, announce)], answers={"ver": (0, VER)})
    r = run(store, server, monkeypatch)
    assert r["outcome"] == "heard" and server.commands == []
    assert "last heard over the mesh 2 h ago" in r["lines"][0] and "no Wi-Fi" in r["lines"][0]


def test_a_device_without_a_whole_key_is_not_looked_up(store, monkeypatch):
    store.add_device("Old", "C4D5E6F7", "JKG")
    monkeypatch.setattr(transport, "_client", lambda *_a, **_k: pytest.fail("no broker for a lou-19 node"))
    assert actions.check_added(store, store.device("C4D5E6F7"))["outcome"] == "skipped"


def test_an_unreachable_command_server_adds_and_sends_nothing(store, monkeypatch):
    def refuse(*_a, **_k):
        raise transport.BrokerError("cannot reach broker.invalid:8883")
    monkeypatch.setattr(plane, "_dial", refuse)
    r = actions.check_added(store, store.device(NODE[:8]))
    assert r["outcome"] == "unknown" and r["sent"] == [] and "it is added, nothing was sent" in r["lines"][0]


def test_the_command_line_add_prints_the_look_up_and_no_check_skips_it(tmp_path, monkeypatch, capsys):
    home = tmp_path / "cli"
    monkeypatch.setenv("MCCONTROL_HOME", str(home))
    monkeypatch.delenv("MCCONTROL_FAKE_RESULTS", raising=False)
    monkeypatch.setattr(plane, "RETAINED_WAIT_SECS", 0.3)
    monkeypatch.setattr(transport, "TICK_SECS", 0.02)
    plane.new_session()
    s = _store.Store(home)
    s.create_key()
    s.save_config(broker="broker.invalid", port=8883, tls=True, wait_secs=1)
    server = Server(owner_of(s), retained=sealed_alive(owner_of(s)).encode(),
                    answers={"ver": (0, VER), "get sensors": (0, SENSORS)})
    monkeypatch.setattr(transport, "_client", server.client)
    assert cli.main(["add", "Mast", NODE]) == 0
    out = capsys.readouterr().out
    assert "added Mast" in out and "online" in out and f"version {VER}" in out and f"sensors {SENSORS}" in out
    assert server.commands == ["ver", "get sensors"]
    assert cli.main(["add", "Other", "00" + NODE[2:], "--no-check"]) == 0
    assert server.commands == ["ver", "get sensors"]
