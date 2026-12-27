"""The owner's node book on the command server (W-42e): two stores with one key converge through a
FAKE broker that keeps retained messages; a removal holds against discovery; the book is read and
written on the exact topic only, written only when it changed and at most once a minute; `book off`
clears the server's copy. Nothing here opens a broker."""
import json
import secrets
import threading
import types

import pytest

from mccontrol import actions, apiclient, book, cli, envelope, mcc3, plane, store as _store, transport, webexport
from test_plane import NODE, OWNER_SEED, STRANGER, alive

T0 = 2000000000                       # after any stamp the clock gives these tests
BOOK_ID = book.book_ids(OWNER_SEED)[0]
TOPIC = "mcc/book/" + BOOK_ID


class Broker:
    """Enough of paho: a login, retained messages delivered on an exact subscription, publishes kept."""

    retained, published, subscribed = {}, [], []

    def __init__(self, config, seed_hex=None):
        self.on_connect = self.on_message = self.on_subscribe = None

    def username_pw_set(self, user, password):
        pass

    def connect(self, *_a, **_k):
        pass

    def loop_start(self):
        self.on_connect(self, None, None, types.SimpleNamespace(is_failure=False))

    def subscribe(self, topic, qos=0):
        Broker.subscribed.append(topic)
        for t, payload in list(Broker.retained.items()):
            if t == topic or (topic.endswith("/+") and t.rsplit("/", 1)[0] == topic[:-2]):
                self.on_message(self, None, types.SimpleNamespace(topic=t, payload=payload.encode()))

    def publish(self, topic, payload, qos=0, retain=False):
        Broker.published.append((topic, payload, retain))
        if retain:
            if payload:
                Broker.retained[topic] = payload
            else:
                Broker.retained.pop(topic, None)
        return types.SimpleNamespace(wait_for_publish=lambda timeout=0: None)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


@pytest.fixture
def broker(monkeypatch):
    Broker.retained, Broker.published, Broker.subscribed = {}, [], []
    monkeypatch.setattr(transport, "_client", Broker)
    monkeypatch.setattr(transport, "_wait", lambda total, done, answered, progress: None)
    plane.new_session()
    yield Broker
    plane.new_session()


def make(tmp_path, name):
    s = _store.Store(tmp_path / name)
    s.import_key(OWNER_SEED)
    s.save_config(broker="broker.invalid")
    return s


def names(s):
    return sorted((d["key"], d["name"]) for d in s.devices())


def book_writes(b):
    return [p for t, p, _r in b.published if t == TOPIC]


def test_two_stores_with_one_key_converge(tmp_path, broker):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast", NODE, "", key=NODE)
    b.add_device("Far", STRANGER, "", key=STRANGER)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert actions.book_sync(b, now=T0 + 1)["state"] == "written"           # merged A's into B's
    assert actions.book_sync(a, now=T0 + 2)["state"] == "unchanged"         # A takes B's, nothing to add
    assert names(a) == names(b) == sorted([(NODE, "Mast"), (STRANGER, "Far")])
    assert broker.subscribed and set(broker.subscribed) == {TOPIC}          # the exact topic, never mcc/book/+
    assert all(r for t, _p, r in broker.published if t == TOPIC)            # retained
    counter, doc = book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])
    assert counter == T0 + 1 and doc["by"] == "cli" and set(doc["nodes"]) == {NODE, STRANGER}


def test_the_newest_field_wins_and_an_unchanged_book_is_not_written(tmp_path, broker):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0)
    actions.book_sync(b, now=T0 + 10)
    b.update_device(NODE[:8], name="Mast-north", _from_book={"name": T0 + 500})
    b.update_device(NODE[:8], ver="v1.18.0-lou-21-arrc")                  # stamped now: newer than both
    assert actions.book_sync(b, now=T0 + 600)["state"] == "written"
    actions.book_sync(a, now=T0 + 700)
    d = a.device(NODE[:8])
    assert d["name"] == "Mast-north" and d["ver"] == "v1.18.0-lou-21-arrc"
    before = len(book_writes(broker))
    assert actions.book_sync(a, now=T0 + 800)["state"] == "unchanged"
    assert len(book_writes(broker)) == before


def test_at_most_one_write_a_minute_and_the_change_waits(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    a.add_device("Far", STRANGER, "", key=STRANGER)
    assert a.book_state()["dirty"]
    assert actions.book_sync(a, now=T0 + 30)["state"] == "waiting"
    assert a.book_state()["dirty"] and len(book_writes(broker)) == 1
    assert actions.book_sync(a, now=T0 + 61)["state"] == "written"
    assert not a.book_state()["dirty"]
    counters = [book.open_book(OWNER_SEED, BOOK_ID, p)[0] for p in book_writes(broker)]
    assert counters == [T0, T0 + 61]


def test_due_follows_the_read_age_and_a_waiting_change(tmp_path, broker, monkeypatch):
    monkeypatch.delenv("MCCONTROL_BOOK_AUTO")
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    assert actions.book_due(a, now=T0)                                      # never read
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert not actions.book_due(a, now=T0 + 299) and actions.book_due(a, now=T0 + 301)
    a.add_device("Far", STRANGER, "", key=STRANGER)
    assert not actions.book_due(a, now=T0 + 59) and actions.book_due(a, now=T0 + 60)
    a.book_on(False)
    assert not actions.book_due(a, now=T0 + 1000)


def test_a_removed_node_stays_out_when_heard_again_until_added_back(tmp_path, broker):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    broker.retained[mcc3.alive_topic(NODE)] = alive()
    actions.discover_alive(a, add=True)
    assert a.device(NODE[:8])["key"] == NODE
    actions.book_sync(a, now=T0)
    actions.book_sync(b, now=T0 + 1)
    assert b.device(NODE[:8]) is not None
    a.remove_device(NODE[:8])
    actions.book_sync(a, now=T0 + 100)
    found = actions.discover_alive(a, add=True)                            # its alive opens again
    assert [e["added"] for e in found if e["key"] == NODE] == [False] and a.device(NODE[:8]) is None
    actions.book_sync(b, now=T0 + 200)
    assert b.device(NODE[:8]) is None                                       # B forgets it too
    actions.discover_alive(b, add=True)
    assert b.device(NODE[:8]) is None
    entry = book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]["nodes"][NODE]
    assert not book.listed(entry) and entry["f"]["name"][0] == "SE-JKG-MAST"   # evidence kept, still removed
    a.add_device("Mast", NODE, "", key=NODE)                                # the owner adds it back
    actions.book_sync(a, now=T0 + 300)
    actions.book_sync(b, now=T0 + 400)
    assert b.device(NODE[:8]) is not None                                   # listed again for B


def test_the_old_hidden_list_moves_into_the_book(tmp_path, broker):
    a = make(tmp_path, "a")
    a.save_tried({NODE: "1.1.1!"})
    a.hide(NODE[:8])
    a.hide("DEADBEEF")                                                      # no whole key known: kept as it was
    state = a.book_state()
    assert not book.listed(state["doc"]["nodes"][NODE]) and state["dirty"]
    assert a.hidden() == {NODE[:8], "DEADBEEF"}
    assert a._keyed("hidden")["nodes"] == ["DEADBEEF"]
    actions.book_sync(a, now=T0)
    assert NODE in book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]["nodes"]


def test_two_writers_whose_clocks_differ_keep_each_others_nodes(tmp_path, broker):
    # B's clock is five hours behind, and it writes without having seen A's book: a lower counter
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast", NODE, "", key=NODE)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    broker.retained.clear()
    b.add_device("Far", STRANGER, "", key=STRANGER)
    assert actions.book_sync(b, now=T0 - 5 * 3600)["counter"] == T0 - 5 * 3600
    assert actions.book_sync(a, now=T0 + 100)["state"] == "written"
    assert names(a) == sorted([(NODE, "Mast"), (STRANGER, "Far")])
    counter, doc = book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])
    assert set(doc["nodes"]) == {NODE, STRANGER} and counter == T0 + 100
    actions.book_sync(b, now=T0 - 5 * 3600 + 200)
    assert names(b) == names(a)


def ahead_book(broker, t, name="Wrong"):
    """The book as a peer whose clock is ahead wrote it: the node added and named at `t`."""
    doc = {"v": 1, "at": t, "by": "web", "nodes": {NODE: {"added": t, "removed": None, "f": {"name": [name, t]}}}}
    broker.retained[TOPIC] = book.seal_book(OWNER_SEED, doc, t)


def server(broker):
    return book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]


def test_a_new_name_wins_over_one_from_a_clock_that_was_ahead(tmp_path, broker):
    a = make(tmp_path, "a")
    ahead_book(broker, T0 + 18000)
    actions.book_sync(a, now=T0)
    assert names(a) == [(NODE, "Wrong")]
    a.update_device(NODE[:8], name="Mast")
    assert actions.book_sync(a, now=T0 + 100)["state"] == "written"
    assert names(a) == [(NODE, "Mast")]
    assert server(broker)["nodes"][NODE]["f"]["name"] == ["Mast", T0 + 18001]


def test_a_node_added_again_keeps_its_new_name(tmp_path, broker):
    # the old name is only in the kept book: the device is gone from the list here
    a = make(tmp_path, "a")
    ahead_book(broker, T0 + 18000)
    actions.book_sync(a, now=T0)
    a.remove_device(NODE[:8])
    actions.book_sync(a, now=T0 + 100)
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0 + 200)
    assert names(a) == [(NODE, "Mast")] and server(broker)["nodes"][NODE]["f"]["name"][0] == "Mast"


@pytest.mark.parametrize("act", ["remove", "rename"])
def test_a_change_made_while_the_book_is_published_is_kept(tmp_path, broker, monkeypatch, act):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    write = plane.write_book

    def slow_write(*args, **kw):        # the owner acts in another screen while the server answers
        write(*args, **kw)
        a.remove_device(NODE[:8]) if act == "remove" else a.update_device(NODE[:8], name="Hill")

    monkeypatch.setattr(plane, "write_book", slow_write)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert a.book_state()["dirty"], "it waits for the next write"
    monkeypatch.setattr(plane, "write_book", write)
    assert actions.book_sync(a, now=T0 + 100)["state"] == "written"
    assert not a.book_state()["dirty"]
    entry = server(broker)["nodes"][NODE]
    if act == "remove":
        assert names(a) == [] and not book.listed(entry)
    else:
        assert names(a) == [(NODE, "Hill")] and entry["f"]["name"][0] == "Hill"


def test_a_removal_in_another_thread_waits_for_the_save(tmp_path):
    """The owner removes a node in one screen while another is saving the state it synced: between that
    screen's read and its save, the removal has to wait, or the save undoes it."""
    a = make(tmp_path, "a")
    a.book_entry(NODE, added=T0)
    remove = threading.Thread(target=a.book_entry, args=(NODE,), kwargs={"removed": T0 + 5})
    with a.book_change() as state:
        remove.start()
        remove.join(0.2)
        assert remove.is_alive(), "it waits"
        state["last_sync"] = T0
    remove.join(5)
    state = a.book_state()
    assert state["doc"]["nodes"][NODE]["removed"] == T0 + 5 and state["last_sync"] == T0 and state["dirty"]


def test_moving_the_old_list_in_waits_for_another_threads_save(tmp_path):
    a = make(tmp_path, "a")
    reads = threading.Thread(target=a.book_state)      # the first read may move the old list in, and save
    with a.book_change():
        reads.start()
        reads.join(0.2)
        assert reads.is_alive(), "it waits"
    reads.join(5)
    assert not reads.is_alive()


def test_a_book_cut_to_size_is_written_once(tmp_path, broker):
    """120 listed nodes and 120 removed ones do not fit: the oldest removals are left out, so the
    server's copy differs from ours for good. That must not mean a write at every sync."""
    a = make(tmp_path, "a")
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    state = a.book_state()
    state["doc"]["nodes"] = many
    a.save_book_state(state)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert len(server(broker)["nodes"]) < 240 == len(a.book_state()["doc"]["nodes"])
    assert [actions.book_sync(a, now=T0 + n)["state"] for n in (100, 1000, 100000)] == ["unchanged"] * 3


def test_two_stores_agree_on_a_removal_that_would_be_cut_away(tmp_path, broker):
    """a removed the node long ago; b was away since, and still lists it."""
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    oldest = min((k for k, e in many.items() if e["removed"]), key=lambda k: many[k]["removed"])
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    for store, nodes in ((a, many), (b, {k: dict(e, removed=None) for k, e in many.items() if e["removed"] is None or k == oldest})):
        state = store.book_state()
        state["doc"]["nodes"] = nodes
        store.save_book_state(state)
    said = [[actions.book_sync(s, now=T0 + 1000 * n + 100 * i)["state"] for i, s in enumerate((a, b))] for n in range(5)]
    assert said[2:] == [["unchanged"] * 2] * 3, said
    assert not book.listed(b.book_state()["doc"]["nodes"][oldest])


def test_many_removed_at_once_from_a_full_book_reach_the_other_store(tmp_path, broker):
    """A removal is almost as big as a node, so they do not all fit at once."""
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None, "f": {}} for _ in range(130)}
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    state = a.book_state()
    state["doc"]["nodes"] = many
    a.save_book_state(state)
    assert [actions.book_sync(s, now=T0 + 10 * i)["state"] for i, s in enumerate((a, b))] == ["written", "unchanged"]
    state = a.book_state()
    state["doc"]["nodes"] = {k: dict(e, removed=T0 + i if i < 60 else None) for i, (k, e) in enumerate(many.items())}
    a.save_book_state(state)
    said = [[actions.book_sync(s, now=T0 + 1000 * n + 100 * i)["state"] for i, s in enumerate((a, b))] for n in range(1, 7)]
    assert "too-big" not in sum(said, []) and said[-1] == ["unchanged"] * 2, said
    assert sum(book.listed(e) for e in b.book_state()["doc"]["nodes"].values()) == 70


def test_a_book_the_server_holds_is_not_too_big_here(tmp_path, broker, monkeypatch):
    """Another program's DEFLATE can be smaller: what it could write needs no write from here."""
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    monkeypatch.setattr(book, "MAX_BODY", 20)
    assert actions.book_sync(a, now=T0 + 100)["state"] == "unchanged"
    a.add_device("Dal", "B" * 64, "", key="B" * 64)
    assert actions.book_sync(a, now=T0 + 200)["state"] == "too-big"


def test_a_book_too_big_is_not_written_and_the_change_still_waits(tmp_path, broker):
    a = make(tmp_path, "a")
    state = a.book_state()
    state["doc"]["nodes"] = {secrets.token_hex(32).upper(): {"added": 1, "removed": None, "f": {}} for _ in range(300)}
    state["dirty"] = True
    a.save_book_state(state)
    assert actions.book_sync(a, now=T0)["state"] == "too-big"
    assert TOPIC not in broker.retained and a.book_state()["dirty"]


def test_an_older_book_put_back_does_not_undo_a_removal(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0)
    old = broker.retained[TOPIC]
    a.remove_device(NODE[:8])
    assert actions.book_sync(a, now=T0 + 100)["state"] == "written"
    broker.retained[TOPIC] = old
    assert actions.book_sync(a, now=T0 + 200)["state"] == "written"
    assert names(a) == []
    assert not book.listed(book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]["nodes"][NODE])


def test_a_clock_that_was_ahead_does_not_hold_the_next_write(tmp_path, broker, monkeypatch):
    monkeypatch.delenv("MCCONTROL_BOOK_AUTO")
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0 + 7200)
    assert not a.book_state()["dirty"] and actions.book_due(a, now=T0)     # the read too
    a.add_device("Far", STRANGER, "", key=STRANGER)
    assert actions.book_due(a, now=T0)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[0] == T0 + 7201   # still above the last


@pytest.mark.parametrize(("since", "state"), [
    (-1, "written"),    # the clock was ahead at the last write: not held
    (0, "waiting"),     # the same second
    (59, "waiting"),    # the last second of the minute
    (60, "written"),    # the minute is over
])
def test_the_minute_between_writes_at_its_limits(tmp_path, broker, monkeypatch, since, state):
    monkeypatch.delenv("MCCONTROL_BOOK_AUTO")
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0)
    a.add_device("Far", STRANGER, "", key=STRANGER)
    # at -1 the last read is ahead too, which alone makes a sync due
    assert actions.book_due(a, now=T0 + since) == (state == "written")
    assert actions.book_sync(a, now=T0 + since)["state"] == state


@pytest.mark.parametrize(("since", "due"), [(-1, True), (0, False), (300, False), (301, True)])
def test_when_the_book_is_read_again(tmp_path, broker, monkeypatch, since, due):
    monkeypatch.delenv("MCCONTROL_BOOK_AUTO")
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0)
    assert not a.book_state()["dirty"]
    assert actions.book_due(a, now=T0 + since) is due


def test_a_book_that_does_not_open_is_ignored_and_replaced(tmp_path, broker):
    a = make(tmp_path, "a")
    other = book.seal_book("33" * 32, {"v": 1, "at": 1, "by": "cli", "nodes": {
        STRANGER: {"added": T0, "removed": None, "f": {}}}}, T0)               # another key's book on our topic
    broker.retained[TOPIC] = other
    a.add_device("Mast", NODE, "", key=NODE)
    assert actions.book_sync(a, now=T0)["state"] == "written"
    assert names(a) == [(NODE, "Mast")]
    assert set(book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]["nodes"]) == {NODE}


def test_the_relay_paths_travel_by_whole_key(tmp_path, broker):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast", NODE, "", key=NODE)
    a.add_device("Relay", STRANGER, "", key=STRANGER)
    a.remember_relay_path(NODE[:8], STRANGER[:8], 2, b"\xa1\xb2")
    actions.book_sync(a, now=T0)
    doc = book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]
    assert doc["nodes"][NODE]["f"]["relayPaths"][STRANGER][0] == {"len": 2, "path": "a1b2"}
    actions.book_sync(b, now=T0 + 1)
    p = b.device(NODE[:8])["relay_paths"][STRANGER[:8]]
    assert (p["len"], p["path"], p["key"]) == (2, "A1B2", STRANGER)


def test_book_off_clears_the_server_copy_and_stops(tmp_path, monkeypatch, capsys, broker):
    home = tmp_path / "cli"
    monkeypatch.setenv("MCCONTROL_HOME", str(home))
    s = make(tmp_path, "cli")
    s.add_device("Mast", NODE, "", key=NODE)
    assert cli.main(["book", "sync"]) == 0
    captured = capsys.readouterr()
    assert "node book written; 1 nodes, 0 removed" in captured.out
    assert "only your key opens it" in captured.err                       # the first-use notice, once
    assert TOPIC in broker.retained
    assert cli.main(["book", "sync"]) == 0
    assert "only your key opens it" not in capsys.readouterr().err
    monkeypatch.setattr("builtins.input", lambda: "n")
    assert cli.main(["book", "off"]) == 2 and TOPIC in broker.retained     # asked, and kept on a no
    monkeypatch.setattr("builtins.input", lambda: "y")
    assert cli.main(["book", "off"]) == 0
    assert TOPIC not in broker.retained and broker.published[-1] == (TOPIC, "", True)
    assert s.book_on() is False
    published = len(broker.published)
    assert cli.main(["book", "sync"]) == 0 and "off" in capsys.readouterr().out
    assert len(broker.published) == published
    assert cli.main(["book"]) == 0 and capsys.readouterr().out.startswith("node book off")
    assert cli.main(["book", "on"]) == 0
    assert TOPIC in broker.retained and s.book_on() is True


def test_a_key_replacement_writes_the_book_under_the_new_id(tmp_path, broker):
    from mccontrol import rekey
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    a.add_device("Far", STRANGER, "", key=STRANGER)
    a.remove_device(STRANGER[:8])
    actions.book_sync(a, now=T0)
    new_seed = "44" * 32
    rekey.start(a, new_seed)
    rekey.finish(a, leave_behind=True)
    state = a.book_state()
    assert state["dirty"] and NODE in state["doc"]["nodes"] and not book.listed(state["doc"]["nodes"][STRANGER])
    assert actions.book_sync(a, now=T0 + 100)["state"] == "written"
    new_id = book.book_ids(new_seed)[0]
    doc = book.open_book(new_seed, new_id, broker.retained["mcc/book/" + new_id])[1]
    assert book.listed(doc["nodes"][NODE]) and not book.listed(doc["nodes"][STRANGER])
    assert TOPIC in broker.retained                                         # the old one is left to expire


def test_the_screens_start_a_book_sync_when_due(tmp_path, monkeypatch):
    from mccontrol import launch
    from mccontrol.ui import MeshcoreCommander
    monkeypatch.setenv("MCCONTROL_HOME", str(tmp_path / "ui"))
    make(tmp_path, "ui")
    jobs = []
    monkeypatch.setattr(MeshcoreCommander, "run", lambda client: jobs.append(client.call("GET", "/jobs")) or 0)
    assert launch.run(None, "MeshcoreCommander") == 0
    (job,) = jobs[0]["jobs"]
    assert job["verb"] == "book-sync"


def test_a_kept_list_with_what_cannot_be_used_is_cleaned_and_not_written_again_and_again(tmp_path, broker):
    a = make(tmp_path, "a")
    state = a.book_state()
    state["doc"]["nodes"] = {"1" * 64: {"added": 5, "f": {"name": ["x", "now"]}}, "2" * 64: {"added": "5"}}
    a.save_book_state(state)
    assert a.book_state()["doc"]["nodes"] == {"1" * 64: {"added": 5, "f": {}}}
    states = [actions.book_sync(a, now=T0 + 120 * i)["state"] for i in range(4)]
    assert states[0] == "written" and states[2:] == ["unchanged", "unchanged"], "at most once more, when the node is added here"


# -- whose name wins: the owner's, with a time or without, over the one the node gave itself ----------

def _put(broker, name, at, counter=T0):
    """Another tool's book on the server, with one node and its name."""
    doc = {"v": 1, "at": counter, "by": "ha", "nodes": {NODE: {"added": 1795000000, "removed": None,
                                                               "f": {"name": [name, at]}}}}
    broker.retained[TOPIC] = book.seal_book(OWNER_SEED, doc, counter)


def _served(broker):
    return book.open_book(OWNER_SEED, BOOK_ID, broker.retained[TOPIC])[1]["nodes"][NODE]["f"]["name"]


def _undate(store):
    """A name from before the book: the device has no time for it."""
    devices = store.devices()
    devices[0].pop("book_at")
    store._write_json(store.root / "devices.json", devices)


@pytest.mark.parametrize("own", ["Aaa", "Zzz"])                     # before and after the owner's in the alphabet
def test_a_name_without_a_date_wins_over_the_nodes_own(tmp_path, broker, own):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    _undate(a)
    _put(broker, own, 3)
    assert actions.book_sync(a, now=T0 + 10)["state"] == "written"
    assert a.device(NODE[:8])["name"] == "Mast" and _served(broker) == ["Mast", _store.UNDATED_NAME_AT]
    assert actions.book_sync(a, now=T0 + 100)["state"] == "unchanged"
    _put(broker, "Hill", 1790000000, T0 + 200)                      # a name given since wins
    actions.book_sync(a, now=T0 + 300)
    assert a.device(NODE[:8])["name"] == "Hill"


@pytest.mark.parametrize("own", ["Aaa", "Zzz"])
def test_a_found_nodes_own_name_yields_to_one_without_a_date_from_another_tool(tmp_path, broker, own):
    a = make(tmp_path, "a")
    actions.adopt(a, {"node": NODE, "key": NODE, "region": ""}, own, own_name=True)
    assert a.device(NODE[:8])["book_at"] == {"name": _store.OWN_NAME_AT}
    _put(broker, "Mast", 0)
    assert actions.book_sync(a, now=T0 + 10)["state"] == "written"
    assert a.device(NODE[:8])["name"] == "Mast" and _served(broker) == ["Mast", _store.UNDATED_NAME_AT]
    a.update_device(NODE[:8], name="Hill")                          # the owner's own act: now
    assert a.device(NODE[:8])["book_at"]["name"] > 1790000000


def test_a_found_nodes_own_name_yields_to_a_dated_one(tmp_path, broker):
    a = make(tmp_path, "a")
    actions.adopt(a, {"node": NODE, "key": NODE, "region": ""}, "Own", own_name=True)
    _put(broker, "Mast", 1795000000)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(NODE[:8])["name"] == "Mast" and _served(broker) == ["Mast", 1795000000]


@pytest.mark.parametrize("name", ["", None, 5])
def test_an_undated_value_that_is_no_name_is_left_as_it_is(tmp_path, broker, name):
    a = make(tmp_path, "a")
    actions.adopt(a, {"node": NODE, "key": NODE, "region": ""}, "Own", own_name=True)
    _put(broker, name, 0)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(NODE[:8])["name"] == "Own" and _served(broker) == ["Own", 1]


def test_a_name_typed_for_a_found_node_is_the_owners(tmp_path, broker):
    a = make(tmp_path, "a")
    actions.adopt(a, {"node": NODE, "key": NODE, "region": ""}, "Hill")
    _put(broker, "Mast", 1790000000)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(NODE[:8])["name"] == "Hill"


def test_a_missing_name_filled_in_by_the_node_yields_to_the_owners(tmp_path, broker, monkeypatch):
    a = make(tmp_path, "a")
    a.add_device("", NODE, "", key=NODE)
    answer = types.SimpleNamespace(ok=True, reply="> Own", code=0)
    monkeypatch.setattr(actions, "send", lambda _s, _c, device=None, **_k: (0, 0, {device["node"]: answer}, 0))
    assert actions.refresh_names(a, a.devices())[0] == 1
    d = a.device(NODE[:8])
    assert d["name"] == "Own" and d["book_at"]["name"] == 1 and d["book_at"]["ver"] > 1790000000
    _put(broker, "Mast", 0)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(NODE[:8])["name"] == "Mast"


def test_a_name_the_owner_cleared_gives_way_to_the_nodes_own(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    actions.book_sync(a, now=T0 + 10)
    cleared = a.update_device(NODE[:8], name="")["book_at"]["name"]
    assert a.update_device(NODE[:8], name="Own", _own_name=True)["book_at"] == {"name": 1, "cleared": cleared}
    actions.book_sync(a, now=T0 + 100)
    assert a.device(NODE[:8])["name"] == "Own" and _served(broker) == ["", cleared]
    named = a.update_device(NODE[:8], name="Hill")["book_at"]["name"]     # a new one is later than the clearing
    assert named > cleared
    actions.book_sync(a, now=T0 + 200)
    assert _served(broker) == ["Hill", named]


@pytest.mark.parametrize("case", webexport.mcc3_vectors()["book"]["names"], ids=lambda c: c["name"][:2])
def test_the_name_cases_every_tool_shares(tmp_path, broker, case):
    a = make(tmp_path, "a")
    if case["here"]:
        a.add_device("", NODE, "", key=NODE)
        a.update_device(NODE[:8], name=case["here"][0], _from_book={"name": case["here"][1]})
    if case["book"]:
        _put(broker, *case["book"])
    actions.book_sync(a, now=T0 + 10)
    if a.device(NODE[:8]) is None:
        a.add_device("", NODE, "", key=NODE)
    a.update_device(NODE[:8], name=case["own"], _own_name=True)
    actions.book_sync(a, now=T0 + 100)
    assert (a.device(NODE[:8])["name"], _served(broker)) == (case["shown"], case["kept"])
    assert actions.book_sync(a, now=T0 + 200)["state"] == "unchanged"


@pytest.mark.parametrize("cleared", [True, False])
@pytest.mark.parametrize("known", [True, False])
def test_the_owners_name_is_not_held_up_by_another_nodes_own(tmp_path, broker, cleared, known):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast" if cleared else "", NODE, "", key=NODE)
    if cleared:
        a.update_device(NODE[:8], name="")
    a.update_device(NODE[:8], name="Same", _own_name=True)
    if known:
        a.add_device("Hill", STRANGER, "", key=STRANGER)
        actions.book_sync(a, now=T0 + 10)
        actions.book_sync(b, now=T0 + 20)
        b.update_device(NODE[:8], name="")
        b.update_device(STRANGER[:8], name="same")
    else:
        b.add_device("same", STRANGER, "", key=STRANGER)
    actions.book_sync(b, now=T0 + 100)
    actions.book_sync(a, now=T0 + 200)
    assert a.device(STRANGER[:8])["name"] == "same" and a.device(NODE[:8])["name"] == ""
    assert not 0 < a.device(NODE[:8])["book_at"]["name"] < _store.UNDATED_NAME_AT
    actions.book_sync(a, now=T0 + 300)
    assert actions.book_sync(a, now=T0 + 400)["state"] == "unchanged"


def test_a_nodes_own_name_that_another_has_is_not_filled_in(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Same", STRANGER, "", key=STRANGER)
    a.add_device("", NODE, "", key=NODE)
    d = a.update_device(NODE[:8], name="same", ver="v1", _own_name=True)
    assert (d["name"], d["ver"]) == ("", "v1")


def test_a_nodes_own_name_does_not_move_another_nodes_aside(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Same", STRANGER, "", key=STRANGER, own_name=True)
    _put(broker, "Same", 1)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(STRANGER[:8])["name"] == "Same" and a.device(NODE[:8])["name"] == ""


def test_the_owners_name_saved_again_keeps_its_time(tmp_path, broker, monkeypatch):
    a = make(tmp_path, "a")
    at = a.add_device("Mast", NODE, "", key=NODE)["book_at"]
    monkeypatch.setattr(_store, "_epoch", lambda: T0)
    assert a.update_device(NODE[:8], name="Mast")["book_at"] == at


def test_an_owners_name_without_a_date_is_not_moved_aside(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Hill", STRANGER, "", key=STRANGER)
    _undate(a)
    _put(broker, "Hill", T0)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(STRANGER[:8])["name"] == "Hill" and a.device(NODE[:8])["name"] == ""


def test_the_nodes_own_name_typed_by_the_owner_is_the_owners(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    a.update_device(NODE[:8], name="")
    a.update_device(NODE[:8], name="Own", _own_name=True)
    assert a.update_device(NODE[:8], name="Own", _own_name=True)["book_at"]["name"] == 1     # says it again
    assert a.update_device(NODE[:8], name="Own")["book_at"]["name"] > _store.UNDATED_NAME_AT
    actions.book_sync(a, now=T0 + 10)
    assert _served(broker)[0] == "Own"


def test_two_nodes_cleared_elsewhere_both_lose_their_names(tmp_path, broker):
    a, b = make(tmp_path, "a"), make(tmp_path, "b")
    a.add_device("Mast", NODE, "", key=NODE)
    a.add_device("Hill", STRANGER, "", key=STRANGER)
    actions.book_sync(a, now=T0 + 10)
    actions.book_sync(b, now=T0 + 20)
    assert {d["name"] for d in b.devices()} == {"Mast", "Hill"}
    for d in a.devices():
        a.update_device(d["node"], name="")
    actions.book_sync(a, now=T0 + 100)
    actions.book_sync(b, now=T0 + 200)
    assert [d["name"] for d in b.devices()] == ["", ""]


@pytest.mark.parametrize("value", [None, 0, False, []])
def test_what_is_no_text_is_no_clearing(tmp_path, broker, value):
    a = make(tmp_path, "a")
    a.add_device("Mast", NODE, "", key=NODE)
    _put(broker, value, T0)
    actions.book_sync(a, now=T0 + 10)
    assert a.device(NODE[:8])["name"] == "Mast"


def test_the_form_tells_the_name_the_node_gave_and_not_the_numbered_one(tmp_path, monkeypatch):
    a = make(tmp_path, "a")
    a.add_device("Same", STRANGER, "", key=STRANGER)
    found = {"node": NODE, "key": NODE, "region": ""}
    d = actions.adopt(a, found, "Sa\x1bme\x00", own_name=True)
    assert (d["name"], d["node_name"]) == ("Same-2", "Same")
    d["own_name"] = _store.stands_in(d)
    assert apiclient.own_name_lines(d)[0] == "The node calls itself Same."
    # the name it says later is the newer one; the list keeps the name it has
    answer = types.SimpleNamespace(ok=True, reply="> Re\x00named", code=0)
    monkeypatch.setattr(actions, "send", lambda _s, _c, device=None, **_k: (0, 0, {device["node"]: answer}, 0))
    actions.refresh_names(a, [a.device(NODE[:8])])
    d = a.device(NODE[:8])
    assert d["name"] == "Same-2" and apiclient.own_name_lines({**d, "own_name": True})[0] == "The node calls itself Renamed."
    a.remove_device(NODE[:8])
    assert "node_name" not in actions.adopt(a, found, "Other", own_name=True)
    a.remove_device(NODE[:8])
    assert "node_name" not in actions.adopt(a, found, "Same")             # a name the owner typed


def test_the_nodes_own_name_never_replaces_one_that_came_while_it_was_asked(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("", NODE, "", key=NODE)
    a.update_device(NODE[:8], name="Mast")                              # typed, or taken from the list
    at = a.device(NODE[:8])["book_at"]["name"]
    d = a.update_device(NODE[:8], name="Own", ver="v1", _own_name=True)     # what a caller with an old device does
    assert (d["name"], d["book_at"]["name"], d["ver"]) == ("Mast", at, "v1")


def test_an_undated_name_in_the_kept_list_wins_over_the_nodes_own(tmp_path, broker):
    a = make(tmp_path, "a")
    a.add_device("Mast", STRANGER, "", key=STRANGER)                    # the name is taken here, so NODE has none
    a.add_device("", NODE, "", key=NODE)
    with a.book_change() as state:
        state["doc"]["nodes"][NODE] = {"added": 5, "removed": None, "f": {"name": ["Mast", 0]}}
    _put(broker, "Own", 1)
    actions.book_sync(a, now=T0 + 10)
    assert _served(broker) == ["Mast", _store.UNDATED_NAME_AT]


def test_an_edit_form_sends_only_what_was_changed():
    d = {"name": "Own", "region": "", "notes": None}
    assert apiclient.edited(d, name="Own", region="", notes="on the roof") == {"notes": "on the roof"}
    assert apiclient.edited(d, name="", region="", notes="") == {"name": ""}        # emptied is a change
    assert apiclient.edited({"name": "Own "}, name="Own") == {}                          # a space at the end is not


def test_a_name_the_node_gave_itself_becomes_the_owners_by_typing_it_in_a_form(tmp_path):
    a = make(tmp_path, "a")
    a.add_device("Own", NODE, "", key=NODE, own_name=True)
    d = {**a.device(NODE[:8]), "own_name": _store.stands_in(a.device(NODE[:8]))}
    assert (apiclient.shown_name(d), apiclient.own_name_lines(d)[0]) == ("", "The node calls itself Own.")
    assert apiclient.edited(d, name="", region="", notes="") == {}                      # left empty: still the node's own
    assert apiclient.edited(d, name=" Own ", region="", notes="") == {"name": "Own"}
    d = a.update_device(NODE[:8], **apiclient.edited(d, name="Own"))
    assert d["name"] == "Own" and d["book_at"]["name"] > _store.UNDATED_NAME_AT and not _store.stands_in(d)
    assert apiclient.shown_name({**d, "own_name": False}) == "Own" and apiclient.own_name_lines(d) == []
    assert apiclient.shown_name({"name": None}) == ""
