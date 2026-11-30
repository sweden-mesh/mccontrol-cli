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
