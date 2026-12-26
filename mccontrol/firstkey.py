"""A node's first command key over an admin login, through your companion (W-45b; the web app's
W-45, `web/lib/jobs/firstkey.js`; design: planning/mccontrol/first-key-admin-login-design-20261125.md).

A keyless node opens no sealed command, so the key goes in as the repeater's own console takes it:
log in as its admin, `set cmd.pubkey <your key>`, `set cmd on`, and on an Observer image `reboot`.

    job = FirstKey(store, companion, spec, owner_key_hex, node_key_hex)
    await job.login(password)   {result: admin|guest|failed|silent, flood, left}
    await job.set_key()         {reply, ok, reason, need_reboot, others}
    await job.plane_on()        {reply, ok, reason, need_reboot, others}
    await job.reboot()          {others}            (a reboot answers nothing)

Each step runs once, when asked, and never repeats by itself. At most LOGINS logins per node in
WINDOW_SECS, counted on disk (each run of the tool is a new process): the repeater locks a sender
out for 10 minutes after 5 wrong ones, and wrong looks like lost (both are silence). The password
is a parameter of login() and nothing else: never kept, returned, logged or put in an error.
The password crosses only a link that is not a plain network one: serial, Bluetooth, or TCP to
this machine (an ssh -L tunnel); operator ruling 2026-11-30.
"""

import ipaddress
import re
import time

from . import mesh

LOGINS = 3
WINDOW_SECS = 10 * 60
MAX_PASSWORD = 15           # the companion and the repeater cut a password to 15 bytes
TRIES_FILE = "firstkey-tries.json"

# The firmware's answers to `set cmd.pubkey` and `set cmd on` (MqttControlLogic.h, MqttControl.cpp,
# MqttCommandHooks.cpp), as a reason word explained under the firmware's own line.
REFUSALS = [
    (r"^Err - a key is set", "keySet"),
    (r"^Err - the admin password is still the default", "defaultPassword"),
    (r"^Err - the admin password is under 8 characters", "shortPassword"),
    (r"^Err - the admin password equals the guest password", "guestPassword"),
    (r"^Err - use: set cmd\.pubkey", "badKey"),
    (r"^Err - no free slot", "noSlot"),
    (r"^Unknown command", "unknownCommand"),
]

EXPLAIN = {
    "keySet": "The node already has a command key. Replacing one is done on its serial console, or "
              "with a key replacement from the old key (mccontrol help rekey).",
    "defaultPassword": "The node refuses while its admin password is the default: change it first.",
    "shortPassword": "The node refuses while its admin password is under 8 characters.",
    "guestPassword": "The node refuses while its admin password equals the guest password.",
    "badKey": "The node did not take the key as written; this is a fault in mccontrol, please report it.",
    "noSlot": "The node has no free broker slot for the command plane: free one on its console.",
    "unknownCommand": "The node's firmware has no command plane: flash a lou image first.",
    "silent": "No answer. The command may still have run: check before trying again.",
    "other": "An answer mccontrol does not know.",
}


class FirstKeyError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code    # insecure | password | tries | order | key


def secure_link(spec):
    """True for a companion link the password may cross: serial, Bluetooth, or TCP to this machine."""
    kind, args = mesh.parse_spec(spec)
    if kind in ("serial", "ble"):
        return True
    host = str(args[0]).strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def password_problem(password):
    n = len(str(password or "").encode("utf-8"))
    if not n:
        return "empty"
    if n > MAX_PASSWORD:
        return "long"
    return None


def verdict_of(reply):
    text = str(reply or "").strip()
    if not text:
        return {"ok": False, "reason": "silent", "need_reboot": False}
    if re.match(r"^OK\b", text):
        return {"ok": True, "reason": None, "need_reboot": bool(re.search(r"reboot to apply", text, re.I))}
    for pattern, reason in REFUSALS:
        if re.match(pattern, text, re.I):
            return {"ok": False, "reason": reason, "need_reboot": False}
    return {"ok": False, "reason": "other", "need_reboot": False}


def _recent(store, node, now):
    book = store._read_json(store.root / TRIES_FILE, {})
    return book, [t for t in book.get(node, []) if now - t < WINDOW_SECS]


def logins_left(store, node_key_hex, now=None):
    now = time.time() if now is None else now
    _book, recent = _recent(store, node_key_hex.upper(), now)
    return max(0, LOGINS - len(recent))


def _count_login(store, node, now):
    book, recent = _recent(store, node, now)
    book = {k: [t for t in v if now - t < WINDOW_SECS] for k, v in book.items()}
    book[node] = recent + [now]
    store._write_json(store.root / TRIES_FILE, {k: v for k, v in book.items() if v})


class FirstKey:
    def __init__(self, store, companion, spec, owner_key_hex, node_key_hex, now=time.time):
        self.node = str(node_key_hex or "").upper()
        self.owner = str(owner_key_hex or "").upper()
        if not re.fullmatch(r"[0-9A-F]{64}", self.node):
            raise FirstKeyError("key", "the node's public key is 64 hex characters")
        if not re.fullmatch(r"[0-9A-F]{64}", self.owner):
            raise FirstKeyError("key", "there is no key of yours to give the node")
        self.store, self.companion, self.spec, self.now = store, companion, spec, now
        self.admin = self.key_set = False

    async def login(self, password):
        if not secure_link(self.spec):
            raise FirstKeyError("insecure", "an admin password crosses only a serial, Bluetooth or local "
                                            "(127.0.0.1, e.g. an ssh -L tunnel) link to the companion")
        problem = password_problem(password)
        if problem:
            raise FirstKeyError("password", f"the companion cuts a password to {MAX_PASSWORD} bytes"
                                if problem == "long" else "type the admin password")
        if not logins_left(self.store, self.node, self.now()):
            raise FirstKeyError("tries", f"{LOGINS} logins to this node in 10 minutes already: wait, a "
                                         "repeater locks a sender out after 5 wrong ones")
        _count_login(self.store, self.node, self.now())
        out = await self.companion.login(self.node, password)
        self.admin = out["result"] == "admin"
        return {"result": out["result"], "flood": out.get("flood"), "left": logins_left(self.store, self.node, self.now())}

    async def set_key(self):
        if not self.admin:
            raise FirstKeyError("order", "log in as the admin first")
        out = await self.companion.cli(self.node, f"set cmd.pubkey {self.owner}")
        v = verdict_of(out["reply"])
        self.key_set = v["ok"]
        return {"reply": out["reply"], **v, "others": out["others"]}

    async def plane_on(self):
        if not self.key_set:
            raise FirstKeyError("order", "set the key first")
        out = await self.companion.cli(self.node, "set cmd on")
        return {"reply": out["reply"], **verdict_of(out["reply"]), "others": out["others"]}

    async def reboot(self):
        if not self.key_set:
            raise FirstKeyError("order", "set the key first")
        out = await self.companion.cli(self.node, "reboot")
        return {"others": out["others"]}


async def run(store, companion, spec, node_key_hex, password, reboot=False, name=""):
    """The whole flow, each step once, stopping at the first refusal; then the node is remembered
    and the history says what was done (never the password). `reboot`: the owner's answer, asked
    before anything is sent, to rebooting when the node says the plane starts at the next restart.
    Returns {ok, need_reboot, rebooted, steps: [...], others: [...]}."""
    owner = store.public_key()
    steps, others = [], []
    result = {"ok": False, "need_reboot": False, "rebooted": False, "steps": steps, "others": others}
    await companion.open()
    try:
        job = FirstKey(store, companion, spec, owner, node_key_hex)
        login = await job.login(password)
        steps.append({"step": "login", "result": login["result"], "left": login["left"]})
        if login["result"] != "admin":
            return result
        out = None
        for step, call in (("set cmd.pubkey", job.set_key), ("set cmd on", job.plane_on)):
            out = await call()
            others.extend(out["others"])
            steps.append({"step": step, "reply": out["reply"], "ok": out["ok"], "reason": out["reason"],
                          "explain": EXPLAIN.get(out["reason"]) if out["reason"] else None})
            if not out["ok"]:
                return result
        result.update(ok=True, need_reboot=out["need_reboot"])
        if out["need_reboot"] and reboot:
            others.extend((await job.reboot())["others"])
            steps.append({"step": "reboot"})
            result["rebooted"] = True
    finally:
        await companion.close()
    node8 = job.node[:8]
    if store.device(node8) is None:
        store.add_device(name or "", node8, "", key=job.node)    # unnamed until you name it: the id stands in
    if not result["need_reboot"]:           # a plain OK: no Observer image, so no Wi-Fi road
        store.update_device(node8, mesh_only=True)
    store.record(node8, "first key set, via admin", f"mesh/{node8}", None,
                 note=f"key {owner[:8].upper()}...{owner[-4:].upper()}", road="mesh")
    return result
