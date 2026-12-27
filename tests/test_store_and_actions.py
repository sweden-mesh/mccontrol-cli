import os
import stat

import pytest

from mccontrol import actions, envelope, store as _store

NODE = "AAAAAAAA"


@pytest.fixture
def store(tmp_path):
    return _store.Store(tmp_path / "home")


def test_the_key_is_created_once_private_and_never_overwritten_by_accident(store):
    public = store.create_key()
    assert len(public) == 64
    assert stat.S_IMODE(store.key_path.stat().st_mode) == 0o600
    with pytest.raises(_store.StoreError, match="already exists"):
        store.create_key()
    assert store.public_key() == public
    assert store.create_key(overwrite=True) != public


def test_a_key_readable_by_others_is_refused(store):
    store.create_key()
    os.chmod(store.key_path, 0o644)
    with pytest.raises(_store.StoreError, match="chmod 600"):
        store.seed()


def test_devices_are_found_by_name_node_or_unique_prefix(store):
    store.add_device("MAST", NODE, "JKG", "the bench repeater")
    store.add_device("Marsta", "BBBBBBBB", "JKG")
    assert store.device("mast")["node"] == NODE
    assert store.device("AAAA")["name"] == "MAST"
    assert store.device("A" * 64)["name"] == "MAST"
    assert store.device("ma") is None                      # ambiguous
    assert store.device("mas")["name"] == "MAST"
    with pytest.raises(_store.StoreError):
        store.add_device("again", NODE, "JKG")
    with pytest.raises(_store.StoreError):
        store.add_device("short", "ABC", "JKG")
    assert store.add_device("whole", "E" * 64, "JKG")["node"] == "EEEEEEEE"
    with pytest.raises(_store.StoreError, match="region"):
        store.add_device("noregion", "DDDDDDDD", "")
    assert store.regions() == ["JKG"]


def test_history_records_what_was_sent_and_what_came_back(store):
    store.add_device("MAST", NODE, "JKG")
    ok = envelope.parse_result("r1|1|0|region|> * F", NODE)
    store.record(NODE, "region", "meshcore/JKG/" + NODE + "/cmd", ok)
    store.record(NODE, "region save", "meshcore/JKG/" + NODE + "/cmd", None)
    lines = store.history(NODE)
    assert [l["command"] for l in lines] == ["region", "region save"]
    assert lines[0]["reply"] == "> * F" and lines[1]["code"] is None
    assert store.device("MAST")["last_result"] is None      # the last send got no answer


def test_cautions_name_what_a_command_takes_away():
    assert "no scope" in actions.caution("region denyf *")
    assert "that scope" in actions.caution("region denyf se-jkp")
    assert actions.caution("region remove se06")
    assert actions.caution("region put se-jkp *") is None
    assert actions.caution("get autoreply") is None


def test_a_dry_run_signs_and_sends_nothing(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    monkeypatch.setattr(actions.transport, "send", lambda *a, **k: pytest.fail("sent"))
    topic, payload, answers, lines = actions.send(store, "region", device=store.device("MAST"),
                                                  dry_run=True)
    assert topic == "meshcore/JKG/" + NODE + "/cmd"
    assert envelope.verify(store.public_key(), topic, payload)
    assert answers == {} and lines[-1] == "not sent (dry run)"


def test_a_broadcast_of_a_transmit_command_is_refused_before_signing(store):
    store.create_key()
    with pytest.raises(envelope.EnvelopeError, match="every node"):
        actions.send(store, "trigger test", region="JKG", dry_run=True)


def test_an_update_to_an_area_goes_one_node_at_a_time_spaced_wide(store):
    store.create_key()
    with pytest.raises(envelope.EnvelopeError, match="no device of yours in JKG"):
        actions.send(store, "ota update", region="JKG", dry_run=True)
    store.add_device("MAST", NODE, "JKG")
    topic, _payload, _answers, _lines = actions.send(store, "ota update", device=store.device("MAST"),
                                                     dry_run=True)
    assert topic == "meshcore/JKG/" + NODE + "/cmd"
    assert "restarts the node" in actions.caution("ota update")
    # a restart in an area act is spaced 5-30 min, anything else 10-90 s (IATA-2 §6)
    assert actions.act_spacing("ota update") == actions.act_spacing("reboot") == (300, 1800)
    assert actions.act_spacing("get name") == (10, 90)
    _t, _p, _a, lines = actions.send(store, "reboot", region="JKG", dry_run=True)
    assert lines[0] == f"would publish to meshcore/JKG/{NODE}/cmd"          # its own topic, never all/cmd


def test_an_area_act_is_shuffled_spaced_and_one_command_per_node(store, monkeypatch):
    store.create_key()
    for n in ("AAAAAAAA", "BBBBBBBB", "CCCCCCCC"):
        store.add_device(n, n, "JKG")
    sent, slept = [], []
    monkeypatch.setattr(actions.transport, "send",
                        lambda cfg, seed, topic, cmd, nodes_to_hear=(), **k: sent.append(topic) or ("p", {}))
    monkeypatch.setattr(actions.time, "sleep", lambda secs: slept.append(secs))
    clock = iter(range(0, 10 ** 6, 1000))
    monkeypatch.setattr(actions.time, "monotonic", lambda: next(clock))

    class _Rng:
        def shuffle(self, items):
            items.reverse()

        def uniform(self, lo, hi):
            slept.append(("drawn", lo, hi))
            return lo
    actions.act(store, "get name", store.devices(), "JKG", rng=_Rng())
    assert sent == [f"meshcore/JKG/{n}/cmd" for n in ("CCCCCCCC", "BBBBBBBB", "AAAAAAAA")]
    assert [s for s in slept if isinstance(s, tuple)] == [("drawn", 10, 90)] * 2      # between nodes, not before
    assert store.history(None)[-1]["note"] == "0 of 3 answered"


def test_aao_goes_only_to_a_node_whose_firmware_takes_it_and_never_as_a_broadcast(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    monkeypatch.setattr(actions.transport, "send", lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(envelope.EnvelopeError, match="lou-17"):
        actions.send(store, "set name SE-JKP-Väster", device=store.device("MAST"), dry_run=True)
    store.update_device(NODE, ver="esp32s3-v1.18.0-lou-16-arrc-observer-7f153bc")
    with pytest.raises(envelope.EnvelopeError, match="lou-16.*plain ASCII"):
        actions.send(store, "set name SE-JKP-Väster", device=store.device("MAST"), dry_run=True)
    store.update_device(NODE, ver="esp32s3-v1.18.0-lou-17-arrc-observer-1a2b3c4d")
    topic, payload, _a, _l = actions.send(store, "set name SE-JKP-Väster",
                                          device=store.device("MAST"), dry_run=True)
    assert topic.endswith("/cmd") and payload
    # an area act asks each node in turn: one too old for åäö is reported, never sent
    store.add_device("OLD", "BBBBBBBB", "JKG")
    _t, _p, _a, lines = actions.send(store, "set name Väster", region="JKG", dry_run=True)
    assert any(l.startswith("OLD          not sent:") and "plain ASCII" in l for l in lines)


def test_a_region_act_goes_to_that_regions_devices_each_on_its_own_topic(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    store.add_device("FAR", "BBBBBBBB", "GOT")
    heard = []
    monkeypatch.setattr(actions.transport, "send",
                        lambda cfg, seed, topic, cmd, nodes_to_hear=(), **k: heard.append(
                            (topic, list(nodes_to_hear), cfg["region"])) or ("p", {}))
    actions.send(store, "region put se-jkp *", region="jkg")
    assert heard == [(f"meshcore/JKG/{NODE}/cmd", [NODE], "JKG")]


def test_a_device_without_a_region_cannot_be_sent_to(store):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    store.update_device(NODE, region="")
    with pytest.raises(envelope.EnvelopeError, match="no region"):
        actions.send(store, "region", device=store.device("MAST"), dry_run=True)


def test_send_records_every_device_asked_even_the_silent_ones(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    store.add_device("UGO", "BBBBBBBB", "JKG")
    answer = envelope.parse_result("r1|1|0|region put se-jkp *|OK", NODE)
    monkeypatch.setattr(actions.transport, "send",
                        lambda cfg, seed, topic, cmd, nodes_to_hear=(), **k: ("payload", {NODE: answer}))
    monkeypatch.setattr(actions.random, "shuffle", lambda items: None)
    monkeypatch.setattr(actions, "pause", lambda *a, **k: 0)
    _t, _p, answers, lines = actions.send(store, "region put se-jkp *", region="JKG")
    assert lines == ["MAST         OK", "UGO          no answer"]
    assert store.history("BBBBBBBB")[0]["code"] is None
    assert store.history(None)[0]["note"] == "1 of 2 answered"


class _FakeClient:
    """Enough of paho: connect fires on_connect; a publish to all/cmd draws the scripted answers."""

    answers = []          # (node, code, reply) published on .../{node}/res with the request's counter
    logins = []           # (username, password) each client was given

    def __init__(self, _config, seed_hex=None):
        self.on_connect = self.on_message = None

    def username_pw_set(self, user, password):
        _FakeClient.logins.append((user, password))

    def connect(self, *_a, **_k):
        pass

    def loop_start(self):
        class _RC:
            is_failure = False
        self.on_connect(self, None, None, _RC())

    def subscribe(self, topic, qos=0):
        pass

    def publish(self, topic, payload, qos=0):
        import types
        counter = payload.split("|")[1]
        region = topic.split("/")[1]
        for node, code, reply in self.answers:
            self.on_message(self, None, types.SimpleNamespace(
                topic=f"meshcore/{region}/{node}/res",
                payload=f"r1|{counter}|{code}|get autoreply|{reply}".encode()))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


def test_a_send_without_the_nodes_keys_still_hears_their_answers(store, monkeypatch):
    """`keys` only adds the whole key to verify a signed result with; left out, a result is
    heard all the same, unverified, never dropped."""
    from mccontrol import transport
    store.create_key()
    _FakeClient.answers = [(NODE, 0, "> on")]
    monkeypatch.setattr(transport, "_client", _FakeClient)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    config = dict(store.config(), region="JKG")
    for keys in ({}, None):
        _payload, answers = transport.send(config, store.seed(), f"meshcore/JKG/{NODE}/cmd", "get autoreply",
                                           nodes_to_hear=[NODE], **({} if keys is None else {"keys": keys}))
        assert list(answers) == [NODE] and answers[NODE].reply == "> on" and answers[NODE].verified is None


def test_discover_finds_the_nodes_that_answer_your_signature_and_marks_the_known_ones(store, monkeypatch):
    from mccontrol import transport
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    _FakeClient.answers = [(NODE, 0, "> on"), ("BBBBBBBB", 17, ""), ("short", 0, "x")]
    monkeypatch.setattr(transport, "_client", _FakeClient)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    found = actions.discover(store, "jkg")
    assert [(e["node"], e["region"], e["code"]) for e in found] == [("AAAAAAAA", "JKG", 0), ("BBBBBBBB", "JKG", 17)]
    assert found[0]["known_as"] == "MAST" and found[1]["known_as"] is None
    assert found[0]["outcome"] == "> on" and found[1]["outcome"].startswith("refused: rate-limited")
    monkeypatch.setattr(transport, "discover", lambda *_a, **_k: [{"node": "BBBBBBBB", "region": "JKG", "code": 0, "reply": "> on"}])
    monkeypatch.setattr(transport, "send", lambda *_a, **_k: (0, {"BBBBBBBB": envelope.Result("BBBBBBBB", 0, 0, "get name", "> Fa\x1bgers\x00lätt")}))
    assert actions.discover(store, "jkg")[0]["name"] == "Fagerslätt"
    entry = actions.adopt(store, found[1])
    assert entry["name"] == "" and entry["region"] == "JKG"          # unnamed until you name it
    assert store.device("BBBBBBBB")["node"] == "BBBBBBBB"
    assert actions.adopt(store, dict(found[1], node="CCCCCCCC"), name="UGO")["name"] == "UGO"
    assert actions.adopt(store, dict(found[1], node="DDDDDDDD"), name="UGO")["name"] == "UGO-2"


def test_discovery_broadcasts_one_signed_read_on_the_control_broker(store, monkeypatch):
    from mccontrol import transport, envelope
    store.create_key()
    published = {}

    class _Spy(_FakeClient):
        def publish(self, topic, payload, qos=0):
            published["topic"], published["payload"] = topic, payload
            return super().publish(topic, payload, qos)

    _FakeClient.answers = []
    monkeypatch.setattr(transport, "_client", _Spy)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    assert actions.discover(store, "JKG") == []
    assert published["topic"] == "meshcore/JKG/all/cmd"
    assert envelope.verify(store.public_key(), published["topic"], published["payload"])
    assert "|get autoreply|" in published["payload"]


def test_the_connection_test_reports_each_step_and_stops_at_the_first_failure(monkeypatch):
    from mccontrol import transport

    class _Echo(_FakeClient):
        def subscribe(self, topic, qos=0):
            self._topic = topic
            self.on_subscribe(self, None, 1, [0], None)          # SUBACK: granted QoS 0
        def publish(self, topic, payload, qos=0):
            import types
            self.on_message(self, None, types.SimpleNamespace(topic=topic, payload=payload.encode()))
            return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

    steps = transport.test_connection({"broker": "b", "port": 1, "username": "u", "password": "p"},
                                      client_factory=_Echo, timeout=0.2)
    assert [(s, ok) for s, ok, _d in steps] == [("connect and sign in", True),
                                                ("subscribe to a result topic", True),
                                                ("publish", True),
                                                ("receive what we published", True)]
    assert "TEST/mccontrol-test/res" in steps[1][2]

    # a token login stands in for a node under its own key, the one /res a strict ACL allows
    _FakeClient.logins.clear()
    steps = transport.test_connection({"broker": "b", "port": 1, "username": "", "password": ""},
                                      client_factory=_Echo, timeout=0.2, seed_hex="11" * 32)
    assert steps[1][2].endswith("/res") and _FakeClient.logins[-1][0][3:] in steps[1][2]

    class _RefuseSub(_Echo):
        def subscribe(self, topic, qos=0):
            self.on_subscribe(self, None, 1, [0x87], None)       # SUBACK: not authorized

    steps = transport.test_connection({"broker": "b", "port": 1, "username": "u", "password": "p"},
                                      client_factory=_RefuseSub, timeout=0.2)
    assert [(s, ok) for s, ok, _d in steps] == [("connect and sign in", True), ("subscribe to a result topic", False)]
    assert "refused the subscription" in steps[1][2]

    class _Refuse(_FakeClient):
        def loop_start(self):
            class _RC:
                is_failure = True
                def __str__(self):
                    return "Not authorized"
            self.on_connect(self, None, None, _RC())

    steps = transport.test_connection({"broker": "b", "port": 1, "username": "u", "password": "p"},
                                      client_factory=_Refuse, timeout=0.2)
    assert steps == [("connect and sign in", False, "b refused the connection: Not authorized")]


def test_the_configuration_holds_only_the_control_broker(store):
    # beacon_url is a read-only HTTP service with no credentials, not a second broker; the
    # observer feed and its username and password never appear here. The companion is the
    # operator's own radio for the mesh road, a place to connect to and no credential.
    assert set(store.config()) == {"broker", "brokers", "port", "tls", "username", "password", "ttl_secs", "wait_secs",
                                   "beacon_url", "columns", "companion", "mesh_after_mins"}
    # the command plane is TLS on 8883: the plugin refuses commands on the plain listener
    assert (store.config()["port"], store.config()["tls"]) == (8883, True)


def test_discovery_asks_several_regions_in_one_run_and_star_means_every_region_you_have(store, monkeypatch):
    from mccontrol import transport
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    store.add_device("FAR", "C4D5E6F7", "GOT")
    asked = []

    class _Spy(_FakeClient):
        def publish(self, topic, payload, qos=0):
            asked.append(topic)
            _FakeClient.answers = [(NODE, 0, "> on")] if "/JKG/" in topic else [("C4D5E6F7", 0, "> off")]
            return super().publish(topic, payload, qos)

    monkeypatch.setattr(transport, "_client", _Spy)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    assert actions.regions_asked("jkg, got", store) == ["JKG", "GOT"]
    assert actions.regions_asked("*", store) == store.regions()
    assert actions.regions_asked("JKG JKG;got", store) == ["JKG", "GOT"]
    found = actions.discover(store, "JKG, GOT")
    assert [(e["node"], e["region"]) for e in found] == [(NODE, "JKG"), ("C4D5E6F7", "GOT")]
    # two broadcasts per region: the discovery read, then the names read
    assert asked == ["meshcore/JKG/all/cmd"] * 2 + ["meshcore/GOT/all/cmd"] * 2
    assert found[0]["known_as"] == "MAST" and found[1]["known_as"] == "FAR"
    found = actions.discover(store, "*")
    assert {e["region"] for e in found} == set(store.regions())


def test_a_command_set_runs_in_order_and_stops_at_the_first_refusal(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    sent = []

    def fake_send(cfg, seed, topic, cmd, nodes_to_hear=(), **k):
        sent.append(cmd)
        code = 14 if cmd.startswith("region allowf") else 0
        return "payload", {NODE: envelope.parse_result(f"r1|1|{code}|{cmd}|> ok", NODE)}

    monkeypatch.setattr(actions.transport, "send", fake_send)
    assert store.sets()["add-scope"][0] == "region put {arg} *"
    with pytest.raises(envelope.EnvelopeError, match="arg"):
        actions.fill(store.sets()["add-scope"], "")
    steps = actions.fill(store.sets()["add-scope"], "se-jkp")
    lines, stopped = actions.run_set(store, steps, device=store.device("mast"))
    assert sent == ["region put se-jkp *", "region allowf se-jkp"]       # save and read never sent
    assert stopped == 1 and "stopped at step 2" in lines[-1] and "2 step(s) not sent" in lines[-1]
    assert lines[0] == "-- 1/4: region put se-jkp *"
    sent.clear()
    lines, stopped = actions.run_set(store, ["region", "ver"], device=store.device("mast"))
    assert stopped is None and sent == ["region", "ver"]
    # silence stops it too
    monkeypatch.setattr(actions.transport, "send", lambda *a, **k: ("payload", {}))
    _l, stopped = actions.run_set(store, ["region", "ver"], device=store.device("mast"))
    assert stopped == 0


def test_sets_are_saved_removed_and_the_shipped_one_can_go(store):
    assert store.save_set("Rollout", ["region put {arg} *", "", "region save"]) == ["region put {arg} *", "region save"]
    assert store.sets()["rollout"] == ["region put {arg} *", "region save"]
    with pytest.raises(_store.StoreError):
        store.save_set("two words", ["x"])
    with pytest.raises(_store.StoreError):
        store.save_set("empty", ["", " "])
    store.remove_set("add-scope")
    assert "add-scope" not in store.sets() and "rollout" in store.sets()
    with pytest.raises(_store.StoreError):
        store.remove_set("nothing")


def test_refresh_names_names_the_unnamed_and_stores_every_version(store, monkeypatch):
    store.create_key()
    store.add_device("", NODE, "JKG")
    store.add_device("UGO", "BBBBBBBB", "JKG")

    def fake_send(cfg, seed, topic, cmd, nodes_to_hear=(), **k):
        node = topic.split("/")[2]
        if node == "BBBBBBBB" and cmd == "get name":
            return "p", {node: envelope.parse_result(f"r1|1|14|{cmd}|", node)}      # older firmware
        reply = "> SE-JKG-Meadow-A1B2" if cmd == "get name" else "> esp32s3-v1.17.1-ar-10-observer-42f48ce9"
        return "p", {node: envelope.parse_result(f"r1|1|0|{cmd}|{reply}", node)}

    monkeypatch.setattr(actions.transport, "send", fake_send)
    named, versioned, lines = actions.refresh_names(store, store.devices())
    assert (named, versioned) == (1, 2)
    assert store.device(NODE)["name"] == "SE-JKG-Meadow-A1B2"
    assert store.device("ugo")["name"] == "UGO"                        # a name you gave is kept
    assert store.device("ugo")["ver"].endswith("42f48ce9")
    assert any("get name: refused: not-allowed" in l for l in lines)


def test_a_result_of_any_kind_counts_as_heard_and_silence_does_not(store):
    store.add_device("MAST", NODE, "JKG")
    store.record(NODE, "region", "t", None)
    assert store.device("mast").get("last_heard") is None
    store.record(NODE, "region", "t", envelope.parse_result("r1|1|17||", NODE))      # a refusal
    assert store.device("mast")["last_heard"] == store.device("mast")["last_sent"]


def test_a_good_answer_to_a_read_is_kept_and_a_refusal_keeps_the_last_good_one(store, monkeypatch):
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    answers = {}
    monkeypatch.setattr(actions.transport, "send", lambda cfg, seed, topic, cmd, nodes_to_hear=(), **k: ("p", dict(answers)))
    answers[NODE] = envelope.parse_result("r1|1|0|ver|> v1.17.1-ar-10", NODE)
    actions.send(store, "ver", device=store.device("mast"))
    answers[NODE] = envelope.parse_result("r1|1|0|set autoreply on|OK", NODE)
    actions.send(store, "set autoreply on", device=store.device("mast"))          # a write: not kept
    assert [(c, r) for c, r, _at in store.reads("mast")] == [("ver", "> v1.17.1-ar-10")]
    answers[NODE] = envelope.parse_result("r1|1|14|ver|", NODE)
    actions.send(store, "ver", device=store.device("mast"))                       # refused: the old stays
    answers.clear()
    actions.send(store, "ver", device=store.device("mast"))                       # silence: the old stays
    assert store.reads("mast")[0][1] == "> v1.17.1-ar-10"
    answers[NODE] = envelope.parse_result("r1|1|0|get name|> Meadow", NODE)
    actions.send(store, "get  name", device=store.device("mast"))
    assert [c for c, _r, _at in store.reads("mast")][0] == "get name"              # normalised, newest first


def test_a_device_keeps_its_whole_key_and_commands_go_to_the_topic_it_listens_on(store, monkeypatch):
    store.create_key()
    KEY = "A1B2C3D4A64AA29167DF4392538DD101A0C9C64268047B7700F55B9CC135C74A"
    store.add_device("New", KEY, "JKG")                       # a whole key given as the node
    store.add_device("Old", "BBBBBBBB", "JKG")                 # only the id: an ar-10 node
    assert store.device("new")["node"] == "A1B2C3D4" and store.device("new")["key"] == KEY
    assert store.device("old")["key"] is None
    seen = {}

    def fake_send(cfg, seed, topic, cmd, nodes_to_hear=(), keys=None, **k):
        seen["topic"], seen["keys"] = topic, dict(keys or {})
        return "p", {}
    monkeypatch.setattr(actions.transport, "send", fake_send)
    actions.send(store, "ver", device=store.device("new"))
    assert seen["topic"] == f"meshcore/JKG/{KEY}/cmd"
    actions.send(store, "ver", device=store.device("old"))
    assert seen["topic"] == "meshcore/JKG/BBBBBBBB/cmd"
    assert seen["keys"] == {"A1B2C3D4": KEY}


def test_discovery_learns_a_known_devices_key_from_its_whole_key_topic(store, monkeypatch):
    from mccontrol import transport
    store.create_key()
    store.add_device("Old", "A1B2C3D4", "JKG")
    KEY = "A1B2C3D4A64AA29167DF4392538DD101A0C9C64268047B7700F55B9CC135C74A"

    class _Keyed(_FakeClient):
        def publish(self, topic, payload, qos=0):
            import types
            counter = payload.split("|")[1]
            self.on_message(self, None, types.SimpleNamespace(topic=f"meshcore/JKG/{KEY}/res",
                                                               payload=f"r1|{counter}|0|get autoreply|> on".encode()))
            return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)
    monkeypatch.setattr(transport, "_client", _Keyed)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    found = actions.discover(store, "JKG")
    assert found[0]["node"] == "A1B2C3D4" and found[0]["key"] == KEY and found[0]["known_as"] == "Old"
    assert store.device("old")["key"] == KEY                  # learned, so the next command uses it


def test_a_send_to_the_default_broker_signs_in_with_the_tools_own_key(store, monkeypatch):
    from mccontrol import token, transport
    store.create_key()
    store.add_device("MAST", NODE, "JKG")
    _FakeClient.logins.clear()
    _FakeClient.answers = []
    monkeypatch.setattr(transport, "_client", _FakeClient)
    monkeypatch.setattr(transport, "_wait", lambda *a, **k: None)
    actions.send(store, "ver", device=store.device("mast"))
    user, password = _FakeClient.logins[-1]
    assert user == token.username(store.seed()) and token.verify(password, "mqtt-meshcore.louie.se")[0]
    store.save_config(username="mcoar", password="pw")              # a password-file login
    actions.send(store, "ver", device=store.device("mast"))
    assert _FakeClient.logins[-1] == ("mcoar", "pw")


def test_a_stored_former_default_beacon_moves_to_ours_and_a_chosen_one_stays(store):
    import json
    ours = "https://beacon.meshcoresverige.se/api/v1"
    for former in ("https://beacon.meshat.se/api/v1", "https://beacon.meshcore-jkp.se/api/v1"):
        (store.root / "config.json").write_text(json.dumps({"beacon_url": former}))
        assert store.config()["beacon_url"] == ours
        assert json.loads((store.root / "config.json").read_text())["beacon_url"] == ours
    (store.root / "config.json").write_text(json.dumps({"beacon_url": "https://beacon.example/api/v1"}))
    assert store.config()["beacon_url"] == "https://beacon.example/api/v1"


@pytest.mark.parametrize("former", ["mqtt.meshcore-jkp.se", "mqtt.louie.se"])
def test_a_stored_former_broker_name_moves_to_the_new_one_and_the_token_follows(store, monkeypatch, former):
    import json
    from mccontrol import token, transport
    store.create_key()
    (store.root / "config.json").write_text(json.dumps({
        "broker": former, "port": 8883, "wait_secs": 7,
        "registered": {"broker": former, "at": "2026-10-08 10:00:00"},
        "tested": {"broker": former, "port": 8883, "ok": True, "at": "2026-10-08 10:00:00"}}))
    config = store.config()
    assert config["broker"] == "mqtt-meshcore.louie.se" and config["wait_secs"] == 7
    assert store.registration() == {"broker": "mqtt-meshcore.louie.se", "at": "2026-10-08 10:00:00"}
    assert store.tested()["broker"] == "mqtt-meshcore.louie.se"
    on_disk = json.loads((store.root / "config.json").read_text())
    assert on_disk["broker"] == "mqtt-meshcore.louie.se"          # written back, once
    assert on_disk["registered"]["broker"] == "mqtt-meshcore.louie.se"
    user, password = transport.login(config, store.seed())
    assert token.verify(password, "mqtt-meshcore.louie.se")[0]
    assert token.verify(password, former) == (False, "audience")


def test_a_broker_the_user_chose_is_not_migrated(store):
    store.save_config(broker="mqtt.example.org")
    assert store.config()["broker"] == "mqtt.example.org"


def test_registering_publishes_the_signed_key_once_and_remembers_the_brokers_ok(store, monkeypatch):
    from mccontrol import envelope, transport
    store.create_key()
    public = store.public_key()
    seen = {}

    class _Broker(_FakeClient):
        """A broker with the registration hook: verifies the line and acknowledges."""
        def publish(self, topic, payload, qos=0):
            import types
            seen["topic"], seen["payload"] = topic, payload
            verdict = "ok" if envelope.verify_registration(payload) else "refused bad signature"
            self.on_message(self, None, types.SimpleNamespace(topic=envelope.register_ack_topic(public), payload=verdict.encode()))
            return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)
    monkeypatch.setattr(transport, "_client", _Broker)
    ok, detail = actions.register(store)
    assert ok and detail == "ok" and seen["topic"] == "mccontrol/register"
    assert envelope.verify_registration(seen["payload"])[0] == public
    assert store.registration()["broker"] == "mqtt-meshcore.louie.se"

    class _Silent(_FakeClient):
        def publish(self, topic, payload, qos=0):
            import types
            return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)
    ok, detail = transport.register(store.config(), store.seed(), wait_secs=0, client_factory=_Silent)
    assert not ok and "no acknowledgement" in detail


def test_a_signed_result_is_shown_verified_and_a_forged_one_is_not_kept(store, monkeypatch):
    from Crypto.Signature import eddsa
    from mccontrol import envelope
    store.create_key()
    node_seed = "33" * 32
    key = envelope.public_key_hex(node_seed)
    store.add_device("New", key, "JKG")
    topic = f"meshcore/JKG/{key}/res"

    def signed_by(seed, line):
        sig = eddsa.new(envelope.key_from_seed(seed), "rfc8032").sign(envelope.signed_message(topic, line))
        return f"{line}|{sig.hex().upper()}"

    def fake_send(cfg, seed, t, cmd, nodes_to_hear=(), keys=None, **k):
        counter = 1
        line = f"r2|{counter}|0|{cmd}|> v1.17.1-ar-11"
        payload = signed_by(fake_send.signer, line)
        return "p", {key[:8]: envelope.parse_result(payload, key[:8], topic=topic, key_hex=key)}
    fake_send.signer = node_seed
    monkeypatch.setattr(actions.transport, "send", fake_send)
    monkeypatch.setattr(actions.transport, "FAKE_WAIT_SECS", 0.0)
    _t, _p, answers, lines = actions.send(store, "ver", device=store.device("new"))
    assert answers[key[:8]].verified is True and "> v1.17.1-ar-11 [signed]" in lines[0]
    assert store.reads("new")[0][1] == "> v1.17.1-ar-11"
    fake_send.signer = "44" * 32                                   # a stranger signing in the node's name
    _t, _p, answers, lines = actions.send(store, "get name", device=store.device("new"))
    assert "BAD SIGNATURE" in lines[0] and not answers[key[:8]].ok
    assert [c for c, _r, _at in store.reads("new")] == ["ver"]    # the forged line was not kept


def test_a_private_test_between_sub_types_is_said_to_get_no_answer(store):
    # 0x04 up to ar-13, 0xF0 from lou-14, no overlap (firmware TODO 22a ruling 20).
    from mccontrol import firmware
    assert firmware.private_subtype("esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d") == 0xF0
    assert firmware.private_subtype("esp32s3-v1.17.1-ar-13-observer-16a05810") == 0x04
    assert firmware.private_subtype(None) == 0x04
    target = "C" * 64
    store.add_device("asker", "A" * 64, "JKG")
    store.add_device("old", target, "JKG")
    store.add_device("new", "B" * 64, "JKG")
    store.update_device("AAAAAAAA", ver="esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d")
    store.update_device("CCCCCCCC", ver="esp32s3-v1.17.1-ar-13-observer-16a05810")
    store.update_device("BBBBBBBB", ver="esp32s3-v1.17.1-lou-14-rc-observer-1a2b3c4d")
    asker = store.device("asker")
    line = actions.private_mismatch(store, asker, "trigger private " + target)
    assert "0xF0" in line and "0x04" in line and "no answer" in line
    assert actions.private_mismatch(store, asker, "trigger private " + "B" * 64) is None   # both lou-14
    assert actions.private_mismatch(store, asker, "trigger private " + "D" * 64) is None   # unknown target
    assert actions.private_mismatch(store, asker, "trigger test") is None
    store.update_device("CCCCCCCC", ver=None)
    assert actions.private_mismatch(store, asker, "trigger private " + target) is None     # version not read


def test_at_moment_turns_a_relative_or_local_time_into_the_epoch_the_node_reads():
    from mccontrol import actions
    assert actions.at_moment("at +2h reboot", now=1900000000) == "at 1900007200 reboot"
    assert actions.at_moment("AT  +30m  get stats", now=1900000000) == "at 1900001800 get stats"
    assert actions.at_moment("at +1d set txdelay 0.5", now=1900000000) == "at 1900086400 set txdelay 0.5"
    import datetime
    want = int(datetime.datetime(2026, 12, 16, 3, 0).timestamp())
    assert actions.at_moment("at 2026-12-16 03:00 reboot") == f"at {want} reboot"
    assert actions.at_moment("at 2026-12-16T03:00 reboot") == f"at {want} reboot"
    for same in ("at 2026-13-40 03:00 reboot", "at +2h", "at 1900000000 reboot", "get stats", "at +2w ver"):
        assert actions.at_moment(same, now=1900000000) == same


def test_an_alive_record_keeps_its_at_runs_and_names_the_newest():
    import datetime
    from mccontrol import actions
    ran = int(datetime.datetime(2026, 12, 16, 3, 0).timestamp())
    fields = {"boot": 1, "sequence": 1, "uptime": 1, "clock": 1, "last_counter": 1, "interval": 900, "flags": 0,
              "mesh": 0, "fingerprint": "00000000", "version": "lou-23", "region": "", "name": "n",
              "at_results": [{"id": 12, "ran": ran, "text": "OK"}]}
    rec = actions._alive_record(fields, "online", ran)
    assert rec["at_results"] == fields["at_results"]
    assert actions._alive_record({**fields, "at_results": []}, "online", ran)["at_results"] == []
    assert actions.at_run_line(rec["at_results"][0]) == "at #12 ran 2026-12-16 03:00: OK"
    assert actions.at_run_line({"id": 1, "ran": 0, "text": ""}) == "at #1 ran ?: "
