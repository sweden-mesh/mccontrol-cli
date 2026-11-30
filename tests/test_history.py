"""The sealed history on the command server (W-65a): requests, chunks, records and thinning, against the
design note and vectors/history-vectors.json."""
import json
import struct

import pytest

from mccontrol import envelope, history, mcc3, webexport

SPEC = webexport.ROOT / "spec" / "vectors"
NODE = envelope.public_key_hex(webexport.MCC3_SEEDS["node"])
OTHER = envelope.public_key_hex(webexport.MCC3_SEEDS["other_node"])


@pytest.fixture(scope="module")
def vec():
    return webexport.history_vectors()


def test_sizes():
    assert history.RECORD == 194 and history.BODY == 189 and history.ANNOUNCE_TRAVEL == 164
    assert history.REQUEST_SIZES[0] == 38 and history.REQUEST_SIZES[-1] == 1030
    assert history.CHUNK_RECORDS == 62
    full = history.encode_chunk(0, 1, NODE, [history.record(1, history.KIND_OFFLINE)] * 62)
    assert len(full) <= history.MAX_CHUNK_CHARS < len(full) + 4 * history.RECORD // 3
    # the whole MQTT packet: fixed header (up to 4), topic length and topic, packet id, payload
    assert 1 + 4 + 2 + len("mcc/h/") + 32 + 2 + len(full) < history.MAX_PACKET
    with pytest.raises(history.HistoryError):
        history.encode_chunk(0, 1, NODE, [history.record(1, history.KIND_OFFLINE)] * 63)


def test_topics(vec):
    t = vec["topics"]
    assert t["request"] == "mcc/hist/" + t["rid"] and t["reply"] == "mcc/h/" + t["rid"]


def test_alive_record_is_the_published_bytes_and_opens(vec):
    r = vec["records"][0]
    raw = bytes.fromhex(r["record"])
    assert struct.unpack_from("<IB", raw) == (r["arrival"], 0x41)
    assert raw[5:] == mcc3.unb64(r["published"])
    keys = mcc3.owner_keys(webexport.MCC3_SEEDS["command"], NODE)
    parsed = history.parse_record(raw)
    assert parsed["payload"] == r["published"]
    assert mcc3.open_alive(keys, parsed["payload"]) == r["opened"]
    assert r["opened"]["battery_mv"] == 3920


def test_announce_record_is_the_firmware_vector_a1():
    """The record's announce is the firmware's own A1, rebuilt here byte for byte."""
    a1 = next(a for a in json.loads((SPEC / "malive-vectors.json").read_text())["announces"] if a["name"] == "A1")
    r = webexport.history_vectors()["records"][1]
    assert r["published"] == a1["payload"]
    raw = bytes.fromhex(r["record"])
    assert raw[4] == 0x4D and raw[5:5 + 164] == bytes.fromhex(a1["payload"])[1:] and not any(raw[5 + 164:])
    parsed = history.parse_record(raw)
    assert parsed["payload"].hex().upper() == a1["payload"]
    cmd_key = envelope.public_key_hex(webexport.MCC3_SEEDS["command"])
    k = bytes.fromhex(webexport.history_vectors()["keys"]["k_malive"])
    assert mcc3.open_signed_announce(k, cmd_key, parsed["payload"]) == r["opened"]
    assert r["opened"]["battery_mv"] == a1["opened"]["battery_mv"]


def test_offline_record(vec):
    raw = bytes.fromhex(vec["records"][2]["record"])
    assert raw[4] == 0x4F and not any(raw[5:])
    assert history.parse_record(raw)["payload"] is None


def test_requests_round_trip(vec):
    for q in vec["requests"]:
        assert history.encode_request(q["start"], q["keys"]) == q["payload"]
        assert history.decode_request(q["payload"]) == (q["start"], q["keys"])
        assert q["bytes"] in history.REQUEST_SIZES
    with pytest.raises(history.HistoryError):
        history.encode_request(0, [])
    with pytest.raises(history.HistoryError):
        history.encode_request(0, [NODE] * 33)


def test_answers(vec):
    for a in vec["answers"]:
        stored = {k: [bytes.fromhex(r) for r in recs] for k, recs in a["stored"].items()}
        assert history.answer(a["start"], a["keys"], stored, max_chunks=a.get("max_chunks", 512),
                              budget=a.get("budget")) == a["chunks"], a["name"]
        chunks = [history.decode_chunk(c) for c in a["chunks"]]
        assert [c["number"] for c in chunks] == list(range(len(chunks)))
        assert [c["last"] for c in chunks] == [False] * (len(chunks) - 1) + [True]
        assert [c["cut"] for c in chunks] == [False] * (len(chunks) - 1) + ["cut" in a["name"]
                                                                            or "not sent" in a["name"]]
        assert all(len(c) <= history.MAX_CHUNK_CHARS for c in a["chunks"])
        if "budget" in a:
            assert sum(map(len, a["chunks"])) <= a["budget"] or not chunks[0]["records"]
        if "budget" in a or "max_chunks" in a:
            continue
        got = [r for c in chunks for r in c["records"]]
        want = [bytes.fromhex(r) for k in a["keys"] for r in a["stored"].get(k, [])
                if struct.unpack_from("<I", bytes.fromhex(r))[0] >= a["start"]]
        assert got == want, a["name"]
    empty = history.decode_chunk(vec["answers"][2]["chunks"][0])
    assert empty["records"] == [] and empty["key"] == "00" * 32 and empty["last"]
    assert [len(history.decode_chunk(c)["records"]) for c in vec["answers"][3]["chunks"]] == [62, 1]
    assert [len(history.decode_chunk(c)["records"]) for c in vec["answers"][4]["chunks"]] == [62]
    assert [len(history.decode_chunk(c)["records"]) for c in vec["answers"][5]["chunks"]] == [0]
    assert [history.decode_chunk(c)["key"] for c in vec["answers"][6]["chunks"]] == [NODE]


def test_at_most_512_chunks():
    stored = {NODE: [history.record(i, history.KIND_OFFLINE) for i in range(62 * 513)]}
    chunks = history.answer(0, [NODE], stored)
    assert len(chunks) == 512 and history.decode_chunk(chunks[-1])["cut"]


def test_thinning_at_each_tier_edge(vec):
    t = vec["thinning"]
    kinds = {"A": history.KIND_ALIVE, "M": history.KIND_ANNOUNCE, "O": history.KIND_OFFLINE}
    recs = [history.record(r["arrival"], kinds[r["kind"]], b"" if r["kind"] == "O" else
                           (bytes(189) if r["kind"] == "A" else bytes(164))) for r in t["records"]]
    kept = history.thin(recs, t["now"])
    assert [r in kept for r in recs] == [r["kept"] for r in t["records"]]
    assert history.thin(kept, t["now"]) == kept                      # a second sweep changes nothing
    assert history.thin(kept, t["now"] + 3600) == history.thin(recs, t["now"] + 3600)


def test_thinning_keeps_the_first_of_each_hour():
    now = 1829995200
    base = now - 10 * 86400
    recs = [history.record(base + 600 * i, history.KIND_ALIVE, bytes(189)) for i in range(12)]   # 2 hours
    assert [struct.unpack_from("<I", r)[0] for r in history.thin(recs, now)] == [base, base + 3600]


def test_refusals(vec):
    for r in vec["refusals"]:
        decode = {"request": history.decode_request, "chunk": history.decode_chunk,
                  "record": lambda x: history.parse_record(bytes.fromhex(x))}[r["kind"]]
        with pytest.raises(history.HistoryError) as e:
            decode(r["input"])
        assert str(e.value) == r["outcome"], r["name"]


# -- the battery command (W-65i): fetched over MQTT, opened here --------------------------------

import time                                     # noqa: E402
import types                                    # noqa: E402

from mccontrol import actions, cli, plane, store as _store, transport   # noqa: E402

CMD_SEED = webexport.MCC3_SEEDS["command"]
CMD_KEY = envelope.public_key_hex(CMD_SEED)
T0 = 1795000010


def _alive_rec(arrival, boot, battery_mv, owner_seed=CMD_SEED):
    keys = mcc3.node_keys(webexport.MCC3_SEEDS["node"], envelope.public_key_hex(owner_seed))
    fields = {"boot": boot, "sequence": 1, "uptime": 60, "clock": arrival, "last_counter": 0, "interval": 900,
              "flags": 0, "mesh": 0, "fingerprint": envelope.public_key_hex(owner_seed)[:8], "via": 0,
              "battery_mv": battery_mv, "version": "lou-21", "region": "se-jkp", "name": "SE-JKG-MAST"}
    return history.record(arrival, history.KIND_ALIVE, mcc3.unb64(mcc3.seal_alive(keys, fields)))


class HistoryBroker:
    """Enough of paho for a history request: the command server's answer (`history.answer`, the
    reference the broker is tested against) to `mcc/hist/<RID>`, on `mcc/h/<RID>`. `mangle(chunks)`
    changes what is delivered: dropped, reordered or foreign chunks."""

    stored, published, subscribed = {}, [], []
    mangle = staticmethod(lambda chunks: chunks)
    budget = None

    def __init__(self, config, seed_hex=None):
        self.on_connect = self.on_message = self.on_subscribe = None

    def username_pw_set(self, user, password):
        pass

    def connect(self, *_a, **_k):
        pass

    def loop_start(self):
        self.on_connect(self, None, None, types.SimpleNamespace(is_failure=False))

    def subscribe(self, topic, qos=0):
        HistoryBroker.subscribed.append(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        HistoryBroker.published.append((topic, payload))
        if topic.startswith(history.REQUEST_TOPIC_PREFIX):
            start, keys = history.decode_request(payload)
            reply = history.REPLY_TOPIC_PREFIX + topic[len(history.REQUEST_TOPIC_PREFIX):]
            for t, c in self.mangle([(reply, c) for c in history.answer(start, keys, self.stored, budget=self.budget)]):
                self.on_message(self, None, types.SimpleNamespace(topic=t, payload=c.encode()))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


@pytest.fixture
def hbroker(monkeypatch, vec):
    HistoryBroker.published, HistoryBroker.subscribed = [], []
    HistoryBroker.mangle, HistoryBroker.budget = staticmethod(lambda chunks: chunks), None
    recs = [bytes.fromhex(r["record"]) for r in vec["records"]]       # alive 3920 mV, announce 3987 mV, offline
    HistoryBroker.stored = {NODE: [
        _alive_rec(T0 - 3 * 86400, 6, 3700),                           # older than --days 2: not asked for
        recs[0], recs[1], recs[2],
        _alive_rec(T0 + 1800, 9, 3600),                                # boot 9 after 7: a reboot
        _alive_rec(T0 + 2700, 9, 3600, owner_seed=webexport.MCC3_SEEDS["other_owner"]),   # does not open
        _alive_rec(T0 + 1900, 9, None),                                # no reading
        _alive_rec(T0 + 3600, 9, 3800)]}                               # the next hour
    monkeypatch.setattr(transport, "_client", HistoryBroker)
    monkeypatch.setattr(transport, "_wait", lambda total, done, answered, progress: None)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    plane.new_session()
    yield HistoryBroker
    plane.new_session()
    monkeypatch.delenv("TZ")
    time.tzset()


@pytest.fixture
def hstore(tmp_path):
    s = _store.Store(tmp_path / "home")
    s.import_key(CMD_SEED)
    s.save_config(broker="broker.invalid")
    s.add_device("Mast", NODE, None)
    return s


def test_battery_asks_for_the_nodes_records_over_mqtt_and_opens_them(hstore, hbroker):
    h = actions.battery(hstore, hstore.device(NODE[:8]), days=2, now=T0 + 86400)
    rid = mcc3.reply_topic(plane.session()["rid"]).rsplit("/", 1)[1]
    assert hbroker.subscribed == [f"mcc/h/{rid}"]                             # the exact reply topic, nothing else
    assert hbroker.published == [(f"mcc/hist/{rid}", history.encode_request(T0 - 86400, [NODE]))]
    assert (h["state"], h["unopened"], h["start"]) == ("complete", 1, T0 - 86400)
    assert [(p["at"] - T0, p["kind"], p["battery_mv"], p["boot"], p["reboot"]) for p in h["points"]] == [
        (0, "alive", 3920, 3, False),
        (60, "announce", 3987, 7, True),                               # the vectors' boot 3, then 7
        (900, "offline", None, None, False),
        (1800, "alive", 3600, 9, True),
        (1900, "alive", None, 9, False),
        (3600, "alive", 3800, 9, False)]
    assert h["points"][1]["version"] == "lou-21-arrc"
    # the S of the node, cached for the next time as discovery does
    assert hstore.ecdh_cache()[NODE] == mcc3.shared_secret(CMD_SEED, NODE).hex()


def test_battery_lines_are_a_table_by_hour_and_a_sparkline(hstore, hbroker):
    lines = actions.battery(hstore, hstore.device(NODE[:8]), days=2, now=T0 + 86400)["lines"]
    when = time.strftime("%Y-%m-%d %H:00", time.gmtime(T0))
    assert lines[0].startswith("Mast: 6 points since ")
    assert lines[1] == "1 records did not open with your key (another owner's, or from before a rekey)"
    assert lines[2] == "3.60 V ▁█ 3.80 V"                         # each hour's last reading
    assert lines[4].split() == ["when", "points", "min", "V", "max", "V", "last", "V", "reboots", "offline"]
    assert lines[5].split()[2:] == ["5", "3.60", "3.99", "3.60", "2", "1"] and lines[5].startswith(when)
    assert lines[6].split()[2:] == ["1", "3.80", "3.80", "3.80", "0", "0"]
    by_day = actions.battery(hstore, hstore.device(NODE[:8]), days=7, now=T0 + 86400)["lines"]
    assert [l.split()[0] for l in by_day[5:]] == [time.strftime("%Y-%m-%d", time.gmtime(T0 - 3 * 86400)),
                                                  time.strftime("%Y-%m-%d", time.gmtime(T0))]


def test_battery_assembles_chunks_in_any_order_and_says_what_is_missing(hstore, hbroker):
    many = {NODE: [_alive_rec(T0 + i, 7, 3000 + 20 * i) for i in range(130)]}           # 3 chunks: 62, 62, 6
    hbroker.stored = many
    stray = history.encode_chunk(0, history.FLAG_LAST, NODE, [history.record(T0, history.KIND_OFFLINE)])
    hbroker.mangle = staticmethod(lambda cs: [("mcc/h/someone-else", stray)] + cs[::-1])   # another login's first
    h = actions.battery(hstore, hstore.device(NODE[:8]), days=1, now=T0 + 3600)
    assert h["state"] == "complete" and [p["battery_mv"] for p in h["points"]] == [3000 + 20 * i for i in range(130)]
    hbroker.mangle = staticmethod(lambda cs: cs[:1] + cs[2:])                       # the middle chunk lost
    h = actions.battery(hstore, hstore.device(NODE[:8]), days=1, now=T0 + 3600)
    assert h["state"] == "partial" and "not every part" in h["lines"][1]
    hbroker.mangle = staticmethod(lambda cs: cs[:2])                                # the last chunk lost
    assert actions.battery(hstore, hstore.device(NODE[:8]), days=1, now=T0 + 3600)["state"] == "partial"
    hbroker.mangle = staticmethod(lambda cs: [])                                    # no server side yet
    h = actions.battery(hstore, hstore.device(NODE[:8]), days=1, now=T0 + 3600)
    assert (h["state"], h["points"]) == ("silent", []) and "did not answer" in h["lines"][1]
    hbroker.mangle = staticmethod(lambda cs: cs)
    hbroker.budget = 2 * len(history.encode_chunk(0, 0, NODE, [many[NODE][0]] * 62))  # the hourly cap: 2 of 3
    h = actions.battery(hstore, hstore.device(NODE[:8]), days=1, now=T0 + 3600)
    assert (h["state"], len(h["points"])) == ("cut", 124) and "cap" in h["lines"][1]


def test_battery_needs_the_whole_key_and_sends_nothing_to_a_node(hstore, hbroker):
    hstore.add_device("Old", "A1B2C3D4", "JKG")
    with pytest.raises(envelope.EnvelopeError, match="whole public key"):
        actions.battery(hstore, hstore.device("A1B2C3D4"))
    actions.battery(hstore, hstore.device(NODE[:8]))
    assert all(t.startswith("mcc/hist/") for t, _p in hbroker.published)


def test_battery_through_the_api_and_the_command_line(hstore, hbroker, tmp_path, monkeypatch, capsys):
    from mccontrol.api import serve, stop
    from test_api import call, run
    hstore.add_device("Old", "A1B2C3D4", "JKG")
    server, url = serve(hstore)
    try:
        job = run(url, "battery", {"device": "mast", "days": 400})
        assert job["status"] == "done" and job["result"]["state"] == "complete" and len(job["result"]["points"]) == 7
        assert job["cancellable"]
        for body, why in [({"device": "old"}, "whole public key"), ({"device": "mast", "days": 401}, "1 to 400"),
                          ({"device": "mast", "days": 0}, "1 to 400"), ({"device": "mast", "days": True}, "1 to 400"),
                          ({}, "device is required")]:
            status, err = call(url, "POST", "/jobs/battery", body)
            assert status == 400 and why in err["error"]["message"], body
        assert call(url, "POST", "/jobs/battery", {"device": "nobody"})[0] == 404
    finally:
        stop(server)
    monkeypatch.setenv("MCCONTROL_HOME", str(hstore.root))
    assert cli.main(["battery", "mast", "--days", "400"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Mast: 7 points since ") and "reboots" in out
    hbroker.mangle = staticmethod(lambda cs: [])
    assert cli.main(["battery", "mast"]) == 1
    assert "did not answer" in capsys.readouterr().out
