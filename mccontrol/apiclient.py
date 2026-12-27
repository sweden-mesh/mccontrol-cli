"""The client of the mccontrol API: one method per route, parsed JSON back.

This is the only module an interface imports from the package. It knows HTTP and the
routes in `api/openapi.json` (each method is named by its operationId), nothing of the
backend. A failure is an `ApiError(code, message, status)`; status 0 means the server could
not be reached.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

FINISHED = ("done", "failed", "cancelled")


class ApiError(Exception):
    def __init__(self, code, message, status, cautions=None):
        super().__init__(f"{message} ({code})")
        self.code, self.message, self.status = code, message, status
        self.cautions = cautions or []      # a 409 confirm_required: [{command, caution}]


def _q(ref):
    return urllib.parse.quote(str(ref), safe="")


def edited(device, **fields):
    """The fields an edit form changed: the rest of what it showed may be older than the store by now."""
    was = {**device, "name": shown_name(device)}
    return {k: v.strip() for k, v in fields.items() if v.strip() != (was.get(k) or "").strip()}


def shown_name(device):
    """What an edit form has in its name field: only a name the owner gave. A name the node gave itself is told
    beside the field (`own_name_lines`), so that typing it makes it the owner's and leaving the field empty changes nothing."""
    return "" if device.get("own_name") else device.get("name") or ""


def own_name_lines(device):
    """What the node calls itself, for the form; nothing when the owner named it. The list may have a number after
    the name, when another device had it already: `node_name` is what the node said last."""
    if not device.get("own_name"):
        return []
    return [f"The node calls itself {device.get('node_name') or device['name']}.", "Type a name to give it yours."]


def on_screen(text):
    """`text` as one row can show it: a line break (a region map is several lines) or another control character is a
    space. Curses would jump to the next row, or stop the program at a zero byte."""
    return "".join(c if c.isprintable() or c == JOINER else " " for c in text)


JOINER = "\u200d"           # holds the parts of one emoji together
CHARACTER = 0x200000        # added to a character's number, so that no curses key has the same one


def character(first, win, ungetch):
    """The key for a character that is not ASCII, whose first byte curses has just given: a terminal sends it as two
    to four bytes, and curses hands them over one by one. Bytes that are not a character give `first` back, which
    no screen has a use for; a key that came after them is put back with `ungetch`. Leaves `win` waiting for keys without a limit."""
    more = 1 if 0xC2 <= first <= 0xDF else 2 if 0xE0 <= first <= 0xEF else 3 if 0xF0 <= first <= 0xF4 else 0
    data = [first]
    win.timeout(300)        # they come together, or nearly so on a slow link; a lone byte is from a terminal without UTF-8
    try:
        while len(data) <= more:
            byte = win.getch()
            if not 0x80 <= byte <= 0xBF:
                if byte != -1:
                    ungetch(byte)
                return first
            data.append(byte)
    finally:
        win.timeout(-1)
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        return first
    return CHARACTER + ord(text) if text.isprintable() or text == JOINER else first


def typed(key):
    """The character a key types into a field, or "" for a key that types none."""
    return chr(key) if 32 <= key < 127 else chr(key - CHARACTER) if key >= CHARACTER else ""


class Client:
    def __init__(self, base_url, timeout=30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method, path, query=None, body=None, raw=False):
        """One request; the parsed JSON (or the text, with `raw`)."""
        query = {k: v for k, v in (query or {}).items() if v is not None}
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                err = json.loads(exc.read().decode("utf-8"))["error"]
                raise ApiError(err["code"], err["message"], exc.code, err.get("cautions")) from None
            except (ValueError, KeyError, TypeError):
                raise ApiError("http", f"{method} {path} answered {exc.code}", exc.code) from None
        except (urllib.error.URLError, OSError) as exc:
            why = getattr(exc, "reason", exc)          # host:port and the reason; never the secret path
            why = getattr(why, "strerror", None) or why
            where = urllib.parse.urlsplit(self.base_url).netloc
            raise ApiError("unreachable", f"the mccontrol API at {where} cannot be reached: {why}", 0) from None
        return text if raw else json.loads(text)

    # -- meta ----------------------------------------------------------------------------

    def openapi(self):
        return self.call("GET", "/openapi.json")

    def docs_page(self):
        return self.call("GET", "/docs", raw=True)

    # -- configuration and keys ----------------------------------------------------------

    def config(self):
        return self.call("GET", "/config")

    def set_config(self, **changes):
        return self.call("PATCH", "/config", body=changes)

    def key(self):
        return self.call("GET", "/key")

    def create_key(self, overwrite=False, seed=None, file=None, passphrase=None):
        body = {"overwrite": overwrite}
        for name, value in (("seed", seed), ("file", file), ("passphrase", passphrase)):
            if value is not None:
                body[name] = value
        return self.call("POST", "/key", body=body)

    def export_key(self, passphrase):
        return self.call("POST", "/key/backup", body={"passphrase": passphrase})

    # -- devices -------------------------------------------------------------------------

    def devices(self, sort=None, width=None):
        return self.call("GET", "/devices", {"sort": sort, "width": width})

    def add_device(self, node, region, name="", notes="", key=None):
        return self.call("POST", "/devices", body={"node": node, "region": region, "name": name, "notes": notes, "key": key})

    def adopt(self, node, region, key=None, name="", own_name=False):
        return self.call("POST", "/devices/adopt", body={"node": node, "region": region, "key": key, "name": name,
                                                            "own_name": own_name})

    def device(self, ref):
        return self.call("GET", f"/devices/{_q(ref)}")

    def edit_device(self, ref, **changes):
        return self.call("PATCH", f"/devices/{_q(ref)}", body=changes)

    def forget(self, ref):
        return self.call("DELETE", f"/devices/{_q(ref)}")

    def history(self, ref, limit=None):
        return self.call("GET", f"/devices/{_q(ref)}/history", {"limit": limit})

    def broadcast_history(self, limit=None):
        return self.call("GET", "/history", {"limit": limit})

    def reads(self, ref):
        return self.call("GET", f"/devices/{_q(ref)}/reads")

    def facts(self, ref):
        return self.call("GET", f"/devices/{_q(ref)}/facts")

    def device_commands(self, ref):
        return self.call("GET", f"/devices/{_q(ref)}/commands")

    def commands(self):
        return self.call("GET", "/commands")

    def check_command(self, command, device=None):
        return self.call("GET", "/commands/check", {"command": command, "device": device})

    def build_command(self, command, values):
        return self.call("POST", "/commands/build", body={"command": command, "values": list(values)})

    # -- tags and regions ----------------------------------------------------------------

    def tags(self):
        return self.call("GET", "/tags")

    def set_tags(self, nodes):
        return self.call("PUT", "/tags", body={"nodes": list(nodes)})

    def tag(self, devices=None, region=None):
        return self.call("POST", "/tags", body={"devices": list(devices or []), "region": region or ""})

    def untag(self, devices=None, region=None):
        return self.call("DELETE", "/tags", {"devices": ",".join(devices) if devices else None, "region": region})

    def invert_tags(self):
        return self.call("POST", "/tags/invert", body={})

    def regions(self):
        return self.call("GET", "/regions")

    def resolve_regions(self, text):
        return self.call("GET", "/regions/resolve", {"text": text})

    # -- groups ------------------------------------------------------------------------

    def list_groups(self):
        return self.call("GET", "/groups")

    def get_group(self, name):
        return self.call("GET", f"/groups/{_q(name)}")

    def create_group(self, name, devices=None):
        return self.call("POST", "/groups", body={"name": name, "devices": list(devices or [])})

    def delete_group(self, name):
        return self.call("DELETE", f"/groups/{_q(name)}")

    def group_add(self, name, devices):
        return self.call("POST", f"/groups/{_q(name)}/devices", body={"devices": list(devices)})

    def group_remove(self, name, devices):
        return self.call("DELETE", f"/groups/{_q(name)}/devices", {"devices": ",".join(devices)})

    # -- sets and shortcuts --------------------------------------------------------------

    def sets(self):
        return self.call("GET", "/sets")

    def filled_set(self, name, arg=None):
        return self.call("GET", f"/sets/{_q(name)}", {"arg": arg})

    def save_set(self, name, steps):
        return self.call("PUT", f"/sets/{_q(name)}", body={"steps": list(steps)})

    def remove_set(self, name):
        return self.call("DELETE", f"/sets/{_q(name)}")

    def shortcuts(self):
        return self.call("GET", "/shortcuts")

    def set_shortcuts(self, shortcuts):
        return self.call("PUT", "/shortcuts", body={"shortcuts": list(shortcuts)})

    # -- help ----------------------------------------------------------------------------

    def help_index(self, ui=None):
        return self.call("GET", "/help", {"ui": ui})

    def help_topic(self, name, ui=None):
        return self.call("GET", f"/help/{_q(name)}", {"ui": ui})

    # -- jobs ----------------------------------------------------------------------------

    def jobs(self):
        return self.call("GET", "/jobs")

    def job(self, job_id):
        return self.call("GET", f"/jobs/{_q(job_id)}")

    def cancel_job(self, job_id):
        return self.call("DELETE", f"/jobs/{_q(job_id)}")

    def _start(self, verb, **body):
        return self.call("POST", f"/jobs/{verb}", body={k: v for k, v in body.items() if v is not None})

    def start_firstkey(self, device, password, reboot=False, name=None):
        return self._start("firstkey", device=device, password=password, reboot=reboot, name=name)

    def start_send(self, command, devices=None, tagged=None, region=None, dry_run=None, confirm=None, wait_secs=None,
                   group=None, via=None, county=None, relay=None, route=None, path=None):
        return self._start("send", command=command, devices=devices, tagged=tagged, region=region, group=group,
                           county=county, dry_run=dry_run, confirm=confirm, wait_secs=wait_secs, via=via,
                           relay=relay, route=route, path=path)

    def start_run_set(self, name, arg=None, devices=None, tagged=None, region=None, dry_run=None, confirm=None, wait_secs=None,
                      group=None, county=None):
        return self._start("run-set", set=name, arg=arg, devices=devices, tagged=tagged, region=region, group=group,
                           county=county, dry_run=dry_run, confirm=confirm, wait_secs=wait_secs)

    def start_discover(self, region=None, wait_secs=None, add=None):
        return self._start("discover", region=region, wait_secs=wait_secs, add=add)

    def start_refresh_names(self, devices=None, tagged=None, wait_secs=None):
        return self._start("refresh-names", devices=devices, tagged=tagged, wait_secs=wait_secs)

    def start_refresh_fleet(self, devices=None, tagged=None):
        return self._start("refresh-fleet", devices=devices, tagged=tagged)

    def start_statistics(self, device, range=None, interval=None, live=None):
        return self._start("statistics", device=device, range=range, interval=interval, live=live)

    def start_battery(self, device, days=None):
        return self._start("battery", device=device, days=days)

    def start_check_added(self, device):
        return self._start("check-added", device=device)

    def start_test(self, broker=None, region=None):
        return self._start("test", broker=broker, region=region)

    def start_register(self, broker=None, region=None):
        return self._start("register", broker=broker, region=region)

    def start_book_sync(self, if_due=None):
        return self._start("book-sync", if_due=if_due)

    def get_book(self):
        return self.call("GET", "/book")

    def put_book(self, on, confirm=None):
        """On: the book (200). Off: a job (202) that clears the server's copy; needs confirm."""
        return self.call("PUT", "/book", body={k: v for k, v in (("on", on), ("confirm", confirm)) if v is not None})

    def wait_job(self, job_id, on_progress=None, poll=0.2, timeout=None):
        """Poll a job until it is no longer running and return its record.

        `on_progress(job)` is called after every poll; returning True cancels the job (the
        way a progress callback's True stops a wait), and the wait goes on until the server
        says it has stopped. `timeout` seconds without finishing cancels the job and raises
        an ApiError, so nothing is left running behind the caller."""
        start = time.monotonic()
        cancelled = False
        while True:
            job = self.job(job_id)
            if job["status"] in FINISHED:
                return job
            if on_progress and on_progress(job) and not cancelled:
                cancelled = self._cancel_quietly(job_id)
            if timeout is not None and time.monotonic() - start > timeout:
                self._cancel_quietly(job_id)
                raise ApiError("timeout", f"job {job_id} still running after {timeout} s; cancelled", 0)
            time.sleep(poll)

    def _cancel_quietly(self, job_id):
        """Cancel; a job that finished in the meantime is not an error here."""
        try:
            self.cancel_job(job_id)
        except ApiError as exc:
            if exc.code != "finished":
                raise
        return True
