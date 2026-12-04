"""The control plane's deny list, mirrored from the firmware.

Must match `mqttCtrlCommandDenied` and the admitted verbs in `mqttCtrlCommandAllowed`
(`src/helpers/MqttControlLogic.h` in the Observer auto-reply firmware, 2026-10-08). The
firmware is the authority: a node refuses what it refuses whatever this says. This copy
exists so the Send dialog and the command line can say *why* before signing, instead of
spending a command slot to be told `not-allowed`.

A node on firmware older than 2026-10-08 admits far less (an allowlist of fourteen
entries); it answers `not-allowed` to the rest, and the tool reports that as the node did.
"""

import re

# Families: the boundary rule (end of string, a space or a dot after the prefix).
DENIED_FAMILIES = (
    ("set prv.key", "identity: a changed key is a different node"),
    ("set public.key", "identity: a changed key is a different node"),
    ("set cmd", "the control plane itself: it would take the node off it"),
    ("get cmd.pubkey", "the command key"),
    # the same under their names before lou-20 (`mqtt.cmd.*`), for the nodes still on them
    ("set mqtt.cmd", "the control plane itself: it would take the node off it"),
    ("get mqtt.cmd.pubkey", "the command key"),
    ("set wifi.pwd", "a credential"), ("get wifi.pwd", "a credential"),
    ("set wifi.ssid", "which network the node is on"), ("get wifi.ssid", "which network the node is on"),
    ("set password", "a credential"), ("get password", "a credential"), ("password", "a credential"),
    ("set guest.password", "a credential"), ("get guest.password", "a credential"),
    ("set ro.password", "a credential"), ("get ro.password", "a credential"),   # MeshCore 1.19
    ("set alert.psk", "a credential"), ("get alert.psk", "a credential"),
    ("set bridge.secret", "a credential"), ("get bridge.secret", "a credential"),
    ("set snmp.community", "a credential"), ("get snmp.community", "a credential"),
    ("set mqtt.email", "ownership"), ("get mqtt.email", "ownership"),
    ("set mqtt.owner", "ownership"), ("get mqtt.owner", "ownership"),
    ("set owner.info", "ownership"), ("get owner.info", "ownership"),
    ("set tls", "TLS material"), ("get tls", "TLS material"), ("tls.bundletest", "serial-only"),
    ("get prv.key", "the private key"),
    ("erase", "destructive, no way back"),
    ("start", "the SoftAP paths (webconfig, hand-uploaded OTA) need someone at the node"),
    ("poweroff", "no way back from the road"), ("shutdown", "no way back from the road"),
    ("set bootloader.ver", "destructive"),
    ("set lat", "position is the owner's to publish, per node"), ("set lon", "position is the owner's to publish, per node"),
    ("get lat", "position is the owner's to publish, per node"), ("get lon", "position is the owner's to publish, per node"),
    ("set role", "the node's role"),
    ("set repeat", "the remote kill switch: how a leaked key would silence a region"),
    ("set freq", "the radio: a wrong value takes the node off the mesh"),
    ("set radio", "the radio: a wrong value takes the node off the mesh"),
    ("set tx", "the radio: a wrong value takes the node off the mesh"),
    ("set extra.sf", "the radio"), ("set dutycycle", "the radio"), ("tempradio", "the radio"),
    ("alert", "a transmission"),
    ("set advert.interval", "airtime"), ("set flood.advert.interval", "airtime"),
    ("time", "steps the clock that judges expiry"),
    ("log", "serial-only"), ("stats-core", "serial-only"), ("stats-packets", "serial-only"),
    ("stats-radio", "serial-only"), ("stats-radio-diag", "serial-only"),
)

# The secrets: denied by bare prefix, no boundary, as the firmware does.
DENIED_PREFIXES = (
    "get prv", "set prv", "get password", "set password", "get guest.password",
    "get ro.password", "set ro.password",
    "get wifi.pwd", "set wifi.pwd", "get alert.psk", "set alert.psk",
    "get bridge.secret", "set bridge.secret", "get snmp.community", "set snmp.community",
    "get cmd.pubkey", "set cmd", "get mqtt.cmd.pubkey", "set mqtt.cmd", "get tls", "set tls",
)

SLOT_CREDENTIAL_LEAVES = (".password", ".token", ".username")

# What a command must begin with; (text, exact).
VERBS = (
    ("set", False), ("get", False), ("region", False), ("trigger test", False),
    ("trigger private", False), ("neighbor.remove", False), ("sensor", False),
    ("gps", False), ("powersaving", False), ("clock", False),
    ("rekey", False),              # lou-20: a new command key offered by the one in use
    ("ver", True), ("reboot", True), ("clkreboot", True), ("neighbors", True),
    ("board", True), ("memory", True), ("clear stats", True), ("ota check", True),
    ("cmd ping", True),            # a ping to the broker and back (lou-20's name)
    ("mqtt.cmd ping", True),       # the same before lou-20 (ar-12)
    ("ota update", True),               # lou-19: one node at a time, see BROADCAST_REFUSED
    ("advert", True), ("advert.zerohop", True),   # lou-21: one remote advert per 30 minutes, the node's limit
    ("filter", False),             # lou-21: the forwarding filter, read, added and switched live
)

# What the broadcast topic refuses besides a transmit (`mqttCtrlBroadcastRefused`, lou-19):
# `ota update` and `reboot` (operator 2026-11-17) restart every node they reach, so one publish
# would take a region off the air at once. The node answers them `broadcast-transmit`, as it
# does a broadcast trigger.
BROADCAST_REFUSED = ("ota update", "reboot")
BROADCAST_REFUSED_WHY = ("it restarts the node, so it goes to one node at a time; "
                         "the firmware refuses it as a broadcast, and so does this")


def _boundary(text, prefix):
    if not text.lower().startswith(prefix.lower()):
        return False
    return len(text) == len(prefix) or text[len(prefix)] in " ."


def _slot_credential_read(text):
    low = text.lower()
    if not low.startswith("get mqtt") or len(low) < 10 or not low[8].isdigit():
        return False
    rest = low[9:]
    return any(rest.startswith(leaf) and (len(rest) == len(leaf) or rest[len(leaf)] in " .")
               for leaf in SLOT_CREDENTIAL_LEAVES)


def broadcast_refusal(command):
    """Why a command that travels to one node may not go to every node in a region, beyond
    a transmit (`envelope.is_transmit`), or None."""
    text = " ".join((command or "").split()).lower()
    return BROADCAST_REFUSED_WHY if text in BROADCAST_REFUSED else None


def refusal(command):
    """Why the firmware will refuse `command`, or None when it travels.

    The reason is for the person; the node says only `not-allowed`."""
    text = " ".join((command or "").split())
    if not text:
        return "an empty command"
    if "|" in text:
        return "'|' is the envelope's field separator; region put one name at a time"
    low = text.lower()
    if clock_step(text):
        return None                    # lou-21: a clock step on either road, either way (below)
    for prefix, why in DENIED_FAMILIES:
        if _boundary(text, prefix):
            return f"denied: {why}"
    for prefix in DENIED_PREFIXES:
        if low.startswith(prefix):
            return "denied: a secret"
    if _slot_credential_read(text):
        return "denied: a broker slot's credential"
    if low in ("set", "get"):
        return "names no setting"
    for verb, exact in VERBS:
        if (low == verb) if exact else _boundary(text, verb):
            return None
    return "not a command the control plane admits"


# -- the mesh road (OTM-1 firmware, lou-19; operator ruling 2026-11-16) ------------------------
#
# Over the mesh a command is encrypted to the node, so the road may repair a broken uplink: the
# Wi-Fi network and its password, and the command slot pointed at a broker
# (`mqttCtrlMeshAllowance`). Matched as the node's CLI matches, case and all, and only with a
# value: `set wifi.pwdx` and a bare `set wifi.ssid` stay denied. Everything else denied stays
# denied on both roads. `reboot`, to apply the repair, is admitted on both already.
MESH_ALLOWANCE_WITH_VALUE = ("set wifi.ssid ", "set wifi.pwd ", "set cmd on ", "set mqtt.cmd on ")
MESH_ALLOWANCE_EXACT = ("set cmd on", "set mqtt.cmd on")
# From lou-20 the mesh road also mends a clock that fell behind: `time <epoch>`, all digits, a
# time at or before the command's own expiry by an hour at most (`mqttCtrlMeshClockStep`). It is
# admitted on a mesh-only node too. From lou-21 over MQTT as well, and it sets the clock back as
# well as forward (operator 2026-11-30); lou-20 refuses it over MQTT (firmware.ARRIVED).
MESH_CLOCK_STEP = re.compile(r"time [0-9]{10}")
CLOCK_STEP_FLOOR = 1735689600     # 2025-01-01: an earlier time is no clock step, and stays denied


def clock_step(command):
    """Is `command` a whole clock step the firmware admits (`mqttCtrlMeshClockStep`)?"""
    text = command or ""
    return MESH_CLOCK_STEP.fullmatch(text) is not None and CLOCK_STEP_FLOOR <= int(text[5:]) <= 0xFFFFFFFF

# A mesh-only node (an `rc`/`arrc` image without the Observer bridge) has no Wi-Fi and no MQTT:
# the allowance repairs an uplink it has none of, and these need one
# (`mqttCtrlNeedsUplink`, matched whole, any case), as do the broker slots' settings: this prefix,
# a slot digit and a dot (`set mqtt1.preset ...`, not `set cmd`). The node answers them
# not-allowed (14).
NEEDS_UPLINK = ("ota check", "ota update", "cmd ping", "mqtt.cmd ping")
NEEDS_UPLINK_SLOT_PREFIX = "set mqtt"
MESH_ONLY_WHY = "a mesh-only node has no Wi-Fi or MQTT; the firmware refuses it there (not-allowed)"


def mesh_allowed(command):
    """Is `command` on the mesh road's repair allowance (with an uplink)?"""
    text = command or ""
    return (any(len(text) > len(p) and text.startswith(p) for p in MESH_ALLOWANCE_WITH_VALUE)
            or text in MESH_ALLOWANCE_EXACT)


def needs_uplink(command):
    text = " ".join((command or "").split()).lower()
    return (text in NEEDS_UPLINK or (text.startswith(NEEDS_UPLINK_SLOT_PREFIX)
                                     and re.match(r"[0-9]\.", text[len(NEEDS_UPLINK_SLOT_PREFIX):]) is not None))


def mesh_refusal(command, mesh_only=False):
    """Why the firmware will refuse `command` over the mesh road, or None when it travels.

    With an uplink the road admits the deny list's admissions and the repair allowance; on a
    mesh-only node the deny list in full, less what needs an uplink."""
    if clock_step(command):
        return None
    if mesh_only:
        if needs_uplink(command) or mesh_allowed(" ".join((command or "").split())):
            return f"denied: {MESH_ONLY_WHY}"
        return refusal(command)
    if mesh_allowed(" ".join((command or "").split())):
        return None
    return refusal(command)
