"""Everything mccontrol remembers, under one directory the user owns.

    ~/.config/mccontrol/
        key.seed          the private signing seed, 64 hex, mode 0600; never printed
        config.json       brokers (the shared one, and any region's own), defaults
        devices.json      the devices you manage: name, node hex, notes, last seen
        groups.json       named groups of devices (`canary`, a site): name -> node ids
        history/<node>.jsonl   every command sent to that device and what came back
        ecdh/<key id>.json     mcc3: the X25519 secret shared with each node key seen, per
                          command key, mode 0600 like the seed (it opens that node's messages)

Override the directory with MCCONTROL_HOME. Nothing here is ever sent anywhere except the
signed envelope, and the seed is never part of it.
"""

import contextlib
import datetime
import json
import os
import pathlib
import stat
import threading

from . import book, envelope, mcc3

# The configuration is the control brokers and nothing else: the ones that take the signed
# commands and carry the results back. A region is a property of each device, since one
# person may run repeaters in several; `broker` is the shared broker every region uses unless
# `brokers` names its own (RB-1): `{"VGR": "mqtt.meshcore-vgr.se"}`. Port, TLS and a password
# login are the same for every broker.
DEFAULT_CONFIG = {
    "broker": "mqtt-meshcore.louie.se",
    "brokers": {},
    # The command plane is TLS on 8883: the broker's plugin refuses commands and registration
    # on the plain listener, where a token could be copied off the wire.
    "port": 8883,
    "tls": True,
    "username": "",
    "password": "",
    "ttl_secs": envelope.DEFAULT_TTL_SECS,
    "wait_secs": 20,
    # The mesh road (OTM-2): your own companion radio, `tcp:HOST:PORT`, `serial:PORT` or
    # `ble:ADDRESS`; empty until set. The auto road takes the mesh when a node has not been
    # heard over MQTT for `mesh_after_mins` (the firmware's own auto opens after 15).
    "companion": "",
    "mesh_after_mins": 15,
    # Statistics come from a Beacon server (read-only HTTP, no credentials); one URL, since
    # one Beacon covers a country, and another region's Beacon is this one setting.
    "beacon_url": "https://beacon.meshcoresverige.se/api/v1",
    # Which optional columns the directory shows after name and node (directory.COLUMNS);
    # a narrow terminal shows what is chosen here rather than the first that fit.
    "columns": ["reg", "sent", "batt", "seen", "ver", "result"],
}

# A device's fields that travel in the book, by the book's name for them; each change is stamped
# in the device's `book_at` (Unix seconds), so the newest evidence wins a merge.
_BOOK_LOCK = threading.RLock()       # around each read, change and save of the book's state
# A name's time in the book: a real one, or one of these. A name a node gave itself never wins over one
# the owner gave; one the owner gave before there was a book has no time of its own.
# A name the owner cleared is an empty one with the time of the clearing. The node's own name may stand in
# for it on the screen: `book_at` then holds that time as `cleared`, and the book keeps the empty name.
OWN_NAME_AT = 1
UNDATED_NAME_AT = 1_000_000_000


def stands_in(device):
    """Whether a device shows the name the node gave itself, which gives way to any the owner gives."""
    return bool(device.get("name")) and 0 < int((device.get("book_at") or {}).get("name") or 0) < UNDATED_NAME_AT


BOOK_FIELDS = {"name": "name", "ver": "ver", "mesh_only": "meshOnly", "relay_choice": "relayChoice"}

# Alt+1..9 on the main screen and `mccontrol alt <n>` on the command line: a command each,
# sent without a dialog. Reads by default; a user may put anything there, and a caution
# still asks.
# A command set: a named list sent in order to a device, stopping at the first refusal or
# silence. `{arg}` in a step is filled in when the set is run. One shipped as the example.
DEFAULT_SETS = {
    "add-scope": ["region put {arg} *", "region allowf {arg}", "region save", "region"],
}
SET_STEPS = 6

# Earlier names of the default broker, newest first. All name the same server, and its
# plugin accepts a token only for a name it lists, so a configuration still holding one is
# moved to the current default on load: the next login signs for the name the broker takes.
FORMER_BROKERS = ("mqtt.meshcore-jkp.se", "mqtt.louie.se")
# A saved configuration holds every default as it was when saved, so a former default Beacon
# is moved to the current one like a former broker.
FORMER_BEACONS = ("https://beacon.meshat.se/api/v1", "https://beacon.meshcore-jkp.se/api/v1")

_login_seed = None      # the throwaway login key of this run of the tool (Store.login_seed)


def forget_login():
    """Start as a new run of the tool would: no login key yet."""
    global _login_seed
    _login_seed = None

RELAY_PATH_FAILS = 2            # direct sends in a row without an answer before a stored path is forgotten

SHORTCUT_SLOTS = 9
DEFAULT_SHORTCUTS = ["region", "ver", "get name", "get autoreply", "get radio", "get repeat"]


def _migrate_broker(stored):
    """Rename a former default broker in a stored configuration, and in its records of
    registering and testing there, to the current default, and a former default Beacon. True
    when anything changed."""
    changed = False
    if stored.get("beacon_url") in FORMER_BEACONS:
        stored["beacon_url"] = DEFAULT_CONFIG["beacon_url"]
        changed = True
    for record in (stored, stored.get("registered"), stored.get("tested")):
        if isinstance(record, dict) and record.get("broker") in FORMER_BROKERS:
            record["broker"] = DEFAULT_CONFIG["broker"]
            changed = True
    # A region pointed at a former name of the shared broker, and a registration there.
    brokers = stored.get("brokers")
    if isinstance(brokers, dict):
        for region, host in brokers.items():
            if host in FORMER_BROKERS:
                brokers[region] = DEFAULT_CONFIG["broker"]
                changed = True
    regs = stored.get("registrations")
    if isinstance(regs, dict):
        for host in [h for h in regs if h in FORMER_BROKERS]:
            at = regs.pop(host)
            regs[DEFAULT_CONFIG["broker"]] = max(at, regs.get(DEFAULT_CONFIG["broker"]) or at)
            changed = True
    # The one registration kept before RB-1 joins the per-broker record; it stays where it
    # was too, for an older mccontrol reading the same directory.
    reg = stored.get("registered")
    if isinstance(reg, dict) and reg.get("broker") and reg.get("at"):
        regs = stored.setdefault("registrations", {})
        if not isinstance(regs, dict):
            regs = stored["registrations"] = {}
        if (regs.get(reg["broker"]) or "") < reg["at"]:
            regs[reg["broker"]] = reg["at"]
            changed = True
    return changed


def valid_region(region):
    """An IATA code as the topics carry it: 2 to 8 letters or digits, upper case here."""
    region = (region or "").strip().upper()
    return region if 2 <= len(region) <= 8 and region.isalnum() and region.isascii() else None


def valid_host(host):
    """A broker's host name: letters, digits, hyphens and dots, at least one dot."""
    import re
    host = (host or "").strip().lower()
    label = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
    return host if re.fullmatch(rf"{label}(\.{label})+", host) and len(host) <= 253 else None


class StoreError(Exception):
    pass


def home(env=None):
    env = os.environ if env is None else env
    path = env.get("MCCONTROL_HOME")
    if path:
        return pathlib.Path(path)
    base = env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME", "~"), ".config")
    return pathlib.Path(os.path.expanduser(base)) / "mccontrol"


class Store:
    def __init__(self, root=None, env=None):
        self.root = pathlib.Path(root) if root else home(env)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "history").mkdir(exist_ok=True)

    # -- key ---------------------------------------------------------------------------

    @property
    def key_path(self):
        return self.root / "key.seed"

    def has_key(self):
        return self.key_path.is_file()

    def create_key(self, overwrite=False):
        """A new signing key. Refuses to replace one unless told to: every node provisioned
        with the old public key would stop listening."""
        if self.has_key() and not overwrite:
            raise StoreError(f"a key already exists at {self.key_path}; "
                             f"replacing it would silence every node provisioned with it")
        seed = envelope.generate_seed()
        self._write_private(self.key_path, seed + "\n")
        return envelope.public_key_hex(seed)

    def import_key(self, seed_hex, overwrite=False):
        if self.has_key() and not overwrite:
            raise StoreError(f"a key already exists at {self.key_path}")
        public = envelope.public_key_hex(seed_hex)      # validates before anything is written
        self._write_private(self.key_path, seed_hex.strip() + "\n")
        return public

    def seed(self):
        if not self.has_key():
            raise StoreError("no signing key yet: create one first")
        mode = stat.S_IMODE(self.key_path.stat().st_mode)
        if mode & 0o077:
            raise StoreError(f"{self.key_path} is readable by others (mode {mode:o}); "
                             f"chmod 600 it")
        return self.key_path.read_text(encoding="utf-8").strip()

    def public_key(self):
        return envelope.public_key_hex(self.seed())

    @staticmethod
    def _write_private(path, text):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(path, 0o600)

    # -- the login key ------------------------------------------------------------------

    def login_seed(self, now=None, fresh=False):
        """`(seed, new)`: the throwaway key the tool signs in to the command server with. One
        per run of the tool, kept in memory only, so the commands of one run are one login key
        to the server and not one each. `new` says it was drawn now: the first time in this
        run, or with `fresh` (the server refused the kept one). It signs the login and
        nothing else, and is drawn at random: nothing in it comes from the command key."""
        global _login_seed
        if _login_seed is not None and not fresh:
            return _login_seed, False
        _login_seed = envelope.generate_seed()
        return _login_seed, True

    # -- config ------------------------------------------------------------------------

    def config(self):
        data = dict(DEFAULT_CONFIG)
        stored = self._read_json(self.root / "config.json", {})
        if _migrate_broker(stored):
            self._write_json(self.root / "config.json", stored)
        data.update(stored)
        return data

    def save_config(self, **changes):
        data = self.config()
        data.update({k: v for k, v in changes.items() if v is not None})
        self._write_json(self.root / "config.json", data)
        return data

    def sets(self):
        """Named command sets, the shipped example included until it is removed or renamed."""
        sets = dict(DEFAULT_SETS)
        sets.update(self.config().get("sets", {}))
        return {n: [str(s).strip() for s in steps if str(s).strip()] for n, steps in sets.items() if steps}

    def save_set(self, name, steps):
        name = (name or "").strip().lower()
        if not name or " " in name:
            raise StoreError("a set's name is one word")
        sets = dict(self.config().get("sets", {}))
        sets.setdefault(name, [])
        sets.update({n: s for n, s in DEFAULT_SETS.items() if n not in sets})
        sets[name] = [s.strip() for s in steps if s and s.strip()]
        if not sets[name]:
            raise StoreError("a set needs at least one command")
        self.save_config(sets=sets)
        return sets[name]

    def remove_set(self, name):
        sets = dict(self.config().get("sets", {}))
        sets.update({n: s for n, s in DEFAULT_SETS.items() if n not in sets})
        if name not in sets:
            raise StoreError(f"no set named {name}")
        sets[name] = []                   # an empty list is a removed set, the shipped one included
        self.save_config(sets=sets)

    # -- brokers, per region (RB-1) -----------------------------------------------------

    def broker_for(self, region, config=None):
        """The broker a region's devices use: its own when `brokers` names one, else the
        shared broker (`broker`)."""
        config = config or self.config()
        own = (config.get("brokers") or {}).get((region or "").strip().upper())
        return own or config["broker"]

    def config_for(self, region, config=None):
        """The configuration to reach `region` with: its broker as `broker`, so the login
        token is signed for that broker's name, and the region itself."""
        config = config or self.config()
        return dict(config, broker=self.broker_for(region, config), region=(region or "").strip().upper())

    def brokers(self):
        """Every broker in use, each once: the shared one first, then each region's own."""
        config = self.config()
        return list(dict.fromkeys([config["broker"]] + list((config.get("brokers") or {}).values())))

    def set_region_broker(self, region, host):
        """Point `region` at its own broker, or with an empty host (or the shared broker's
        name) back at the shared one. A device keeps its region either way: moving a region
        between brokers loses no device, only the registration with the new broker is new."""
        code = valid_region(region)
        if not code:
            raise StoreError("a region is its IATA code: 2 to 8 letters or digits, e.g. VGR")
        brokers = dict(self.config().get("brokers") or {})
        host = (host or "").strip()
        if host and not valid_host(host):
            raise StoreError(f"{host!r} is not a host name, e.g. mqtt.meshcore-vgr.se")
        host = valid_host(host) if host else ""
        if not host or host == self.config()["broker"]:
            brokers.pop(code, None)
        else:
            brokers[code] = host
        return self.save_config(brokers=brokers)["brokers"]

    def registration(self, broker=None):
        """`{broker, at}` when this key is registered with `broker` (the shared broker when
        not given), else None."""
        config = self.config()
        broker = broker or config["broker"]
        at = (config.get("registrations") or {}).get(broker)
        return {"broker": broker, "at": at} if at else None

    def registrations(self):
        """`{broker: at or None}` for every broker in use: what the key screens show."""
        regs = self.config().get("registrations") or {}
        return {b: regs.get(b) for b in self.brokers()}

    def remember_registration(self, broker):
        config = self.config()
        regs = dict(config.get("registrations") or {})
        regs[broker] = _now()
        changes = {"registrations": regs}
        if broker == config["broker"]:
            changes["registered"] = {"broker": broker, "at": regs[broker]}   # read by mccontrol before RB-1
        self.save_config(**changes)

    def tested(self):
        """`{broker, port, ok, at}` of the last connection test, else None."""
        return self.config().get("tested") or None

    def remember_test(self, broker, port, ok):
        self.save_config(tested={"broker": broker, "port": port, "ok": bool(ok), "at": _now()})

    def shortcuts(self):
        """Nine slots, Alt+1 first; an empty string is an unused slot."""
        slots = list(self.config().get("shortcuts", DEFAULT_SHORTCUTS))
        slots = [str(s).strip() for s in slots[:SHORTCUT_SLOTS]]
        return slots + [""] * (SHORTCUT_SLOTS - len(slots))

    # -- devices -----------------------------------------------------------------------

    def devices(self):
        """Your devices, in the order you added them."""
        return self._read_json(self.root / "devices.json", [])

    def regions(self):
        """The regions your devices are in, each once, in first-seen order."""
        return list(dict.fromkeys(d.get("region", "") for d in self.devices() if d.get("region")))

    def device(self, ref):
        """By name, by node hex, or by a unique prefix of either; None if nothing matches."""
        ref = (ref or "").strip()
        if not ref:
            return None
        # A whole public key names the node by its first eight characters, like the topics.
        key = ref.upper()[:envelope.NODE_HEX_LEN] if len(ref) >= envelope.NODE_HEX_LEN and all(
            c in "0123456789abcdefABCDEF" for c in ref) else None
        exact = [d for d in self.devices() if d["name"] and d["name"].lower() == ref.lower()
                 or d["node"].upper() == ref.upper() or (key and d["node"].upper() == key)]
        if len(exact) == 1:
            return exact[0]
        prefix = [d for d in self.devices() if (d["name"] and d["name"].lower().startswith(ref.lower()))
                  or d["node"].upper().startswith(ref.upper())]
        return prefix[0] if len(prefix) == 1 else None

    def add_device(self, name, node, region, notes="", key=None, _from_book=None, own_name=False):
        try:
            key = envelope.node_key(key) if key else envelope.node_key(node)   # a whole key given as the node is kept
            node = envelope.node_id(node)
        except envelope.NodeIdError as exc:
            raise StoreError(str(exc)) from None
        name = name.strip()          # empty is allowed: the id stands in until you name it
        if (region or "").strip() in ("", "-") and key:
            region = ""              # mcc3 (lou-20 and later) is keyed by the node alone: no IATA
        else:
            region = valid_region(region)
            if not region:
                raise StoreError("a device needs its region (the IATA code its observers use, e.g. JKG), "
                                 "or its whole public key for lou-20 and later, which need none")
        devices = self.devices()
        if name and any(d["name"].lower() == name.lower() for d in devices):
            raise StoreError(f"a device named {name!r} already exists")
        if any(d["node"] == node for d in devices):
            raise StoreError("that node is already in the list")
        entry = {"name": name, "node": node, "region": region, "notes": notes.strip(), "added": _now(),
                 "last_sent": None, "last_result": None, "key": key}
        if name:
            entry["book_at"] = {"name": _from_book["name"] if "name" in (_from_book or {})
                                else OWN_NAME_AT if own_name
                                else self._book_stamp(key, "name")}
        devices.append(entry)
        if self.has_key() and node in self.hidden():
            self.unhide(node)           # added again by hand: discover may keep it current
        if self.has_key() and key and _from_book is None:
            self.book_entry(key, added=_epoch())        # an owner's add: listed again even after a removal
        self._write_json(self.root / "devices.json", devices)
        return entry

    def update_device(self, node, _from_book=None, _own_name=False, **changes):
        """Change a device's fields. A field the book carries is stamped now in `book_at` when its
        value changes; a merge from the book passes the book's stamps as `_from_book`.
        `_own_name`: a new name is the one the node gave itself. It only fills an empty one, when no other
        device has it, looked at
        here and not by the caller, whose device may be from before an answer or a merge."""
        devices = self.devices()
        for entry in devices:
            if entry["node"] == node:
                if _own_name and (entry.get("name") or any(
                        d["name"].lower() == str(changes.get("name") or "").lower() for d in devices if d is not entry)):
                    changes.pop("name", None)
                for kind in ("heard", "alive"):          # what the node calls itself, from a message not read before
                    new, old = changes.get(kind) or {}, entry.get(kind) or {}
                    if new.get("name") and any(new.get(k) != old.get(k) for k in ("boot", "sequence")):
                        # an announce has room for 16 bytes: a name that long may be cut off, before a letter of up to four
                        cut = kind == "heard" and len(new["name"].encode()) > 12
                        changes["node_name"] = new["name"] + "…" * cut
                changed = [f for f in BOOK_FIELDS if f in changes and changes[f] != entry.get(f)]
                if changes.get("name") and "name" not in changed and stands_in(entry) and _from_book is None:
                    changed.append("name")              # the owner gives it the name it gave itself: now the owner's
                if changed or _from_book is not None:
                    at = dict(entry.get("book_at") or {})
                    if _own_name and "name" in changed and int(at.get("name") or 0) >= UNDATED_NAME_AT:
                        at["cleared"] = at.pop("name")
                    if _from_book is None:
                        at.update({f: int(at.get(f) or 0) + OWN_NAME_AT if f == "name" and _own_name
                                   else self._book_stamp(entry.get("key"), f, at.get(f)) for f in changed})
                    at.update(_from_book or {})
                    changes["book_at"] = at
                if (changed or {"relay_paths", "relay_hears"} & set(changes)) and _from_book is None \
                        and entry.get("key") and self.has_key():
                    self.book_dirty()
                entry.update(changes)
                self._write_json(self.root / "devices.json", devices)
                return entry
        raise StoreError("no such device")

    def remove_device(self, node, _from_book=False):
        gone = next((d for d in self.devices() if d["node"] == node), None)
        if gone is not None and gone.get("key") and self.has_key():
            if not _from_book:          # the owner's removal: it stays out, heard again or not, until added back
                self.book_entry(gone["key"], removed=_epoch())
        elif gone is not None and gone.get("heard"):
            self.hide(node)             # found in the shared node store: it would come back on the next discover
        devices = [d for d in self.devices() if d["node"] != node]
        self._write_json(self.root / "devices.json", devices)
        groups = self._read_json(self.root / "groups.json", {})
        if any(node in members for members in groups.values()):      # a forgotten device leaves its groups
            self._write_json(self.root / "groups.json", {n: [m for m in ms if m != node] for n, ms in groups.items()})

    def next_counter(self, node, now=None):
        """The mcc3 counter for the node's next command, stored before it is sent:
        `max(now, highest known + 1)`, the highest from what was sent and from its alive."""
        import time
        d = next((e for e in self.devices() if e["node"] == node), None)
        if d is None:
            raise StoreError("no such device")
        known = max(int(d.get("counter") or 0), int((d.get("alive") or {}).get("last_counter") or 0))
        counter = max(int(time.time() if now is None else now), known + 1)
        self.update_device(node, counter=counter)
        return counter

    def next_forward_counter(self, relay_node, now=None):
        """The counter for the next forward through a relay, stored before it is sent:
        `max(now, last + 1)`. Its own count per relay, apart from the relay's command counter."""
        import time
        d = next((e for e in self.devices() if e["node"] == relay_node), None)
        if d is None:
            raise StoreError("no such device")
        counter = max(int(time.time() if now is None else now), int(d.get("forward_counter") or 0) + 1)
        self.update_device(relay_node, forward_counter=counter)
        return counter

    def remember_relay_path(self, node, relay_node, path_len, path, proven=True):
        """The path from a relay to the node, as an answer taught the relay: the default for
        the next direct forward to this node through that relay. `proven` says the answer
        came to a direct send, so the path worked. One a flood's answer taught is not proven:
        it is stored when there is none, and beside a stored one that differs (`next`), which
        stays the default until the new one has answered a direct send."""
        d = next((e for e in self.devices() if e["node"] == node), None)
        if d is None:
            raise StoreError("no such device")
        paths = dict(d.get("relay_paths") or {})
        new = {"len": path_len, "path": bytes(path).hex().upper(), "at": _now()}
        old = paths.get(relay_node)
        same = old is not None and (old["len"], old["path"]) == (new["len"], new["path"])
        if proven or old is None:
            paths[relay_node] = new
        elif not same:
            paths[relay_node] = dict(old, next=new)
        return self.update_device(node, relay_paths=paths)

    def relay_path_failed(self, node, relay_node, path_len, path):
        """A direct send along `path` through the relay got no answer. When that is the stored
        path, its count of such sends in a row goes up, and at `RELAY_PATH_FAILS` it is
        forgotten: the path a flood taught since takes its place, else there is none.
        Returns `(forgotten, next)`: the entry dropped and the one in its place, each or None."""
        d = next((e for e in self.devices() if e["node"] == node), None)
        paths = dict((d or {}).get("relay_paths") or {})
        old = paths.get(relay_node)
        if old is None or (old["len"], old["path"]) != (path_len, bytes(path).hex().upper()):
            return None, None
        fails = int(old.get("fails") or 0) + 1
        if fails < RELAY_PATH_FAILS:
            paths[relay_node] = dict(old, fails=fails)
            self.update_device(node, relay_paths=paths)
            return None, None
        after = old.get("next")
        gone = {}
        if after:
            paths[relay_node] = after
        else:
            del paths[relay_node]
            gone = {"relay_paths_gone": dict(d.get("relay_paths_gone") or {}, **{relay_node: _epoch()})}
        self.update_device(node, relay_paths=paths, **gone)
        return old, after

    def next_guest_counter(self, relay_key_hex, now=None):
        """The counter for the next guest forward through a stranger's relay (lou-21), stored
        before it is sent: `max(now, last + 1)`, kept per relay key for this command key."""
        import time
        kept = self._keyed("guest-counters")
        key = envelope.node_key(relay_key_hex)
        counter = max(int(time.time() if now is None else now), int(kept.get(key) or 0) + 1)
        kept[key] = counter
        self._save_keyed("guest-counters", kept)
        return counter

    # -- the shared node store (lou-21) ------------------------------------------------
    # Per command key: the stamp (boot, sequence, report) of every entry tried, so a later
    # discover opens only what is new or changed, and the nodes forgotten after the store found
    # them, so it does not add them again.

    def _keyed_path(self, name):
        return self.root / name / f"{self.public_key()[:16]}.json"

    def _keyed(self, name):
        return dict(self._read_json(self._keyed_path(name), {}))

    def _save_keyed(self, name, data):
        path = self._keyed_path(name)
        path.parent.mkdir(exist_ok=True)
        self._write_json(path, data)

    def tried(self):
        """`{node KEY: "boot.sequence.report"}`, a `!` at the end for one that opened under this key."""
        return self._keyed("node-store")

    def save_tried(self, tried):
        self._save_keyed("node-store", tried)

    def hidden(self):
        """The nodes (8 hex) the owner removed: kept out of discover. The removals in the book, and
        any of the old list whose whole key is not known (`book_state` moves the rest)."""
        doc = self.book_state()["doc"]
        gone = {k[:envelope.NODE_HEX_LEN] for k, e in doc["nodes"].items() if not book.listed(e)}
        return gone | set(self._keyed("hidden").get("nodes") or [])

    def hide(self, node):
        nodes = set(self._keyed("hidden").get("nodes") or []) | {node.upper()}
        self._save_keyed("hidden", {"nodes": sorted(nodes)})

    def unhide(self, node):
        nodes = set(self._keyed("hidden").get("nodes") or []) - {node.upper()}
        self._save_keyed("hidden", {"nodes": sorted(nodes)})

    # -- the owner's node book (W-42) ---------------------------------------------------
    # Per command key, book/<key16>.json: whether the book is on (by default) and its notice was
    # said, the book as last merged (`doc`, whose `added` and `removed` are the owner's own and up
    # to date between syncs), the highest counter seen or written, when it was last read and
    # written, and whether a change waits to be written.

    def book_state(self):
        with _BOOK_LOCK:                # it may move the old list in, a change of its own
            state = self._keyed("book")
            state["doc"] = book.clean(state["doc"]) if "doc" in state else book.empty()
            for k, v in (("on", True), ("notice_shown", False), ("last_counter", 0), ("last_sync", 0),
                         ("last_write", 0), ("dirty", False), ("changes", 0)):
                state.setdefault(k, v)
            old = self._keyed_path("hidden")
            legacy = set(self._keyed("hidden").get("nodes") or [])
            if legacy:                      # the removals kept before the book: each whole key from the store's tries
                at = int(old.stat().st_mtime)
                keys = {k[:envelope.NODE_HEX_LEN]: k for k in self.tried()}
                moved = {n for n in legacy if n in keys}
                for n in sorted(moved):
                    e = state["doc"]["nodes"].setdefault(keys[n], {"added": None, "removed": None, "f": {}})
                    e["removed"] = max(e.get("removed") or 0, at)
                if moved:
                    state["dirty"] = True
                    self._save_keyed("book", state)
                    self._save_keyed("hidden", {"nodes": sorted(legacy - moved)})
            return state

    def save_book_state(self, state):
        self._save_keyed("book", state)

    @contextlib.contextmanager
    def book_change(self):
        """The book's state to change, saved at the end. One thread at a time: a removal in one screen
        while another saves what it synced would be lost."""
        with _BOOK_LOCK:
            state = self.book_state()
            yield state
            self.save_book_state(state)

    def book_entry(self, key, added=None, removed=None):
        """The owner added (`added`) or removed (`removed`) the node with this whole key, at that time."""
        with self.book_change() as state:
            e = state["doc"]["nodes"].setdefault(key.upper(), {"added": None, "removed": None, "f": {}})
            # the owner's latest act wins, even within the second of the one before it
            if added is not None:
                e["added"] = max(e.get("added") or 0, added, (e.get("removed") or 0) + 1)
            if removed is not None:
                e["removed"] = max(e.get("removed") or 0, removed, (e.get("added") or 0) + 1)
            state["dirty"] = True
            state["changes"] += 1

    def book_on(self, on=None):
        """Whether the book is on for the key in use; with `on`, switch it."""
        state = self.book_state()
        if on is not None and state["on"] != on:
            with self.book_change() as state:
                state["on"] = on
        return state["on"]

    def book_dirty(self):
        """A change waits to be written. `changes` counts them, so that a sync can tell a change made
        while it was publishing from the ones it took with it."""
        with self.book_change() as state:
            state["dirty"] = True
            state["changes"] += 1

    def _book_stamp(self, key, field, mine=0):
        """The time for a new value of a book field: later than the one it replaces, here or in the
        kept book, also when that was stamped by a clock that was ahead. The larger time wins a
        merge, so the change would be undone."""
        kept = None
        if key and self.has_key():
            kept = (self.book_state()["doc"]["nodes"].get(key.upper(), {}).get("f") or {}).get(BOOK_FIELDS[field])
        return max(_epoch(), int(mine or 0) + 1, int(kept[1]) + 1 if book._stamped(kept) else 0)

    # -- mcc3: the shared secret with each node (IATA-2) --------------------------------

    def _ecdh_path(self):
        return self.root / "ecdh" / f"{self.public_key()[:16]}.json"

    def ecdh_cache(self):
        """`{node KEY: S hex}` for the current command key: every node key an alive scan has
        seen, ours or not (a node rekeyed to us later opens with the same S)."""
        return dict(self._read_json(self._ecdh_path(), {}))

    def save_ecdh_cache(self, cache):
        path = self._ecdh_path()
        path.parent.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path.parent, 0o700)
        self._write_private(path, json.dumps(cache, indent=0, sort_keys=True) + "\n")

    def owner_keys(self, key_hex, cache=None):
        """K_cmd, K_mesh, K_alive and K_fwd for the node with `key_hex`, from the cached S when there
        is one; a new S is computed and stored."""
        key = envelope.node_key(key_hex or "")
        own = cache if cache is not None else self.ecdh_cache()
        secret = own.get(key)
        if secret is None:
            secret = mcc3.shared_secret(self.seed(), key).hex()
            own[key] = secret
            if cache is None:
                self.save_ecdh_cache(own)
        return mcc3.derive(bytes.fromhex(secret), key)

    def guest_public_key(self):
        """The guest key a guest forward carries in clear (lou-21): derived from the command key,
        never stored, and not the command key, so a stranger's relay does not learn whose it is."""
        return envelope.public_key_hex(mcc3.guest_seed(self.seed()))

    def guest_keys(self, relay_key_hex):
        """K_gfwd for a guest forward through a stranger's relay (lou-21), from the guest key's S
        with the relay (one X25519; not cached, the S cache holds the command key's)."""
        key = envelope.node_key(relay_key_hex or "")
        return mcc3.guest_keys(mcc3.shared_secret(mcc3.guest_seed(self.seed()), key), key)

    # -- groups (RM-4) -----------------------------------------------------------------
    # A group is a name and the node ids of its members, kept here and nowhere else: a send
    # to a group is one signed per-node command to each member, never a broadcast.

    def groups(self):
        """`{name: [node, ...]}`, sorted by name, each member a device still known."""
        known = {d["node"] for d in self.devices()}
        groups = self._read_json(self.root / "groups.json", {})
        return {n: [m for m in groups[n] if m in known] for n in sorted(groups)}

    def group(self, name):
        """The members of `name`, None when there is no such group."""
        return self.groups().get((name or "").strip().lower())

    def create_group(self, name, nodes=()):
        name = (name or "").strip().lower()
        if not name or not all(c.isalnum() or c in "-_." for c in name):
            raise StoreError("a group's name is one word: letters, digits, - _ .")
        groups = self._read_json(self.root / "groups.json", {})
        if name in groups:
            raise StoreError(f"a group named {name!r} already exists")
        groups[name] = list(dict.fromkeys(nodes))
        self._write_json(self.root / "groups.json", groups)
        return groups[name]

    def delete_group(self, name):
        groups = self._read_json(self.root / "groups.json", {})
        if groups.pop((name or "").strip().lower(), None) is None:
            raise StoreError(f"no group named {name}")
        self._write_json(self.root / "groups.json", groups)

    def change_group(self, name, add=(), remove=()):
        """Add `add` and take out `remove` (node ids); the members after."""
        name = (name or "").strip().lower()
        groups = self._read_json(self.root / "groups.json", {})
        if name not in groups:
            raise StoreError(f"no group named {name}")
        members = [m for m in dict.fromkeys(list(groups[name]) + list(add)) if m not in set(remove)]
        groups[name] = members
        self._write_json(self.root / "groups.json", groups)
        return self.group(name)

    # -- history -----------------------------------------------------------------------

    def remember_read(self, node, command, reply, verified=None):
        """Keep what a node answered to a read, keyed by the command text, with the time and
        whether the node signed it (True; None for an unsigned r1 from older firmware). A
        refusal, a bad signature or silence is never stored and clears nothing: the last good
        answer stays, with its age showing how old it is."""
        key = " ".join(command.split())
        devices = self.devices()
        for entry in devices:
            if entry["node"] == node:
                reads = dict(entry.get("reads") or {})
                seq = 1 + max((v.get("seq", 0) for v in reads.values()), default=0)
                reads[key] = {"reply": reply, "at": _now(), "seq": seq,     # seq orders same-second reads
                              "verified": verified}
                entry["reads"] = reads
                self._write_json(self.root / "devices.json", devices)
                return reads[key]
        raise StoreError("no such device")

    def reads(self, node):
        """`[(command, reply, at), ...]` newest first, for the reads pane."""
        d = self.device(node) if not isinstance(node, dict) else node
        reads = (d or {}).get("reads") or {}
        return [(k, v["reply"], v["at"]) for k, v in
                sorted(reads.items(), key=lambda kv: (kv[1]["at"], kv[1].get("seq", 0)), reverse=True)]

    def record(self, node, command, topic, result, note="", road="mqtt", relay=None):
        """One line per command sent: what, where, by which road (`mqtt`, `mesh` or `relay`),
        and what came back (or nothing). `relay` is what a relay said of its forward:
        `{node, name, route, status, sent, snr}`."""
        line = {"at": _now(), "command": command, "topic": topic, "road": road,
                "code": None if result is None else result.code,
                "code_name": None if result is None else result.code_name,
                "reply": None if result is None else result.reply,
                "verified": None if result is None else result.verified, "note": note}
        if relay:
            line["relay"] = relay
        path = self.root / "history" / f"{node or 'all'}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
        if node:
            changes = {"last_sent": line["at"], "last_result": (None if result is None else result.code_name)}
            if result is not None:
                changes["last_heard"] = line["at"]      # any answer, a refusal too, proves it is there
                changes[f"last_heard_{road}"] = line["at"]      # the auto road asks which way it came
            self.update_device(node, **changes)
        return line

    def history(self, node, limit=200):
        path = self.root / "history" / f"{node or 'all'}.jsonl"
        if not path.is_file():
            return []
        lines = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            line.setdefault("verified", None)       # a line from before signatures were kept: unknown
            line.setdefault("road", "mqtt")         # before the mesh road, every line went over MQTT
            lines.append(line)
        return lines[-limit:] if limit else lines          # None: every line

    # -- files -------------------------------------------------------------------------

    @staticmethod
    def _read_json(path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    @staticmethod
    def _write_json(path, data):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def _now():
    return datetime.datetime.now().replace(microsecond=0).isoformat(sep=" ")


def _epoch():
    import time
    return int(time.time())


def epoch_of(text):
    """Unix seconds of a time as the store writes it (`_now`), 0 when there is none."""
    try:
        return int(datetime.datetime.fromisoformat(text).timestamp()) if text else 0
    except (TypeError, ValueError):
        return 0


def iso_of(secs):
    return datetime.datetime.fromtimestamp(secs).replace(microsecond=0).isoformat(sep=" ")
