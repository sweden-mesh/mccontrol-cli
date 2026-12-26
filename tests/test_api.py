"""The API against its own document: every route in the spec has a handler and every handler
a route; every response validates against its schema; the jobs run over the scripted broker."""
import json
import re
import time
import urllib.error
import urllib.request

import pytest

from conftest import BEACON_FAKE, SPEC, resolve, validate
from mccontrol import envelope, transport
from mccontrol.api import server as api_server

METHODS = ("get", "post", "put", "patch", "delete")
SEEN = set()


def call(url, method, path, body=None, check=True):
    """One request; the response is checked against the spec for its route and status."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status, ctype, raw = resp.status, resp.headers["Content-Type"], resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status, ctype, raw = exc.code, exc.headers["Content-Type"], exc.read().decode("utf-8")
    payload = json.loads(raw) if ctype.startswith("application/json") else raw
    if check:
        conform(method, path.split("?")[0], status, ctype, payload)
    return status, payload


def conform(method, path, status, ctype, payload):
    template, _f, _p = api_server.match(method, path)
    op = SPEC["paths"][template][method.lower()]
    assert str(status) in op["responses"], f"{method} {template} answered {status}, not in the spec: {payload}"
    SEEN.add((method, template))
    response = resolve(op["responses"][str(status)])
    media = ctype.split(";")[0]
    assert media in response["content"], f"{method} {template}: {media}"
    errors = validate(response["content"][media]["schema"], payload)
    assert not errors, f"{method} {template} {status}: {errors}"
    if isinstance(payload, dict) and payload.get("status") in ("done", "cancelled") and payload.get("result") is not None:
        start = SPEC["paths"][f"/jobs/{payload['verb']}"]["post"]
        errors = validate(start["x-result-schema"], payload["result"])
        assert not errors, f"{payload['verb']} result: {errors}"


def test_time_now_is_judged_as_the_number_it_is_sent_as(api):
    """W-77: the check saw the words `time now`, which no node admits, and refused what the tool's
    own help tells owners to send. The words with anything else in them stay refused."""
    _server, url, _store = api
    call(url, "PUT", "/sets/clock", {"steps": ["time NOW"]})
    before = int(time.time())
    for verb, body in (("send", {"command": "Time  now"}), ("run-set", {"set": "clock"})):
        done = run(url, verb, {**body, "devices": ["meadow"]})
        assert done["status"] == "done", done
    sent = [e["command"] for e in call(url, "GET", "/devices/meadow/history")[1]["history"] if e["command"].startswith("time ")]
    assert len(sent) == 2 and all(before <= int(c.split()[1]) <= time.time() for c in sent), sent
    checked = call(url, "GET", "/commands/check?command=time%20now")[1]
    assert (checked["command"], checked["refusal"], checked["mesh_refusal"]) == ("time now", None, None)
    for typed in ("time then", "time now please", "time 12"):
        status, body = call(url, "POST", "/jobs/send", {"command": typed, "devices": ["meadow"]})
        assert (status, body["error"]["code"]) == (400, "refused"), typed
        assert call(url, "GET", "/commands/check?command=" + typed.replace(" ", "%20"))[1]["refusal"], typed


def test_time_now_passes_the_check_on_every_road(api):
    """Over the mesh and through a relay too: that is where a node with a lost clock is reached.
    A dry run signs and builds the request and sends nothing, so no radio is needed."""
    _server, url, store = api
    for node, key in (("A1B2C3D4", "A1B2C3D4" + "11" * 28), ("C4D5E6F7", "C4D5E6F7" + "22" * 28)):
        store.update_device(node, key=key, ver="esp32s3-v1.18.0-lou-21-arrc-observer-1a2b3c4d")
    for road in ({}, {"via": "mesh"}, {"via": "auto"}, {"via": "relay", "relay": "Far"}):
        job = run(url, "send", {"command": "time now", "devices": ["A1B2C3D4"], "dry_run": True, **road})
        assert job["status"] == "done", (road, job)
        status, body = call(url, "POST", "/jobs/send", {"command": "time then", "devices": ["A1B2C3D4"], "dry_run": True, **road})
        assert (status, body["error"]["code"]) == (400, "refused"), road


def finish(url, job, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _s, job = call(url, "GET", f"/jobs/{job['id']}")
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    pytest.fail(f"job {job['id']} still running: {job['progress']}")


def run(url, verb, body=None):
    status, job = call(url, "POST", f"/jobs/{verb}", body or {})
    assert status == 202, job
    return finish(url, job)


def spec_routes():
    return {(m.upper(), p) for p, ops in SPEC["paths"].items() for m in ops if m in METHODS}


def test_every_route_in_the_spec_has_a_handler_and_every_handler_a_route():
    handlers = {(m, t) for m, t, _rx, _f in api_server.ROUTES}
    assert spec_routes() - handlers == set()
    assert handlers - spec_routes() == set()
    ids = [op["operationId"] for ops in SPEC["paths"].values() for m, op in ops.items() if m in METHODS]
    assert len(ids) == len(set(ids))


def test_every_schema_reference_resolves_and_every_job_names_its_result():
    text = json.dumps(SPEC)
    for ref in {part.split('"')[0] for part in text.split('"$ref": "')[1:]}:
        resolve({"$ref": ref})
    for path, ops in SPEC["paths"].items():
        if path.startswith("/jobs/") and "post" in ops:
            resolve(ops["post"]["x-result-schema"])


def test_every_route_answers_as_its_schema_says(api, monkeypatch):
    _server, url, _store = api
    monkeypatch.setenv("MCCONTROL_FAKE_BEACON", BEACON_FAKE)
    monkeypatch.setenv("MCCONTROL_FAKE_REGISTER", "ok")
    SEEN.clear()
    assert call(url, "GET", "/openapi.json")[1]["openapi"].startswith("3.0")
    assert 'url: "openapi.json"' in call(url, "GET", "/docs")[1]
    assert call(url, "GET", "/config")[1]["broker"] == "127.0.0.1"
    assert call(url, "PATCH", "/config", {"wait_secs": 5, "columns": ["ver", "reg"]})[1]["columns"] == ["reg", "ver"]
    assert call(url, "PATCH", "/config", {"ui": "MeshcoreCommander"})[1]["ui"] == "MeshcoreCommander"
    assert call(url, "PATCH", "/config", {"ui": 1})[0] == 400
    assert call(url, "GET", "/key")[1]["exists"] is True
    assert call(url, "POST", "/key", {})[0] == 409
    assert call(url, "POST", "/key", {"overwrite": True, "seed": "22" * 32})[0] == 201
    assert call(url, "POST", "/key", {"overwrite": True, "seed": ""})[0] == 400     # an empty import makes no key
    assert call(url, "GET", "/key")[1]["public"] == envelope.public_key_hex("22" * 32)
    assert call(url, "POST", "/key/backup", {"passphrase": "short"})[0] == 400
    status, backup = call(url, "POST", "/key/backup", {"passphrase": "long enough"})
    assert status == 200 and backup["public_key"] == envelope.public_key_hex("22" * 32) and "22" * 32 not in json.dumps(backup)
    file = json.dumps(backup)
    assert call(url, "POST", "/key", {"overwrite": True, "file": file, "passphrase": "wrong one"})[0] == 400
    assert call(url, "POST", "/key", {"overwrite": True, "file": file, "passphrase": "long enough"})[1]["public"] == backup["public_key"]
    listing = call(url, "GET", "/devices?sort=region&width=60")[1]
    assert [d["node"] for d in listing["devices"]] == ["C4D5E6F7", "A1B2C3D4", "9E8F7A6B"]
    assert listing["footer"] == "3 devices" and len(listing["devices"][0]["row"]) <= 59
    assert call(url, "POST", "/devices", {"name": "MAST", "node": "C0FFEE42", "region": "jkg"})[1]["region"] == "JKG"
    assert call(url, "POST", "/devices", {"name": "again", "node": "C0FFEE42", "region": "JKG"})[0] == 409
    assert call(url, "POST", "/devices/adopt", {"node": "B1C2D3E4", "region": "JKG", "name": "Meadow"})[1]["name"] == "Meadow-2"
    assert _store.device("B1C2D3E4")["book_at"]["name"] > 1790000000             # typed: the owner's
    assert call(url, "POST", "/devices/adopt", {"node": "B1C2D3E5", "region": "JKG", "name": "Own", "own_name": True})[0] == 201
    assert _store.device("B1C2D3E5")["book_at"] == {"name": 1}
    assert call(url, "DELETE", "/devices/B1C2D3E5")[0] < 300
    assert call(url, "GET", "/devices/gise")[0] == 404                          # ambiguous now
    assert call(url, "GET", "/devices/meadow")[1]["node"] == "A1B2C3D4"
    assert call(url, "PATCH", "/devices/MAST", {"notes": "bench", "region": "got"})[1]["region"] == "GOT"
    assert call(url, "PATCH", "/devices/MAST", {"name": "Far"})[0] == 409
    assert call(url, "DELETE", "/devices/MAST")[1] == {"forgot": "C0FFEE42"}
    assert call(url, "GET", "/devices/nobody")[0] == 404
    assert call(url, "GET", "/devices/meadow/history")[1]["history"] == []
    assert call(url, "GET", "/history?limit=5")[1]["node"] is None
    assert call(url, "GET", "/devices/meadow/reads")[1]["reads"] == []
    assert call(url, "GET", "/devices/meadow/facts")[1] == {"node": "A1B2C3D4", "facts": [], "raw": []}
    assert call(url, "GET", "/devices/nobody/facts")[0] == 404
    table = call(url, "GET", "/devices/meadow/commands")[1]
    assert table["firmware"] == "ar-10" and table["greyed"] > 0 and table["revision"] is None   # no version read yet: the oldest
    _store.update_device("C4D5E6F7", ver="esp32s3-v1.17.1-ar-11-observer-2c079ed7")
    assert call(url, "GET", "/devices/far/commands")[1]["revision"] == 11
    # lou-14 (ruling 10): an image without auto-reply has no triggers and no autoreply
    # settings, so they are hidden rather than greyed as waiting for a newer build.
    _store.update_device("C4D5E6F7", ver="esp32s3-v1.17.1-lou-14-rc-observer-1a2b3c4d")
    rc = call(url, "GET", "/devices/far/commands")[1]
    assert rc["revision"] == 14 and rc["features"] == "rc" and rc["firmware"] == "lou-14"
    rows = {c["text"]: c for g in rc["groups"] for c in g["commands"]}
    assert rows["trigger test"]["hidden"] and not rows["ver"]["hidden"]
    assert call(url, "GET", "/commands/check?command=trigger+test&device=far")[1]["lacks"] == "ar"
    _store.update_device("C4D5E6F7", ver="esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d")
    arrc = call(url, "GET", "/devices/far/commands")[1]
    rows = {c["text"]: c for g in arrc["groups"] for c in g["commands"]}
    assert not rows["trigger test"]["hidden"] and rows["trigger test"]["admitted"]
    assert arrc["greyed"] == 43 and not rows["ota update"]["admitted"]      # ota update from lou-19; get sensors, relay, get cmd.mesh and get alive.interval from lou-20; get relay.guest and the four announce.*, advert, advert.zerohop and the 22 of upkeep, retx, clock.mesh and filter from lou-21; region client-default and region beacon from lou-22; get crash, get mqtt.stacks, get mqtt.selfheal, get stack, set mqtt.selfheal and clear crash from lou-23
    assert not rows["set relay"]["admitted"] and not rows["get relay"]["admitted"]     # from lou-20
    assert call(url, "GET", "/commands")[1]["node"] is None
    check = call(url, "GET", "/commands/check?command=set+prv.key+00&device=meadow")[1]
    assert check["refusal"].startswith("denied") and check["admitted"] is False
    assert call(url, "GET", "/commands/check")[0] == 400
    assert call(url, "POST", "/commands/build", {"command": "region put", "values": ["se-jkp *"]})[1] == {"command": "region put se-jkp *"}
    assert call(url, "POST", "/commands/build", {"command": "set autoreply", "values": ["", "off"]})[1]["command"] == "set autoreply off"
    assert call(url, "POST", "/commands/build", {"command": "nothing", "values": []})[0] == 404
    assert call(url, "POST", "/commands/build", {"command": "ver"})[0] == 400
    assert call(url, "POST", "/tags", {"region": "JKG"})[1]["footer"] == "3 of 4 tagged"
    assert call(url, "DELETE", "/tags?devices=meadow")[1]["tagged"] == ["9E8F7A6B", "B1C2D3E4"]
    assert call(url, "POST", "/tags/invert", {})[1]["tagged"] == ["A1B2C3D4", "C4D5E6F7"]
    assert call(url, "PUT", "/tags", {"nodes": ["far"]})[1]["tagged"] == ["C4D5E6F7"]
    assert call(url, "DELETE", "/tags")[1]["tagged"] == []
    assert call(url, "GET", "/tags")[1]["footer"] == "4 devices"
    assert call(url, "GET", "/regions")[1]["regions"] == ["JKG", "GOT"]
    assert call(url, "GET", "/regions/resolve?text=jkg;+got,JKG")[1]["regions"] == ["JKG", "GOT"]
    assert call(url, "GET", "/regions/resolve?text=*")[1]["regions"] == ["JKG", "GOT"]
    assert call(url, "GET", "/regions/resolve?text=")[1]["regions"] == []
    assert call(url, "GET", "/regions/resolve")[0] == 400
    assert "add-scope" in call(url, "GET", "/sets")[1]["sets"]
    filled = call(url, "GET", "/sets/add-scope?arg=se-jkp")[1]
    assert filled["name"] == "add-scope" and filled["steps"][0] == "region put se-jkp *" and "{arg}" not in str(filled)
    status, body = call(url, "GET", "/sets/add-scope")
    assert status == 400 and body["error"]["message"] == "this set needs a value for {arg}"
    assert call(url, "GET", "/sets/nothing")[0] == 404
    assert call(url, "PUT", "/sets/reads", {"steps": ["ver", " get name "]})[1]["steps"] == ["ver", "get name"]
    assert call(url, "DELETE", "/sets/add-scope")[1] == {"removed": "add-scope"}
    assert call(url, "DELETE", "/sets/add-scope")[0] == 404
    assert call(url, "POST", "/groups", {"name": "Canary", "devices": ["meadow"]})[0] == 201
    assert call(url, "POST", "/groups", {"name": "canary"})[0] == 409
    assert call(url, "POST", "/groups/canary/devices", {"devices": ["far"]})[1]["members"][1]["node"] == "C4D5E6F7"
    assert call(url, "DELETE", "/groups/canary/devices?devices=meadow")[1]["members"] == [
        {"node": "C4D5E6F7", "name": "Far", "region": "GOT"}]
    assert call(url, "GET", "/groups/canary")[1]["name"] == "canary"
    assert [g["name"] for g in call(url, "GET", "/groups")[1]["groups"]] == ["canary"]
    assert call(url, "DELETE", "/groups/canary")[1] == {"removed": "canary"}
    assert call(url, "DELETE", "/groups/canary")[0] == 404
    assert call(url, "GET", "/shortcuts")[1]["shortcuts"][0] == "region"
    assert call(url, "PUT", "/shortcuts", {"shortcuts": ["ver"]})[1]["shortcuts"][:2] == ["ver", ""]
    assert any(t["name"] == "send" for t in call(url, "GET", "/help")[1]["topics"])
    assert call(url, "GET", "/help/index")[1]["links"]
    assert call(url, "GET", "/help/..%2F..%2Fetc%2Fpasswd")[0] == 404
    for verb, body in [("send", {"command": "region", "devices": ["meadow"]}),
                       ("run-set", {"set": "reads", "devices": ["meadow"]}),
                       ("discover", {"region": "JKG"}),
                       ("refresh-names", {"devices": ["meadow"]}),
                       ("refresh-fleet", {"devices": ["meadow"]}),
                       ("statistics", {"device": "meadow", "live": False}),
                       ("check-added", {"device": "meadow"}),     # no whole key: skipped, nothing sent
                       ("register", {})]:
        assert run(url, verb, body)["status"] == "done", verb
    assert run(url, "test")["result"]["ok"] is False
    tested = call(url, "GET", "/config")[1]["tested"]                      # kept, so a screen can say it later
    assert tested["ok"] is False and tested["broker"] == "127.0.0.1" and tested["at"]
    status, body = call(url, "POST", "/jobs/firstkey", {"device": "meadow", "password": "pw-not-echoed"})
    assert status == 400 and "pw-not-echoed" not in json.dumps(body)     # no companion: refused, no job
    status, body = call(url, "POST", "/jobs/battery", {"device": "meadow"})
    assert status == 400 and "whole public key" in body["error"]["message"]   # no whole key: refused, no job
    jobs = call(url, "GET", "/jobs")[1]["jobs"]
    assert jobs[0]["verb"] == "test" and len(jobs) == 9
    assert {j["verb"] for j in jobs if not j["cancellable"]} == {"test", "register"}
    status, body = call(url, "DELETE", f"/jobs/{jobs[0]['id']}")
    assert status == 409 and body["error"]["code"] == "finished"
    assert call(url, "GET", f"/jobs/{jobs[0]['id']}")[1]["cancel_requested"] is False
    assert call(url, "GET", "/jobs/nope")[0] == 404
    # the owner's node book (W-42), over a broker that keeps nothing
    from mccontrol import plane
    written = []
    monkeypatch.setattr(plane, "read_book", lambda *a, **k: None)
    monkeypatch.setattr(plane, "write_book", lambda config, seed, payload, **k: written.append(payload))
    assert call(url, "GET", "/book")[1]["on"] is True
    assert run(url, "book-sync", {"if_due": True})["result"]["state"] == "not-due"     # never on its own in the tests
    assert run(url, "book-sync")["result"]["state"] == "unchanged" and written == []   # no node has a whole key
    assert call(url, "PUT", "/book", {"on": "no"})[0] == 400
    assert call(url, "PUT", "/book", {"on": False})[1]["error"]["code"] == "confirm_required"
    status, job = call(url, "PUT", "/book", {"on": False, "confirm": True})
    assert status == 202 and finish(url, job)["result"]["state"] == "off" and written == [""]
    assert call(url, "GET", "/book")[1]["on"] is False
    assert call(url, "PUT", "/book", {"on": True})[1]["on"] is True
    assert spec_routes() - SEEN == set(), "routes the walk did not exercise"


def test_ui_settings_merge_interface_by_interface_and_key_by_key(api):
    _server, url, store = api
    assert call(url, "GET", "/config")[1]["ui_settings"] == {}              # none stored: an empty object
    assert "ui_settings" not in store.config()
    got = call(url, "PATCH", "/config", {"ui_settings": {"Monolith": {"palette": "green", "n": 2}}})[1]
    assert got["ui_settings"] == {"Monolith": {"palette": "green", "n": 2}}
    got = call(url, "PATCH", "/config", {"ui_settings": {"IBMi": {"rows": [1, 2]}, "Monolith": {"palette": "amber"}}})[1]
    assert got["ui_settings"] == {"IBMi": {"rows": [1, 2]}, "Monolith": {"palette": "amber", "n": 2}}
    got = call(url, "PATCH", "/config", {"ui_settings": {"Monolith": {"n": None}, "IBMi": {"rows": None, "gone": None}}})[1]
    assert got["ui_settings"] == {"Monolith": {"palette": "amber"}}         # null deletes; an empty interface goes
    assert store.config()["ui_settings"] == {"Monolith": {"palette": "amber"}}
    assert call(url, "PATCH", "/config", {"wait_secs": 3})[1]["ui_settings"] == {"Monolith": {"palette": "amber"}}
    for wrong in ("green", ["Monolith"], {"Monolith": "green"}, {"Monolith": None}, {"Monolith": {"palette": "green"}, "IBMi": 1}):
        assert call(url, "PATCH", "/config", {"ui_settings": wrong})[0] == 400, wrong
    assert store.config()["ui_settings"] == {"Monolith": {"palette": "amber"}}  # a refused change changes nothing


def test_errors_are_one_shape_with_proper_status(api):
    _server, url, _store = api
    assert call(url, "GET", "/nope", check=False) == (404, {"error": {"code": "not_found", "message": "no route /nope"}})
    status, body = call(url, "PUT", "/config", {}, check=False)
    assert status == 405 and body["error"]["code"] == "method_not_allowed"
    req = urllib.request.Request(url + "config", data=b"{not json", method="PATCH", headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 400 and json.loads(exc.value.read())["error"]["code"] == "bad_request"
    assert call(url, "PATCH", "/config", {"colour": "green"})[1]["error"]["code"] == "bad_request"
    assert call(url, "PATCH", "/config", {"port": "1883"})[0] == 400
    assert call(url, "POST", "/devices", {"node": "XYZ", "region": "JKG"})[1]["error"]["code"] == "store"
    assert call(url, "POST", "/devices", {"node": "AAAAAAAA", "region": "J"})[1]["error"]["code"] == "store"


def test_a_send_is_refused_before_anything_is_signed(api):
    _server, url, _store = api
    status, body = call(url, "POST", "/jobs/send", {"command": "set prv.key 00", "devices": ["meadow"]})
    assert status == 400 and body["error"]["code"] == "refused" and "denied" in body["error"]["message"]
    status, body = call(url, "POST", "/jobs/send", {"command": "trigger test", "region": "JKG"})
    assert status == 400 and "transmits" in body["error"]["message"]
    # lou-23: `at +2h` is turned into the epoch first, then the command it holds is judged
    status, body = call(url, "POST", "/jobs/send", {"command": "at +2h set prv.key 00", "devices": ["meadow"]})
    assert status == 400 and "the held command: denied" in body["error"]["message"]
    # a restart goes to an area one node at a time, spaced (actions.pause): asked first, as for one node
    status, body = call(url, "POST", "/jobs/send", {"command": "ota update", "region": "JKG"})
    assert status == 409 and body["error"]["code"] == "confirm_required"
    status, body = call(url, "POST", "/jobs/send", {"command": "get name", "region": "XYZ"})
    assert status == 400 and "no device of yours in XYZ" in body["error"]["message"]
    status, body = call(url, "POST", "/jobs/send", {"command": "region denyf *", "devices": ["meadow"]})
    assert status == 409 and body["error"]["code"] == "confirm_required" and "no scope" in body["error"]["message"]
    assert body["error"]["cautions"] == [{"command": "region denyf *", "caution": body["error"]["cautions"][0]["caution"]}]
    assert "no scope" in body["error"]["cautions"][0]["caution"]
    assert call(url, "POST", "/jobs/send", {"command": "region", "devices": ["meadow"], "region": "JKG"})[0] == 400
    assert call(url, "POST", "/jobs/send", {"command": "region", "tagged": True})[1]["error"]["message"] == "nothing is tagged"
    assert call(url, "POST", "/jobs/send", {"command": "region", "devices": ["nobody"]})[0] == 404
    assert call(url, "POST", "/jobs/run-set", {"set": "nope", "devices": ["meadow"]})[0] == 404
    assert call(url, "POST", "/jobs/run-set", {"set": "add-scope", "devices": ["meadow"]})[1]["error"]["code"] == "refused"
    assert call(url, "GET", "/jobs")[1]["jobs"] == []                       # nothing started


def test_a_send_to_the_tagged_lands_an_outcome_per_device_and_keeps_history(api):
    _server, url, store = api
    call(url, "POST", "/tags", {"region": "JKG"})
    job = run(url, "send", {"command": "region", "tagged": True})
    assert job["progress"]["text"] == "2 of 2 answered"        # a refusal is an answer
    assert [(o["node"], o["ok"], o["line"]) for o in job["outcomes"]] == [
        ("A1B2C3D4", True, "> * F"), ("9E8F7A6B", False, "refused: not-allowed -- " + _help14())]
    assert job["result"]["answered"] == 2 and job["result"]["asked"] == 2
    assert [l["command"] for l in call(url, "GET", "/devices/A1B2C3D4/history")[1]["history"]] == ["region"]
    read = call(url, "GET", "/devices/meadow/reads")[1]["reads"][0]
    assert read["reply"] == "> * F" and read["verified"] is None                # the scripted broker answers r1
    known = call(url, "GET", "/devices/meadow/facts")[1]
    assert [(f["key"], f["value"], f["age"], f["source"], f["read"]) for f in known["facts"]] == [
        ("regions", "* F", "now", "region", "region")]
    assert call(url, "GET", "/devices/9E8F7A6B/facts")[1]["facts"] == []       # a refusal teaches nothing


def test_facts_land_with_the_reply_that_carries_them(api):
    from conftest import SCRIPT
    from mccontrol.api.server import serve, stop
    _server, _url, store = api
    server, url = serve(store, transport=dict(SCRIPT, **{"A1B2C3D4|set txdelay 0.7": [0, "OK"],
                                                         "A1B2C3D4|get rxdelay": [0, "> 0.3"]}))
    try:
        store.remember_read("A1B2C3D4", "neighbors", "> 0 neighbours")
        for command in ("set txdelay 0.7", "get rxdelay", "ver"):
            assert run(url, "send", {"command": command, "devices": ["meadow"]})["status"] == "done"
        known = call(url, "GET", "/devices/meadow/facts")[1]
    finally:
        stop(server)
    assert [(f["key"], f["value"], f["source"]) for f in known["facts"]] == [   # the fixed order, not the order learned
        ("version", "esp32s3-v1.17.1-ar-11-observer-90e86c88", "ver"), ("txdelay", "0.7", "set txdelay 0.7"),
        ("rxdelay", "0.3", "get rxdelay")]
    assert [(r["command"], r["reply"]) for r in known["raw"]] == [("neighbors", "> 0 neighbours")]


def _help14():
    from mccontrol import envelope
    return envelope.RESULT_HELP[14]


def test_a_region_act_is_one_command_per_node_and_a_dry_run_sends_nothing(api, monkeypatch):
    _server, url, store = api
    job = run(url, "send", {"command": "get autoreply", "region": "jkg"})
    assert job["progress"]["text"] == "2 of 2 answered"
    assert {o["node"] for o in job["outcomes"]} == {"A1B2C3D4", "9E8F7A6B"}
    assert sorted(job["result"]["topics"]) == ["meshcore/JKG/9E8F7A6B/cmd", "meshcore/JKG/A1B2C3D4/cmd"]
    assert store.history(None)[-1]["note"] == "2 of 2 answered"
    monkeypatch.setattr(transport, "send", lambda *a, **k: pytest.fail("sent"))
    job = run(url, "send", {"command": "region denyf *", "devices": ["meadow"], "dry_run": True})
    assert job["result"]["lines"][-1] == "not sent (dry run)" and job["outcomes"][0]["line"] == "not sent (dry run)"


def test_a_job_is_cancelled_and_keeps_what_landed(api, monkeypatch):
    _server, url, store = api
    monkeypatch.setattr(transport, "FAKE_WAIT_SECS", 30.0)
    _s, job = call(url, "POST", "/jobs/send", {"command": "region", "devices": ["meadow", "far"]})
    time.sleep(0.3)
    running = call(url, "GET", f"/jobs/{job['id']}")[1]
    assert running["status"] == "running" and "waiting for Meadow (1 of 2)" in running["progress"]["text"]
    started = time.monotonic()
    assert call(url, "DELETE", f"/jobs/{job['id']}")[1]["cancel_requested"] is True
    job = finish(url, job, seconds=3.0)
    assert time.monotonic() - started < 2.0
    assert job["status"] == "cancelled" and job["result"]["asked"] == 1        # Far never sent
    assert [o["node"] for o in job["outcomes"]] == ["A1B2C3D4"]


def test_a_job_that_ran_to_the_end_is_done_however_late_the_cancel(api, monkeypatch):
    _server, url, _store = api
    import threading
    release = threading.Event()
    monkeypatch.setattr(transport, "test_connection",
                        lambda *a, **k: release.wait(5) and [("connect and sign in", True, "faked")])
    _s, job = call(url, "POST", "/jobs/test", {})
    assert job["cancellable"] is False
    time.sleep(0.3)
    assert call(url, "DELETE", f"/jobs/{job['id']}")[1]["cancel_requested"] is True
    release.set()
    job = finish(url, job)
    assert job["status"] == "done" and job["result"]["ok"] is True and job["cancel_requested"] is True


def test_a_command_set_stops_at_the_first_refusal(api):
    _server, url, store = api
    call(url, "PUT", "/sets/two", {"steps": ["region", "get autoreply"]})
    job = run(url, "run-set", {"set": "two", "devices": ["meadow", "9E8F7A6B"]})
    assert job["result"]["runs"] == [{"target": "A1B2C3D4", "stopped_at": None}, {"target": "9E8F7A6B", "stopped_at": 0}]
    assert [o["ok"] for o in job["outcomes"]] == [True, False]
    assert job["progress"]["steps"] == 2


def test_discovery_finds_names_and_adopts_with_add(api):
    _server, url, store = api
    call(url, "DELETE", "/devices/9E8F7A6B")
    job = run(url, "discover", {"region": "JKG", "add": True})
    found = {e["node"]: e for e in job["result"]["found"]}
    assert found["A1B2C3D4"]["known_as"] == "Meadow" and not found["A1B2C3D4"]["added"]
    assert {"A1B2C3D4", "B1C2D3E4"} <= set(job["progress"]["heard"])     # who answered, during the wait
    assert found["B1C2D3E4"]["added"] and found["B1C2D3E4"]["name"] == "SE-JKG-Uplands"
    assert call(url, "GET", "/devices/B1C2D3E4")[1]["name"] == "SE-JKG-Uplands"
    assert store.device("B1C2D3E4")["book_at"] == {"name": 1}            # its own name: one you gave it elsewhere wins
    assert call(url, "POST", "/jobs/discover", {"region": 5})[0] == 400


def test_names_versions_fleet_and_statistics(api, monkeypatch):
    _server, url, store = api
    monkeypatch.setenv("MCCONTROL_FAKE_BEACON", BEACON_FAKE)
    job = run(url, "refresh-names", {"devices": ["9E8F7A6B"]})
    assert job["result"] == {"named": 1, "versioned": 1, "asked": 1, "lines": job["result"]["lines"]}
    assert call(url, "GET", "/devices/9E8F7A6B")[1]["name"] == "SE-JKG-Valley-9e8f"
    job = run(url, "refresh-fleet", {})
    assert job["result"] == {"updated": 1, "failed": 2, "asked": 3}
    assert call(url, "GET", "/devices/meadow")[1]["cells"]["batt"].strip()
    from mccontrol import beacon
    store.update_device("A1B2C3D4", observer_id=None)                      # cold: the id is looked up once
    asked, real = [], beacon._get
    monkeypatch.setattr(beacon, "_get", lambda config, path, params=None: asked.append(path) or real(config, path, params))
    job = run(url, "statistics", {"device": "meadow", "range": "48h", "live": False})
    assert sorted(asked) == ["/nodes", "/observers/2dbb8990-2a6a-4fb8-adef-8a581498a803",
                             "/observers/2dbb8990-2a6a-4fb8-adef-8a581498a803/telemetry"]
    assert job["result"]["lines"][0].startswith("Beacon: sampled")
    assert job["result"]["sample"]["stats"]["battery_mv"] > 0 and job["result"]["sample"]["age_secs"] >= 0
    assert job["result"]["points"] and all(isinstance(p["t"], int) for p in job["result"]["points"])
    assert call(url, "GET", "/devices/meadow/reads")[1]["reads"][0]["command"] == "stats (Beacon)"
    job = run(url, "statistics", {"device": "far", "live": False})
    assert job["status"] == "failed" and job["error"]["code"] == "beacon"
    _server.ctx.script["C4D5E6F7|get stats"] = [0, "> batt=4100mV up=60s"]
    job = run(url, "statistics", {"device": "far"})                       # live answered, Beacon has nothing
    assert job["result"]["lines"][0] == "live, just now (get stats)"
    assert job["result"]["sample"] is None and job["result"]["points"] is None
    assert call(url, "POST", "/jobs/statistics", {"device": "meadow", "range": "1y"})[0] == 400


def test_help_for_one_interface_takes_its_own_text_falls_back_and_refuses_an_unknown_one(api, tmp_path, monkeypatch):
    from mccontrol import helptext
    _server, url, _store = api
    (tmp_path / "IBMi").mkdir()
    (tmp_path / "a.txt").write_text("A\n\nshared a, see [[b]]\n")
    (tmp_path / "b.txt").write_text("B\n\nshared b\n")
    (tmp_path / "IBMi" / "b.txt").write_text("B on the green screen\n\nsee [[c]]\n")
    (tmp_path / "IBMi" / "c.txt").write_text("C\n\nonly here\n")
    monkeypatch.setattr(helptext, "HERE", tmp_path)
    assert call(url, "GET", "/help/b?ui=IBMi")[1]["title"] == "B on the green screen"
    assert call(url, "GET", "/help/b")[1]["title"] == call(url, "GET", "/help/b?ui=Monolith")[1]["title"] == "B"
    assert call(url, "GET", "/help/a?ui=IBMi")[1]["text"] == "A\n\nshared a, see [b]"
    link = call(url, "GET", "/help/b?ui=IBMi")[1]["links"][0]["target"]
    assert call(url, "GET", f"/help/{link}?ui=IBMi")[1]["title"] == "C" and call(url, "GET", f"/help/{link}")[0] == 404
    assert [t["name"] for t in call(url, "GET", "/help?ui=IBMi")[1]["topics"]] == ["a", "b", "c"]
    assert call(url, "GET", "/help?ui=Monolith")[1]["context"]["main"] == "keys"
    assert call(url, "GET", "/help")[1]["context"]["main"] == "screen"
    for path in ("/help?ui=Nope", "/help/a?ui=Nope", "/help/a?ui=..", "/help?ui=ibmi"):
        status, body = call(url, "GET", path)
        assert status == 400 and "no interface" in body["error"]["message"], path
    assert call(url, "GET", "/help/a?ui=")[0] == 200                 # empty is no interface: the shared text


def test_a_job_without_a_key_is_refused_at_once(api):
    _server, url, store = api
    store.key_path.unlink()
    status, body = call(url, "POST", "/jobs/send", {"command": "region", "devices": ["meadow"]})
    assert status == 400 and body["error"]["code"] == "store" and "no signing key" in body["error"]["message"]
    assert call(url, "GET", "/key")[1] == {"exists": False, "public": None, "path": str(store.key_path),
                                          "registered": None, "provision": [],
                                          "registrations": [{"broker": store.config()["broker"], "at": None}]}


def test_nothing_in_the_api_imports_curses_and_the_document_ships_with_the_package():
    import pathlib
    here = pathlib.Path(api_server.__file__).parent
    assert not [p.name for p in here.glob("*.py") if re.search(r"^\s*(import|from) +[\w.]*curses", p.read_text(encoding="utf-8"), re.M)]
    assert '"api/*.json"' in (here.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert (here.parents[1] / "docs" / "api" / "openapi.json").samefile(here / "openapi.json")


def test_without_a_store_the_server_opens_the_one_in_mccontrol_home(tmp_path, monkeypatch):
    from mccontrol import store as _store
    monkeypatch.setenv("MCCONTROL_HOME", str(tmp_path))
    _store.Store().add_device("Home", "A1B2C3D4", "JKG")
    server, url = api_server.serve()
    try:
        assert [d["name"] for d in call(url, "GET", "/devices")[1]["devices"]] == ["Home"]
    finally:
        api_server.stop(server)


def test_devices_can_be_listed_in_the_order_they_were_added(api):
    _server, url, _store = api
    listing = call(url, "GET", "/devices?sort=added")[1]
    assert [d["node"] for d in listing["devices"]] == ["A1B2C3D4", "9E8F7A6B", "C4D5E6F7"]
    assert listing["sort"] == "added" and "added" in listing["sorts"]


def test_a_server_stops_at_once():
    server, _url = api_server.serve(store=object())
    start = time.monotonic()
    api_server.stop(server)
    assert time.monotonic() - start < 0.2


def test_the_broker_password_is_written_never_read(api):
    _server, url, _store = api
    assert call(url, "GET", "/config")[1]["password_set"] is False
    status, body = call(url, "PATCH", "/config", {"username": "mcoar", "password": "hunter2-secret"})
    assert status == 200 and body["password_set"] is True
    for path in ("config", "openapi.json", "key", "devices", "jobs"):
        text = raw(url + path)[1].decode()
        assert "hunter2-secret" not in text, path
    assert '"password"' not in raw(url + "config")[1].decode()
    assert _store.config()["password"] == "hunter2-secret"


def raw(url, method="GET", data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_only_the_secret_base_url_reaches_the_api(api):
    _server, url, _store = api
    m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/([A-Za-z0-9_-]{43})/", url)
    assert m, url
    root = f"http://127.0.0.1:{m.group(1)}"
    assert raw(url + "config")[0] == 200
    for path in ("/config", "/openapi.json", "/docs", "/", f"/{m.group(2)[:-1]}/config", f"/{m.group(2)}x/config",
                 f"/{m.group(2)[::-1]}/config"):
        assert raw(root + path) == (404, b""), path
    assert raw(root + "/jobs/send", "POST", b'{"command": "region", "region": "JKG"}',
               {"Content-Type": "application/json"}) == (404, b"")
    page = raw(url + "docs")[1].decode()
    assert 'url: "openapi.json"' in page and json.loads(raw(url + "openapi.json")[1])["servers"] == [{"url": "."}]


def test_another_origin_and_a_body_that_is_not_json_are_refused(api):
    _server, url, _store = api
    origin = url.split("/", 3)
    origin = f"{origin[0]}//{origin[2]}"
    body = b'{"command": "get autoreply", "region": "JKG", "confirm": true}'
    status, out = raw(url + "jobs/send", "POST", body, {"Content-Type": "application/json", "Origin": "http://evil.example"})
    assert status == 403 and json.loads(out)["error"]["code"] == "forbidden"
    assert raw(url + "config", headers={"Origin": "null"})[0] == 403
    status, out = raw(url + "jobs/send", "POST", body, {"Content-Type": "text/plain"})
    assert status == 415 and json.loads(out)["error"]["code"] == "unsupported_media_type"
    assert raw(url + "jobs", headers={"Origin": origin})[0] == 200
    port = int(origin.rsplit(":", 1)[1])
    assert raw(url + "jobs", headers={"Origin": f"http://localhost:{port}"})[0] == 200
    for other in (f"http://localhost:{port + 1}", f"https://localhost:{port}", f"http://localhost:{port}.evil.example",
                  f"http://127.0.0.1:{port + 1}", "http://localhost"):
        assert raw(url + "jobs", headers={"Origin": other})[0] == 403, other
    assert json.loads(raw(url + "jobs")[1])["jobs"] == []                    # nothing started


def test_an_interrupt_while_the_server_starts_leaves_nothing_serving(monkeypatch):
    import threading
    started, real = [], threading.Thread.start

    def start(self):
        real(self)
        if self.name == "mccontrol-api":
            started.append(self)
            raise KeyboardInterrupt
    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(KeyboardInterrupt):
        api_server.serve(store=object())
    started[0].join(1)
    assert not started[0].is_alive()


def test_firstkey_runs_as_a_job_and_keeps_no_password(api, monkeypatch):
    """W-45b-3: the job over a fake companion; the password is in no job record."""
    from mccontrol import mesh

    class Comp:
        async def open(self): pass
        async def close(self): pass
        async def login(self, key, password): return {"result": "admin", "flood": True, "timeout": 0}
        async def cli(self, key, text): return {"reply": "OK", "others": []}

    _server, url, store = api
    store.save_config(companion="serial:/dev/ttyUSB0")
    monkeypatch.setattr(mesh, "open_companion", lambda spec: Comp())
    job = run(url, "firstkey", {"device": "c0ffee42" + "ab" * 28, "password": "pw-not-kept", "name": "Mast"})
    assert job["status"] == "done" and job["result"]["ok"] and [s["step"] for s in job["result"]["steps"]] == [
        "login", "set cmd.pubkey", "set cmd on"]
    assert "pw-not-kept" not in json.dumps(call(url, "GET", "/jobs")[1])
    assert store.device("C0FFEE42")["mesh_only"] is True
    store.save_config(companion="tcp:10.0.0.5:5000")
    status, body = call(url, "POST", "/jobs/firstkey", {"device": "Mast", "password": "x"})
    assert status == 400 and "serial, Bluetooth" in body["error"]["message"]
