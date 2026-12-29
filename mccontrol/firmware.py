"""What each firmware version admits over the control plane.

The fleet runs several versions at once and will for months, so the command list must know,
per device, what would come back `not-allowed` before a command slot is spent finding out.
One table, oldest first; a device's `ver` reply is matched on its revision: `lou-N` from
lou-14 (`esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d`), `ar-N` before it
(`esp32s3-v1.17.1-ar-10-observer-42f48ce9`). One counter: lou-14 follows ar-13. A version the
table does not know, or none at all, is treated as the oldest: nothing is offered that an old
node would refuse.

From lou-14 the version also names the image's features (firmware docs/fork.md, TODO 22a
ruling 8): `ar` auto-reply, `rc` this command plane, `as` auto-scope, run together in that
order. Every release before lou-14 carried both auto-reply and the plane, so a version with
no feature token is `arrc`. Without `ar` a node refuses the triggers and the `autoreply`
settings as not-allowed (ruling 10); without `rc` it has no plane at all.

The sets are taken from the firmware's own history (`src/helpers/MqttControlLogic.h`):

  ar-10   the fourteen-entry allowlist the field runs (built at 42f48ce9): the auto-reply
          family, the two triggers, and ten reads. Not `region`, not `ver`, not `get name`.
  ar-11   the deny list of 2026-10-08 (621218cb) and `get stats` (2c079ed7): everything
          `denylist.refusal` admits. `region`, `ver` and `get name` arrived between the
          two on the same branch and ship with ar-11.
  ar-12   ar-11's and `cmd ping` (2026-10-10).
  ar-13   ar-12's, and the encrypted `v2` envelope (firmware TODO 17a): from here a command
          to one node is sent as v2, below it (and every broadcast) as v1.
  lou-14  ar-13's, less what the image's features leave out (above).
  lou-17  a command may hold UTF-8 (`set name SE-JKP-Väster`); before it, printable ASCII
          only, and the broker counted anything else as malformed toward a lockout.
  lou-19  lou-14's and `ota update`, to one node (operator 2026-11-17); before it denied.
          From lou-19 an `rc` image also takes the plane's commands over the mesh (OTM-1),
          and an `rc` image without the Observer bridge (no `-observer` in its version)
          takes them over the mesh alone: it is "mesh only".
  lou-23  `at`: a command held on the node to run at a set moment (L23-3).
          The reads `get crash`, `get mqtt.stacks`, `get mqtt.selfheal` (upstream) and `get stack`,
          the switch `set mqtt.selfheal on|off`, and `clear crash` (operator 2026-12-17).
"""
import re

from . import denylist

AR10 = (
    "set autoreply", "get autoreply", "trigger test", "trigger private",
    "get txdelay", "get direct.txdelay", "get rxdelay", "get af", "get cad", "get int.thresh",
    "get radio", "get repeat", "get flood.max", "get flood.max.unscoped",
)
AR10_FAMILIES = ("set autoreply", "get autoreply", "trigger test", "trigger private")

# (tag, number, admitted): admitted is a tuple of families/exact entries, or None for
# "everything the deny list admits". Oldest first.
ADMITTED = (
    ("ar-10", 10, AR10),
    ("ar-11", 11, None),
    ("ar-12", 12, None),
    ("ar-13", 13, None),
    ("lou-14", 14, None),
    ("lou-19", 19, None),
    ("lou-20", 20, None),
    ("lou-21", 21, None),
    ("lou-22", 22, None),
    ("lou-23", 23, None),
)

FEATURE_TOKENS = ("as", "ar", "rc", "asar", "asrc", "arrc", "asarrc",
                  "base")  # lou-25: none of the three. No node with it obeys the plane; its version is still read
# Every image before lou-14 had auto-reply and the plane, and said nothing about it.
FEATURES_BEFORE_LOU = "arrc"
# What a node without auto-reply refuses: the firmware's mqttCtrlCommandAllowed (T-08 of F06).
AUTOREPLY_FAMILIES = ("trigger", "set autoreply", "get autoreply")

# Commands the deny list admits that arrived after ar-11: the revision that admits each. A key is
# the command itself or, for a setting that takes a value, its name: `set announce.low 3600`
# falls under `set announce.low` (`arrived_in`).
ARRIVED = {"mqtt.cmd ping": 12, "cmd ping": 20, "ota update": 19,
           "get relay": 20, "get sensors": 20, "set relay off": 20, "set relay own": 20,
           "get cmd.mesh": 20, "get alive.interval": 20, "set relay any": 21, "get relay.guest": 21,
           "get announce.low": 21, "get announce.critical": 21,
           "set announce.low": 21, "set announce.critical": 21, "advert": 21, "advert.zerohop": 21,
           "time": 21,   # `time <epoch>` over MQTT (over the mesh from lou-20: denylist.MESH_CLOCK_STEP)
           "get cutoff": 21, "set cutoff": 21, "get watchdog": 21, "set watchdog": 21,
           "get advert.spread": 21, "set advert.spread": 21, "get advert.limit": 21, "set advert.limit": 21,
           "get clock.mesh": 21, "set clock.mesh": 21, "get retx": 21, "set retx": 21, "filter": 21,
           "region client-default": 22, "region beacon": 22,
           "at": 23, "get crash": 23, "get mqtt.stacks": 23, "get mqtt.selfheal": 23, "get stack": 23,
           "set mqtt.selfheal": 23, "clear crash": 23}  # `at`, `at cancel <counter>`, `at <epoch> <command>` (denylist.at_form)

# The first revision that opens a v2 envelope.
V2_FROM = 13

# The first revision that admits UTF-8 in a command (åäö in a name). The broker plugin that
# passes it must be live before any node runs it.
UTF8_FROM = 17

# The first revision whose `rc` image takes a signed command over the mesh (OTM-1).
MESH_FROM = 19

# The first revision that speaks mcc3, the plane keyed by the node and sealed to the owner
# (IATA-2): `mcc/cmd/<KEY>`, alive messages, the mesh road's 0xC2. lou-20 also keeps the old
# per-node IATA scheme; lou-19 and older speak only that.
MCC3_FROM = 20

# The first revision whose Observer image relays: it transmits its owner's mesh-road request
# to another node and returns the answer over MQTT (`set relay off|own`). From lou-21 it relays for
# anyone by default (`set relay any|own|off`, `set relay.guest <0-100>`).
RELAY_FROM = 20
# The first revision with `rekey` (a new command key offered by the one in use).
REKEY_FROM = 20
# The first revision whose image without Wi-Fi announces itself over the mesh, signed, and whose
# Observer image hands every valid announce it hears to the command server's shared node store
# (`mcc/seen/<KEY>`, kept on `mcc/node/<KEY>`). lou-20 does neither.
ANNOUNCE_FROM = 21


# The features follow the revision as a token of their own. A release candidate's revision
# ends in `rc` or `rcN` (`-lou-20rc-arrc-`), which is not the feature `rc`.
LOU_FEATURES = re.compile(r"-lou-\d+(?:rc\d*)?-([a-z]+)-")


def _text(version_text):
    """A version string in lower case. A node's alive names its version without the board and
    MeshCore prefix (`lou-20rc-arrc-observer-60407864`): read it as `-lou-...`, like `ver`'s."""
    text = (version_text or "").lower()
    if text.startswith("o-lou-"):
        # An Observer's alive from lou-22 names it with a leading `o-` and no `-observer`
        # (`o-lou-23rc2-asarrc-915d25df`, MqttControlV3.h): read it as `-lou-...-observer-<hash>`.
        head, _, tail = text[2:].rpartition("-")
        text = f"{head}-observer-{tail}" if head else text[2:] + "-observer"
    return "-" + text if text.startswith("lou-") else text


def revision(version_text):
    """The revision in a version string, or None: `-lou-N-` first, then `-ar-N-`.

    `-lou-` wins because an image with auto-reply alone reads `...-lou-14-ar-1a2b3c4d`,
    whose `-ar-` would otherwise give the hash's leading digits."""
    text = _text(version_text)
    for tag in ("-lou-", "-ar-"):
        at = text.find(tag)
        if at < 0:
            continue
        m = re.match(r"\d+", text[at + len(tag):])
        return int(m.group()) if m else None
    return None


def features(version_text):
    """The features a version names (`ar`, `rc`, `arrc`, ...). A version before lou-14
    names none and had both: `arrc`. A lou version whose token is not a combination in the
    fixed order is not trusted with any: ``""``."""
    text = _text(version_text)
    m = LOU_FEATURES.search(text)
    if m is None:
        return "" if "-lou-" in text else FEATURES_BEFORE_LOU
    return m.group(1) if m.group(1) in FEATURE_TOKENS else ""


def has(version_text, code):
    """Does the node's image carry the feature `code` (`ar`, `rc`, `as`)?"""
    token = features(version_text)
    return code in [token[i:i + 2] for i in range(0, len(token), 2)]


def entry_for(version_text):
    """The table row a version falls under: the newest row whose number it reaches; an
    unknown or missing version falls to the oldest row."""
    rev = revision(version_text)
    row = ADMITTED[0]
    if rev is None:
        return row
    for candidate in ADMITTED:
        if rev >= candidate[1]:
            row = candidate
    return row


def _boundary(text, prefix):
    if not text.lower().startswith(prefix):
        return False
    return len(text) == len(prefix) or text[len(prefix)] in " ."


def arrived_in(command):
    """The revision `command` arrived in: the newest of the ARRIVED keys it is or begins with
    (followed by a space or a dot), 0 for one that was always there."""
    low = " ".join((command or "").split()).lower()
    return max([n for key, n in ARRIVED.items() if _boundary(low, key)], default=0)


def _row_admits(row, command):
    text = " ".join((command or "").split())
    _tag, n, allowed = row
    if allowed is None:
        return denylist.refusal(text) is None and n >= arrived_in(text)
    low = text.lower()
    for entry in allowed:
        if entry in AR10_FAMILIES:
            if _boundary(text, entry):
                return True
        elif low == entry:
            return True
    return False


def admits(version_text, command):
    """Does a node on `version_text` admit `command`? Unknown versions are the oldest; a
    node without the plane admits nothing, and one without auto-reply none of its commands."""
    if not has(version_text, "rc"):
        return False
    text = " ".join((command or "").split())
    held = denylist.at_inner(text)          # lou-23: what an `at` holds is judged as itself
    if not has(version_text, "ar") and any(_boundary(held or text, f) for f in AUTOREPLY_FAMILIES):
        return False
    return _row_admits(entry_for(version_text), command)


# The sub-type byte of the private test request a node sends for `trigger private` and
# answers: 0x04 up to ar-13, 0xF0 from lou-14, with no overlap (TODO 22a ruling 20, a hard
# cut-off). The node builds the request; this only says which byte each side speaks.
PRIVATE_SUBTYPE_OLD = 0x04
PRIVATE_SUBTYPE = 0xF0
PRIVATE_SUBTYPE_FROM = 14


def private_subtype(version_text):
    """The private test sub-type a node on `version_text` sends and answers. Unknown: the
    oldest, 0x04."""
    rev = revision(version_text)
    return PRIVATE_SUBTYPE if rev is not None and rev >= PRIVATE_SUBTYPE_FROM else PRIVATE_SUBTYPE_OLD


def lacks(version_text, command):
    """The feature a node's image is built without that `command` belongs to -- "ar" for a
    trigger or an `autoreply` setting on an image without auto-reply, "rc" for anything on
    one without the plane -- or None. Such a command is not too new for the node: it does
    not exist there, and is hidden rather than offered for a later build (ruling 10)."""
    if not has(version_text, "rc"):
        return "rc"
    text = " ".join((command or "").split())
    text = denylist.at_inner(text) or text       # lou-23: what an `at` holds, as itself
    if not has(version_text, "ar") and any(_boundary(text, f) for f in AUTOREPLY_FAMILIES):
        return "ar"
    return None


def needs(command):
    """The oldest tag that admits `command`, or None when none does."""
    for row in ADMITTED:
        if _row_admits(row, command):
            return row[0]
    return None


def speaks_v2(version_text):
    """Does a node on `version_text` open the encrypted v2 envelope? Unknown: no."""
    rev = revision(version_text)
    return rev is not None and rev >= V2_FROM


def speaks_mcc3(version_text):
    """Does a node on `version_text` take mcc3 (lou-20 and later)? Unknown: no."""
    rev = revision(version_text)
    return rev is not None and rev >= MCC3_FROM


def relays(version_text):
    """Can a node on `version_text` carry a mesh-road request for its owner (lou-20 and later,
    an image on MQTT)? Unknown: no."""
    rev = revision(version_text)
    return rev is not None and rev >= RELAY_FROM and not mesh_only(version_text)


def admits_utf8(version_text):
    """Does a node on `version_text` take a command that is not plain ASCII? Unknown: no."""
    rev = revision(version_text)
    return rev is not None and rev >= UTF8_FROM


def speaks_mesh(version_text):
    """Does a node on `version_text` take the plane's commands over the mesh? True from lou-19
    with the plane, False when the version says otherwise, None when it is not known."""
    rev = revision(version_text)
    if rev is None:
        return None
    return rev >= MESH_FROM and has(version_text, "rc")


def mesh_only(version_text):
    """Is the image a mesh-only one: the plane (`rc`) without the Observer bridge, so no Wi-Fi
    and no MQTT? Only a lou version names its features; anything else is not. A lou-gdpr image
    (`-gdpr-` in `ver` and in its alive, from lou-24) is an Observer build."""
    text = _text(version_text)
    return "-lou-" in text and has(version_text, "rc") and "-observer" not in text and "-gdpr" not in text


def device_mesh_only(device):
    """A device's own `mesh_only` flag when set, else what its version says."""
    flag = (device or {}).get("mesh_only")
    return bool(flag) if flag is not None else mesh_only((device or {}).get("ver"))
