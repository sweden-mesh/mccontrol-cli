"""mcc3 on the broker: a sealed command to one node, its sealed result, and the alive scan.

The plane of lou-20 and later (IATA-2), keyed by the node alone and sealed to the owner
(`mcc3`). No IATA, no region, no broadcast: a command goes to `mcc/cmd/<KEY>` of one node,
its result comes back on `mcc/r/<RID>`, a reply topic named only inside the sealed command,
and the owner finds its nodes by opening the retained `mcc/alive/<KEY>` messages.

The command key signs and seals; it never touches the broker. The broker login is a
throwaway key, drawn at random once per run of the tool and kept in memory (`Store.login_seed`),
because the broker admits only so many new login keys an hour from one address; the RID is
drawn once per process. Neither comes from the command key, so the broker sees no owner
(RC-ALIVE decision 6). The broker takes `mcc/cmd` only on its TLS listener.

A run of commands (`run`) shares one connection, since the broker also counts new
connections per address.
"""

import contextlib
import re
import threading
import time

from . import book, envelope, history, mcc3, transport

_session = None
_session_lock = threading.Lock()


def session():
    """`{seed, rid}`: the reply id, drawn once per process, and a login key for a caller
    that has no store to keep one in."""
    global _session
    with _session_lock:
        if _session is None:
            _session = {"seed": envelope.generate_seed(), "rid": mcc3.new_rid()}
        return _session


def new_session():
    """Forget the session: the next command draws a new RID."""
    global _session
    with _session_lock:
        _session = None


def _login_config(config):
    """The configuration for a plane connection: a token login with the throwaway key, never
    the password-file pair (the broker gives such a login nothing under `mcc/`)."""
    return dict(config, username="", password="")


NOT_AUTHORIZED = ("{broker} refused the login (not authorized). The likely cause: too many new logins from this "
                  "address in the last hour (the server admits 60 new login keys an hour and 30 new connections "
                  "a minute from one address). Wait, up to an hour, and send again; nothing was sent.")


def _dial(config, client_factory=None, store=None):
    """A signed-in connection. The login is the key kept in `store` (without one, this
    process's own); a kept key the broker refuses is replaced once, and a new key refused
    is said with its likely cause."""
    cfg = _login_config(config)
    seed, new = (session()["seed"], True) if store is None else store.login_seed()
    while True:
        client = (client_factory or transport._client)(cfg, seed)
        try:
            transport._connect(client, cfg, seed_hex=seed)
            return client
        except transport.Refused as exc:
            if not exc.not_authorized:
                raise
            if new:
                raise transport.BrokerError(NOT_AUTHORIZED.format(broker=config["broker"])) from None
            seed, new = store.login_seed(fresh=True)


def _hang_up(client):
    client.loop_stop()
    client.disconnect()


_held = threading.local()


@contextlib.contextmanager
def run():
    """One connection for the commands sent inside (this thread's): opened by the first that
    needs one, closed at the end. A run inside a run is the same run."""
    if getattr(_held, "run", None) is not None:
        yield
        return
    _held.run = {}
    try:
        yield
    finally:
        held, _held.run = _held.run, None
        if held.get("client") is not None:
            _hang_up(held["client"])


@contextlib.contextmanager
def _connection(config, client_factory=None, store=None):
    """The run's connection when there is a run (dialled again if it dropped or the broker is
    another), else one opened and closed here."""
    held = getattr(_held, "run", None)
    if held is None:
        client = _dial(config, client_factory, store)
        try:
            yield client
        finally:
            _hang_up(client)
        return
    at = (config["broker"], config.get("port"))
    client = held.get("client")
    if client is not None and (held["at"] != at or not getattr(client, "is_connected", lambda: True)()):
        held["client"] = None
        _hang_up(client)
        client = None
    if client is None:
        client = _dial(config, client_factory, store)
        held.update(client=client, at=at)
    yield client


def send(config, seed_hex, node_key_hex, command, counter, keys=None, wait_secs=20.0, ttl_secs=None,
         progress=None, script=None, client_factory=None, now=None, store=None):
    """Seal `command` for the node with `node_key_hex`, publish it on `mcc/cmd/<KEY>` and wait
    for its sealed result on this session's RID. Returns `(topic, payload, {node: Result})`;
    a missing node is silence. The result opens only under K_cmd, which only the node and
    the owner hold, so an answer that opens is the node's own (`verified` True)."""
    if not config.get("tls"):
        raise transport.BrokerError("the mcc/ plane takes commands on the broker's TLS listener only: "
                                    "mccontrol config --tls on --port 8883")
    key = envelope.node_key(node_key_hex)
    node = key[:envelope.NODE_HEX_LEN]
    keys = keys or mcc3.owner_keys(seed_hex, key)
    s = session()
    ttl = ttl_secs or config.get("ttl_secs", envelope.DEFAULT_TTL_SECS)
    expiry = int(time.time() if now is None else now) + int(ttl)
    try:
        payload = mcc3.seal_command(seed_hex, key, counter, expiry, s["rid"], command, keys=keys)
    except mcc3.Mcc3Error as exc:
        raise envelope.EnvelopeError(str(exc)) from None
    topic = mcc3.command_topic(key)
    faked = transport._fake(topic, command, counter, [node], script)
    if faked is not None:
        transport._wait(transport.FAKE_WAIT_SECS, lambda: False, lambda: list(faked), progress)
        return topic, payload, faked
    reply = mcc3.reply_topic(s["rid"])
    answers = {}
    done = threading.Event()

    def on_message(_c, _u, msg):
        if msg.topic != reply:
            return
        try:
            r = mcc3.open_result(keys, msg.payload)
        except mcc3.Refused:
            return                      # another node's answer on this RID, or altered
        if r["counter"] != counter:
            return
        answers[node] = envelope.Result(node, counter, r["code"], r["command"] or command, r["reply"], True)
        done.set()

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(reply, qos=1)
        info = client.publish(topic, payload, qos=1)
        info.wait_for_publish(timeout=10)
        transport._wait(wait_secs, done.is_set, lambda: list(answers), progress)
    return topic, payload, dict(answers)


# -- a command that restarts the node (W-73, W-74) -------------------------------------------

# How long to watch for the node to come back. A reboot takes well under a minute; `ota update`
# reboots into update mode, downloads and reboots again (~1 min offline, more on a slow link).
RESTART_WAIT_SECS = {"reboot": 180, "clkreboot": 180, "ota update": 600}
RETAINED_WAIT_SECS = 2.0        # the retained alive comes right after the subscription, or not at all
UPTIME_SLACK_SECS = 30          # with no alive before, a new one counts when its uptime fits the wait
UPDATE_STARTS = re.compile(r"^>?\s*(Updating to |Beginning update)")


def restart_wait(command):
    """Seconds to watch for the node's boot alive after `command`, or None for one that does not restart it."""
    return RESTART_WAIT_SECS.get(" ".join((command or "").lower().split()))


def restarts(command, result):
    """Does the node restart after this answer? Not after a refusal, nor after an `ota update`
    that said anything but that it is updating (up to date, an error). Silence: perhaps."""
    if result is None:
        return True
    if not result.ok:
        return False
    if " ".join(command.lower().split()) == "ota update":
        return bool(UPDATE_STARTS.match(result.reply or ""))
    return True


def send_restart(config, seed_hex, node_key_hex, command, counter, cache, before=None, keys=None,
                 wait_secs=None, ttl_secs=None, progress=None, script=None, client_factory=None, store=None,
                 now=None, clock=time.monotonic, sleep=time.sleep):
    """`send` for a command that restarts the node, then watch its alive until it is back: on one
    connection, the node's own `mcc/alive/<KEY>` is read first (the retained one is the alive
    before), the command published, and its answer and the alive watched together. The node is
    back when an alive that opens under our key has a higher boot counter than the one before
    (`before`, the device's kept alive, when the retained one did not come); with no alive before
    at all, when its uptime fits inside the wait. The node often restarts before it answers, so
    silence is not a failure here.

    Returns `(topic, payload, {node: Result}, watch)`, watch `{state, after, waited, fields, gone}`:
    state `back` (after: seconds from the publish), `not-back` (nothing within `wait_secs`,
    default `restart_wait`), `no-restart` (a refusal, or an `ota update` that did not start), or
    `stopped` (Esc), `unwatched` (a scripted broker). `gone` says the will (an empty alive) was seen. `cache` as `open_alive`'s."""
    if not config.get("tls"):
        raise transport.BrokerError("the mcc/ plane takes commands on the broker's TLS listener only: "
                                    "mccontrol config --tls on --port 8883")
    total = float(wait_secs or restart_wait(command) or RESTART_WAIT_SECS["reboot"])
    key = envelope.node_key(node_key_hex)
    node = key[:envelope.NODE_HEX_LEN]
    keys = keys or mcc3.owner_keys(seed_hex, key)
    s = session()
    ttl = ttl_secs or config.get("ttl_secs", envelope.DEFAULT_TTL_SECS)
    expiry = int(time.time() if now is None else now) + int(ttl)
    try:
        payload = mcc3.seal_command(seed_hex, key, counter, expiry, s["rid"], command, keys=keys)
    except mcc3.Mcc3Error as exc:
        raise envelope.EnvelopeError(str(exc)) from None
    topic = mcc3.command_topic(key)
    faked = transport._fake(topic, command, counter, [node], script)
    if faked is not None:           # the interface's scripted tests: no alive to watch
        transport._wait(transport.FAKE_WAIT_SECS, lambda: False, lambda: list(faked), progress)
        return topic, payload, faked, {"state": "unwatched", "after": None, "waited": 0, "fields": None, "gone": False}
    reply = mcc3.reply_topic(s["rid"])
    alive_at = mcc3.alive_topic(key)
    answers, alives = {}, []        # alives: (state, fields) in the order they came
    lock = threading.Lock()

    def on_message(_c, _u, msg):
        if msg.topic == alive_at:
            got = open_alive(seed_hex, cache, key, msg.payload)
            with lock:
                alives.append(got)
            return
        if msg.topic != reply:
            return
        try:
            r = mcc3.open_result(keys, msg.payload)
        except mcc3.Refused:
            return
        if r["counter"] != counter:
            return
        answers[node] = envelope.Result(node, counter, r["code"], r["command"] or command, r["reply"], True)

    watch = {"state": "not-back", "after": None, "waited": 0, "fields": None, "gone": False}
    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(alive_at, qos=1)
        start = clock()
        while not alives and clock() - start < RETAINED_WAIT_SECS:
            sleep(0.1)
        with lock:
            first = alives[0] if alives else None
            del alives[:]
        base = first[1] if first and first[0] == "ours" else (before if (before or {}).get("boot") is not None else None)
        client.subscribe(reply, qos=1)
        info = client.publish(topic, payload, qos=1)
        info.wait_for_publish(timeout=10)
        start = clock()
        while True:
            elapsed = clock() - start
            with lock:
                came, alives[:] = list(alives), []
            for state, fields in came:
                if state == "empty":
                    watch["gone"] = True
                elif state == "ours" and (fields["boot"] > base["boot"] if base
                                          else fields["uptime"] <= elapsed + UPTIME_SLACK_SECS):
                    watch.update(state="back", after=int(round(elapsed)), fields=fields)
            if watch["state"] == "back":
                break
            if node in answers and not restarts(command, answers[node]):
                watch["state"] = "no-restart"
                break
            if progress and progress(min(elapsed, total), total, list(answers)):
                watch["state"] = "stopped"
                break
            if elapsed >= total:
                break
            sleep(min(transport.TICK_SECS, max(0.0, total - elapsed)))
        watch["waited"] = int(round(clock() - start))
    return topic, payload, dict(answers), watch


def update_target(reply):
    """The build an `ota update` answer names: `Updating to v1.19.0-lou-23 (c435adc): ...` gives
    `v1.19.0-lou-23 (c435adc)`; None when it names none."""
    m = re.match(r"^>?\s*Updating to (.+?): rebooting", reply or "")
    return m.group(1).strip() if m else None


def runs_build(target, ver_reply):
    """Does a `ver` answer show the build `target` names? Its short hash (the part in brackets,
    or all of it when that is a bare hash) found in the answer, or failing a hash its version."""
    target, ver = (target or "").strip(), (ver_reply or "").lower()
    if not target or not ver:
        return False
    m = re.fullmatch(r"(.*?)\s*\(([0-9a-fA-F]{6,40})\)", target)
    bare = re.fullmatch(r"[0-9a-fA-F]{6,40}", target)
    version, hashed = (m.group(1), m.group(2)) if m else ("", target) if bare else (target, "")
    if hashed:
        return any(h.startswith(hashed.lower()) or hashed.lower().startswith(h)
                   for h in re.findall(r"[0-9a-f]{6,40}", ver) if len(h) >= 6)
    return bool(version) and version.lower() in ver


# -- a forward through a relay ---------------------------------------------------------------

# A relay refuses an expiry more than 300 s ahead of its own clock; half of that leaves room
# for two clocks that disagree.
FORWARD_TTL_SECS = 150
# The relay waits 120 s for the target's answer before it says no-answer.
FORWARD_WAIT_SECS = 135.0


def forward_payload(relay_keys, relay_key_hex, counter, target_key_hex, route, body, path_len=0, path=b"",
                    ttl_secs=FORWARD_TTL_SECS, now=None, guest_key_hex=None):
    """The sealed forward for `mcc/cmd/<RELAY KEY>`, its result named to this session's RID.
    With `guest_key_hex` (our guest key, `store.guest_public_key`) the relay is a stranger's (lou-21): a guest
    forward, kind G, and `relay_keys` are `mcc3.guest_keys`."""
    expiry = int(time.time() if now is None else now) + min(int(ttl_secs), FORWARD_TTL_SECS)
    try:
        if guest_key_hex:
            return mcc3.seal_guest_forward(relay_keys, guest_key_hex, relay_key_hex, counter, expiry, session()["rid"],
                                           target_key_hex, route, body, path_len=path_len, path=path)
        return mcc3.seal_forward(relay_keys, relay_key_hex, counter, expiry, session()["rid"], target_key_hex,
                                 route, body, path_len=path_len, path=path)
    except mcc3.Mcc3Error as exc:
        raise envelope.EnvelopeError(str(exc)) from None


def forward(config, relay_key_hex, relay_keys, payload, counter, wait_secs=FORWARD_WAIT_SECS, progress=None,
            client_factory=None, store=None):
    """Publish a sealed forward (`forward_payload`) on the relay's `mcc/cmd/<KEY>` and wait for
    its result on this session's RID. Returns `(topic, result)`: what `mcc3.open_forward_result`
    gives under the relay's K_fwd for this forward counter, or None when the relay said
    nothing. A result that opens is the relay's own word; the answer inside is still sealed
    to the target's owner."""
    if not config.get("tls"):
        raise transport.BrokerError("the mcc/ plane takes commands on the broker's TLS listener only: "
                                    "mccontrol config --tls on --port 8883")
    topic = mcc3.command_topic(relay_key_hex)
    reply = mcc3.reply_topic(session()["rid"])
    got, replay = [], []
    done = threading.Event()

    def on_message(_c, _u, msg):
        if msg.topic != reply:
            return
        try:
            r = mcc3.open_forward_result(relay_keys, msg.payload)
        except mcc3.Refused:
            return                      # a command's result, another relay's, or altered
        if r["counter"] != counter:
            return
        if r["status"] == mcc3.FORWARD_REPLAY:     # MQTT can deliver it twice: the first copy's answer may still come
            replay.append(r)
            return
        got.append(r)
        done.set()

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(reply, qos=1)
        info = client.publish(topic, payload, qos=1)
        info.wait_for_publish(timeout=10)
        transport._wait(wait_secs, done.is_set, lambda: [], progress)
    return topic, next(iter(got or replay), None)


# -- alive -----------------------------------------------------------------------------------

def open_alive(seed_hex, cache, key, payload):
    """`(state, fields)` for one alive message: `("ours", fields)` when it opens under our
    command key, `("empty", None)` for the will (the node went offline), `("foreign", None)`
    when it does not open (another owner's node, or altered). `cache` maps node KEY to S hex
    and gains the S of a key not seen before (~1 ms of X25519; every later open ~10 us)."""
    if not payload:
        return "empty", None
    secret = cache.get(key)
    if secret is None:
        secret = cache[key] = mcc3.shared_secret(seed_hex, key).hex()
    try:
        return "ours", mcc3.open_alive(mcc3.derive(bytes.fromhex(secret), key), payload)
    except mcc3.Refused:
        return "foreign", None


def newer(fields, than):
    """Does an alive with `fields` replace one with `than`? A higher (boot, sequence) wins;
    anything lower is stale, a replay by the broker."""
    if not than:
        return True
    return (fields["boot"], fields["sequence"]) > (than.get("boot", -1), than.get("sequence", -1))


def open_node(seed_hex, cache, topic_key, payload):
    """One entry of the shared node store (`mcc/node/<KEY>`, lou-21), checked in the note's
    order: the owner tag with our command key (one SHA-256; nearly every entry stops here), the
    node's signature, then the seal with K_malive. `{node_key, boot, sequence, uptime, clock,
    last_counter, flags, battery_mv, version, name, report, catchers}`, or None: another owner's
    entry, a forged or altered one, or one under another key's topic never shows as a node.
    `cache` as `open_alive`'s; it gains S only for an entry that is ours."""
    try:
        entry = mcc3.open_node_entry(payload)
    except mcc3.Refused:
        return None
    if entry["node_key"] != topic_key:
        return None
    mine = envelope.public_key_hex(seed_hex)
    if not mcc3.announce_is_for(mine, entry["announce"]) or not mcc3.announce_signature_ok(entry["announce"]):
        return None
    node = entry["node_key"]
    if cache.get(node) is None:
        cache[node] = mcc3.shared_secret(seed_hex, node).hex()
    try:
        fields = mcc3.open_announce(mcc3.malive_key(bytes.fromhex(cache[node]), node), mine, entry["announce"])
    except (mcc3.Refused, mcc3.Mcc3Error):
        return None
    return dict(fields, report=entry["report"], catchers=entry["catchers"])


def retained(config, seed_hex, cache, key, wait_secs=RETAINED_WAIT_SECS, client_factory=None, store=None,
             clock=time.monotonic, sleep=time.sleep):
    """One node's retained messages, on its exact topics (W-75): `(alive, node)`, `alive` as
    `open_alive`'s `(state, fields)` or None when the broker holds none, `node` its entry in the
    shared node store opened (`open_node`) or None. Reads only: nothing is published."""
    key = envelope.node_key(key)
    alive_at, node_at = mcc3.alive_topic(key), mcc3.node_topic(key)
    got = {}

    def on_message(_c, _u, msg):
        if msg.topic in (alive_at, node_at) and msg.topic not in got:
            got[msg.topic] = msg.payload

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(alive_at, qos=1)
        client.subscribe(node_at, qos=1)
        start = clock()
        while alive_at not in got and clock() - start < wait_secs:
            sleep(0.1)
    alive = open_alive(seed_hex, cache, key, got[alive_at]) if alive_at in got else None
    node = open_node(seed_hex, cache, key, got[node_at]) if got.get(node_at) else None
    return alive, node


def scan(config, seed_hex, cache, wait_secs=10.0, progress=None, client_factory=None, store=None, nodes=None):
    """Subscribe `mcc/alive/+` and read the retained snapshot (and any live update) for
    `wait_secs`. Returns `{KEY: (state, fields, received_at)}`, the newest per node, states
    as `open_alive`. Reads only: nothing is published.

    With `nodes` (a dict), the shared node store `mcc/node/+` (lou-21) is read on the same
    connection and the dict gains `{node KEY: payload}`, unopened: the caller tries them
    (`open_node`). A command server that does not keep the store refuses that subscription;
    nothing is found there then, and nothing else changes."""
    seen = {}
    lock = threading.Lock()
    acks = []                   # (mid, codes) of each subscription the broker answered
    asked = {}

    def refused():
        """The refusals that count, once both subscriptions are sent: not the store filter's."""
        if "done" not in asked:
            return []
        return [str(c) for mid, codes in list(acks) if mid is None or mid != asked.get("nodes") for c in codes
                if (c.is_failure if hasattr(c, "is_failure") else int(c) >= 128)]

    def on_message(_c, _u, msg):
        entry = mcc3.node_entry_key(msg.topic) if nodes is not None else None
        if entry:
            with lock:
                if msg.payload:
                    nodes[entry] = msg.payload
                else:
                    nodes.pop(entry, None)      # the entry was emptied
            return
        key = mcc3.node_from_topic(msg.topic)
        if not key or not msg.topic.startswith(f"{mcc3.TOPIC_ROOT}alive/"):
            return
        state, fields = open_alive(seed_hex, cache, key, msg.payload)
        with lock:
            old = seen.get(key)
            if state == "ours" and old and old[0] == "ours" and not newer(fields, old[1]):
                return
            seen[key] = (state, fields, time.time())

    def on_subscribe(_c, _u, mid, codes, _props=None):
        acks.append((mid, list(codes)))

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.on_subscribe = on_subscribe
        client.subscribe(mcc3.ALIVE_FILTER, qos=1)
        if nodes is not None:
            sent = client.subscribe(mcc3.NODE_FILTER, qos=1)
            if isinstance(sent, tuple):
                asked["nodes"] = sent[1]
        asked["done"] = True
        transport._wait(wait_secs, lambda: bool(refused()),
                        lambda: [k for k, v in list(seen.items()) if v[0] == "ours"], progress)
    if refused():
        raise transport.BrokerError(f"{config['broker']} refused the subscription to {mcc3.ALIVE_FILTER}: "
                                    f"{', '.join(refused())}")
    return seen


# -- the owner's node book (W-42) ------------------------------------------------------------

BOOK_WAIT_SECS = 2.0            # the retained book comes right after the subscription, or not at all


def read_book(config, seed_hex, wait_secs=BOOK_WAIT_SECS, client_factory=None, store=None):
    """The retained book on the exact `mcc/book/<ID>` (never `mcc/book/+`: the ID is the book's
    secret): `(counter, doc)`, or None when there is none, it is empty, or it does not open (a
    reader refuses silently and changes nothing). A counter lower than one seen before is no reason
    to refuse: another writer's clock may be behind, and merging loses nothing. Reads only."""
    topic = book.topic(book.book_ids(seed_hex)[0])
    got = {}
    done = threading.Event()

    def on_message(_c, _u, msg):
        if msg.topic == topic:
            got["payload"] = msg.payload
            done.set()

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(topic, qos=1)
        transport._wait(wait_secs, done.is_set, lambda: [], None)
    payload = got.get("payload")
    if not payload:
        return None
    try:
        return book.open_book(seed_hex, book.book_ids(seed_hex)[0], payload)
    except mcc3.Refused:
        return None


def write_book(config, seed_hex, payload, client_factory=None, store=None):
    """Publish a sealed book (or "", which clears the server's copy) retained on `mcc/book/<ID>`;
    inside a `run`, on the connection the read used."""
    topic = book.topic(book.book_ids(seed_hex)[0])
    with _connection(config, client_factory, store) as client:
        info = client.publish(topic, payload, qos=1, retain=True)
        info.wait_for_publish(timeout=10)
    return topic


# -- the sealed history on the command server (W-65) ------------------------------------------

HISTORY_WAIT_SECS = 30.0        # a whole answer for one key is at most about 115 chunks


def fetch_history(config, keys, start, wait_secs=HISTORY_WAIT_SECS, progress=None, client_factory=None, store=None):
    """Ask the command server for what it kept of `keys` since `start` (Unix seconds): the request
    on `mcc/hist/<RID>`, the answer in chunks on `mcc/h/<RID>`, which the server sends to this
    login only. Returns `({KEY: [194-byte records, oldest first]}, state)`, unopened; `state` is
    `complete`, `cut` (the server's cap stopped it: ask again later for the rest), `partial`
    (the last chunk, or one before it, did not come within `wait_secs`) or `silent` (no chunk came). Nothing is sent to a node."""
    s = session()
    payload = history.encode_request(start, keys)
    reply = history.reply_topic(s["rid"])
    chunks = {}
    done = threading.Event()

    def complete():
        last = [n for n, c in chunks.items() if c["last"]]
        return bool(last) and all(n in chunks for n in range(min(last)))

    def on_message(_c, _u, msg):
        if msg.topic != reply:
            return
        try:
            c = history.decode_chunk(msg.payload)
        except history.HistoryError:
            return                      # not a chunk: nothing of ours
        chunks.setdefault(c["number"], c)
        if complete():
            done.set()

    with _connection(config, client_factory, store) as client:
        client.on_message = on_message
        client.subscribe(reply, qos=1)
        info = client.publish(history.request_topic(s["rid"]), payload, qos=1)
        info.wait_for_publish(timeout=10)
        transport._wait(wait_secs, done.is_set, lambda: sorted({c["key"] for c in chunks.values()}), progress)
    got = {}
    end = min((n for n, c in chunks.items() if c["last"]), default=None)
    for n in sorted(chunks):
        if end is not None and n > end:
            break
        if chunks[n]["records"]:
            got.setdefault(chunks[n]["key"], []).extend(chunks[n]["records"])
    state = "silent" if not chunks else "partial" if not complete() else ("cut" if chunks[end]["cut"] else "complete")
    return got, state


def open_record(seed_hex, cache, key, raw):
    """One history record opened as its live message would be: `(arrival, kind, state, fields)`,
    kind `alive`, `announce` or `offline`, state as `open_alive`'s (`ours`, `empty` for offline,
    `foreign` for one that does not open). An alive goes through `open_alive`; an announce
    through the owner tag, the node's signature and K_malive. `cache` as `open_alive`'s."""
    r = history.parse_record(raw)
    if r["kind"] == history.KIND_OFFLINE:
        return r["arrival"], "offline", "empty", None
    if r["kind"] == history.KIND_ALIVE:
        state, fields = open_alive(seed_hex, cache, key, r["payload"])
        return r["arrival"], "alive", state, fields
    if cache.get(key) is None:
        cache[key] = mcc3.shared_secret(seed_hex, key).hex()
    try:
        fields = mcc3.open_signed_announce(mcc3.malive_key(bytes.fromhex(cache[key]), key),
                                           envelope.public_key_hex(seed_hex), r["payload"])
    except (mcc3.Refused, mcc3.Mcc3Error):
        return r["arrival"], "announce", "foreign", None
    return r["arrival"], "announce", "ours", fields
