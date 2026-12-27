"""What the screens and the command line both do, so they cannot disagree."""

import datetime
import os
import random
import re
import time

from . import beacon, book, commands, denylist, envelope, firmware, history, mcc3, mesh, nodestats, plane, silence, store as _store, transport
from .store import _now as _store_now

# Commands that take something away from a repeater. Each is sent only after the person has
# been told what it does; the node itself does not second-guess a signed command.
CAUTIONS = (
    ("region denyf *", "stops this repeater forwarding every message that carries no scope. "
                       "It may be the only link between two places that rely on that."),
    ("region denyf", "stops this repeater forwarding that scope."),
    ("region remove", "deletes that region from the repeater. Messages scoped to it are dropped."),
    ("set autoreply off", "stops this repeater answering test requests."),
    # `set repeat off`, `erase` and `set cmd*` used to be here; the firmware's deny list of
    # 2026-10-08 refuses them outright (`denylist.py`), so there is nothing to ask.
    # Admitted since that list; each can take the node out of reach for a while or move
    # where it listens, so the person is told first.
    ("reboot", "restarts the node. It is off the air and off the control plane until it is back."),
    ("clkreboot", "restarts the node. It is off the air and off the control plane until it is back."),
    ("ota update", "downloads the newest signed firmware and restarts the node on it. It is off the air "
                   "for about a minute; if the new image never works, the node goes back to the old one."),
    ("set mqtt.iata", "moves the node to another region's topics: this tool must change its region to match."),
    ("set mqtt1*", "changes slot 1's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set mqtt2*", "changes slot 2's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set mqtt3*", "changes slot 3's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set mqtt4*", "changes slot 4's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set mqtt5*", "changes slot 5's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set mqtt6*", "changes slot 6's broker or credentials; if the control plane rides this slot, it may go silent."),
    ("set name", "renames the node as the whole mesh sees it in every advert."),
    ("advert", "floods the node's advert: every repeater in range sends it on. The node takes one "
               "remote advert per 30 minutes (lou-21) and refuses the next as rate-limited."),
    # The mesh road's repair allowance (OTM-1): admitted over the mesh only.
    ("set wifi.ssid", "moves the node to another Wi-Fi network; a wrong one keeps it off MQTT "
                      "until the mesh road sets it again."),
    ("set wifi.pwd", "changes the Wi-Fi password the node uses; a wrong one keeps it off MQTT "
                     "until the mesh road sets it again."),
    ("set cmd on", "points the node's command slot at a broker; a wrong one keeps it off the "
                        "control plane until the mesh road sets it again."),
)


def caution(command):
    """A sentence saying what a command takes away, or None for a harmless one."""
    text = " ".join(command.lower().split())
    for prefix, why in CAUTIONS:
        if prefix.endswith("*") and not prefix.endswith(" *"):   # `set mqtt1*`: any setting of the slot
            if text.startswith(prefix[:-1]):
                return why
        elif text == prefix or text.startswith(prefix + " "):   # `region denyf *` is a literal star
            return why
    return None


def private_mismatch(store, device, command):
    """For `trigger private <key>`: a sentence when the asking node and the target speak
    different private-test sub-types -- 0xF0 from lou-14, 0x04 before it, no overlap -- so
    the request would go out and no answer could come back. None when they agree, or when
    either side's version is not known."""
    words = command.split()
    if device is None or len(words) < 3 or [w.lower() for w in words[:2]] != ["trigger", "private"]:
        return None
    key = words[2].upper()
    target = next((d for d in store.devices() if (d.get("key") or "").upper() == key), None)
    if target is None or not device.get("ver") or not target.get("ver"):
        return None
    ours, theirs = firmware.private_subtype(device["ver"]), firmware.private_subtype(target["ver"])
    if ours == theirs:
        return None
    return (f"{device['name'] or device['node']} sends the private test as 0x{ours:02X} and "
            f"{target['name'] or target['node']} answers only 0x{theirs:02X}: no answer will come "
            f"(0xF0 from lou-14, 0x04 before; flash the older one)")


def outcome_line(result, version=None):
    """One line describing a result, as the screens and the log show it. A not-allowed
    from a node whose firmware the table says admits the command is a finding -- the
    table or the version is wrong -- and is said as such rather than hidden."""
    if result is None:
        return "no answer"
    if result.verified is False:
        return "BAD SIGNATURE: the line on this node's result topic was not signed by its key -- forged or altered; reply ignored"
    tag = " [signed]" if result.verified else ""        # an r1 (older firmware) carries no mark
    if result.ok:
        return (result.reply or "OK") + tag
    line = f"refused: {result.code_name}" + tag
    if result.code == 14 and version and firmware.admits(version, result.command):
        line += f" [the table says {firmware.entry_for(version)[0]} admits this: the table or the version is wrong]"
    return line + (f" -- {result.help}" if result.help else "")


ROADS = ("mqtt", "mesh", "auto")


def _when(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp() if text else None
    except (TypeError, ValueError):
        return None


def mqtt_heard_at(store, device, now=None):
    """When the node was last heard over MQTT, as unix seconds, or None: its status on Beacon
    (asked now, a read that costs no airtime), else its last answer over MQTT, else the
    fleet's last-seen."""
    try:
        return beacon.stats(store, device, now=now)["sampled_at"]
    except beacon.BeaconError:
        pass
    seen = [_when(device.get("last_heard_mqtt")), _when((device.get("fleet") or {}).get("seen"))]
    if not device.get("last_heard_mesh") and not device.get("last_heard_relay"):
        seen.append(_when(device.get("last_heard")))      # from before roads were recorded: MQTT
    seen = [s for s in seen if s is not None]
    return max(seen) if seen else None


def road(store, device, command, via="mqtt", now=None):
    """`(road, why)`: which road a command to `device` (None: a broadcast) takes. `via` is
    the person's choice; `auto` is the mesh for a mesh-only node, for a command only the mesh
    admits, and for a node not heard over MQTT for `mesh_after_mins`; otherwise MQTT (and the
    mesh after all if the broker cannot be reached: `send` does that)."""
    via = (via or "mqtt").lower()
    if via not in ROADS:
        raise envelope.EnvelopeError(f"the road is one of {', '.join(ROADS)}")
    if device is None:
        if via == "mesh":
            raise envelope.EnvelopeError("the mesh road goes to one node at a time; a broadcast goes over MQTT")
        return "mqtt", ""
    if firmware.device_mesh_only(device):
        if via == "mqtt":
            raise envelope.EnvelopeError(f"{device.get('name') or device['node']} is mesh only (no Wi-Fi, "
                                         f"no MQTT); send it --via mesh")
        return "mesh", "mesh only"
    if via != "auto":
        return via, ""
    text = " ".join((command or "").split())
    # a clock step goes over MQTT only from lou-21; on an older or unknown node the mesh takes it
    older_step = denylist.clock_step(text) and not firmware.admits(device.get("ver"), text)
    if (denylist.refusal(text) or older_step) and denylist.mesh_refusal(text) is None:
        return "mesh", "only the mesh road admits it"
    mins = int(store.config().get("mesh_after_mins", 15))
    now = time.time() if now is None else now
    heard = mqtt_heard_at(store, device, now=now)
    if heard is not None and now - heard >= mins * 60:
        return "mesh", f"not heard over MQTT for {int((now - heard) // 60)} min"
    return "mqtt", ""


SCHEMES = ("mcc3", "old")


def scheme(device):
    """Which plane a node speaks (IATA-2 §7): `mcc3` when it has an alive of its own (one that
    does not open with our key too: only lou-20 and later send one, and a node rekeyed to us
    waits for our first mcc3 command, W-72) or its version is lou-20 or later; else `old`,
    the per-node IATA scheme of lou-19 and older (on its stored region). lou-20 takes both."""
    alive = (device or {}).get("alive") or {}
    if alive:
        return "mcc3"
    device = device or {}
    if firmware.speaks_mcc3(device.get("ver")):
        return "mcc3"
    # Added by its key, nothing read from it yet (a node without MQTT cannot say its version
    # before the first command reaches it) and no region to address the old scheme by: the old
    # scheme cannot be tried at all, so the first command goes the new way.
    if not alive and not device.get("ver") and envelope.node_key(device.get("key") or "") and not (device.get("region") or "").strip():
        return "mcc3"
    return "old"


def area_devices(store, region=None, county=None):
    """The devices an area act goes to, one command each: those in IATA `region` (the old
    scheme's region), or in `county`, a node's own `region home` from its alive (folded)."""
    if county:
        want = county.strip().lower()
        return [d for d in store.devices() if ((d.get("alive") or {}).get("region") or "").lower() == want]
    want = (region or "").strip().upper()
    return [d for d in store.devices() if (d.get("region") or "").upper() == want]


# An area act is one sealed command per node, in random order, spaced so the fleet does not
# reboot and re-announce at one instant for everyone to see (IATA-2 §6); a command that
# restarts the node is spaced wider.
ACT_SPACING = (10, 90)
ACT_SPACING_RESTART = (300, 1800)


def act_spacing(command):
    """`(low, high)` seconds between two nodes of an area act."""
    return ACT_SPACING_RESTART if denylist.broadcast_refusal(command) else ACT_SPACING


def faked(script=None):
    """Is the broker scripted (tests, the screenshots)? Then an area act waits nothing between nodes."""
    return script is not None or os.environ.get("MCCONTROL_FAKE_RESULTS") is not None


def pause(command, stop=None, script=None, rng=random):
    """Wait the spacing before the next node of an area act; `stop()` True ends it early.
    Returns the seconds drawn (0 when scripted)."""
    if faked(script):
        return 0
    secs = rng.uniform(*act_spacing(command))
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if stop and stop():
            break
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))
    return secs


def area_topic(label):
    """What the history's summary line of an area act names (no topic is published): `area/<label>/act`."""
    return f"area/{label}/act"


def area_refusal(command):
    """Why `command` may not go to every node of an area, or None."""
    if envelope.is_transmit(command):
        return "a command that transmits may not be sent to every node of an area; send it to one"
    return None


@plane.run()             # one connection for the whole run
def act(store, command, devices, label, dry_run=False, wait_secs=None, progress=None, script=None, via="mqtt",
        rng=random):
    """`command` to each of `devices`, one sealed per-node command each (never a broadcast),
    in random order and spaced (`pause`). A node that cannot take it is reported and the
    rest still go. Returns `(None, None, {node: Result}, lines)`."""
    why = area_refusal(command)
    if why:
        raise envelope.EnvelopeError(why)
    if via == "mesh":
        raise envelope.EnvelopeError("the mesh road goes to one node at a time; an area act goes over MQTT")
    if via == RELAY_ROAD:
        raise envelope.EnvelopeError(RELAY_ONE_NODE)
    if not devices:
        raise envelope.EnvelopeError(f"no device of yours in {label}")
    order = list(devices)
    rng.shuffle(order)
    answers, lines = {}, []
    for i, d in enumerate(order):
        if i and not dry_run:
            pause(command, script=script, rng=rng)
        label_d = (d.get("name") or d["node"])[:12]
        try:
            _t, _p, got, l = send(store, command, device=d, dry_run=dry_run, wait_secs=wait_secs,
                                  progress=progress, script=script, via=via)
        except (envelope.EnvelopeError, mesh.MeshError) as exc:
            lines.append(f"{label_d:12} not sent: {exc}")
            continue
        answers.update(got)
        lines += l
    if not dry_run:
        store.record(None, command, area_topic(label), None, note=f"{len(answers)} of {len(devices)} answered", road=via)
    return None, None, answers, lines


AT_RELATIVE = re.compile(r"at \+([0-9]{1,6})([mhd]) (.+)", re.IGNORECASE)
AT_LOCAL = re.compile(r"at ([0-9]{4}-[0-9]{2}-[0-9]{2})[T ]([0-9]{2}:[0-9]{2}) (.+)", re.IGNORECASE)
AT_UNIT_SECS = {"m": 60, "h": 3600, "d": 86400}


def clock_now(command):
    """`time now` as the node reads it, `time <epoch>`: this computer's clock, for a node whose own is
    behind (lou-20, the mesh road) or ahead (lou-21, either road). Anything else comes back unchanged.
    Every check judges this form; `send` makes it again for each node, so a late one is not set back."""
    return f"time {int(time.time())}" if " ".join((command or "").split()).lower() == "time now" else command


def at_moment(command, now=None):
    """`at +<n>m|h|d <command>` or `at <YYYY-MM-DD> <HH:MM> <command>` (this computer's local time)
    as the node reads it, `at <epoch> <command>` (lou-23). Anything else comes back unchanged."""
    text = " ".join((command or "").split())
    m = AT_RELATIVE.fullmatch(text)
    if m:
        now = int(time.time()) if now is None else now
        return f"at {now + int(m.group(1)) * AT_UNIT_SECS[m.group(2).lower()]} {m.group(3)}"
    m = AT_LOCAL.fullmatch(text)
    if m:
        try:
            moment = datetime.datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
        except ValueError:
            return command
        return f"at {int(moment.timestamp())} {m.group(3)}"
    return command


def send(store, command, device=None, region=None, dry_run=False, wait_secs=None, progress=None, script=None,
         via="mqtt", county=None, relay=None, route="direct", path=None):
    """Sign and send `command` to one device; with `region` (an IATA code) or `county` (a
    node's `region home`), to each of your devices there in turn (`act`): there is no
    broadcast. `script`, here and below, stands in for the broker in tests
    (`transport._fake`). `via` picks the road (`road`): MQTT, the mesh through your
    companion, or auto. The plane is the node's (`scheme`): mcc3 for lou-20 and later, the
    old per-node IATA scheme before. `via="relay"` is asked for by name, never chosen by
    auto: `relay` (a device of yours on MQTT) transmits the request (`send_relay`).

    Returns `(topic, payload, {node: Result}, lines)`, where `lines` is what to show.
    Raises `envelope.EnvelopeError`, `transport.BrokerError`, `mesh.MeshError` or
    `store.StoreError`.
    """
    command = at_moment(clock_now(command))
    if via == RELAY_ROAD:
        if device is None:
            raise envelope.EnvelopeError(RELAY_ONE_NODE)
        return send_relay(store, command, device, relay, route=route, path=path, dry_run=dry_run,
                          wait_secs=wait_secs, progress=progress, script=script)
    if device is None:
        if not (region or county):
            raise envelope.EnvelopeError("a command goes to a device, or to each device of an area")
        devices = area_devices(store, region, county)
        label = county.strip().lower() if county else (region or "").strip().upper()
        return act(store, command, devices, label, dry_run, wait_secs, progress, script, via)
    config = store.config()
    chosen, why_road = road(store, device, command, via)
    if chosen == "mesh":
        return send_mesh(store, command, device, dry_run=dry_run, wait_secs=wait_secs, progress=progress,
                         script=script, why=why_road, fallback=via == "auto")
    if via == "auto" and not dry_run:
        try:
            return _send_mqtt(store, config, command, device, dry_run, wait_secs, progress, script)
        except transport.BrokerError as exc:
            return send_mesh(store, command, device, wait_secs=wait_secs, progress=progress, script=script,
                             why=f"MQTT unreachable: {exc}")
    return _send_mqtt(store, config, command, device, dry_run, wait_secs, progress, script)


def send_mesh(store, command, device, dry_run=False, wait_secs=None, progress=None, script=None, why="",
              fallback=False):
    """One command to one node over the mesh, through the companion in the configuration.
    With `fallback` (the auto road), a `mesh-closed` answer -- the node's road is shut
    because its MQTT works -- sends it again over MQTT."""
    config = store.config()
    text = " ".join((command or "").split())
    only = firmware.device_mesh_only(device)
    refused = denylist.mesh_refusal(text, mesh_only=only)
    if refused:
        raise envelope.EnvelopeError(f"the node would refuse {command!r} over the mesh: {refused}")
    if scheme(device) == "mcc3":
        return _send_mesh_mcc3(store, config, command, device, dry_run, wait_secs, progress, script, why, fallback)
    region = (device.get("region") or "").upper()
    topic = _mesh_topic(command, device, only)
    spec = config.get("companion") or ""
    head = f"over the mesh{f' ({why})' if why else ''}"
    if dry_run:
        body = mesh.build(store.seed(), topic, 0, command, ttl_secs=config.get("ttl_secs", envelope.DEFAULT_TTL_SECS))
        return topic, body.hex().upper(), {}, [f"would send {head} through {spec or 'your companion (none set)'}",
                                               f"signed for {topic}", body.hex().upper(), "not sent (dry run)"]
    mesh.parse_spec(spec)                   # no companion set: said now, before signing
    wait = wait_secs or max(config.get("wait_secs", 20), mesh.MESH_WAIT_SECS)
    counter = store.next_counter(device["node"])
    faked = transport._fake(topic, command, counter, [device["node"]], script)
    if faked is not None:
        transport._wait(transport.FAKE_WAIT_SECS, lambda: False, lambda: list(faked), progress)
        r = faked.get(device["node"])
        body = mesh.build(store.seed(), topic, counter, command, ttl_secs=config.get("ttl_secs", envelope.DEFAULT_TTL_SECS))
        result = None if r is None else mesh.MeshResult(r.node, counter, r.code, command, r.reply, None)
        info = {"path": "faked", "contact": "known"}
    else:
        topic, body, result, info = mesh.send(spec, store.seed(), region, device["key"], command, mesh_only=only,
                                              name=device.get("name") or "", counter=counter,
                                              ttl_secs=config.get("ttl_secs", envelope.DEFAULT_TTL_SECS),
                                              wait_secs=wait, progress=progress)
    return _mesh_done(store, config, command, device, topic, body, result, info, head, spec, why, fallback,
                      wait_secs, progress, script)


def _mesh_topic(command, device, only):
    """The topic a lou-19 mesh request is signed for, after the checks that come before any
    signing: 59 bytes, a version with the road, plain ASCII where the node takes only that."""
    mesh.check_command(command)
    if firmware.speaks_mesh(device.get("ver")) is False:
        raise envelope.EnvelopeError(f"{device['name'] or device['node']} runs {device.get('ver')}; the mesh "
                                     f"road needs lou-19 with the plane (rc)")
    if not command.isascii() and not firmware.admits_utf8(device.get("ver")):
        raise envelope.EnvelopeError(f"{device['name']} runs {device.get('ver') or 'an unknown version'}, "
                                     f"which takes plain ASCII only")
    return mesh.topic((device.get("region") or "").upper(), device.get("key"), only)


def _mesh_done(store, config, command, device, topic, body, result, info, head, spec, why, fallback, wait_secs,
               progress, script):
    if fallback and result is not None and result.code == 19:
        store.record(device["node"], command, topic, result, note="mesh closed: sent over MQTT", road="mesh")
        _advice(store, device, command, result, "mesh")
        t, p, answers, lines = _send_mqtt(store, config, command, device, False, wait_secs, progress, script)
        return t, p, answers, [f"{head}: the node's mesh road is closed (its MQTT works); sent over MQTT"] + lines
    store.record(device["node"], command, topic, result, note=why, road="mesh")
    if result is not None and result.ok and commands.is_read(command):
        store.remember_read(device["node"], command, result.reply or "OK", result.verified)
    path = info.get("path", "")
    added = "; the node was made a contact on the companion" if info.get("contact") == "added" else ""
    line = outcome_line(result, device.get("ver"))
    if result is None and plane.restart_wait(command):
        line += " (expected: the node restarts before it answers, and over the mesh there is no alive to watch)"
    elif result is None:
        line += " (not a refusal: the node may have run the command)"
    more = _advice(store, device, command, result, "mesh", direct=path.startswith("direct"))
    return topic, body.hex().upper(), {device["node"]: result} if result is not None else {}, [
        f"{head} through {spec}: {path}{added}",
        f"{(device.get('name') or device['node'])[:12]:12} {line}"] + more


def _send_mesh_mcc3(store, config, command, device, dry_run, wait_secs, progress, script, why, fallback):
    """The mesh road to a lou-20 node: 0xC2, sealed to the node, 57 bytes of command."""
    mesh.check_command_mcc3(command)        # before anything is signed
    key = _whole_key(device)
    topic = mcc3.command_topic(key)         # what the history names: the node, never a region
    spec = config.get("companion") or ""
    head = f"over the mesh{f' ({why})' if why else ''}"
    ttl = config.get("ttl_secs", envelope.DEFAULT_TTL_SECS)
    keys = store.owner_keys(key)
    if dry_run:
        body = mesh.build_mcc3(store.seed(), key, 0, command, keys=keys, ttl_secs=ttl)
        return topic, body.hex().upper(), {}, [f"would send {head} through {spec or 'your companion (none set)'}",
                                               f"sealed for {key[:8]} (mcc3, 0xC2)", body.hex().upper(),
                                               "not sent (dry run)"]
    mesh.parse_spec(spec)
    wait = wait_secs or max(config.get("wait_secs", 20), mesh.MESH_WAIT_SECS)
    counter = store.next_counter(device["node"])
    hit = transport._fake(topic, command, counter, [device["node"]], script)
    if hit is not None:
        transport._wait(transport.FAKE_WAIT_SECS, lambda: False, lambda: list(hit), progress)
        r = hit.get(device["node"])
        body = mesh.build_mcc3(store.seed(), key, counter, command, keys=keys, ttl_secs=ttl)
        result = None if r is None else mesh.MeshResult(r.node, counter, r.code, command, r.reply, None)
        info = {"path": "faked", "contact": "known"}
    else:
        body, result, info = mesh.send_mcc3(spec, store.seed(), key, command, counter, keys,
                                            name=device.get("name") or "", ttl_secs=ttl, wait_secs=wait,
                                            progress=progress)
    return _mesh_done(store, config, command, device, topic, body, result, info, head, spec, why, fallback,
                      wait_secs, progress, script)


def _advice(store, device, command, result, road, direct=False, unknown=False):
    """Keep the device's silence state after one send and return the lines `silence.advice`
    has for it, indented to go under the result. Uses what was read; sends nothing."""
    node = device["node"]
    outcome = ("unknown" if unknown or (result is not None and result.verified is False) else
               "silent" if result is None else "ok" if result.ok else "refused")
    read = silence.refused_count(command, result.reply) if outcome == "ok" else None
    if road not in silence.MESH_ROADS and read is None:
        return []
    kept = next((d.get("silence") for d in store.devices() if d["node"] == node), None)
    state, before, after = silence.step(kept, road, outcome, direct, read)
    store.update_device(node, silence=state)
    return [f"{'':12} {line}" for line in silence.advice(road, outcome, state["direct"], before, after)]


# -- through a relay ---------------------------------------------------------------------------
#
# A node of yours on MQTT transmits the mesh-road request to another node and returns the
# answer over MQTT. It spends the relay's airtime, so it is asked for by name, one node at a
# time, and the request is a mesh-road request: the same rules as `send_mesh`.

RELAY_ROAD = "relay"
RELAY_ONE_NODE = "a relay carries a command to one node at a time; an area or a group goes over MQTT"
ROUTE_TEXT = {"direct": "direct", "flood": "flood in the relay's region",
              "flood-wide": "flood in the relay's default scope"}


def relay_refusal(relay):
    """Why `relay` cannot carry a request, or None: it must be on MQTT and known to run
    lou-20 or later (its alive opened with your key, or its version says so)."""
    name = relay.get("name") or relay["node"]
    if firmware.device_mesh_only(relay):
        return f"{name} is mesh only (no MQTT), so it cannot relay"
    alive = relay.get("alive") or {}
    if not (alive and alive.get("state") != "not-yours") and not firmware.relays(relay.get("ver")):
        return (f"{name} is not known to run lou-20 or later, which a relay needs; "
                f"refresh it to read its version")
    return None


def relay_for(store, device, ref):
    """The relay `ref` names for a send to `device`: a device of yours, else (lou-21) an Observer
    that caught `device`'s announce (by name, node id or key), as `{node, key, name, guest: True}`
    when it is not yours. `auto` is the best of the catchers (`rank_catchers`): your own first,
    else the fewest hops, then the best SNR, never one demoted for this node. None when nothing matches."""
    ref = (ref or "").strip()
    rows = rank_catchers(device, store.devices())
    if ref.lower() == "auto":
        pick = next((c for c in rows if not c["demoted"]), None)
    else:
        own = store.device(ref)
        if own is not None:
            return own
        up = ref.upper()
        pick = next((c for c in rows if (c["name"] and c["name"].lower() == ref.lower()) or c["key"] == up
                     or (len(up) >= 4 and c["node"].startswith(up))), None)
    if pick is None:
        return None
    if pick["own"]:
        return next(d for d in store.devices() if (d.get("key") or "").upper() == pick["key"])
    return {"node": pick["node"], "key": pick["key"], "name": pick["name"], "guest": True}


def relay_path(text):
    """`(path length byte, path bytes)` from a path as typed: hex of one-byte hashes
    (`A1B2`), or `2:HEX` / `3:HEX` for longer hashes; empty or `none` is no hops."""
    text = (text or "").strip()
    if text.lower() in ("", "none"):
        return 0, b""
    size, _, hops = text.rpartition(":")
    try:
        size = int(size or 1)
        path = bytes.fromhex(hops)
    except ValueError:
        raise envelope.EnvelopeError("a path is hex, e.g. A1B2 (2:A1B2C3D4 for two-byte hashes), "
                                     "or none") from None
    if size not in (1, 2, 3) or len(path) % size or not path:
        raise envelope.EnvelopeError("a path is whole hashes of 1, 2 or 3 bytes")
    path_len = (size - 1) << 6 | len(path) // size
    if len(path) // size > 63 or mcc3.path_bytes(path_len, mcc3.FORWARD_PATH) is None:
        raise envelope.EnvelopeError(f"a path through a relay is at most {mcc3.FORWARD_PATH} bytes")
    return path_len, path


def _hops(path_len, path=b""):
    """`no hops` says who can be reached that way; a path is shown, so that the one a flood's
    answer taught can be told from the one that worked before."""
    if not path_len & 63:
        return "no hops: only a node the relay hears itself"
    size = (path_len >> 6) + 1
    hops = ">".join(path[i:i + size].hex().upper() for i in range(0, len(path), size))
    return f"{path_len & 63} hop(s) via {hops}" if hops else f"{path_len & 63} hop(s)"


def _typed(path_len, path_hex):
    """A stored path as `--path` takes it."""
    size = (path_len >> 6) + 1
    return path_hex if size == 1 else f"{size}:{path_hex}"


def send_relay(store, command, device, relay, route="direct", path=None, dry_run=False, wait_secs=None,
               progress=None, script=None):
    """One command to `device` through `relay`, a node of yours on MQTT that transmits the
    mesh-road request and returns the answer. `route` is direct (along `path`; by default the
    stored path, else no hops), flood or flood-wide. The stored path is the one that last
    answered a direct send; one a flood's answer taught waits beside it until it has, and a
    stored path that got no answer to `RELAY_PATH_FAILS` direct sends in a row is forgotten.
    Everything is checked before anything is signed. Returns as `send`."""
    config = store.config()
    text = " ".join((command or "").split())
    if relay is None:
        raise envelope.EnvelopeError("name the relay, a device of yours on MQTT: --via relay:<device>")
    if relay["node"] == device["node"]:
        raise envelope.EnvelopeError("a node cannot relay to itself; send it over MQTT")
    guest = bool(relay.get("guest"))        # a stranger's Observer that caught the node (lou-21): nothing known of it
    why = None if guest else relay_refusal(relay)
    if why:
        raise envelope.EnvelopeError(why)
    if route not in mcc3.ROUTES:
        raise envelope.EnvelopeError(f"the route is one of {', '.join(mcc3.ROUTES)}")
    only = firmware.device_mesh_only(device)
    refused = denylist.mesh_refusal(text, mesh_only=only)
    if refused:
        raise envelope.EnvelopeError(f"the node would refuse {command!r} over the mesh: {refused}")
    relay_key = _whole_key(relay)
    # A relay carries the lou-20 request (0xC2) only: lou-21's relay refuses the older 0xC1, whose
    # only targets ran a firmware that was never released.
    if scheme(device) != "mcc3":
        raise envelope.EnvelopeError(f"{device.get('name') or device['node']} runs a firmware older than lou-20; "
                                     "a relay reaches lou-20 or later only")
    mesh.check_command_mcc3(command)
    key = _whole_key(device)
    topic = mcc3.command_topic(key)     # what the history names: the node
    keys = store.owner_keys(key)
    if route != "direct":
        if path:
            raise envelope.EnvelopeError("a path goes with the direct route only")
        path_len, hops = 0, b""
    elif path is None:
        known = (device.get("relay_paths") or {}).get(relay["node"])
        path_len, hops = (known["len"], bytes.fromhex(known["path"])) if known else (0, b"")
    else:
        path_len, hops = relay_path(path)
    # one transmission each way, and only when the relay was told the node is its neighbour
    flags = mcc3.FLAG_ZERO_HOP if route == "direct" and not path_len & 63 else 0
    ttl = config.get("ttl_secs", envelope.DEFAULT_TTL_SECS)
    relay_keys = store.guest_keys(relay_key) if guest else store.owner_keys(relay_key)
    relay_name, name = relay.get("name") or relay["node"], device.get("name") or device["node"]
    how = ROUTE_TEXT[route] + (f", {_hops(path_len, hops)}" if route == "direct" else "")
    head = f"through relay {relay_name} ({how}{', someone else' + chr(39) + 's Observer' if guest else ''})"
    misses = int((device.get("relay_misses") or {}).get(relay["node"]) or 0)
    if misses >= RELAY_DEMOTE_AFTER:
        head += f"; moved down for {name}: no answer the last {misses} times through it"
    note = silence.path_note(path)          # sent as given; said under the result
    note = [f"{'':12} {note}"] if note else []

    def build(counter):
        return mesh.build_mcc3(store.seed(), key, counter, command, keys=keys, ttl_secs=ttl, flags=flags)

    def seal(forward_counter, body):
        return plane.forward_payload(relay_keys, relay_key, forward_counter, key, mcc3.ROUTES.index(route), body,
                                     path_len=path_len, path=hops, ttl_secs=ttl,
                                     guest_key_hex=store.guest_public_key() if guest else None)

    if dry_run:
        payload = seal(0, build(0))
        return topic, payload, {}, [f"would send {head}", f"would publish to {mcc3.command_topic(relay_key)} "
                                    f"(mcc3, a sealed forward)", payload, "not sent (dry run)"] + note
    counter = store.next_counter(device["node"])
    forward_counter = store.next_guest_counter(relay_key) if guest else store.next_forward_counter(relay["node"])
    payload = seal(forward_counter, build(counter))
    node = device["node"]
    hit = transport._fake(topic, command, counter, [node], script)
    if hit is not None:
        transport._wait(transport.FAKE_WAIT_SECS, lambda: False, lambda: list(hit), progress)
        r = hit.get(node)
        result = None if r is None else mesh.MeshResult(r.node, counter, r.code, command, r.reply, None)
        got = {"status": mcc3.FORWARD_NO_ANSWER if r is None else mcc3.FORWARD_ANSWERED, "path_len": None,
               "sent": mcc3.SENT_DIRECT if route == "direct" else mcc3.SENT_FLOOD, "snr": None}
    else:
        _topic, got = plane.forward(config, relay_key, relay_keys, payload, forward_counter,
                                    wait_secs=wait_secs or max(config.get("wait_secs", 20), plane.FORWARD_WAIT_SECS),
                                    progress=progress, store=store)
        result = None
        if got is not None and got["status"] == mcc3.FORWARD_ANSWERED:
            result = mesh.parse_mcc3(keys, got["response"], node, command, counter)
    said = {"node": relay["node"], "name": relay_name, "route": route, "status": None, "sent": None, "snr": None}
    paths = []                              # what became of the stored path, said under the result
    if got is None:
        line = (f"no answer from the relay {relay_name}: is it online, on lou-20 or later, and relaying "
                f"(get relay)?")
    else:
        status = got["status"]
        said.update(status=mcc3.status_name(status) or f"unknown-{status}",
                    sent={mcc3.SENT_DIRECT: "direct", mcc3.SENT_FLOOD: "flood"}.get(got["sent"]),
                    snr=None if got["snr"] is None else got["snr"] / 4)
        direct = route == "direct"
        if result is not None and got["path_len"] is not None:      # only the node's own answer teaches a path
            kept = (device.get("relay_paths") or {}).get(relay["node"])
            taught = (got["path_len"], bytes(got["path"]).hex().upper())
            store.remember_relay_path(node, relay["node"], got["path_len"], got["path"], proven=direct)
            if not direct and kept and (kept["len"], kept["path"]) != taught:
                paths.append(f"{'':12} the answer taught another path ({_hops(got['path_len'], got['path'])}); the "
                             f"stored one ({_hops(kept['len'], bytes.fromhex(kept['path']))}) stays the default "
                             f"until the new one has answered a direct send (--path {_typed(*taught)})")
        elif result is not None and direct and path_len & 63:       # the path sent along answered
            store.remember_relay_path(node, relay["node"], path_len, hops)
        elif direct and status == mcc3.FORWARD_NO_ANSWER:
            gone, after = store.relay_path_failed(node, relay["node"], path_len, hops)
            if gone:
                then = (f"the next direct send goes along the one a flood taught ({_hops(after['len'], bytes.fromhex(after['path']))})"
                        if after else "the next direct send has no hops; a flooded send finds a new path (--route flood)")
                paths.append(f"{'':12} the stored path ({_hops(path_len, hops)}) got no answer "
                             f"{_store.RELAY_PATH_FAILS} times in a row and is forgotten; {then}")
        if result is not None:
            line = outcome_line(result, device.get("ver"))
        elif status == mcc3.FORWARD_ANSWERED:
            line = "an answer came that does not open with this node's key; ignored"
        elif status == mcc3.FORWARD_NO_ANSWER:
            line = "no answer (not a refusal: the node may have run the command)"
        elif status == mcc3.FORWARD_REPLAY:
            line = f"no answer, the relay says {said['status']}: {mcc3.FORWARD_HELP[status]}"
        elif status in mcc3.FORWARD_HELP:
            line = f"not sent, the relay says {said['status']}: {mcc3.FORWARD_HELP[status]}"
        else:
            line = f"the relay says {said['status']}, which this version does not know"
    store.record(node, command, topic, result, road=RELAY_ROAD, relay=said,
                 note="" if result is not None else said["status"] or "the relay did not answer")
    # Two relays in a row with no answer for this node move the relay to the end of its list.
    kept = dict((store.device(node) or device).get("relay_misses") or {})
    if said["status"] == "answered":
        kept.pop(relay["node"], None)
    elif said["status"] in (None, "no-answer"):
        kept[relay["node"]] = int(kept.get(relay["node"]) or 0) + 1
    if kept != ((store.device(node) or device).get("relay_misses") or {}):
        store.update_device(node, relay_misses=kept)
    if result is not None and result.ok and commands.is_read(command):
        store.remember_read(node, command, result.reply or "OK", result.verified)
    heard = "" if said["snr"] is None else f", answer heard at {said['snr']:g} dB"
    sent = f": sent {said['sent']}{heard}" if said["sent"] else ""
    more = []
    if got is None or got["status"] in (mcc3.FORWARD_ANSWERED, mcc3.FORWARD_NO_ANSWER, mcc3.FORWARD_REPLAY):
        # any other status: nothing went on the air
        more = _advice(store, device, command, result, RELAY_ROAD, direct=route == "direct",
                       unknown=got is None or got["status"] == mcc3.FORWARD_REPLAY
                       or result is None and got["status"] == mcc3.FORWARD_ANSWERED)
    return topic, payload, {node: result} if result is not None else {}, [f"{head}{sent}", f"{name[:12]:12} {line}"] + more + paths + note


def _whole_key(device):
    key = envelope.node_key(device.get("key") or "")
    if not key:
        raise envelope.EnvelopeError(f"{device.get('name') or device['node']} speaks mcc3, which needs its whole "
                                     f"public key (64 hex); discover it or change the device to add it")
    return key


def _send_mqtt(store, config, command, device, dry_run, wait_secs, progress, script):
    why = denylist.refusal(command)
    if why:
        raise envelope.EnvelopeError(f"the node would refuse {command!r}: {why}")
    if scheme(device) == "mcc3":
        return _send_mcc3(store, config, command, device, dry_run, wait_secs, progress, script)
    if not command.isascii():
        if not firmware.admits_utf8(device.get("ver")):
            raise envelope.EnvelopeError(
                f"{device['name']} runs {device.get('ver') or 'an unknown version'}, which takes "
                f"plain ASCII only; letters such as åäö need lou-17 (refresh to read its version)")
    region = (device.get("region") or "").upper()
    if not region:
        raise envelope.EnvelopeError(f"{device['name'] or device['node']} has no region, which lou-19 and older "
                                     f"need; change the device and set it")
    topic = envelope.command_topic(region, device["node"], device.get("key"))
    hear = [device["node"]]
    keys = {d["node"]: d.get("key") for d in store.devices() if d.get("key")}
    # v2, encrypted, to one node whose firmware opens it and whose whole key is known
    v2_key = None if not firmware.speaks_v2(device.get("ver")) else envelope.node_key(device.get("key") or "")
    if dry_run:
        payload = (envelope.build_v2(store.seed(), topic, 0, command, v2_key) if v2_key
                   else envelope.build(store.seed(), topic, 0, command))
        return topic, payload, {}, [f"would publish to {topic}", payload, "not sent (dry run)"]
    payload, answers = transport.send(store.config_for(region, config), store.seed(), topic, command,
                                      nodes_to_hear=hear, keys=keys, v2_key=v2_key,
                                      wait_secs=wait_secs or config.get("wait_secs", 20),
                                      progress=progress, script=script)
    lines = []
    mismatch = private_mismatch(store, device, command)
    if mismatch:
        lines.append(mismatch)
    names = {d["node"]: (d["name"] or d["node"]) for d in store.devices()}
    versions = {d["node"]: d.get("ver") for d in store.devices()}
    for node in hear:
        result = answers.get(node)
        store.record(node, command, topic, result, note="", road="mqtt")
        if result is not None and result.ok and commands.is_read(command) and node in names:
            store.remember_read(node, command, result.reply or "OK", result.verified)
        lines.append(f"{names.get(node, node[:8])[:12]:12} {outcome_line(result, versions.get(node))}")
        lines += _advice(store, device, command, result, "mqtt")
    return topic, payload, answers, lines


def _send_mcc3(store, config, command, device, dry_run, wait_secs, progress, script):
    """One sealed command to one lou-20 node on `mcc/cmd/<KEY>`, through the shared broker,
    its result on this session's reply topic. No region anywhere."""
    key = _whole_key(device)
    if len(command.encode("utf-8")) > mcc3.MAX_COMMAND:
        raise envelope.EnvelopeError(f"a command is at most {mcc3.MAX_COMMAND} bytes")
    keys = store.owner_keys(key)
    topic = mcc3.command_topic(key)
    if dry_run:
        try:
            payload = mcc3.seal_command(store.seed(), key, 0, 0, plane.session()["rid"], command, keys=keys)
        except mcc3.Mcc3Error as exc:
            raise envelope.EnvelopeError(str(exc)) from None
        return topic, payload, {}, [f"would publish to {topic} (mcc3, sealed)", payload, "not sent (dry run)"]
    counter = store.next_counter(device["node"])
    watch = None
    if plane.restart_wait(command):
        cache = store.ecdh_cache()
        before = len(cache)
        topic, payload, answers, watch = plane.send_restart(config, store.seed(), key, command, counter, cache,
                                                            before=device.get("alive"), keys=keys,
                                                            progress=progress, script=script, store=store)
        if len(cache) != before:
            store.save_ecdh_cache(cache)
    else:
        topic, payload, answers = plane.send(config, store.seed(), key, command, counter, keys=keys,
                                             wait_secs=wait_secs or config.get("wait_secs", 20),
                                             progress=progress, script=script, store=store)
    lines = []
    mismatch = private_mismatch(store, device, command)
    if mismatch:
        lines.append(mismatch)
    node = device["node"]
    result = answers.get(node)
    store.record(node, command, topic, result, note="mcc3", road="mqtt")
    if result is not None and result.ok and commands.is_read(command):
        store.remember_read(node, command, result.reply or "OK", result.verified)
    name = (device.get('name') or node)[:12]
    if watch is None:
        lines.append(f"{name:12} {outcome_line(result, device.get('ver'))}")
        lines += _advice(store, device, command, result, "mqtt")
        return topic, payload, answers, lines
    if watch["state"] == "back":
        store.update_device(node, alive=_alive_record(watch["fields"], "online", time.time()))
    if result is not None or watch["state"] != "back":
        lines += _advice(store, device, command, result, "mqtt")   # back without an answer is no silence
    lines += restart_lines(name, command, result, watch, device.get("ver"))
    if " ".join(command.lower().split()) == "ota update" and watch["state"] == "back":
        lines += _verify_update(store, config, device, result, progress, script)
    return topic, payload, answers, lines


def restart_lines(name, command, result, watch, version=None):
    """What a command that restarts the node shows (W-73): its answer, if any, and whether the
    node came back, from its boot alive. Silence from a node that came back is expected (it
    restarts before it answers); one that is not back yet is not an error."""
    state = watch["state"]
    if state in ("no-restart", "stopped", "unwatched") or (state != "back" and result is not None and not result.ok):
        line = outcome_line(result, version)
        return [f"{name:12} {line}" + ("; stopped watching for it to come back" if state == "stopped" else "")]
    said = outcome_line(result, version) if result is not None else "restarting (it restarts before it can answer)"
    if state == "back":
        f = watch["fields"] or {}
        return [f"{name:12} {said}", f"{'':12} back after {watch['after']} s (boot {f.get('boot')}, "
                                     f"{f.get('version') or 'version unknown'})"]
    mins = max(1, round(watch["waited"] / 60))
    return [f"{name:12} {said}",
            f"{'':12} not back yet after {mins} min: not an error, a restart can take longer; "
            f"`mccontrol discover` shows it once it is back"]


def _verify_update(store, config, device, result, progress, script):
    """After `ota update` and the node's boot alive (W-74): one `ver`, held against the build the
    node said it was updating to; on a mismatch, `get ota` says why. Never updates again."""
    target = plane.update_target(result.reply if result is not None else "")
    name = (device.get('name') or device["node"])[:12]
    fresh = store.device(device["node"]) or device
    _t, _p, got, _l = _send_mcc3(store, config, "ver", fresh, False, None, progress, script)
    ver = got.get(device["node"])
    if ver is None or not ver.ok:
        return [f"{'':12} ver: {outcome_line(ver, fresh.get('ver'))}"]
    text = mcc3.printable((ver.reply or "").lstrip("> ")).strip()
    store.update_device(device["node"], ver=text[:60])
    text = text.split(" (Build")[0]
    if target is None:
        return [f"{'':12} now on {text} (the answer named no build to compare with)"]
    if plane.runs_build(target, text):
        return [f"{'':12} updated to {text}"]
    _t, _p, why, _l = _send_mcc3(store, config, "get ota", fresh, False, None, progress, script)
    ota = why.get(device["node"])
    return [f"{'':12} still on {text}, not {target}",
            f"{'':12} get ota: {outcome_line(ota, fresh.get('ver'))}"]


def fill(steps, arg):
    """The set's commands with `{arg}` filled in; refuses a set that needs one and has none."""
    if any("{arg}" in s for s in steps) and not (arg or "").strip():
        raise envelope.EnvelopeError("this set needs a value for {arg}")
    return [s.replace("{arg}", (arg or "").strip()) for s in steps]


@plane.run()             # one connection for the whole run
def run_set(store, steps, device=None, region=None, dry_run=False, wait_secs=None, on_step=None, progress=None,
            script=None, county=None):
    """Send `steps` in order to one device (or to each of your devices in `region` or
    `county`, one after another, never a broadcast), stopping at the first refusal or
    silence. Returns `(lines, stopped_at)`: what to show, and the index of the step that
    stopped it (on any device), or None when every step was answered ok."""
    if device is None:
        lines, stopped = [], None
        devices = area_devices(store, region, county)
        if not devices:
            raise envelope.EnvelopeError(f"no device of yours in {county or region}")
        for d in devices:
            l, s = run_set(store, steps, device=d, dry_run=dry_run, wait_secs=wait_secs, on_step=on_step,
                           progress=progress, script=script)
            lines += [f"== {d.get('name') or d['node']}"] + l
            stopped = s if stopped is None else stopped
        return lines, stopped
    lines, stopped = [], None
    for i, command in enumerate(steps):
        if on_step:
            on_step(i, command)
        _t, _p, answers, step_lines = send(store, command, device=device, region=region,
                                           dry_run=dry_run, wait_secs=wait_secs, progress=progress, script=script)
        lines.append(f"-- {i + 1}/{len(steps)}: {command}")
        lines += step_lines
        if dry_run:
            continue
        if len(answers) < 1 or any(not r.ok for r in answers.values()):
            stopped = i
            lines.append(f"stopped at step {i + 1}: not every node answered ok; "
                         f"{len(steps) - i - 1} step(s) not sent")
            break
    return lines, stopped


def live_statistics(store, device, progress=None, script=None):
    """One signed `get stats` to the device: `(lines, note)`. `lines` is the sample as
    `beacon.stat_lines` lays it out, headed "live, just now"; empty when the node did not
    answer or refused, with `note` saying which (older firmware answers not-allowed)."""
    try:
        _t, _p, answers, _l = send(store, "get stats", device=device, progress=progress, script=script)
    except (envelope.EnvelopeError, transport.BrokerError, _store.StoreError) as exc:
        return [], f"live: {exc}"
    r = answers.get(device["node"])
    if r is None:
        return [], "live: no answer"
    if not r.ok:
        return [], f"live: refused {r.code_name}" + (" (older firmware: the read needs the 2026-10-08 build)" if r.code == 14 else "")
    block = nodestats.parse(r.reply)
    if not block:
        return [], f"live: {r.reply[:40]}"
    sample = {"stats": block, "sampled_at": None, "age_secs": 0, "firmware": "", "model": "", "name": ""}
    lines = beacon.stat_lines(sample)
    lines[0] = "live, just now (get stats)"
    return lines, ""


def statistics(store, device, range_="24h", interval="6h", live=False, progress=None, script=None, details=False):
    """The lines to show for a device's statistics: the live sample first when asked for
    and answered, then Beacon's sample with its age and the telemetry buckets. Raises
    `beacon.BeaconError` with the reason when Beacon has none and there is no live one.
    With `details`, `(lines, sample, points)`: what Beacon gave, each None where it gave
    nothing, so a dashboard has the numbers without asking Beacon twice."""
    head = []
    if live:
        live_lines, note = live_statistics(store, device, progress=progress, script=script)
        head = live_lines + [""] if live_lines else [note, ""]
    sample = points = None
    try:
        sample = beacon.stats(store, device)
    except beacon.BeaconError as exc:
        if head and head[0].startswith("live, just now"):
            lines = head + [f"Beacon: {exc}"]
            return (lines, None, None) if details else lines
        raise
    lines = beacon.stat_lines(sample)
    lines[0] = "Beacon: " + lines[0]
    device = store.device(device["node"]) or device       # with the observer id the read above found
    try:
        points = beacon.telemetry(store, device, range_, interval)
    except beacon.BeaconError as exc:
        lines = head + lines + ["", f"no telemetry: {exc}"]
    else:
        lines = head + lines + ["", f"last {range_} at {interval}:"] + beacon.telemetry_lines(points)
    return (lines, sample, points) if details else lines


BATTERY_MAX_DAYS = history.DROP_AFTER_SECS // 86400      # 400: the server keeps nothing older
SPARK = "▁▂▃▄▅▆▇█"


def battery(store, device, days=7, wait_secs=None, progress=None, client_factory=None, now=None):
    """A node's battery history from the command server's sealed history (W-65): every alive and
    announce it kept of the node since `days` ago, opened here with the command key, and the
    offline marks. Returns `{node, name, days, start, state, unopened, points, lines}`: `points`
    oldest first, `{at, kind, battery_mv, boot, uptime, version, reboot}` (battery_mv None for an
    offline mark or a node that sends no reading, reboot True where the boot count changed),
    `lines` the text table and the sparkline (`battery_lines`). Reads only; nothing reaches a node."""
    key = (device.get("key") or "").upper()
    if len(key) != 64:
        raise envelope.EnvelopeError("the node's whole public key is needed: add it with its 64-hex key first")
    config, seed, cache = store.config(), store.seed(), store.ecdh_cache()
    before = len(cache)
    now = int(time.time() if now is None else now)
    start = max(0, now - int(days) * 86400)
    got, state = plane.fetch_history(config, [key], start, wait_secs=wait_secs or plane.HISTORY_WAIT_SECS,
                                     progress=progress, client_factory=client_factory, store=store)
    points, unopened, boot = [], 0, None
    for raw in got.get(key, []):
        at, kind, opened, fields = plane.open_record(seed, cache, key, raw)
        if opened == "foreign":
            unopened += 1               # another owner's, or from before a rekey
            continue
        fields = fields or {}
        reboot = boot is not None and fields.get("boot") is not None and fields["boot"] != boot
        boot = fields.get("boot", boot)
        points.append({"at": at, "kind": kind, "battery_mv": fields.get("battery_mv"), "boot": fields.get("boot"),
                       "uptime": fields.get("uptime"), "version": fields.get("version"), "reboot": reboot})
    if len(cache) != before:
        store.save_ecdh_cache(cache)
    out = {"node": device["node"], "name": device.get("name") or device["node"], "days": int(days), "start": start,
           "state": state, "unopened": unopened, "points": points}
    out["lines"] = battery_lines(out)
    return out


def _spark(values):
    """One block per value, scaled from the lowest to the highest present; None is a gap."""
    present = [v for v in values if v is not None]
    if not present:
        return ""
    low, high = min(present), max(present)
    top = len(SPARK) - 1
    return "".join(" " if v is None else SPARK[top // 2 if high == low else round((v - low) * top / (high - low))]
                   for v in values)


def battery_lines(h):
    """The table for `battery`: a row per hour (2 days or fewer) or per day, local time, with the
    points, the lowest, highest and last reading in volts, the reboots and the offline marks; above
    it the sparkline of each row's last reading."""
    since = datetime.datetime.fromtimestamp(h["start"]).strftime("%Y-%m-%d %H:%M")
    head = [f"{h['name']}: {len(h['points'])} points since {since} from the command server"]
    if h["state"] == "cut":
        head.append("the server's hourly cap cut the answer short; ask again later for the rest")
    elif h["state"] == "silent":
        head.append("the command server did not answer: the server side of the history may not be deployed there yet")
    elif h["state"] == "partial":
        head.append("not every part of the answer came in time; what came is shown")
    if h["unopened"]:
        head.append(f"{h['unopened']} records did not open with your key (another owner's, or from before a rekey)")
    if not h["points"]:
        return head
    hourly = h["days"] <= 2
    rows = {}
    for p in h["points"]:
        t = datetime.datetime.fromtimestamp(p["at"])
        rows.setdefault(t.strftime("%Y-%m-%d %H:00" if hourly else "%Y-%m-%d"), []).append(p)
    readings = [p["battery_mv"] for p in h["points"] if p["battery_mv"] is not None]
    if not readings:
        head.append("no battery readings: lou-20 sends none; a lou-21 node does")
    volts = lambda mv: "-" if mv is None else f"{mv / 1000:.2f}"
    table = [f"{'when':16} {'points':>6} {'min V':>6} {'max V':>6} {'last V':>6} {'reboots':>7} {'offline':>7}"]
    last = []
    for when, ps in rows.items():
        mv = [p["battery_mv"] for p in ps if p["battery_mv"] is not None]
        last.append(mv[-1] if mv else None)
        table.append(f"{when:16} {len(ps):>6} {volts(min(mv) if mv else None):>6} {volts(max(mv) if mv else None):>6} "
                     f"{volts(mv[-1] if mv else None):>6} {sum(p['reboot'] for p in ps):>7} "
                     f"{sum(p['kind'] == 'offline' for p in ps):>7}")
    shown = [v for v in last if v is not None]
    spark = [f"{volts(min(shown))} V {_spark(last)} {volts(max(shown))} V"] if shown else []
    return head + spark + [""] + table


def refresh_fleet(store, devices, now=None):
    """Battery and last-seen from Beacon for each device, stored as `fleet` on the device.
    Returns `(updated, failed)` counts; a device Beacon does not know keeps nothing stale:
    its `fleet` is cleared."""
    updated = failed = 0
    for d in devices:
        try:
            sample = beacon.stats(store, d, now=now)
        except beacon.BeaconError:
            store.update_device(d["node"], fleet=None)
            failed += 1
            continue
        seen = datetime.datetime.fromtimestamp(sample["sampled_at"]).isoformat(timespec="seconds")
        store.update_device(d["node"], fleet={"battery_mv": sample["stats"].get("battery_mv"),
                                               "seen": seen, "firmware": sample["firmware"],
                                               "fetched": _store_now()})
        updated += 1
    return updated, failed


@plane.run()             # one connection for the whole run
def refresh_names(store, devices, wait_secs=None, progress=None, script=None):
    """`get name` and `ver` to each device, one signed read each: an unnamed device takes the
    fleet's name, every device stores `ver`. Returns `(named, versioned, lines)`. A node whose
    firmware admits neither answers not-allowed and keeps what it had."""
    named = versioned = 0
    lines = []
    for d in devices:
        label = d.get("name") or d["node"]
        changes = {}
        for command in ("get name", "ver"):
            try:
                _t, _p, answers, _l = send(store, command, device=d, wait_secs=wait_secs, progress=progress,
                                           script=script)
            except (envelope.EnvelopeError, transport.BrokerError, _store.StoreError) as exc:
                lines.append(f"{label[:12]:12} {command}: {exc}")
                continue
            r = answers.get(d["node"])
            if r is None or not r.ok or not r.reply:
                lines.append(f"{label[:12]:12} {command}: {outcome_line(r)}")
                continue
            value = mcc3.printable(r.reply.lstrip("> ")).strip()
            if command == "ver":
                changes["ver"] = value[:40]
                versioned += 1
            elif value:
                changes["node_name"] = value[:40]
                if not d.get("name"):
                    changes["name"] = value[:40]
            lines.append(f"{label[:12]:12} {command}: {value[:40]}")
        if changes:
            kept = store.update_device(d["node"], _own_name=True, **changes)
            named += "name" in changes and kept["name"] == changes["name"]
    return named, versioned, lines


def register(store, broker=None):
    """Register the signing key with one control broker (the shared one when not given),
    once: `(ok, detail)`; remembered per broker on success so the key screens and the
    connection test can say so. The login token is signed for that broker's name."""
    config = store.config()
    broker = broker or config["broker"]
    ok, detail = transport.register(dict(config, broker=broker), store.seed(),
                                    wait_secs=min(10, config.get("wait_secs", 20)))
    if ok:
        store.remember_registration(broker)
    return ok, detail


def register_all(store, brokers=None):
    """Register with each broker in use (`store.brokers()`), or with those given:
    `[(broker, ok, detail)]`. A broker that refuses or is silent does not stop the next."""
    out = []
    for broker in brokers or store.brokers():
        try:
            ok, detail = register(store, broker)
        except transport.BrokerError as exc:
            ok, detail = False, str(exc)
        out.append((broker, ok, detail))
    return out


def regions_asked(text, store):
    """`JKG`, `JKG, GOT` or `*` (every region the directory spans) as a list of IATA codes."""
    text = (text or "").strip()
    if text == "*":
        return store.regions()
    seen = []
    for part in text.replace(";", ",").replace(" ", ",").split(","):
        code = part.strip().upper()
        if code and code not in seen:
            seen.append(code)
    return seen


def discover(store, region, wait_secs=None, progress=None, script=None):
    """The nodes in `region` that answer a command signed with your key, marked if known.
    `region` may name several (`JKG, GOT`) or `*`; one signed read per region, one list."""
    regions = regions_asked(region, store)
    if not regions:
        raise envelope.EnvelopeError("discovery needs a region: the IATA code, e.g. JKG; "
                                     "several with commas, or * for every region you have")
    if len(regions) > 1:
        found = []
        for one in regions:
            found += discover(store, one, wait_secs, progress, script)
        return found
    region = regions[0]
    config = store.config_for(region)       # the region's own broker, or the shared one
    known = {d["node"]: d["name"] for d in store.devices()}
    found = transport.discover(config, store.seed(), region,
                               wait_secs=wait_secs or config.get("wait_secs", 20), progress=progress, script=script)
    for entry in found:
        entry["known_as"] = known.get(entry["node"])
        # a node answering on a whole-key topic (ar-11) tells us its key: keep it on a
        # device we already have, so its next command goes to the topic it listens on
        if entry.get("key") and entry["node"] in known:
            d = store.device(entry["node"])
            if d and d.get("key") != entry["key"]:
                store.update_device(entry["node"], key=entry["key"])
        entry["outcome"] = outcome_line(envelope.Result(entry["node"], 0, entry["code"],
                                                        transport.DISCOVERY_COMMAND, entry["reply"]))
        entry["name"] = ""
        entry["broker"] = config["broker"]
    if found:
        # A second read for the names, which only firmware that admits `get name` answers;
        # the rest stay unnamed and are named by hand.
        try:
            _p, names = transport.send(config, store.seed(),
                                       envelope.command_topic(region), "get name",
                                       nodes_to_hear=[e["node"] for e in found],
                                       keys={e["node"]: e["key"] for e in found if e.get("key")},
                                       wait_secs=min(10, wait_secs or config.get("wait_secs", 20)), script=script)
        except transport.BrokerError:
            names = {}
        for entry in found:
            r = names.get(entry["node"])
            if r is not None and r.ok and r.reply:
                entry["name"] = mcc3.printable(r.reply.lstrip("> ")).strip()[:40]
    return found


def adopt(store, entry, name="", own_name=False):
    """Remember a discovered node; unnamed until you name it, since the old plane carries no
    name (a name-plus-number is used if the name is taken). A node found by its alive has a
    whole key and no region: mcc3 needs none. `own_name`: the name is the
    one the node gave itself, so it does not win over one you gave it in another tool."""
    name = mcc3.printable(name or "").strip()
    base, n = name, 2
    while name and any(d["name"].lower() == name.lower() for d in store.devices()):
        name = f"{base}-{n}"
        n += 1
    added = store.add_device(name, entry["node"], entry.get("region") or "", "found by discovery",
                             key=entry.get("key"), own_name=own_name)
    if own_name and name != base:
        added = store.update_device(added["node"], node_name=base)       # the form tells what the node calls itself
    if entry.get("alive"):
        added = store.update_device(added["node"], alive=entry["alive"])
    return added


# -- discovery from alive (mcc3, IATA-2 §6) ------------------------------------------------

ALIVE_STATES = {"ours": "online", "empty": "offline", "foreign": "not-yours"}


def at_run_line(run):
    """One `at` run from an alive message (lou-23): `at #12 ran 2026-12-16 03:00: OK`."""
    when = datetime.datetime.fromtimestamp(run["ran"]).strftime("%Y-%m-%d %H:%M") if run["ran"] else "?"
    return f"at #{run['id']} ran {when}: {run['text']}"


def _alive_record(fields, state, at):
    rec = {"state": state, "at": datetime.datetime.fromtimestamp(at).replace(microsecond=0).isoformat(sep=" ")}
    if fields:
        rec.update({k: fields[k] for k in ("boot", "sequence", "uptime", "clock", "last_counter", "interval",
                                           "flags", "mesh", "fingerprint", "version", "region", "name")})
        rec["old_scheme"] = bool(fields["flags"] & 1)
        rec["relay"] = bool(fields["flags"] & mcc3.ALIVE_FLAG_RELAY)     # it relays for its owner
        rec["battery_mv"] = fields.get("battery_mv")                     # lou-21; None: no reading
        rec["at_results"] = fields.get("at_results") or []               # lou-23: the last at runs that fit
    return rec


def discover_alive(store, wait_secs=None, progress=None, add=False, client_factory=None, observer_name=None):
    """Your nodes, wherever they are, from the retained alive messages: every `mcc/alive/<KEY>`
    is tried with your command key (the shared secret per node cached beside the key), and
    those that open are yours. A device you have whose alive is empty is offline; one whose
    alive no longer opens is no longer yours (rekeyed). Reads only; nothing is published.

    On the same connection, the shared node store (`mcc/node/<KEY>`, lou-21): a node without
    Wi-Fi that announced itself over the mesh, heard by any lou-21 Observer, is listed with the
    state `heard`, and added as a mesh-only device with `add` (`_announced`, below). Each entry
    is tried once per (boot, sequence) (`store.tried`); a node you forgot after the store found
    it is not added again (`store.hidden`). `observer_name(key)` names a stranger's Observer
    (Beacon); None leaves it unnamed.

    Returns `[{node, key, name, version, state, known_as, added, alive}]`, sorted by name; a
    heard node's entry has `heard` and `catchers` in place of an alive."""
    config = store.config()
    seed = store.seed()
    cache = store.ecdh_cache()
    before = len(cache)
    entries = {}
    seen = plane.scan(config, seed, cache, wait_secs=wait_secs or min(10, config.get("wait_secs", 20)),
                      progress=progress, client_factory=client_factory, store=store, nodes=entries)
    tried = store.tried()
    was = dict(tried)
    announced = {}
    for key, payload in sorted(entries.items()):
        if seen.get(key, ("",))[0] == "ours":
            continue                    # a node with an alive message of its own needs no announce
        try:
            entry = mcc3.open_node_entry(payload)
        except mcc3.Refused:
            continue
        stamp = f"{entry['boot']}.{entry['sequence']}.{entry['report']}"
        if tried.get(key) == stamp:
            continue                    # tried before, not yours
        if tried.get(key) == stamp + "!":
            announced[key] = {"again": True, "catchers": entry["catchers"]}     # yours: the catchers may have moved
            continue
        opened = plane.open_node(seed, cache, key, payload)
        tried[key] = stamp + ("!" if opened else "")
        if opened:
            announced[key] = opened
    if tried != was:
        store.save_tried(tried)
    if len(cache) != before:
        store.save_ecdh_cache(cache)
    by_key = {(d.get("key") or "").upper(): d for d in store.devices() if d.get("key")}
    removed = store.hidden()            # the owner removed them: heard again, they stay out until added back
    found = []
    for key, (state, fields, at) in seen.items():
        d = by_key.get(key)
        if d is None and state == "ours":       # a device kept by its id alone: its alive gives the key
            d = next((x for x in store.devices() if x["node"] == key[:envelope.NODE_HEX_LEN]
                      and not x.get("key")), None)
            if d is not None:
                d = store.update_device(d["node"], key=key)
        if state != "ours" and d is None:
            continue                    # someone else's node, or one we never had: nothing to say
        rec = _alive_record(fields, ALIVE_STATES[state], at)
        if d is not None:
            old = d.get("alive") or {}
            if state == "ours" and old.get("state") == "online" and not plane.newer(fields, old):
                rec = old               # stale: a replay of an older message
            elif state != "ours":
                rec = dict(old, state=rec["state"], at=rec["at"])
            store.update_device(d["node"], alive=rec)
        entry = {"node": key[:envelope.NODE_HEX_LEN], "key": key, "name": (fields or {}).get("name", ""),
                 "version": (fields or {}).get("version", ""), "state": rec["state"],
                 "known_as": None if d is None else (d.get("name") or d["node"]), "added": False, "alive": rec}
        if add and d is None and store.device(entry["node"]) is None and entry["node"] not in removed:
            adopt(store, {"node": key, "key": key, "region": "", "alive": rec}, entry["name"], own_name=True)
            entry["added"] = True
        found.append(entry)
    found += _announced(store, seed, cache, entries, announced, add, observer_name)
    return sorted(found, key=lambda e: (e["name"] or e["node"]).lower())


def _iso(at):
    return datetime.datetime.fromtimestamp(at).replace(microsecond=0).isoformat(sep=" ")


# -- a node just added (W-75) -------------------------------------------------------------------

CHECK_HISTORY_WAIT_SECS = 10.0
NEVER_SEEN_ADVICE = ("on the node, over serial or its console: remote control on (set cmd on), your key as its owner "
                     "key (set cmd.pubkey <your key>; 'mccontrol key' prints it), and Wi-Fi with MQTT working. "
                     "'mccontrol discover' finds it once its alive comes")


def _age(at, now):
    from .directory import ago             # directory imports this module
    return ago(_iso(at), datetime.datetime.fromtimestamp(now))


@plane.run()             # one connection for the look and the two reads
def check_added(store, device, wait_secs=None, progress=None, script=None, client_factory=None, now=None):
    """What can be learnt of a node just added, at no cost on the air (W-75). Its alive is looked
    up on the command server, the retained one first, then the server's sealed history (and its
    entry in the shared node store): "last seen <age>" or "never seen". A node whose alive was
    seen gets one `ver`, over MQTT only; a good answer gets one `get sensors`. One try each, no
    loop. A node never seen, or seen only by its announce over the mesh (no Wi-Fi), gets no
    command at all: never one over the mesh or a relay from here.

    Returns `{node, name, seen, last_seen, outcome, ver, sensors, sent, lines}`: `seen` one of
    `online`, `offline`, `not-yours`, `history`, `heard`, `never`, `unknown` (the command server
    could not be reached), `skipped` (no whole key: lou-19 and older); `outcome` one of `never`,
    `heard`, `silent`, `refused`, `answered`, `unknown`, `skipped`; `sent` the commands sent."""
    name = device.get("name") or device["node"]
    out = {"node": device["node"], "name": name, "seen": "skipped", "last_seen": None, "outcome": "skipped",
           "ver": None, "sensors": None, "sent": [], "lines": []}
    key = (device.get("key") or "").upper()
    if len(key) != 64 or (faked(script) and client_factory is None):     # a scripted broker has no alive to read
        return out
    config, seed, cache = store.config(), store.seed(), store.ecdh_cache()
    before = len(cache)
    now = time.time() if now is None else now
    lines = out["lines"]
    try:
        alive, entry = plane.retained(config, seed, cache, key, wait_secs=plane.RETAINED_WAIT_SECS,
                                       client_factory=client_factory, store=store)
        state, fields = alive or (None, None)
        alive_at = heard_at = None
        if state == "ours":
            clock = fields.get("clock") or 0
            alive_at = clock if 0 < now - clock < history.DROP_AFTER_SECS else now
        elif state != "foreign":
            got, _state = plane.fetch_history(config, [key], 0, wait_secs=CHECK_HISTORY_WAIT_SECS,
                                              progress=progress, client_factory=client_factory, store=store)
            for raw in got.get(key, []):
                at, kind, opened, _f = plane.open_record(seed, cache, key, raw)
                if opened == "ours" and kind == "alive":
                    alive_at = max(alive_at or 0, at)
                elif opened == "ours" and kind == "announce":
                    heard_at = max(heard_at or 0, at)
            if heard_at is None and entry is not None and entry.get("clock"):
                heard_at = entry["clock"]
    except transport.BrokerError as exc:
        out.update(seen="unknown", outcome="unknown")
        lines.append(f"{name}: could not look it up on the command server ({exc}); it is added, nothing was sent")
        return out
    finally:
        if len(cache) != before:
            store.save_ecdh_cache(cache)
    if state is not None:
        store.update_device(device["node"], alive=_alive_record(fields, ALIVE_STATES[state], now))
    seen_alive = state in ("ours", "foreign") or alive_at is not None or state == "empty"
    if state == "ours":
        out["seen"] = "online"
        lines.append(f"{name}: last seen {_age(alive_at, now)}, online (its alive opens with your key)")
    elif state == "foreign":
        out["seen"] = "not-yours"
        lines.append(f"{name}: seen now, but its alive does not open with your key: its owner key is another one")
    elif alive_at is not None:
        out["seen"] = "offline" if state == "empty" else "history"
        lines.append(f"{name}: last seen {_age(alive_at, now)}" + (", offline now" if state == "empty" else ""))
    elif state == "empty":
        out["seen"] = "offline"
        lines.append(f"{name}: seen before, offline now; the command server keeps no time for it")
    if alive_at is not None:
        out["last_seen"] = _iso(alive_at)
    if not seen_alive or firmware.device_mesh_only(store.device(device["node"]) or device):
        if heard_at is not None or firmware.device_mesh_only(device):
            out.update(seen="heard", outcome="heard", last_seen=_iso(heard_at) if heard_at else None)
            lines.append(f"{name}: " + (f"last heard over the mesh {_age(heard_at, now)}, by its announce; " if heard_at
                                         else "mesh only; ")
                         + "it has no Wi-Fi, so nothing is sent by itself. Send to it --via mesh or through a relay "
                           "when you choose to")
        else:
            out.update(seen="never", outcome="never")
            lines += [f"{name}: never seen: no alive of it on the command server, now or in its history. "
                      "Nothing was sent.", f"{'':12} check {NEVER_SEEN_ADVICE}"]
        return out
    replies = {}
    for command in ("ver", "get sensors"):
        fresh = store.device(device["node"]) or device
        out["sent"].append(command)
        _t, _p, got, _l = _send_mcc3(store, config, command, fresh, False, wait_secs, progress, script)
        r = got.get(device["node"])
        if r is None or not r.ok:
            out["outcome"] = "silent" if r is None else "refused"
            lines.append(f"{'':12} {command}: {outcome_line(r, fresh.get('ver'))}"
                         + ("; nothing more is sent. It may be offline, or its owner key is not yours"
                            if r is None else "; nothing more is sent"))
            break
        replies[command] = mcc3.printable((r.reply or "").lstrip("> ")).strip()
        if command == "ver" and replies[command]:
            store.update_device(device["node"], ver=replies[command][:60])
    else:
        out["outcome"] = "answered"
    out["ver"], out["sensors"] = replies.get("ver"), replies.get("get sensors")
    if out["ver"] is not None:
        lines.append(f"{'':12} version {out['ver'] or '(empty)'}")
    if out["sensors"] is not None:
        lines.append(f"{'':12} sensors {out['sensors'] or '(none)'}")
    return out


# A node without Wi-Fi that announces itself does so every 12 or 23 hours: with no newer
# announce for this long it is silent.
ANNOUNCE_SILENT_HOURS = 48


def catcher_rows(catchers, devices, names):
    """What a device keeps of the Observers that caught its announces (the store's two lists):
    one row each, named where known, the SNR in dB, the time by the command server's clock."""
    mine = {(d.get("key") or "").upper(): d for d in devices if d.get("key")}
    return [{"key": c["key"], "node": c["key"][:envelope.NODE_HEX_LEN],
             "name": (mine[c["key"]].get("name") or mine[c["key"]]["node"]) if c["key"] in mine else names.get(c["key"], ""),
             "at": _iso(c["arrival"]), "snr": c["snr"] / 4, "hops": c["hops"], "via": c["via"], "list": c["list"]}
            for c in catchers]


def catcher_hops(c):
    """The hops an announce travelled to its catcher: a zero-hop state packet travelled none."""
    return 0 if c["via"] == mcc3.VIA_ZERO_HOP else c["hops"]


RELAY_DEMOTE_AFTER = 2          # relays in a row with no answer that move one to the end of the list


def rank_catchers(device, devices):
    """The Observers that caught `device`'s announces, one row each (its best report): your own
    first, then the fewest hops, then the best SNR; those demoted for this node (two relays in a
    row with no answer) last. Each row gains `own` and `demoted`."""
    mine = {(d.get("key") or "").upper() for d in devices if d.get("key")}
    misses = device.get("relay_misses") or {}
    best = {}
    def order(c):
        return catcher_hops(c), -c["snr"], c["list"], -(_when(c.get("at")) or 0)
    for c in device.get("catchers") or []:
        if c["key"] == (device.get("key") or "").upper():
            continue
        if c["key"] not in best or order(c) < order(best[c["key"]]):
            best[c["key"]] = c
    rows = [dict(c, own=c["key"] in mine, demoted=int(misses.get(c["node"]) or 0) >= RELAY_DEMOTE_AFTER)
            for c in best.values()]
    return sorted(rows, key=lambda c: (c["demoted"], not c["own"]) + order(c))


def _heard_record(fields, rows, devices):
    """What a device keeps of its newest announce: what it said, who heard it (the best catcher
    of the newest announce) and when, by the command server's clock."""
    ranked = rank_catchers({"catchers": [r for r in rows if r["list"] == 0]}, devices) or rank_catchers(
        {"catchers": rows}, devices)
    by = ranked[0] if ranked else {}
    rec = {"at": by.get("at"), "at_read": False, "by": by.get("node", ""), "by_key": by.get("key", ""),
           "by_name": by.get("name", ""), "snr": by.get("snr"), "hops": by.get("hops"), "via": by.get("via"),
           "battery_mv": fields.get("battery_mv") or None}          # 0: the board cannot read it
    rec.update({k: fields[k] for k in ("boot", "sequence", "uptime", "clock", "last_counter", "flags", "version", "name",
                                       "report") if k in fields})
    return rec


def _announced(store, seed, cache, entries, announced, add, observer_name):
    """The discovery entries for the nodes found in the shared store, `{KEY: opened entry}`. A
    device you have keeps the newest (boot, sequence) as its `heard` and the Observers that
    caught it as its `catchers`; one you do not have is added with `add`, as a mesh-only device
    under the name it announced, unless you forgot it before. A name you gave is never replaced."""
    found = []
    names = {}
    hidden = store.hidden()
    for key, entry in announced.items():
        node = key[:envelope.NODE_HEX_LEN]
        devices = store.devices()
        d = next((x for x in devices if (x.get("key") or "").upper() == key
                  or (x["node"] == node and not x.get("key"))), None)
        if d is None and any(x["node"] == node for x in devices):
            continue                    # the same first 8 characters, another key
        if entry.get("again") and d is None:        # yours, not in the list: open it again to list it
            entry = plane.open_node(seed, cache, key, entries[key])
            if entry is None:
                continue
        mine = {(x.get("key") or "").upper() for x in devices if x.get("key")}
        for c in entry["catchers"]:                 # a stranger's Observer: its name from Beacon, once a discover
            if c["key"] in names or c["key"] in mine:
                continue
            known = next((x for x in (d or {}).get("catchers") or [] if x["key"] == c["key"] and x.get("name")), None)
            names[c["key"]] = known["name"] if known else ""
            if not known and observer_name:
                try:
                    names[c["key"]] = mcc3.printable(observer_name(c["key"]) or "")[:40]
                except Exception:       # noqa: BLE001 -- a name is a nicety; Beacon may be away
                    pass
        rows = catcher_rows(entry["catchers"], devices, names)
        if entry.get("again"):
            if rows != (d.get("catchers") or []):
                heard = dict(d.get("heard") or {})
                who = _heard_record({}, rows, devices)
                heard.update({k: who[k] for k in ("at", "by", "by_key", "by_name", "snr", "hops", "via")})
                d = store.update_device(d["node"], catchers=rows, heard=heard)
            h = d.get("heard") or {}
            found.append({"node": node, "key": key, "name": h.get("name", ""), "version": h.get("version", ""),
                          "state": "heard", "known_as": d.get("name") or d["node"], "added": False, "alive": None,
                          "heard": h, "catchers": d.get("catchers")})
            continue
        rec = _heard_record(entry, rows, devices)
        added = False
        if d is not None:
            if plane.newer(entry, d.get("heard")):
                more = {} if d.get("key") else {"key": key}
                if d.get("mesh_only") is None and not d.get("alive"):
                    more["mesh_only"] = True        # it announced: an image without Wi-Fi
                if not d.get("ver") and entry["version"]:
                    more["ver"] = entry["version"]  # what it announced, until a `ver` says more
                d = store.update_device(d["node"], heard=rec, catchers=rows, **more)
            else:
                rec = d["heard"]        # stale: the store holds an older one than we have
        elif add and node not in hidden and store.device(node) is None:
            adopt(store, {"node": key, "key": key, "region": ""}, entry["name"], own_name=True)
            store.update_device(node, heard=rec, catchers=rows, mesh_only=True,
                                **({"ver": entry["version"]} if entry["version"] else {}))
            added = True
        found.append({"node": node, "key": key, "name": entry["name"], "version": entry["version"],
                      "state": "heard", "known_as": None if d is None else (d.get("name") or d["node"]),
                      "added": added, "alive": None, "heard": rec, "catchers": rows})
    return found


# -- the owner's node book (W-42) ----------------------------------------------------------
# The devices with a whole key, as the book has them, merged with the book on the command server
# on one connection: read, merge, take the merge into the store, write it back only when it
# differs, at most once a minute. Nothing is sent on the air.

# MCCONTROL_BOOK_AUTO=off stops the reads and writes made on their own (the tests set it, and a
# scripted broker stops them too), so nothing reaches a command server by accident.
BOOK_READ_AFTER_SECS = 300      # the terminal tool reads again when the last read is older
BOOK_WRITE_GAP_SECS = 60
BOOK_REWRITE_DAYS = 30          # the server clears a book not written for 180 days
BOOK_NOTICE = ("your node list is kept sealed on the command server so your other mccontrol and Home Assistant "
               "see it; only your key opens it ('mccontrol book off' to stop)")
_book_lock = __import__("threading").Lock()


def _relay_keys(devices):
    """8 hex -> whole key, from your devices and the Observers that caught them."""
    out = {}
    for d in devices:
        for c in d.get("catchers") or []:
            if c.get("key"):
                out.setdefault(c["key"][:envelope.NODE_HEX_LEN], c["key"].upper())
    out.update({d["node"]: d["key"].upper() for d in devices if d.get("key")})
    return out


def _device_fields(d, keys):
    """A device's book fields, `{name: [value, t]}` and the per-relay maps."""
    at = d.get("book_at") or {}
    f = {}
    for field, name in _store.BOOK_FIELDS.items():
        value = d.get(field)
        if field == "name" and not value and not at.get(field) or field in ("ver", "mesh_only") and value is None \
                or field == "relay_choice" and field not in d:
            continue
        f[name] = [value, int(at.get(field) or 0) or (_store.UNDATED_NAME_AT if field == "name" else 0)]
    if at.get("cleared") and f.get("name", ["", 0])[1] < _store.UNDATED_NAME_AT:
        f["name"] = ["", int(at["cleared"])]    # the node's own name stands in here only
    if d.get("relay_hears"):
        f["relayHears"] = dict(d["relay_hears"])
    paths = {}
    for relay, p in (d.get("relay_paths") or {}).items():
        key = p.get("key") or keys.get(relay)
        if key:
            paths[key] = [{"len": p["len"], "path": p["path"].lower()}, _store.epoch_of(p.get("at"))]
    for relay, t in (d.get("relay_paths_gone") or {}).items():
        key = keys.get(relay)
        if key and key not in paths:
            paths[key] = [None, t]
    if paths:
        f["relayPaths"] = paths
    return f


def _date_names(doc):
    """`doc` with a time on the owner's names that have none, so that they win over a name a node
    gave itself (`_store.OWN_NAME_AT` and just after) and yield to every name given since."""
    nodes = dict(doc["nodes"])
    for key, e in nodes.items():
        got = (e.get("f") or {}).get("name")
        if book._stamped(got) and got[1] == 0 and isinstance(got[0], str) and got[0]:
            nodes[key] = {**e, "f": {**e["f"], "name": [got[0], _store.UNDATED_NAME_AT]}}
    return {**doc, "nodes": nodes}


def book_local(store):
    """The book as this store has it: the last merge, with the owner's adds and removals since,
    and each device's fields over it (the newer stamp wins, as in any merge)."""
    devices = store.devices()
    keys = _relay_keys(devices)
    kept = _date_names(store.book_state()["doc"])
    local = book.empty()
    for d in devices:
        key = (d.get("key") or "").upper()
        if key:                         # a device from before the book is added as of when you added it
            added = None if key in kept["nodes"] else _store.epoch_of(d.get("added")) or None
            local["nodes"][key] = {"added": added, "removed": None, "f": _device_fields(d, keys)}
    return book.merge(kept, local)


def _wins(remote, local_value, local_t):
    return (remote[1], book.canonical(remote[0])) > (local_t, book.canonical(local_value))


def _make_room(store, node, got):
    """The owner's name for `node` in the book is free here: another node that shows it only because it
    says so itself gives way."""
    if not book._stamped(got) or not isinstance(got[0], str) or not got[0] or got[1] < _store.UNDATED_NAME_AT:
        return
    for x in store.devices():
        if x["node"] != node and _store.stands_in(x) and x["name"].lower() == got[0].lower():
            store.update_device(x["node"], name="", _from_book={"name": int(x["book_at"].get("cleared") or 0)})


def book_take(store, merged):
    """The merged book into the store: a listed node you do not have is added (named when the
    name is free); a newer field replaces yours; a node removed in the book is forgotten here."""
    for key, e in merged["nodes"].items():
        node = key[:envelope.NODE_HEX_LEN]
        devices = store.devices()
        d = next((x for x in devices if (x.get("key") or "").upper() == key), None)
        if d is None and any(x["node"] == node for x in devices):
            continue                    # the same 8 characters, another key or one kept without its key
        f = e.get("f") or {}
        if not book.listed(e):
            if d is not None:
                store.remove_device(d["node"], _from_book=True)
            continue
        _make_room(store, node, f.get("name"))
        devices = store.devices()
        if d is None:
            name = f.get("name", ["", 0])[0] if book._stamped(f.get("name")) else ""
            name = name if isinstance(name, str) and not any(
                x["name"].lower() == name.lower() for x in devices) else ""
            d = store.add_device(name[:40], key, "", "", key=key,
                                 _from_book={"name": f["name"][1]} if name else {})
        at = d.get("book_at") or {}
        changes, stamps = {}, {}
        for field, name in _store.BOOK_FIELDS.items():
            got = f.get(name)
            if not book._stamped(got) or not _wins(got, d.get(field), int(at.get(field) or 0)):
                continue
            value = got[0]
            if field == "name" and value == "" and _store.stands_in(d):
                continue                    # cleared elsewhere: the node's own name may stay on the screen
            if field == "name" and (not isinstance(value, str) or value and any(
                    x["name"].lower() == value.lower() and x["node"] != d["node"] for x in store.devices())):
                continue
            if field == "ver" and not isinstance(value, str) or field == "mesh_only" and value not in (True, False, None):
                continue
            changes[field], stamps[field] = value, got[1]
        hears = dict(d.get("relay_hears") or {})
        for relay, got in (f.get("relayHears") or {}).items():
            if book._stamped(got) and (relay not in hears or book._newer(got, hears[relay]) is got):
                hears[relay] = got
        if hears != (d.get("relay_hears") or {}):
            changes["relay_hears"] = hears
        paths, gone = dict(d.get("relay_paths") or {}), dict(d.get("relay_paths_gone") or {})
        for relay, got in (f.get("relayPaths") or {}).items():
            if not book._stamped(got) or len(relay) != 64:
                continue
            r8 = relay[:envelope.NODE_HEX_LEN]
            mine = paths.get(r8)
            t = _store.epoch_of(mine.get("at")) if mine else gone.get(r8, -1)
            if got[1] <= t:
                continue
            value = got[0]
            if value is None:
                paths.pop(r8, None)
                gone[r8] = got[1]
            elif isinstance(value, dict) and isinstance(value.get("len"), int) and isinstance(value.get("path"), str):
                paths[r8] = {"len": value["len"], "path": value["path"].upper(), "at": _store.iso_of(got[1]), "key": relay}
        if paths != (d.get("relay_paths") or {}):
            changes["relay_paths"] = paths
        if gone != (d.get("relay_paths_gone") or {}):
            changes["relay_paths_gone"] = gone
        if changes:
            store.update_device(d["node"], _from_book=stamps, **changes)


def book_due(store, now=None):
    """Whether a sync has something to do: the last read is old, or a change waits and may go."""
    now = time.time() if now is None else now
    if os.environ.get("MCCONTROL_BOOK_AUTO", "on") == "off" or faked() or not store.has_key() \
            or not store.book_on():
        return False
    state = store.book_state()
    # a stamp ahead of now is from a clock that was: due, or the book would wait until the clock is there
    return not 0 <= now - state["last_sync"] <= BOOK_READ_AFTER_SECS or (
        state["dirty"] and not 0 <= now - state["last_write"] < BOOK_WRITE_GAP_SECS)


def book_sync(store, now=None, client_factory=None, notice=True):
    """Read, merge, take and (when it differs, at most once a minute) write the book, on one
    connection. `{state, nodes, removed, counter, notice}`: state `off`, `written`, `unchanged`,
    `waiting` (a change waits for the minute) or `too-big` (nothing written; the owner is told)."""
    now = int(time.time() if now is None else now)
    config = store.config()
    if not store.book_on():
        return {"state": "off", "nodes": None, "removed": None, "counter": None, "notice": None}
    seed = store.seed()
    with _book_lock, plane.run():
        got = plane.read_book(config, seed, client_factory=client_factory, store=store)
        remote_counter, remote = got if got else (None, None)
        seen = store.book_state()["changes"]
        merged = book.merge(book_local(store), _date_names(remote)) if remote else book_local(store)
        book_take(store, merged)
        state = store.book_state()
        last_counter, last_write = max(state["last_counter"], remote_counter or 0), state["last_write"]
        differs = book.differs(merged, remote) if remote else bool(merged["nodes"])
        try:
            out = book.prune(dict(merged, at=now, by="cli"), remote)
        except book.TooBig:      # here: another program's DEFLATE can be smaller
            out = None
        need = differs or (
            remote is not None and now - int(remote.get("at") or 0) > BOOK_REWRITE_DAYS * 86400)
        result = "unchanged"
        if need and 0 <= now - state["last_write"] < BOOK_WRITE_GAP_SECS:     # below 0: the clock was ahead then
            result = "waiting"
        elif need and out is None:
            result = "too-big"
        elif need:
            last_counter, last_write = max(now, last_counter + 1), now
            plane.write_book(config, seed, book.seal_book(seed, out, last_counter), client_factory=client_factory,
                             store=store)
            result = "written"
        with store.book_change() as state:      # read again: what the owner did while it was published is kept
            state.update(doc=book.merge(state["doc"], merged), last_sync=now, last_counter=last_counter,
                         last_write=last_write)
            if result != "too-big":
                state["dirty"] = result == "waiting" or state["changes"] != seen
            said = notice and not state["notice_shown"]      # said once, where someone reads it
            notice = BOOK_NOTICE if said else None
            state["notice_shown"] = state["notice_shown"] or said
    return {"state": result, "nodes": sum(book.listed(e) for e in merged["nodes"].values()),
            "removed": sum(not book.listed(e) for e in merged["nodes"].values()), "counter": last_counter,
            "notice": notice}


def book_quietly(store, now=None):
    """A sync when one is due, before or after a command; a failure never stops the command."""
    try:
        if book_due(store, now):
            return book_sync(store, now, notice=False)
    except (transport.BrokerError, OSError, _store.StoreError, envelope.EnvelopeError, ValueError):
        pass
    return None


def book_off(store, client_factory=None):
    """Switch the book off: the server's copy cleared with an empty retained message, then no
    more reading or writing."""
    plane.write_book(store.config(), store.seed(), "", client_factory=client_factory, store=store)
    with store.book_change() as state:
        state.update(on=False, dirty=False, last_write=0, last_sync=0)


def book_view(store):
    """What `mccontrol book show` and GET /book say."""
    out = {"on": store.book_on() if store.has_key() else True, "id": None, "last_sync": None, "last_write": None,
           "dirty": False, "nodes": []}
    if not store.has_key():
        return out
    state = store.book_state()
    doc = book.merge(book_local(store), state["doc"]) if out["on"] else state["doc"]
    out.update(id=book.book_ids(store.seed())[0][:8], dirty=bool(state["dirty"]),
               last_sync=_store.iso_of(state["last_sync"]) if state["last_sync"] else None,
               last_write=_store.iso_of(state["last_write"]) if state["last_write"] else None)
    for key, e in sorted(doc["nodes"].items()):
        name = (e.get("f") or {}).get("name")
        out["nodes"].append({"key": key, "name": name[0] if book._stamped(name) and isinstance(name[0], str) else "",
                             "listed": book.listed(e), "added": e.get("added"), "removed": e.get("removed")})
    return out
