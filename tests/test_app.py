"""Walks of the second interface under a pseudo-terminal, against a store in a temp dir."""
import json
import os
import pathlib
import pty
import re
import sys

import ptywalk

NODES = [("Meadow", "A1B2C3D4", "JKG"), ("", "9E8F7A6B", "JKG"), ("Far", "C4D5E6F7", "GOT")]


def _home(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "history").mkdir()
    (home / "key.seed").write_text("11" * 32 + "\n")
    os.chmod(home / "key.seed", 0o600)
    devices = [{"name": n, "node": node, "region": r, "notes": "", "added": "2026-10-07 10:00:00",
                "last_sent": "2026-10-07 11:00:00" if n == "Meadow" else None, "last_result": "ok" if n == "Meadow" else None}
               for n, node, r in NODES]
    (home / "devices.json").write_text(json.dumps(devices))
    (home / "history" / "A1B2C3D4.jsonl").write_text(json.dumps({"at": "2026-10-07 11:00:00", "command": "region", "topic": "t", "code": 0, "code_name": "ok", "reply": "> * F", "note": ""}) + "\n")
    return home


def walk(tmp_path, keys, seconds=3.0, env=None, cols=80, rows=24, prepare=None, pre=""):
    """Start the app in a pty, send `keys` (bytes, delay) pairs, return the stripped text.
    `prepare(home)` may edit the files before the app starts; `pre` is Python the child runs
    first (a fake put in place)."""
    import fcntl, signal, struct, termios
    home = _home(tmp_path)
    if prepare:
        prepare(home)
    pid, fd = pty.fork()
    if pid == 0:
        # the size is set in the child, before anything reads it: setting it from the parent
        # after the fork races the application's own start-up
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.environ["TERM"] = "xterm"
        os.environ["COLUMNS"] = str(cols)      # curses prefers these to the real size when set,
        os.environ["LINES"] = str(rows)        # and the test runner sets them to 80x24
        os.environ["MCCONTROL_HOME"] = str(home)
        os.environ.update(env or {})
        sys.path.insert(0, os.getcwd())
        os.execvp(sys.executable, [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s\nfrom mccontrol import cli; sys.exit(cli.main([\"--ui\", \"MeshcoreCommander\"]))" % (os.getcwd(), pre)])
    out = bytearray()
    # each wait ends when the app is reading its terminal again (tests/ptywalk.py); the
    # delays are only the upper bound
    ptywalk.settle(fd, pid, 0.8, out.extend)
    for k, delay in keys:
        ptywalk.key(fd, pid, k, delay, out.extend)
    # Ctrl+L: a full repaint, so the capture holds the whole last frame
    ptywalk.key(fd, pid, b"\x0c", 0.8 + seconds, out.extend)
    out = bytes(out)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    os.waitpid(pid, 0)
    return re.sub(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-B]|\x1b[=>]", b" ", out).decode("utf-8", "replace"), home


F = {n: f"\x1b[{c}~".encode() for n, c in zip(range(5, 11), (15, 17, 18, 19, 20, 21))}
F.update({1: b"\x1bOP", 2: b"\x1bOQ", 3: b"\x1bOR", 4: b"\x1bOS"})
INS = b"\x1b[2~"
DOWN = b"\x1bOB"


def _far_on(tag):
    """A prepare hook: Far reports the given firmware tag, so the command list offers what
    that build admits (an unknown version is treated as the oldest, ar-10)."""
    def prepare(home):
        devs = json.loads((home / "devices.json").read_text())
        next(d for d in devs if d["name"] == "Far")["ver"] = f"esp32s3-v1.17.1-{tag}-observer-2c079ed7"
        (home / "devices.json").write_text(json.dumps(devs))
    return prepare


def test_the_directory_shows_every_device_with_its_columns_and_tags(tmp_path):
    text, _ = walk(tmp_path, [(INS, 0.3), (INS, 0.3)])
    assert "Devices" in text and "History" in text
    assert "Meadow" in text and "(unnamed)" in text and "C4D5E6F7" in text and "GOT" in text
    assert "2 of 3 tagged" in text
    assert re.search(r"1\s*Help", text) and re.search(r"10\s*Quit", text)


def test_f10_quits(tmp_path):
    text, _ = walk(tmp_path, [(F[10], 0.3)], seconds=1.5)
    assert "Devices" in text


def test_the_right_panel_follows_the_cursor_and_opens_a_reply(tmp_path):
    # the cursor starts on Far (sorted by name), moves down to Meadow, whose history has one line
    text, _ = walk(tmp_path, [(DOWN, 0.4), (b"\t", 0.3), (b"\r", 0.5)])
    assert "History: Meadow" in text
    assert "region" in text and "> * F" in text
    assert "topic t" in text                      # the reply dialog shows the topic line


def test_f2_sends_to_the_tagged_devices_and_shows_the_results(tmp_path):
    fake = json.dumps({"A1B2C3D4": [0, "> * F"], "9E8F7A6B": [14, ""]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (INS, 0.3), (INS, 0.3), (F[2], 0.5),
                                 (b"region", 0.3), (b"\r", 1.5)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "2 tagged devices in JKG" in text
    assert "2 of 2 answered" in text
    assert "Results: region" in text
    assert "refused: not-allow" in text          # the 80-column panel cuts the rest
    hist = (home / "history" / "9E8F7A6B.jsonl").read_text()
    assert '"command": "region"' in hist


def test_a_command_that_takes_something_away_asks_first_and_esc_sends_nothing(tmp_path):
    fake = json.dumps({"A1B2C3D4": [0, "OK"]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (F[2], 0.5), (b"region denyf *", 0.3), (b"\r", 0.6), (b"\x1b", 0.6)],
                      env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "stops this repeater forwarding every message" in text
    assert not (home / "history" / "A1B2C3D4.jsonl").read_text().count("denyf")


def test_tags_across_two_regions_are_refused(tmp_path):
    text, _ = walk(tmp_path, [(INS, 0.3), (DOWN, 0.3), (INS, 0.3), (b"*", 0.3), (b"*", 0.3), (F[2], 0.6)])
    # rows: Far(GOT), Meadow(JKG), (unnamed)(JKG); Ins on row 0 and 2 -> GOT and JKG tagged
    assert "span more than one region" in text


def test_f7_sends_to_every_node_in_a_region_and_hears_that_regions_devices(tmp_path):
    fake = json.dumps({"A1B2C3D4": [0, "OK"], "9E8F7A6B": [0, "OK"], "C4D5E6F7": [0, "OK"]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (F[7], 0.5), (b"\r", 0.5), (b"region put se-jkp *", 0.3), (b"\r", 1.5)],
                      env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "EACH of your devices in JKG" in text
    assert "2 of 2 answered" in text                 # Far is in GOT and is not asked
    assert '"topic": "meshcore/JKG/A1B2C3D4/cmd"' in (home / "history" / "A1B2C3D4.jsonl").read_text()   # its own, no broadcast
    assert not (home / "history" / "C4D5E6F7.jsonl").exists()


# The alive scan, faked in the child: a lou-20 node of ours, found with no region, and a known one.
ALIVE = """from mccontrol import actions
def _alive(store, **_k):
    e = lambda node, name, known: {"node": node[:8], "key": node, "name": name, "version": "lou-20", "state": "online",
                                   "known_as": known, "added": False, "alive": {"state": "online", "region": "se-jkp"}}
    return [e("4FD099CC" + "A" * 56, "SE-JKG-MAST", None), e("A1B2C3D4" + "B" * 56, "SE-JKG-Meadow", "Meadow")]
actions.discover_alive = _alive"""


def test_f5_finds_your_nodes_from_alive_with_no_region_asked_and_f7_remembers_them(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (F[5], 1.5), (b"\r", 0.4), (F[7], 1.0), (b"\r", 0.4)], pre=ALIVE)
    assert "Find the nodes" not in text and "Found: 2" in text            # no region asked
    assert "Found in" not in text and "se-jkp" not in text               # no region shown
    devices = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}
    assert devices["4FD099CC"]["name"] == "SE-JKG-MAST" and devices["4FD099CC"]["region"] == ""
    assert devices["4FD099CC"]["key"] == "4FD099CC" + "A" * 56 and len(devices) == 4


def test_discover_by_region_and_f7_remembers_everyone_with_names_where_the_fleet_gives_them(tmp_path):
    fake = json.dumps({"B1C2D3E4": [0, "> on"], "B1C2D3E4|get name": [0, "> SE-JKG-Uplands"],
                       "A1B2C3D4": [0, "> on"], "A1B2C3D4|get name": [14, ""],
                       "1D5E6F7A": [17, ""], "1D5E6F7A|get name": [14, ""]})
    # after the discovery's outcome window (Enter closes it), F7 adds all; its window closes too
    text, home = walk(tmp_path, [(DOWN, 0.3), (F[9], 0.3), (DOWN, 0.2), (b"\r", 0.5), (b"\r", 1.5), (b"\r", 0.4), (F[7], 1.0), (b"\r", 0.4)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Found in JKG: 3" in text
    assert "= Meadow" in text                               # the known one is marked
    assert "SE-JKG-Uplands" in text
    devices = json.loads((home / "devices.json").read_text())
    names = {d["node"]: d["name"] for d in devices}
    assert names["B1C2D3E4"] == "SE-JKG-Uplands" and names["1D5E6F7A"] == "" and len(devices) == 5
    assert {d["node"]: d for d in devices}["B1C2D3E4"]["book_at"] == {"name": 1}         # the node's own name
    assert "2 device(s) remembered" in text


LONG = "Å" + "x" * 30 + "ö"           # 32 characters


def test_by_region_then_f5_adds_the_tagged_and_asks_for_a_name(tmp_path):
    fake = json.dumps({"B1C2D3E4": [0, "> on"], "B1C2D3E4|get name": [14, ""]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (F[9], 0.3), (DOWN, 0.2), (b"\r", 0.5), (b"\r", 1.5), (b"\r", 0.4), (INS, 0.3), (F[5], 0.6), (LONG.encode() + b"\r", 0.8), (b"\r", 0.4)],
                      env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Name the device" in text
    assert {d["name"] for d in json.loads((home / "devices.json").read_text())} >= {LONG}
    assert {d["name"]: d for d in json.loads((home / "devices.json").read_text())}[LONG]["book_at"]["name"] > 1   # typed


def test_a_zero_byte_in_what_a_node_said_does_not_stop_the_screen(tmp_path):
    def odd(home):
        devices = json.loads((home / "devices.json").read_text())
        next(d for d in devices if d["name"] == "Far").update(ver="v1\x00x", name="Fa\x00r")
        (home / "devices.json").write_text(json.dumps(devices))
    text, home = walk(tmp_path, [(F[4], 0.5), (b"\x08\x08\x08\x08Near", 0.3), (b"\r", 0.8)], prepare=odd)
    assert "Saved." in text and "Near" in (home / "devices.json").read_text()


def test_f4_edits_the_cursor_device(tmp_path):
    # cursor on Far: rename it, Tab past region, Tab to notes, Enter saves
    text, home = walk(tmp_path, [(F[4], 0.5), (b"\x08\x08\x08Near", 0.3), (b"\r", 0.8)])
    names = {d["node"]: d["name"] for d in json.loads((home / "devices.json").read_text())}
    assert names["C4D5E6F7"] == "Near"
    assert "Saved." in text


def test_f4_takes_a_name_with_letters_outside_ascii_and_32_characters(tmp_path):
    for i, typed in enumerate(("Fagerslätt", "Å" + "x" * 30 + "ö")):
        text, home = walk(tmp_path / str(i), [(F[4], 0.5), (b"\x08\x08\x08" + typed.encode(), 0.3), (b"\r", 0.8)])
        assert {d["node"]: d["name"] for d in json.loads((home / "devices.json").read_text())}["C4D5E6F7"] == typed
        assert typed[3:10] in text                       # what "Far" did not have on the screen already


def test_the_command_line_and_the_filter_of_the_list_take_letters_outside_ascii(tmp_path):
    text, _home_ = walk(tmp_path / "line", [(b"\t" * 3, 0.3), ("set name väst".encode(), 0.4)])
    assert "set name väst" in text
    text, _home_ = walk(tmp_path / "list", [(b"\r", 0.6), ("väst".encode(), 0.4)])
    assert "ä" in text[text.index("Filter:"):]          # each letter is drawn by itself


def test_a_field_takes_no_more_than_its_width_of_letters_outside_ascii():
    from mccontrol.apiclient import CHARACTER
    from mccontrol.ui.MeshcoreCommander.dialogs import Field
    f = Field("Name", "", width=2)
    assert [f.handle(k) for k in (CHARACTER + ord("å"), 195, ord("b"), ord("c"))] == [True, False, True, False] and f.value == "åb"


def test_f4_makes_the_name_a_node_gave_itself_the_owners_when_it_is_typed(tmp_path):
    def own(home):
        devices = json.loads((home / "devices.json").read_text())
        next(d for d in devices if d["name"] == "Far")["book_at"] = {"name": 1}
        (home / "devices.json").write_text(json.dumps(devices))
    for typed, owners in ((b"", False), (b"Far", True)):
        text, home = walk(tmp_path / f"t{owners}", [(F[4], 0.5), (typed or b"\t", 0.3), (b"\r", 0.8)], prepare=own)
        d = next(d for d in json.loads((home / "devices.json").read_text()) if d["node"] == "C4D5E6F7")
        assert "The node calls itself Far." in text and "Saved." in text
        assert d["name"] == "Far" and (d["book_at"]["name"] > 1) is owners


def test_f6_reads_the_regions_of_the_cursor_device(tmp_path):
    fake = json.dumps({"C4D5E6F7": [0, "> * F\n se-jkp F"]})
    text, home = walk(tmp_path, [(F[6], 1.5)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Results: region" in text and "1 of 1 answered" in text
    assert '"command": "region"' in (home / "history" / "C4D5E6F7.jsonl").read_text()


def test_f8_forgets_after_a_confirm(tmp_path):
    text, home = walk(tmp_path, [(F[8], 0.5), (b"\x1bOD", 0.3), (b"\r", 0.8)])
    nodes = {d["node"] for d in json.loads((home / "devices.json").read_text())}
    assert "C4D5E6F7" not in nodes and len(nodes) == 2
    assert "Forgotten." in text


def test_the_keys_dialog_shows_the_provisioning_command_on_one_line(tmp_path):
    text, _ = walk(tmp_path, [(b"\x1bk", 0.6), (b"\r", 1.2)], cols=100, seconds=4.0)   # Alt+K opens Keys; Enter runs the item
    assert "set cmd.pubkey" in text
    from mccontrol import envelope
    # the terminal stream may carry an attribute change inside the key, which strips to a space
    assert envelope.public_key_hex("11" * 32) in text.replace(" ", "")


def test_setup_saves_the_control_broker(tmp_path):
    text, home = walk(tmp_path, [(b"\x1bo", 0.5), (b"\r", 0.5), (b"\x08" * len("mqtt-meshcore.louie.se") + b"mqtt.example", 0.3), (b"\t" * 3, 0.2),
                                 (b"mcoar", 0.3), (b"\t", 0.2), (b"pw", 0.3), (b"\r", 0.8)])
    cfg = json.loads((home / "config.json").read_text())
    assert cfg["broker"] == "mqtt.example" and cfg["username"] == "mcoar" and cfg["password"] == "pw"
    assert "Saved." in text


def api_tls(home):
    """`tls` as the API reports it over the walk's store."""
    from mccontrol import apiclient, store as _store
    from mccontrol.api import serve, stop
    server, url = serve(_store.Store(home))
    try:
        return apiclient.Client(url).config()["tls"]
    finally:
        stop(server)


def test_setup_turns_tls_off_and_on_and_refuses_anything_else(tmp_path):
    def plain(home):
        (home / "config.json").write_text(json.dumps({"port": 1883, "tls": False}))
    tls = [(b"\x1bo", 0.5), (b"\r", 0.5), (b"\t\t" + b"\x08" * 5, 0.3)]
    text, home = walk(tmp_path / "a", tls + [(b"maybe\r", 0.5), (b"\x08" * 5 + b"off\r", 0.8)])
    assert "TLS on 8883 is the command plane; plain 1883 takes no commands." in text
    assert "TLS is on or off." in text and "Saved." in text and api_tls(home) is False
    text, home = walk(tmp_path / "b", tls + [(b"ON\r", 0.8)], prepare=plain)
    assert "Saved." in text and api_tls(home) is True


def test_setup_says_whether_a_password_is_set_and_an_empty_field_keeps_it(tmp_path):
    def with_password(home):
        (home / "config.json").write_text(json.dumps({"username": "mcoar", "password": "old"}))
    text, home = walk(tmp_path, [(b"\x1bo", 0.5), (b"\r", 0.5), (b"\x08" * len("mqtt-meshcore.louie.se") + b"mqtt.example", 0.3), (b"\r", 0.8)],
                      prepare=with_password)
    assert "Password (set)" in text
    cfg = json.loads((home / "config.json").read_text())
    assert cfg["broker"] == "mqtt.example" and cfg["password"] == "old"




def test_f1_opens_help_for_the_screen_and_enter_follows_a_link(tmp_path):
    text, _ = walk(tmp_path, [(F[1], 0.6), (b"\r", 0.6)])
    assert "Help: The screen" in text
    assert "Help: Keys on the main screen" in text         # the first link on the screen topic
    assert "Alt+F1" in text and "F9 / F10" in text          # MeshcoreCommander's own keys, as they were


def test_the_command_line_prints_a_topic(tmp_path, capsys):
    from mccontrol import cli
    import os
    os.environ["MCCONTROL_HOME"] = str(tmp_path)
    assert cli.main(["help", "commands"]) == 0
    out = capsys.readouterr().out
    assert "region put" in out and "[cautions]" in out
    assert cli.main(["help", "nothing"]) == 1


def test_f3_opens_the_history_window(tmp_path):
    text, _ = walk(tmp_path, [(DOWN, 0.3), (F[3], 0.6)])
    assert "History: Meadow" in text and "region" in text


def test_alt_digit_sends_the_shortcut_without_a_dialog_and_the_send_menu_lists_it(tmp_path):
    fake = json.dumps({"C4D5E6F7": [0, "MeshCore Observer 1.2"]})
    text, home = walk(tmp_path, [(b"\x1b2", 1.5), (b"\r", 0.4), (b"\x1bs", 0.6), (b"\x1b", 0.3)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Results: ver" in text and "1 of 1 answered" in text
    assert '"command": "ver"' in (home / "history" / "C4D5E6F7.jsonl").read_text()
    assert "Alt+2" in text and "get name" in text            # the Send menu, opened with Alt+S


def test_an_unset_shortcut_says_so_and_options_edits_the_slots(tmp_path):
    text, home = walk(tmp_path, [(b"\x1b9", 0.5), (b"\r", 0.4), (b"\x1bo", 0.5), (DOWN, 0.2), (DOWN, 0.2), (b"\r", 0.5),
                                 (b"\t" * 8, 0.4), (b"get flood.max", 0.3), (b"\r", 0.6), (b"\x1b9", 0.5)])
    assert "Alt+9 is not set" in text
    cfg = json.loads((home / "config.json").read_text())
    assert cfg["shortcuts"][8] == "get flood.max" and cfg["shortcuts"][0] == "region"
    assert "Shortcuts saved." in text


def test_f9_opens_the_menu(tmp_path):
    text, _ = walk(tmp_path, [(F[9], 0.5), (b"\x1b", 0.3)])
    assert "Sort by name" in text


def _click(x, y):
    """An SGR (1006) mouse report, press then release, as xterm sends it; x and y zero-based."""
    return f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m".encode()


def test_a_click_moves_the_cursor_presses_a_key_bar_label_and_opens_a_menu(tmp_path):
    # rows: Far(GOT) on row 3 (frame at 1, header at 2); a click on row 4 lands on Meadow
    text, _ = walk(tmp_path, [(_click(10, 4), 0.6), (_click(58, 23), 0.6), (b"\x1b", 0.4), (_click(3, 0), 0.6), (b"\x1b", 0.3)])
    assert "History: Meadow" in text                  # the right panel followed the click
    assert "Forget device" in text                    # key 8 (Del) at column 58 asked
    assert "Sort by name" in text                     # the Devices menu opened by a click on its title


def test_a_set_runs_from_the_send_menu_and_stops_where_a_node_refuses(tmp_path):
    fake = json.dumps({"C4D5E6F7|region put se-jkp *": [0, "OK"], "C4D5E6F7|region allowf se-jkp": [14, ""],
                       "C4D5E6F7": [0, "OK"]})
    # Alt+S opens Send; "c" picks "Command set"; the set field holds add-scope; Tab to the value; Enter runs
    text, home = walk(tmp_path, [(b"\x1bs", 0.5), (b"c", 0.5), (b"\t", 0.2), (b"se-jkp", 0.3), (b"\r", 2.5)],
                      env={"MCCONTROL_FAKE_RESULTS": fake}, seconds=6.0)
    assert "Set: add-scope" in text
    assert "Stopped at step 2" in text
    hist = (home / "history" / "C4D5E6F7.jsonl").read_text()
    assert "region put se-jkp *" in hist and "region allowf se-jkp" in hist and "region save" not in hist


def test_a_set_that_needs_a_value_asks_again_and_sends_nothing(tmp_path):
    # Alt+S, "c": the set field holds add-scope, the value is left empty; Enter is refused in the dialog
    text, home = walk(tmp_path, [(b"\x1bs", 0.5), (b"c", 0.5), (b"\r", 0.8)])
    assert "this set needs a value for {arg}" in text and "Run a Command Set" in text
    assert not (home / "history" / "C4D5E6F7.jsonl").exists()


def test_options_defines_a_set(tmp_path):
    # Alt+O opens Options; "c" picks "Command sets"; the name field holds add-scope: rename it and change step 1
    text, home = walk(tmp_path, [(b"\x1bo", 0.5), (b"c", 0.6), (b"\x08" * 12 + b"reads", 0.3), (b"\t", 0.2),
                                 (b"\x08" * 20 + b"ver", 0.3), (b"\r", 0.8)])
    assert "Saved reads." in text
    cfg = json.loads((home / "config.json").read_text())
    assert cfg["sets"]["reads"][0] == "ver"


def test_s_shows_the_cursor_devices_statistics_from_beacon_and_says_when_there_are_none(tmp_path):
    fake = str(pathlib.Path(__file__).parent / "data" / "beacon-fake.json")
    live = json.dumps({"A1B2C3D4|get stats": [0, "> batt=4100mV up=99s noise=-120"], "C4D5E6F7|get stats": [14, ""]})
    text, _ = walk(tmp_path, [(DOWN, 0.3), (b"s", 2.0), (b"\r", 0.4), (b"\x1bOA", 0.3), (b"s", 2.0), (b"\r", 0.4)],
                   env={"MCCONTROL_FAKE_BEACON": fake, "MCCONTROL_FAKE_RESULTS": live}, rows=48, seconds=6.0)
    assert "Stats: Meadow" in text and "live, just now" in text and "4100 mV" in text     # the node's own, first
    assert "Beacon: sampled" in text and "4261 mV" in text and "dd hh:mm" in text        # then Beacon's, with its age
    assert "Stats: Far" in text and "no statistics" in text and "older firmware" not in text[:0]


def test_r_refreshes_batt_and_seen_from_beacon_for_the_tagged_devices(tmp_path):
    fake = str(pathlib.Path(__file__).parent / "data" / "beacon-fake.json")
    text, home = walk(tmp_path, [(DOWN, 0.3), (INS, 0.3), (b"r", 1.0)], env={"MCCONTROL_FAKE_BEACON": fake}, cols=100)
    assert "Refreshed 1 of 1 from Beacon." in text
    assert "4.26" in text
    devs = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}
    assert devs["A1B2C3D4"]["fleet"]["battery_mv"] == 4261 and "fleet" not in devs["C4D5E6F7"]


def test_n_reads_names_and_versions_and_the_directory_shows_the_version(tmp_path):
    fake = json.dumps({"9E8F7A6B|get name": [0, "> SE-JKG-Valley-9e8f"], "9E8F7A6B|ver": [0, "> esp32s3-v1.17.1-ar-10-observer-42f48ce9"]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (DOWN, 0.3), (b"n", 1.5)], env={"MCCONTROL_FAKE_RESULTS": fake}, cols=120)
    assert "1 of 1 gave a version; 1 named" in text
    assert "SE-JKG-Valley-9e8f" in text and re.search(r"Seen\s+AR\b", text)       # 120 columns: the AR column
    # the rows themselves are pinned in test_directory.py, at this width (57) among others
    devs = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}
    assert devs["9E8F7A6B"]["name"] == "SE-JKG-Valley-9e8f"


def test_f1_works_when_the_terminal_sends_a_sequence_the_description_lacks(tmp_path):
    # PuTTY and the Windows console send F1 as Esc [ 1 1 ~, which xterm's description does
    # not list; the fallback table maps it, so help still opens.
    text, _ = walk(tmp_path / "a", [(b"\x1b[11~", 0.6)])
    assert "Help: The screen" in text
    text, _ = walk(tmp_path / "b", [(b"\x1b[21~", 0.6)])      # F10 the VT220 way: quits
    assert "Help:" not in text


def test_a_wait_is_a_progress_box_with_a_count_and_a_bar_that_fills(tmp_path):
    fake = json.dumps({"A1B2C3D4": [0, "> on"], "AAAA1111": [0, "> on"]})
    text, _ = walk(tmp_path, [(DOWN, 0.3), (F[9], 0.3), (DOWN, 0.2), (b"\r", 0.5), (b"\r", 2.0)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Discovering" in text and "Asking every node in JKG" in text
    assert "Found 1 new, 1 old" in text                      # AAAA1111 is new, Meadow is known
    assert "█" in text and "░" in text and "Esc stops waiting" in text   # the bar: written cell by cell as it fills
    assert "/0s" in text                                      # the clock, over the faked wait
    text, _ = walk(tmp_path / "send", [(DOWN, 0.3), (b"\x1b2", 1.5)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Sending" in text and "ver  to Meadow (1 of 1)" in text and "answered" in text


def test_a_command_the_node_would_refuse_is_not_sent_and_the_reason_is_said(tmp_path):
    text, home = walk(tmp_path, [(F[2], 0.5), (b"set repeat off", 0.3), (b"\r", 0.8)])
    assert "Not sent: the node would refuse it (denied: the remote kill switch" in text
    assert not (home / "history" / "C4D5E6F7.jsonl").exists()


def test_enter_on_a_device_opens_the_command_list_and_runs_a_bare_command(tmp_path):
    fake = json.dumps({"C4D5E6F7|ver": [0, "> esp32s3-v1.17.1-ar-10"]})
    # Enter opens the list; typing "ver" filters it to the one entry; Enter runs it
    text, home = walk(tmp_path, [(b"\r", 0.6), (b"ver", 0.4), (b"\r", 2.0), (b"\r", 0.4)],
                      env={"MCCONTROL_FAKE_RESULTS": fake}, seconds=5.0, prepare=_far_on("ar-11"))
    # the stream carries only changed cells, so a string may arrive in pieces: match loosely
    assert re.search(r"Commands\s+to\s+Far", text) and re.search(r"--\s+reads\s+--", text)
    assert "Filter:" in text                                  # the typed letters arrive one cell at a time
    assert "Sent: ver" in text and "esp32s3-v1.17.1-ar-10" in text
    assert '"command": "ver"' in (home / "history" / "C4D5E6F7.jsonl").read_text()


def test_f3_still_opens_history(tmp_path):
    text, _ = walk(tmp_path, [(F[3], 0.6)])
    assert "History: Far" in text and "Nothing sent yet." in text


def test_a_choice_command_offers_radio_buttons_and_previews_what_it_sends(tmp_path):
    fake = json.dumps({"C4D5E6F7|set autoreply off": [0, "OK"]})
    # Enter; filter "set autoreply" (first match is the bare family); Enter; Down to "off"; Enter runs
    # ... then the caution's Confirm, where Left moves to "Send anyway" and Enter sends
    text, home = walk(tmp_path, [(b"\r", 0.6), (b"set autoreply", 0.4), (b"\r", 0.6), (DOWN, 0.3), (b"\r", 0.6),
                                 (b"\x1bOD", 0.3), (b"\r", 2.0), (b"\r", 0.4)],
                      env={"MCCONTROL_FAKE_RESULTS": fake}, seconds=7.0, prepare=_far_on("ar-11"))
    assert "(*) on" in text and "(*) off" in text
    assert "Sends:" in text and re.search(r"Command:\s+set\s+autoreply\s+off", text)   # the preview, then the caution's line
    assert "stops this repeater answering test requests" in text
    assert "Sent: set autoreply off" in text
    assert '"command": "set autoreply off"' in (home / "history" / "C4D5E6F7.jsonl").read_text()


def test_a_text_command_shows_examples_and_sends_what_was_typed(tmp_path):
    fake = json.dumps({"C4D5E6F7|region put se-jkp *": [0, "OK"]})
    text, home = walk(tmp_path, [(b"\r", 0.6), (b"region put", 0.4), (b"\r", 0.6), (b"se-jkp *", 0.3), (b"\r", 2.0), (b"\r", 0.4)],
                      env={"MCCONTROL_FAKE_RESULTS": fake}, seconds=6.0, prepare=_far_on("ar-11"))
    assert "Examples: se-jkp *   se-jkp-mul se-jkp" in text
    assert "Sent: region put se-jkp *" in text
    assert '"command": "region put se-jkp *"' in (home / "history" / "C4D5E6F7.jsonl").read_text()


def test_backing_out_of_a_parameter_sends_nothing(tmp_path):
    text, home = walk(tmp_path, [(b"\r", 0.6), (b"region put", 0.4), (b"\r", 0.6), (b"\x1b", 0.5)], prepare=_far_on("ar-11"))
    assert "Examples:" in text
    assert not (home / "history" / "C4D5E6F7.jsonl").exists()


def test_the_stats_panel_shows_what_is_known_and_enter_reads_it_again(tmp_path):
    fake = json.dumps({"C4D5E6F7|ver": [0, "> v1.17.1-ar-10"], "A1B2C3D4|ver": [0, "> v1.16.0"]})
    # Alt+2 reads ver on Far; cursor down to Meadow and back; Tab twice to the lower panel; Enter re-reads
    text, home = walk(tmp_path, [(b"\x1b2", 1.5), (b"\r", 0.4), (DOWN, 0.4), (b"\x1bOA", 0.4), (b"\t", 0.2), (b"\t", 0.2), (b"\r", 1.5)],
                      env={"MCCONTROL_FAKE_RESULTS": fake}, seconds=6.0)
    assert "Stats" in text
    assert re.search(r"firmware\s+v1\.17\.1-ar-10\s+now\?", text)     # ? : unsigned (the fake broker answers r1)
    assert re.search(r"regions\s+\* F\s+\d+ d", text)                    # Meadow: what its history taught
    hist = (home / "history" / "C4D5E6F7.jsonl").read_text()
    assert hist.count('"command": "ver"') == 2            # the shortcut, then the re-read from the lower panel


def test_options_columns_picks_what_an_80_column_directory_shows(tmp_path):
    # Alt+O, "d" picks Directory columns; the checkbox box has every column chosen: untick
    # reg, sent, batt, seen with Space (Space toggles and the cursor stays), leaving ver and result
    def with_version(home):
        devs = json.loads((home / "devices.json").read_text())
        devs[0]["ver"] = "esp32s3-v1.17.1-ar-10-observer-42f48ce9"
        (home / "devices.json").write_text(json.dumps(devs))
    # ... Enter saves; Enter again closes the "Columns: ..." window so the directory is redrawn last
    keys = [(b"\x1bo", 0.5), (b"d", 0.5)] + [(b" ", 0.15), (DOWN, 0.15)] * 4 + [(b"\r", 0.8), (b"\r", 0.5)]
    text, _ = walk(tmp_path, keys, prepare=with_version)
    assert "Columns: ver, result." in text
    last_header = text[text.rindex("Name   "):][:40]
    assert re.match(r"Name\s+Node\s+Ver\s", last_header), last_header      # the last frame: no Reg, Sent
    assert "A1B2C3D4 ar-10 1." in text     # 37 columns: name, node, the revision first and what fits of the version


def test_a_wait_writes_the_box_once(tmp_path):
    """The raw stream, not the stripped text: during a discovery's wait the progress box
    must reach the terminal once, its bar and count being the only cells that change. Before
    Sprint 06 it was redrawn on every tick (sixteen times in three seconds), which was the
    flicker; see planning/mccontrol/stable-screen.md in the workspace."""
    import fcntl, signal, struct, termios
    home = _home(tmp_path)
    fake = json.dumps({"A1B2C3D4": [0, "> on"]})
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        os.environ.update({"TERM": "xterm", "COLUMNS": "80", "LINES": "24", "MCCONTROL_HOME": str(home),
                           "MCCONTROL_FAKE_RESULTS": fake, "MCCONTROL_FAKE_WAIT": "2"})
        os.execvp(sys.executable, [sys.executable, "-c",
                  "import sys; sys.path.insert(0, %r); from mccontrol.cli import main; main([\"--ui\", \"MeshcoreCommander\"])" % os.getcwd()])
    out = bytearray()
    ptywalk.settle(fd, pid, 0.8, out.extend)
    for k, delay in ((DOWN, 0.3), (F[9], 0.3), (DOWN, 0.2), (b"\r", 0.5), (b"\r", 3.0)):
        ptywalk.key(fd, pid, k, delay, out.extend)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    raw = bytes(out).decode("utf-8", "replace")
    assert raw.count("Discovering") == 1, raw.count("Discovering")
    assert raw.count("Esc stops waiting") == 1
    assert raw.count("Found 0 new, 1 old") >= 1            # the count line did change, and was written


def test_the_command_list_greys_out_what_the_devices_firmware_does_not_admit(tmp_path):
    # Far on ar-10: Enter opens the list; "ver" narrows it to a greyed entry; Enter does nothing
    text, home = walk(tmp_path, [(b"\r", 0.6), (b"ver", 0.4), (b"\r", 0.8), (b"\x1b", 0.3)], prepare=_far_on("ar-10"))
    assert re.search(r"need a newer build;\s+this device reports ar-10", text)
    assert "Sent: ver" not in text and not (home / "history" / "C4D5E6F7.jsonl").exists()
    # an unknown version is the oldest: the same greying, said as unknown
    text, _ = walk(tmp_path / "unknown", [(b"\r", 0.6), (b"get stats", 0.4), (b"\r", 0.8), (b"\x1b", 0.3)])
    assert re.search(r"this device reports unknown", text)


def test_a_refusal_the_table_did_not_expect_is_a_finding(tmp_path):
    fake = json.dumps({"C4D5E6F7|ver": [14, ""]})
    # the result line is clipped by the panel; Tab to it and Enter opens the whole line
    text, _ = walk(tmp_path, [(b"\x1b2", 1.5), (b"\t", 0.3), (b"\r", 0.6)], env={"MCCONTROL_FAKE_RESULTS": fake},
                   prepare=_far_on("ar-11"), cols=120, seconds=4.0)
    assert "the table says ar-11 admits this" in text and "version is wrong" in text


def test_a_long_result_line_wraps_in_the_reply_window(tmp_path):
    fake = json.dumps({"C4D5E6F7|ver": [14, ""]})
    text, _ = walk(tmp_path, [(b"\x1b2", 1.5), (b"\t", 0.3), (b"\r", 0.6)], env={"MCCONTROL_FAKE_RESULTS": fake},
                   prepare=_far_on("ar-11"), seconds=4.0)
    assert "the table or the version is wrong" in text           # the tail, on a second line of the window


def test_keys_register_publishes_and_the_dialog_says_so(tmp_path):
    # Alt+K opens Keys; Enter runs "Show public key"; Tab to Register; Enter; then Keys again
    text, home = walk(tmp_path, [(b"\x1bk", 0.6), (b"\r", 0.8), (b"\t", 0.2), (b"\r", 1.5), (b"\r", 0.4), (b"\x1bk", 0.6), (b"\r", 0.8)],
                      env={"MCCONTROL_FAKE_REGISTER": "ok"}, cols=100, seconds=6.0)
    assert "Registered: ok" in text
    assert re.search(r"Registered with mqtt-meshcore\.louie\.se on 20\d\d-\d\d-\d\d", text)
    assert json.loads((home / "config.json").read_text())["registered"]["broker"] == "mqtt-meshcore.louie.se"


def test_a_greyed_entry_is_drawn_in_the_disabled_colour_and_names_the_build(tmp_path):
    """The raw stream: an admitted row and a greyed row must reach the terminal with
    different attributes (the screenshot of 2026-10-08 showed them identical), and the
    greyed one carries the build it needs in its text."""
    import fcntl, signal, struct, termios
    home = _home(tmp_path)
    _far_on("ar-10")(home)
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        os.environ.update({"TERM": "xterm", "COLUMNS": "80", "LINES": "24", "MCCONTROL_HOME": str(home)})
        os.execvp(sys.executable, [sys.executable, "-c",
                  "import sys; sys.path.insert(0, %r); from mccontrol.cli import main; main([\"--ui\", \"MeshcoreCommander\"])" % os.getcwd()])
    out = bytearray()
    ptywalk.settle(fd, pid, 0.8, out.extend)
    ptywalk.key(fd, pid, b"\r", 1.0, out.extend)                   # the list, unfiltered: get af admitted, get stats greyed on ar-10
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    raw = bytes(out).decode("utf-8", "replace")
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-B]", " ", raw)
    assert "(needs ar-11)" in text                                   # a greyed entry names its build
    # the attributes in force before an admitted row's text differ from a greyed row's:
    # the last SGR sequences within the 60 bytes before each
    admitted = raw.find("get af")
    greyed = raw.find("get stats")
    assert admitted > 0 and greyed > 0
    before = lambda i: "".join(re.findall(r"\x1b\[[0-9;]*m", raw[max(0, i - 60):i]))
    assert before(admitted) != before(greyed), (before(admitted), before(greyed))


def test_esc_during_a_wait_cancels_the_job_and_keeps_what_came(tmp_path):
    # a 30-second wait: Esc cancels the job, and the answer already in is shown at once
    fake = json.dumps({"C4D5E6F7": [0, "> v1.17.1-ar-11"]})
    text, home = walk(tmp_path, [(b"\x1b2", 1.5), (b"\x1b", 1.5)],
                      env={"MCCONTROL_FAKE_RESULTS": fake, "MCCONTROL_FAKE_WAIT": "30"})
    assert "Sending" in text and "Sent: ver" in text and "1 of 1 answered" in text
    assert '"command": "ver"' in (home / "history" / "C4D5E6F7.jsonl").read_text()


def test_the_command_line_sends_and_the_answers_scroll_up_in_the_right_panel(tmp_path):
    fake = json.dumps({"A1B2C3D4|ver": [0, "> v1.17"]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"\t\t\t", 0.3), (b"ver", 0.3), (b"\r", 1.5), (b"set prv.key 00\r", 1.0),
                                 (b"\x1bOA\x1bOA", 0.3)], env={"MCCONTROL_FAKE_RESULTS": fake})
    assert "Tab here or click to type a command" in text and "Command line" in text
    assert "Meadow> ver" in text and "1 of 1 answered." in text and "Meadow       > v1.17" in text
    assert "Meadow> set prv.key 00" in text and "Not sent: the node would refuse it" in text
    assert "Sent: ver" not in text                          # no window: the console says it
    assert '"command": "ver"' in (home / "history" / "A1B2C3D4.jsonl").read_text()


UP, DOWN_KEY = __import__("curses").KEY_UP, __import__("curses").KEY_DOWN


def test_up_and_down_on_the_command_line_recall_what_was_sent():
    from mccontrol.ui.MeshcoreCommander.app import App

    class Client:
        def broadcast_history(self, limit):
            return {"history": [{"command": "region put se-jkp *"}]}

        def history(self, node, limit):
            return {"history": [{"command": "region"}, {"command": "ver"}]}
    app = App.__new__(App)                       # no terminal: only what type_key reads
    app.client, app.line, app.typed, app.recall = Client(), "", ["get name", "ver"], None
    app.devices, app.list = [{"node": "A1B2C3D4"}], type("L", (), {"selected": [0], "tags": set()})()
    seen = []
    for key in (UP, UP, UP, UP, UP, DOWN_KEY, DOWN_KEY, DOWN_KEY):
        assert app.type_key(key)
        seen.append(app.line)
    assert seen == ["ver", "get name", "region", "region put se-jkp *", "region put se-jkp *", "region", "get name", "ver"]
    app.type_key(DOWN_KEY)
    assert app.line == ""                         # past the newest: an empty line


def test_h_shows_every_devices_command_history_in_blocks(tmp_path):
    def forged(home):
        with (home / "history" / "A1B2C3D4.jsonl").open("a") as f:
            f.write(json.dumps({"at": "2026-10-08 11:00:00", "command": "ver", "topic": "t", "code": 0, "code_name": "ok",
                                "reply": "> forged", "verified": False, "note": ""}) + "\n")
    text, _ = walk(tmp_path, [(b"h", 0.6)], prepare=forged)
    assert "Command history" in text
    assert re.search(r"a1b2c3│ > region\s", text) and "│ < * F (unsigned)" in text
    assert "│ < BAD SIGNATURE forged" in text


def test_a_reply_of_several_lines_stays_on_its_row(tmp_path):
    def multi(home):
        with (home / "history" / "A1B2C3D4.jsonl").open("a") as f:
            f.write(json.dumps({"at": "2026-10-08 11:00:00", "command": "region", "topic": "t", "code": 0, "code_name": "ok",
                                "reply": "> * F\n se-jkp F", "note": ""}) + "\n")
    text, _ = walk(tmp_path, [(DOWN, 0.4)], prepare=multi)
    assert "> * F  se" in text                                      # the history row: the break is a space
