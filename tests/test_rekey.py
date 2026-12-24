"""Key rotation (`mccontrol rekey`): the store's side. The wire is the firmware's and the bench's."""
import base64
import stat

import pytest

from mccontrol import actions, envelope, rekey, store as st

A = "A1" * 32
B = "B2" * 32
LOU20 = "esp32s3-v1.18.0-lou-20-arrc-observer-1a2b3c4d"
LOU20_MESH = "nrf52840-v1.18.0-lou-20-rc-1a2b3c4d"
LOU19 = "esp32s3-v1.18.0-lou-19-arrc-observer-1a2b3c4d"


@pytest.fixture
def store(tmp_path):
    s = st.Store(tmp_path)
    s.create_key()
    for name, key, ver in (("relay", A, LOU20), ("solar", B, LOU20_MESH), ("old", "C3" * 32, LOU19), ("unread", "D4" * 32, None)):
        s.add_device(name, key, "", key=key)
        if ver:
            s.update_device(key[:8], ver=ver)
    return s


def scripted(answers):
    """send(): answers by (signer is the next key, command's first word, node) -> ok"""
    sent = []

    def send(store, signer, command, device, **kw):
        nxt = signer.key_path.name == rekey.NEXT
        sent.append((nxt, command, device["name"], kw.get("via"), (kw.get("relay") or {}).get("name")))
        ok = answers.get((nxt, command.split()[0], device["name"]), True)
        return ok, "OK" if ok else "no answer"
    return send, sent


def test_start_makes_a_second_key_and_sends_nothing(store):
    in_use = store.public_key()
    public = rekey.start(store)
    assert public != in_use and store.public_key() == in_use
    path = store.root / rekey.NEXT
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert rekey.next_store(store).public_key() == public
    assert len(rekey.key_text(public)) == 43
    assert base64.urlsafe_b64decode(rekey.key_text(public) + "=").hex().upper() == public.upper()
    with pytest.raises(rekey.RekeyError):
        rekey.start(store)


def test_start_refuses_the_key_in_use(store):
    with pytest.raises(rekey.RekeyError, match="in use"):
        rekey.start(store, store.seed())


def test_a_node_is_offered_with_the_old_key_and_confirmed_with_the_next(store):
    public = rekey.start(store)
    send, sent = scripted({})
    state, lines = rekey.rotate(store, store.device("relay"), send=send)
    assert state == rekey.NEW
    assert sent == [(False, f"rekey {rekey.key_text(public)}", "relay", "mqtt", None), (True, "ver", "relay", "mqtt", None)]
    assert dict((d["name"], s) for d, s in rekey.status(store)) == {
        "relay": rekey.NEW, "solar": rekey.OLD, "old": rekey.CANNOT, "unread": rekey.CANNOT}


def test_an_offer_that_is_not_confirmed_stays_offered_and_is_tried_again(store):
    rekey.start(store)
    send, sent = scripted({(True, "ver", "solar"): False})
    state, lines = rekey.rotate(store, store.device("solar"), via="relay", relay=store.device("relay"), send=send)
    assert state == rekey.OFFERED and "on one of the two keys" in lines[-1]
    send, sent = scripted({})
    assert rekey.rotate(store, store.device("solar"), via="relay", relay=store.device("relay"), send=send)[0] == rekey.NEW
    assert [s[1].split()[0] for s in sent] == ["rekey", "ver"], "offered again: the node may have restarted"


def test_a_node_that_took_the_next_key_unseen_is_found_by_the_next_try(store):
    """The proof arrived and the node changed key, but its answer was lost. It is silent to the key in use from
    then on, so an unanswered offer must not be the end of it."""
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({(True, "ver", "solar"): False})[0])
    send, sent = scripted({(False, "rekey", "solar"): False})
    state, lines = rekey.rotate(store, store.device("solar"), send=send)
    assert state == rekey.NEW and [(s[0], s[1].split()[0]) for s in sent] == [(False, "rekey"), (True, "ver")]


def test_abort_is_refused_while_a_node_may_have_taken_the_next_key(store):
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({(True, "ver", "solar"): False})[0])
    # silent to both keys on the next try too: still not known
    rekey.rotate(store, store.device("solar"), send=scripted({(False, "rekey", "solar"): False, (True, "ver", "solar"): False})[0])
    with pytest.raises(rekey.RekeyError, match="solar may have taken"):
        rekey.abort(store)
    assert (store.root / rekey.NEXT).exists(), "the key is still there"
    seed = (store.root / rekey.NEXT).read_text()
    kept = rekey.abort(store, leave_behind=True)
    assert not rekey.started(store)
    assert kept.read_text() == seed and stat.S_IMODE(kept.stat().st_mode) == 0o600, "never deleted: a node may obey only it"


@pytest.mark.parametrize("hide", ["removed", "unread"])
def test_a_node_on_the_next_key_counts_also_when_the_device_list_does_not_show_it(store, hide):
    """Taken out of the list, or its kept version lost: the node is still on the next key."""
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({})[0])
    if hide == "removed":
        store.remove_device(B[:8])
    else:
        store.update_device(B[:8], ver=None)
        assert dict((d["name"], s) for d, s in rekey.status(store))["solar"] == rekey.NEW
    with pytest.raises(rekey.RekeyError, match="already took"):
        rekey.abort(store)


def test_finish_counts_nodes_that_are_out_of_the_list(store):
    """One proved, one unsure, both taken out of the list: finish names the unsure one, and is not a dead end."""
    other = next(d for d in store.devices() if d["name"] != "solar" and not rekey.why_not(d))
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({})[0])
    rekey.rotate(store, other, send=scripted({(True, "ver", other["name"]): False})[0])
    for d in store.devices():
        store.remove_device(d["node"])
    with pytest.raises(rekey.RekeyError, match=f"not proved on the next key: {other['node']}"):
        rekey.finish(store)
    rekey.rotate(store, other, send=scripted({})[0])
    _public, _kept, left = rekey.finish(store)
    assert left == []


def test_an_unsure_node_whose_version_was_lost_can_still_be_tried(store):
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({(True, "ver", "solar"): False})[0])
    store.update_device(B[:8], ver="?", region="JKG")
    with pytest.raises(rekey.RekeyError, match="not proved on the next key: .*solar"):
        rekey.finish(store)
    seen, send = [], scripted({})[0]
    def look(st, signer, command, device, **kw):
        seen.append(actions.scheme(device))
        return send(st, signer, command, device, **kw)
    assert rekey.rotate(store, store.device("solar"), send=look)[0] == rekey.NEW
    assert set(seen) == {"mcc3"}, "a node that was offered the key is never spoken to as a lou-19"


def test_send_all_goes_on_after_a_node_that_cannot_be_sent_to(store, monkeypatch, capsys):
    monkeypatch.setenv("MCCONTROL_HOME", str(store.root))
    rekey.start(store)
    tried = []
    def rotate(_store, d, **_kw):
        tried.append(d["node"])
        if len(tried) == 1:
            raise rekey.RekeyError("no")
        return rekey.NEW, ["ok"]
    monkeypatch.setattr(rekey, "rotate", rotate)
    monkeypatch.setattr(rekey.firmware, "device_mesh_only", lambda _d: False)
    ready = [d for d, s in rekey.status(store) if s == rekey.OLD]
    assert len(ready) > 1 and rekey.main(["send", "--all"]) == 1
    assert len(tried) == len(ready) and ": no" in capsys.readouterr().out


def test_a_node_on_the_next_key_that_is_silent_once_is_still_on_it(store):
    rekey.start(store)
    rekey.rotate(store, store.device("solar"), send=scripted({})[0])
    state, lines = rekey.rotate(store, store.device("solar"), send=scripted({(True, "ver", "solar"): False})[0])
    assert state == rekey.NEW and "still on it" in lines[-1]


def test_an_offer_the_node_refuses_changes_nothing(store):
    rekey.start(store)
    send, sent = scripted({(False, "rekey", "relay"): False})
    state, lines = rekey.rotate(store, store.device("relay"), send=send)
    assert state == rekey.OLD and len(sent) == 1 and "nothing was changed" in lines[-1]
    assert rekey.abort(store) is None               # no proof was sent: no node can be on the next key


def test_a_node_already_on_the_next_key_is_only_confirmed(store):
    rekey.start(store)
    send, sent = scripted({})
    rekey.rotate(store, store.device("relay"), send=send)
    del sent[:]
    rekey.rotate(store, store.device("relay"), send=send)
    assert [s[1] for s in sent] == ["ver"]


def test_older_firmware_and_unread_nodes_are_refused_with_the_reason(store):
    rekey.start(store)
    with pytest.raises(rekey.RekeyError, match="over USB"):
        rekey.rotate(store, store.device("old"), send=scripted({})[0])
    with pytest.raises(rekey.RekeyError, match="not known"):
        rekey.rotate(store, store.device("unread"), send=scripted({})[0])


def test_finish_waits_for_every_node_that_can_and_keeps_the_replaced_key(store):
    in_use, seed = store.public_key(), store.seed()
    public = rekey.start(store)
    send, _ = scripted({})
    rekey.rotate(store, store.device("relay"), send=send)
    with pytest.raises(rekey.RekeyError, match="solar"):
        rekey.finish(store)
    rekey.rotate(store, store.device("solar"), via="relay", relay=store.device("relay"), send=send)
    now, kept, left = rekey.finish(store)
    assert now == public and store.public_key() == public
    assert kept.read_text().strip() == seed and stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert sorted(d["name"] for d in left) == ["old", "unread"]
    assert not rekey.started(store)
    assert envelope.public_key_hex(kept.read_text().strip()) == in_use


def test_finish_can_leave_nodes_behind_when_told_to(store):
    rekey.start(store)
    rekey.rotate(store, store.device("relay"), send=scripted({})[0])
    _now, _kept, left = rekey.finish(store, leave_behind=True)
    assert "solar" in [d["name"] for d in left]


def test_finish_with_no_node_rotated_is_refused(store):
    rekey.start(store)
    with pytest.raises(rekey.RekeyError):
        rekey.finish(store)


def test_abort_only_while_no_node_took_the_key(store):
    in_use = store.public_key()
    rekey.start(store)
    rekey.abort(store)
    assert not rekey.started(store) and store.public_key() == in_use
    rekey.start(store)
    rekey.rotate(store, store.device("relay"), send=scripted({})[0])
    with pytest.raises(rekey.RekeyError, match="already took"):
        rekey.abort(store)


def test_through_a_relay_the_hop_uses_the_key_the_relay_is_on(store):
    rekey.start(store)
    assert rekey._signer(store, store.device("relay")).key_path.name == "key.seed"
    rekey.rotate(store, store.device("relay"), send=scripted({})[0])
    assert rekey._signer(store, store.device("relay")).key_path.name == rekey.NEXT


def test_the_text_of_a_send_is_its_result_line_not_the_advice_under_it(store, monkeypatch):
    lines = ["over the mesh through tcp:x: direct, 2 hop(s)", "solar        no answer", f"{'':12} it may be out of airtime"]
    monkeypatch.setattr(rekey.actions, "send", lambda *a, **k: (None, None, {}, lines))
    assert rekey._send(store, store, "rekey", store.device("solar"), via="mesh") == (False, "solar        no answer")
