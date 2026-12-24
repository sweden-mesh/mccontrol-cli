"""The owner's node book (W-42d): keys, sealing, refusals and merge, against the design note and the
`book` section of the mcc3 vectors."""
import secrets

import pytest

from mccontrol import book, envelope, mcc3, webexport

SEED = webexport.MCC3_SEEDS["command"]
OTHER = webexport.MCC3_SEEDS["other_owner"]
NODE = envelope.public_key_hex(webexport.MCC3_SEEDS["node"])
RELAY = envelope.public_key_hex(webexport.MCC3_SEEDS["other_node"])


@pytest.fixture(scope="module")
def vec():
    return webexport.mcc3_vectors()["book"]


def doc(nodes=None, at=1796000000, by="cli"):
    return {"v": 1, "at": at, "by": by, "nodes": nodes or {}}


def test_keys_are_hkdf_of_the_seed_with_the_two_infos():
    from Crypto.Hash import SHA256
    from Crypto.Protocol.KDF import HKDF
    id_hex, key = book.book_ids(SEED)
    seed = bytes.fromhex(SEED)
    assert id_hex == HKDF(seed, 32, b"", SHA256, context=b"mcc3/bookid/").hex().upper()
    assert key == HKDF(seed, 32, b"", SHA256, context=b"mcc3/bookkey/")
    assert id_hex != key.hex().upper() and len(id_hex) == 64
    assert book.topic(id_hex) == "mcc/book/" + id_hex
    assert book.book_ids(OTHER)[0] != id_hex


def test_sizes_are_102_plus_256k():
    assert book.SIZES == tuple(102 + 256 * k for k in range(1, 24))
    assert book.SIZES[-1] == 5990 and len(mcc3.b64(bytes(5990))) == 7987


def test_seal_and_open_round_trip_and_layout(vec):
    s = vec["sealed"]
    payload = book.seal_body(SEED, bytes.fromhex(s["body"]), s["counter"], nonce=bytes.fromhex(s["nonce"]))
    assert payload == s["payload"]
    raw = mcc3.unb64(payload)
    assert raw[0] == 0x42 and raw[1] == 1 and raw[2:14] == bytes.fromhex(s["nonce"])
    assert len(raw) == 102 + 256 * s["blocks"]
    counter, opened = book.open_book(SEED, vec["keys"]["id"], payload)
    assert counter == s["counter"] and opened == s["doc"]
    assert book.canonical(opened).decode() == s["canonical"]
    assert book.inflate(bytes.fromhex(s["body"])).decode() == s["canonical"]


def test_padding_follows_the_body_length():
    for n in (0, 1, 253, 254, 255, 509, 510):
        raw = mcc3.unb64(book.seal_body(SEED, bytes(n), 1))
        assert len(raw) == 102 + 256 * max(1, -(-(2 + n) // 256)), n
    with pytest.raises(book.TooBig):
        book.seal_body(SEED, bytes(book.MAX_BODY + 1), 1)
    assert len(mcc3.unb64(book.seal_body(SEED, bytes(book.MAX_BODY), 1))) == 5990


def test_canonical_is_sorted_compact_and_drops_integral_fractions():
    assert book.canonical({"b": 1, "a": [-6.0, -6.5, "Ö"]}) == '{"a":[-6,-6.5,"Ö"],"b":1}'.encode("utf-8")


def test_refusals_in_the_vectors(vec):
    for case in vec["refusals"]:
        with pytest.raises(book.Refused) as exc:
            book.open_book(SEED, case["id"], case["payload"], last_counter=case["last_counter"])
        assert exc.value.outcome == case["outcome"], case["name"]


def test_an_equal_counter_opens():
    payload = book.seal_book(SEED, doc(), 50)
    assert book.open_book(SEED, book.book_ids(SEED)[0], payload, last_counter=50)[0] == 50


@pytest.mark.parametrize("why", ["length", "inflate", "json", "shape"])
def test_a_bad_body_is_refused(why):
    id_hex, key = book.book_ids(SEED)
    body = {"inflate": b"\xff\xff\xff", "json": book.deflate(b"{nope"), "shape": book.deflate(b"[1]"),
            "length": book.deflate(b"{}")}[why]
    payload = book.seal_body(SEED, body, 7)
    if why == "length":                       # rewrite the length past the plain, sealed and signed again
        raw = bytearray(mcc3.unb64(payload))
        nonce = bytes(raw[2:14])
        plain = mcc3._aead(key, nonce, bytes(raw[:14]) + bytes.fromhex(id_hex)).decrypt(bytes(raw[14:-16]))
        plain = bytearray(plain)
        plain[72:74] = (len(plain)).to_bytes(2, "little")
        sealed, tag = mcc3._aead(key, nonce, bytes(raw[:14]) + bytes.fromhex(id_hex)).encrypt_and_digest(bytes(plain))
        payload = mcc3.b64(bytes(raw[:14]) + sealed + tag)
    with pytest.raises(book.Refused) as exc:
        book.open_book(SEED, id_hex, payload)
    assert exc.value.outcome == ("bad-length" if why == "length" else "bad-body")


def test_every_flipped_byte_is_refused():
    payload = book.seal_book(SEED, doc({NODE: {"added": 1, "removed": None, "f": {}}}), 9)
    raw = mcc3.unb64(payload)
    id_hex = book.book_ids(SEED)[0]
    for i in range(0, len(raw), 7):
        with pytest.raises(book.Refused):
            book.open_book(SEED, id_hex, mcc3.b64(raw[:i] + bytes([raw[i] ^ 1]) + raw[i + 1:]))


def test_merge_cases_in_the_vectors(vec):
    for case in vec["merges"]:
        assert book.merge(case["a"], case["b"]) == case["merged"], case["name"]
        assert book.merge(case["b"], case["a"]) == case["merged"], case["name"]
        assert {k: book.listed(e) for k, e in case["merged"]["nodes"].items()} == case["listed"]
    m1, m2, m3 = vec["merges"]
    assert m1["merged"]["nodes"][NODE]["f"]["ver"][0] == "v1.18.0-lou-22-arrc"
    assert "name" in m1["merged"]["nodes"][NODE]["f"]
    assert m2["listed"] == {NODE: False} and m2["merged"]["nodes"][NODE]["f"]["ver"][1] == 1796000350
    assert m3["listed"] == {NODE: True}


def _random_doc(rng):
    nodes = {}
    for key in rng.sample([NODE, RELAY, "A" * 64], rng.randint(0, 3)):
        f = {}
        for name in rng.sample(book.PLAIN_FIELDS, rng.randint(0, 4)):
            f[name] = [rng.choice(["x", "y", 1, None, True]), rng.choice([1, 2, 3])]
        if rng.random() < 0.5:
            f["relayHears"] = {r: [{"hears": rng.random() < .5, "snr": rng.choice([-6.5, 2])}, rng.choice([1, 2])]
                               for r in rng.sample([NODE, RELAY], rng.randint(1, 2))}
        if rng.random() < 0.3:
            f["future"] = rng.choice([[1, 2], {"k": 1}, "z"])
        nodes[key] = {"added": rng.choice([None, 1, 5]), "removed": rng.choice([None, 2, 5]), "f": f}
        if rng.random() < 0.2:
            nodes[key]["unknown"] = rng.choice([1, "q"])
    return doc(nodes, at=rng.choice([1, 2]), by=rng.choice(book.BY))


def test_merge_is_commutative_idempotent_and_associative():
    import random
    rng = random.Random(42)
    for _ in range(300):
        a, b, c = (_random_doc(rng) for _ in range(3))
        assert book.merge(a, b) == book.merge(b, a)
        assert book.merge(a, a) == a
        assert book.merge(book.merge(a, b), c) == book.merge(a, book.merge(b, c))


def test_equal_t_takes_the_larger_canonical_value():
    a = doc({NODE: {"added": 1, "removed": None, "f": {"name": ["Alpha", 5]}}})
    b = doc({NODE: {"added": 1, "removed": None, "f": {"name": ["Beta", 5]}}})
    assert book.merge(a, b)["nodes"][NODE]["f"]["name"] == ["Beta", 5]


def test_unknown_fields_and_keys_are_carried_through():
    a = doc({NODE: {"added": 1, "removed": None, "f": {"later": [{"x": 1}, 3]}, "extra": 9}})
    a["future"] = {"y": 2}
    merged = book.merge(a, doc())
    assert merged["nodes"][NODE]["f"]["later"] == [{"x": 1}, 3]
    assert merged["nodes"][NODE]["extra"] == 9 and merged["future"] == {"y": 2}
    _, opened = book.open_book(SEED, book.book_ids(SEED)[0], book.seal_book(SEED, merged, 1))
    assert opened == merged


def test_listed():
    assert book.listed({"added": 1, "removed": None})
    assert not book.listed({"added": 1, "removed": 1})
    assert not book.listed({"added": None, "removed": 1})
    assert book.listed({"added": 2, "removed": 1})


def test_same_ignores_at_and_by():
    a = doc({NODE: {"added": 1, "removed": None, "f": {}}}, at=1, by="cli")
    assert book.same(a, dict(a, at=99, by="web"))
    assert not book.same(a, doc())


def _big(n_listed, n_removed):
    nodes = {}
    for i in range(n_listed + n_removed):
        key = secrets.token_hex(32).upper()
        nodes[key] = {"added": 1, "removed": None if i < n_listed else 1000 + i,
                      "f": {"name": [secrets.token_hex(40), 1]}}
    return doc(nodes)


def test_prune_drops_removed_fields_then_oldest_removals():
    small = _big(2, 2)
    assert book.fits(small) and book.prune(small) is small
    d = _big(10, 80)
    assert not book.fits(d)
    out = book.prune(d)
    assert book.fits(out)
    gone = {k: e for k, e in d["nodes"].items() if not book.listed(e)}
    assert all(k in out["nodes"] for k, e in d["nodes"].items() if book.listed(e))
    kept_removed = [e for k, e in out["nodes"].items() if not book.listed(e)]
    assert all("f" not in e for e in kept_removed)
    dropped = [k for k in gone if k not in out["nodes"]]
    if dropped and kept_removed:
        assert max(gone[k]["removed"] for k in dropped) < min(e["removed"] for e in kept_removed)
    with pytest.raises(book.TooBig):
        book.prune(_big(80, 0))


# What no program writes, signed by the right key all the same (an older or a broken program): the entries
# A, B, C, E and F are skipped, G and H lose only the fields that cannot be used, an unknown field stays,
# and null for `removed` (D) is the ordinary way to say never.
ODD = (
    '{"v":1,"at":"now","by":"web","x":[1],"nodes":{"A":null,"B":[1],"C":{"added":"5","f":{}},"D":{"added"'
    ':5,"removed":null},"E":{"added":true},"F":{"added":1e400},"G":{"added":5,"removed":0,"y":"z","f":{"n'
    'ame":["Hill",5],"ver":["1","now"],"meshOnly":true,"relayChoice":["own",1e400],"relayHears":{"R":[1,5'
    '],"S":["x","5"],"T":null,"U":[1,1e400]},"relayPaths":[1],"later":"kept"}},"H":{"added":7,"f":"text"}'
    ',"I":{}}}'
)


def test_an_entry_that_cannot_be_used_is_skipped_and_the_rest_is_read():
    payload = book.seal_body(SEED, book.deflate(ODD.encode()), 7)
    counter, doc = book.open_book(SEED, book.book_ids(SEED)[0], payload)
    assert counter == 7 and doc == {"v": 1, "by": "web", "x": [1], "nodes": {
        "G": {"added": 5, "removed": 0, "y": "z",
              "f": {"name": ["Hill", 5], "relayHears": {"R": [1, 5]}, "later": "kept"}},
        "D": {"added": 5, "removed": None}, "H": {"added": 7}, "I": {}}}
    mine = {"v": 1, "at": 9, "by": "cli", "nodes": {k: {"added": 3, "f": {"name": ["Mine", 3]}} for k in "ACG"}}
    merged = book.merge(mine, doc)                             # it stopped here before
    assert merged["nodes"]["A"] == mine["nodes"]["A"] and merged["nodes"]["C"] == mine["nodes"]["C"]
    assert merged["nodes"]["G"]["f"]["name"] == ["Hill", 5] and merged["at"] == 9
    assert book.prune(merged) == merged and book.clean(merged) == merged
