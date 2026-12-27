"""Monolith: its pure helpers and walks of every tile and overlay under a pseudo-terminal
against an in-process API over the scripted broker. What it may import is pinned in
test_isolation.py."""
import curses
import json
import os
import pty
import re
import select
import sys
import time

import ptywalk
from conftest import BEACON_FAKE, NODES, SCRIPT, closed_port
from mccontrol.ui.Monolith import art


def test_monolith_has_its_entry_and_a_one_line_description():
    from mccontrol.ui import Monolith
    assert callable(Monolith.run) and "\n" not in Monolith.DESCRIPTION and Monolith.DESCRIPTION.startswith("Monolith")


# -- the pure helpers ------------------------------------------------------------------

def test_a_sparkline_scales_from_the_lowest_to_the_highest_and_fits_its_width():
    assert art.sparkline([1, 2, 3, 4, 5, 6, 7, 8], 8) == "▁▂▃▄▅▆▇█"
    assert art.sparkline([5, 5, 5], 10) == "▄" * 9               # flat sits in the middle, stretched
    assert art.sparkline([1, None, 8], 6) == "▁▁  ██"            # a gap stays a gap
    assert len(art.sparkline(list(range(100)), 20)) == 20         # buckets when there are more values
    assert art.sparkline(list(range(100)), 20)[0] == "▁" and art.sparkline(list(range(100)), 20)[-1] == "█"
    assert art.sparkline([], 10) == "" and art.sparkline([1, 2], 0) == ""
    assert art.sparkline([1, 8], 2, art.ASCII) == " #"


def test_a_bar_fills_to_its_fraction():
    assert art.bar(0.5, 10) == "█" * 5 + "░" * 5
    assert art.bar(2, 4) == "████" and art.bar(-1, 3) == "░░░"


def test_big_digits_and_the_title_are_three_and_two_rows_of_even_width():
    rows = art.bigtext("12:34")
    assert len(rows) == 3 and len({len(r) for r in rows}) == 1
    title = art.title()
    assert len(title) == 2 and len({len(r) for r in title}) == 1 and len(title[0]) < 80
    assert set("".join(art.bigtext("09", art.ASCII))) <= set("#',. ")
    assert art.duration(3725) == "01:02:05" and art.duration(90061) == "1d 01:01"


def _inside(rect, w, h):
    y, x, rw, rh = rect
    return y >= 0 and x >= 0 and y + rh <= h and x + rw <= w and rw > 0 and rh > 0


def _overlap(a, b):
    return not (a[1] + a[2] <= b[1] or b[1] + b[2] <= a[1] or a[0] + a[3] <= b[0] or b[0] + b[3] <= a[0])


def test_the_grid_reflows_at_80x24_120x40_and_200x60():
    for (w, h), columns, has_clock, head in (((80, 24), 2, False, 1), ((120, 40), 3, True, 3), ((200, 60), 3, True, 3)):
        tiles = art.layout(w, h)
        assert {"header", "hints", "devices", "device", "feed", "status", "history"} <= set(tiles)
        assert ("clock" in tiles) == has_clock and tiles["header"][3] == head
        names = list(tiles)
        for name in names:
            assert _inside(tiles[name], w, h), (w, h, name, tiles[name])
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                assert not _overlap(tiles[a], tiles[b]), (w, h, a, b)
        covered = sum(r[2] * r[3] for r in tiles.values())
        assert covered == w * h, (w, h, covered)                  # the grid uses what it gets
        assert len({tiles[n][1] for n in ("devices", "device", "status")}) == columns
        assert tiles["devices"][2] >= 44 and tiles["device"][3] >= 7 and tiles["feed"][3] >= 7
        assert tiles["history"][3] >= 8 and tiles["devices"][3] >= 14
        if columns == 3:                                          # the status no taller than its lines
            assert tiles["status"][3] == art.STATUS_ROWS + 2 and tiles["history"][1] == tiles["status"][1]
        else:                                                     # 80x24: the history under the directory
            assert tiles["history"][1] == tiles["devices"][1] == 0 and tiles["status"][3] == 6
    assert art.layout(79, 24) == {} and art.layout(80, 23) == {}


def test_the_palettes_have_one_accent_and_a_terminal_without_colour_still_tells_the_roles_apart():
    for name in art.PALETTES:
        assert all(0 <= c < 8 for _n, fg, bg in art.pairs(name, 8) for c in (fg, bg))
        assert any(c >= 8 for _n, fg, bg in art.pairs(name, 256) for c in (fg, bg))
        fg, _dim, accent, bg = art.PALETTES[name][256]
        assert len({fg, accent, bg}) == 3
    mono = art.roles(None)
    assert set(mono) == set(art.ROLES)
    assert mono["cursor"] & curses.A_REVERSE and mono["alert"] & curses.A_REVERSE and mono["bright"] & curses.A_BOLD
    assert len({mono[r] for r in ("base", "dim", "bright", "accent", "cursor", "alert")}) == 6
    coloured = art.roles(lambda n: n << 8)
    assert coloured["accent"] == 3 << 8 and coloured["bright"] == (1 << 8) | curses.A_BOLD
    assert art.glyphs("UTF-8") is art.GLYPHS and art.glyphs("ANSI_X3.4-1968") is art.ASCII


def test_the_palette_filter_is_fuzzy_and_ranks_word_starts_first():
    items = ["send a command", "statistics 24 h", "discover a region", "get name", "set name"]
    assert art.ranked("stat", items)[0] == "statistics 24 h"
    assert art.ranked("dr", items) == ["discover a region"]
    assert art.ranked("sn", items)[0] == "set name"
    assert art.ranked("", items) == items and art.ranked("zz", items) == []
    assert art.wrap("one two three", 7) == ["one two", "three"]


# -- the walks -------------------------------------------------------------------------

CHILD = """
import sys
sys.path.insert(0, {cwd!r})
from mccontrol import store, transport
from mccontrol.api import serve
from mccontrol.apiclient import Client
from mccontrol.ui import Monolith
{pre}
transport.FAKE_WAIT_SECS = {wait}
_server, url = serve(store.Store({home!r}), transport={script!r})
sys.exit(Monolith.run(Client(url)))
"""


def _home(tmp_path, prepare=None):
    from mccontrol import store as _store
    home = tmp_path / "home"
    st = _store.Store(home)
    st.create_key()
    port = closed_port()                    # nothing here may reach a real broker or Beacon
    st.save_config(broker="127.0.0.1", port=port, beacon_url=f"http://127.0.0.1:{port}")
    for name, node, region in NODES:
        st.add_device(name, node, region)
    (home / "history").mkdir(exist_ok=True)
    (home / "history" / "A1B2C3D4.jsonl").write_text(json.dumps(
        {"at": "2026-10-07 11:00:00", "command": "region", "topic": "t", "code": 0, "code_name": "ok", "reply": "> * F", "note": ""}) + "\n")
    if prepare:
        prepare(home)
    return home


class Terminal:
    """Just enough of an xterm to keep the screen curses draws: cursor moves, erases,
    inserts and deletes, scrolling. Colours and modes are ignored."""

    CSI = re.compile(r"\x1b\[([?>]?)([0-9;]*)([A-Za-z@`])")
    OTHER = re.compile(r"\x1b(\][^\x07]*\x07|[()][0-9A-B]|[^\[\]()])")

    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.grid = [[" "] * cols for _ in range(rows)]
        self.y = self.x = self.top = 0
        self.bottom, self.last, self.pending = rows - 1, " ", ""

    def text(self):
        return "\n".join("".join(r).rstrip() for r in self.grid)

    def _scroll(self, at, up=True):
        if up:
            del self.grid[at]
            self.grid.insert(self.bottom, [" "] * self.cols)
        else:
            del self.grid[self.bottom]
            self.grid.insert(at, [" "] * self.cols)

    def feed(self, data):
        data, self.pending, i = self.pending + data, "", 0
        while i < len(data):
            c = data[i]
            if c == "\x1b":
                m = self.CSI.match(data, i) or self.OTHER.match(data, i)
                if not m:
                    self.pending = data[i:]           # a sequence cut by the read
                    return
                i = m.end()
                if m.re is self.CSI and not m.group(1):
                    self._csi([int(v) if v else 0 for v in m.group(2).split(";")] if m.group(2) else [], m.group(3))
                elif m.group(0) == "\x1bM":
                    self._scroll(self.top, up=False) if self.y == self.top else setattr(self, "y", self.y - 1)
                continue
            i += 1
            if c == "\r":
                self.x = 0
            elif c == "\n":
                self._scroll(self.top) if self.y == self.bottom else setattr(self, "y", self.y + 1)
            elif c == "\b":
                self.x = max(0, self.x - 1)
            elif c >= " ":
                self.grid[self.y][min(self.x, self.cols - 1)] = self.last = c
                self.x = min(self.cols, self.x + 1)

    def _csi(self, a, f):
        n = (a[0] if a and a[0] else 1)
        row = self.grid[self.y]
        if f in "Hf":
            self.y, self.x = n - 1, (a[1] if len(a) > 1 and a[1] else 1) - 1
        elif f in "ABCD":
            self.y = max(0, min(self.rows - 1, self.y + {"A": -n, "B": n}.get(f, 0)))
            self.x = max(0, min(self.cols - 1, self.x + {"C": n, "D": -n}.get(f, 0)))
        elif f in "G`":
            self.x = n - 1
        elif f == "d":
            self.y = n - 1
        elif f == "K":
            mode = a[0] if a else 0
            lo, hi = {0: (self.x, self.cols), 1: (0, self.x + 1)}.get(mode, (0, self.cols))
            row[lo:hi] = [" "] * (hi - lo)
        elif f == "J":
            mode = a[0] if a else 0
            rows = range(self.rows) if mode == 2 else range(self.y + 1, self.rows) if mode == 0 else ()
            if mode == 0:
                row[self.x:] = [" "] * (self.cols - self.x)
            for r in rows:
                self.grid[r] = [" "] * self.cols
        elif f == "X":
            row[self.x:self.x + n] = [" "] * len(row[self.x:self.x + n])
        elif f == "P":
            del row[self.x:self.x + n]
            row += [" "] * (self.cols - len(row))
        elif f == "@":
            row[self.x:self.x] = [" "] * n
            del row[self.cols:]
        elif f == "b":
            for _ in range(n):
                if self.x < self.cols:
                    row[self.x] = self.last
                    self.x += 1
        elif f == "r":
            self.top, self.bottom = n - 1, (a[1] if len(a) > 1 and a[1] else self.rows) - 1
            self.y = self.x = 0
        elif f in "LM":
            for _ in range(n):
                self._scroll(self.y, up=f == "M")
        elif f == "S":
            for _ in range(n):
                self._scroll(self.top)


EXITED = []


def walk(tmp_path, keys, cols=80, rows=24, script=None, wait=0.3, prepare=None, settle=1.2, env=None, timed=None, pre=""):
    """Start Monolith in a pty against a fresh API, send `keys` as `(bytes, delay)` pairs,
    and return every screen it showed (one after the other, as text) with the home
    directory. The last screen is `walk.screen`, and every byte it wrote, colours too,
    `walk.raw`. A key of `(cols, rows)` resizes the
    terminal, as a window manager would. `timed` -- `(bytes, text)` -- types the bytes after
    the keys and times, into `walk.latency` (seconds), how long until `text` is gone from the
    screen."""
    import codecs, fcntl, signal, struct, termios
    home = _home(tmp_path, prepare)
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.environ.update(TERM="xterm", COLUMNS=str(cols), LINES=str(rows), MCCONTROL_HOME=str(home),
                          MCCONTROL_FAKE_BEACON=BEACON_FAKE, LANG="C.UTF-8", LC_ALL="C.UTF-8")
        os.environ.pop("MCCONTROL_FAKE_RESULTS", None)
        os.environ.update(env or {})
        code = CHILD.format(cwd=os.getcwd(), wait=wait, home=str(home), script=dict(script or SCRIPT), pre=pre)
        os.execvp(sys.executable, [sys.executable, "-c", code])
    term, decode, screens = Terminal(cols, rows), codecs.getincrementaldecoder("utf-8")("replace"), []
    walk.raw = b""

    def sink(data):
        walk.raw += data
        term.feed(decode.decode(data))
        if not screens or screens[-1] != term.text():
            screens.append(term.text())

    # each wait ends when the board is waiting for a key again (tests/ptywalk.py); the
    # delays are only the upper bound
    open_ = ptywalk.settle(fd, pid, settle, sink)
    for k, delay in keys:
        if isinstance(k, tuple):
            cols, rows = k
            since = ptywalk.switches(pid)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            term = Terminal(cols, rows)
            os.kill(pid, signal.SIGWINCH)
            open_ = ptywalk.settle(fd, pid, delay, sink, since)
        else:
            open_ = ptywalk.key(fd, pid, k, delay, sink)
    if timed and open_:
        data, gone = timed
        assert gone in term.text(), f"{gone!r} is not on the screen to time"
        since, started = ptywalk.switches(pid), time.perf_counter()
        os.write(fd, data)
        walk.latency = None
        while time.perf_counter() - started < 2.0:
            r, _, _ = select.select([fd], [], [], 0.001)
            if r:
                sink(os.read(fd, 65536))
                if gone not in term.text():
                    walk.latency = time.perf_counter() - started
                    break
        open_ = ptywalk.settle(fd, pid, 1.0, sink, since)
    # Ctrl+L: the whole last frame is drawn again
    open_ = ptywalk.key(fd, pid, b"\x0c", 1.0, sink) if open_ else False
    end = time.time() + (1.0 if not open_ else 0)        # the pty closed: give the exit its time
    while not (exited := os.waitpid(pid, os.WNOHANG)[0] == pid) and time.time() < end:
        time.sleep(0.01)
    EXITED[:] = [exited]
    if not EXITED[0]:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    walk.screen = term.text()
    return "\n".join(screens), home


DOWN, UP, ESC, ENTER, TAB = b"\x1bOB", b"\x1bOA", b"\x1b", b"\r", b"\t"


def _ver(node, tag):
    """A prepare hook: `node` reports firmware `tag`, so the command list admits what that
    build admits (an unknown version counts as the oldest, ar-10)."""
    def prepare(home):
        devs = json.loads((home / "devices.json").read_text())
        next(d for d in devs if d["node"] == node)["ver"] = f"esp32s3-v1.17.1-{tag}-observer-2c079ed7"
        (home / "devices.json").write_text(json.dumps(devs))
    return prepare


def _history(home, node):
    path = home / "history" / f"{node}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_the_board_at_80x24_shows_the_directory_status_device_results_and_the_hints(tmp_path):
    text, _ = walk(tmp_path, [(DOWN, 0.4)])
    assert "M O N O L I T H" in text and "DEVICES" in text and "STATUS" in text and "RESULTS" in text
    assert "Meadow" in text and "(unnamed)" in text and "C4D5E6F7" in text and "3 devices" in text
    assert "BROKER" in text and "127.0.0.1" in text and "REG" in text and "no  :register" in text
    assert "STATS MEADOW" in text and re.search(r"regions\s+\* F\s+\d+ d", text)  # what its history taught follows the cursor
    assert re.search(r":\s+menu", text) and re.search(r"Del\s+forget", text) and re.search(r"q\s+quit", text)
    assert "CLOCK" not in text                                                     # no room at 80x24


def test_the_board_reflows_to_three_columns_with_the_title_and_a_clock_at_120x40(tmp_path):
    text, _ = walk(tmp_path, [], cols=120, rows=40)
    assert "CLOCK" in text and "session" in text and art.title()[0] in text
    assert re.search(r"Batt\s+Seen", text) is None                # 120 columns: the directory is 48 wide
    text, _ = walk(tmp_path / "wide", [], cols=200, rows=60)
    assert "CLOCK" in text and re.search(r"Batt\s+Seen\s+Ver", text)


def test_space_tags_star_inverts_and_the_footer_counts(tmp_path):
    text, _ = walk(tmp_path, [(b" ", 0.4), (b" ", 0.4)])
    assert "2 of 3 tagged" in text and "◆ Far" in text
    text, _ = walk(tmp_path / "b", [(b" ", 0.4), (b"*", 0.5)])
    assert "2 of 3 tagged" in text and "◆ Meadow" in text


def test_plus_tags_a_region(tmp_path):
    text, _ = walk(tmp_path, [(DOWN, 0.3), (b"+", 0.5), (b"\r", 0.6)])
    assert "Tag every device in which region?" in text and "2 of 3 tagged" in text


def test_c_sends_to_the_tagged_devices_and_the_feed_shows_each_answer(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b" ", 0.3), (b" ", 0.3), (b"c", 0.5), (b"region", 0.3), (b"\r", 2.0)])
    assert "To 2 tagged in JKG" in text
    assert "SEND region" in text and "2 of 2 answered" in text
    assert "> * F" in text and "refused: not-al" in text
    assert _history(home, "9E8F7A6B")[-1]["command"] == "region"


def test_a_command_that_takes_something_away_asks_first_and_anything_but_y_sends_nothing(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"c", 0.5), (b"region denyf *", 0.3), (b"\r", 0.8), (b"n", 0.8)])
    assert "CONFIRM" in text and "stops this repeater forwarding every message" in text
    assert not [h for h in _history(home, "A1B2C3D4") if "denyf" in h["command"]]
    text, home = walk(tmp_path / "y", [(DOWN, 0.3), (b"c", 0.5), (b"region denyf *", 0.3), (b"\r", 0.8), (b"y", 1.5)])
    assert _history(home, "A1B2C3D4")[-1]["command"] == "region denyf *"


def test_tags_across_two_regions_are_refused(tmp_path):
    text, home = walk(tmp_path, [(b" ", 0.3), (b" ", 0.3), (b"c", 0.8)])
    assert "span more than one region" in text


def test_a_sends_to_every_node_in_a_region(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"a", 0.5), (b"\r", 0.5), (b"get name", 0.3), (b"\r", 2.0)])
    assert "Send to each of your devices in which region?" in text and "To each of your devices in JKG" in text
    assert _history(home, "A1B2C3D4")[-1]["topic"] == "meshcore/JKG/A1B2C3D4/cmd"      # its own, no broadcast
    assert not _history(home, "C4D5E6F7")                     # Far is in GOT and is not asked


def test_a_command_the_node_would_refuse_is_not_sent_and_the_reason_is_said(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"c", 0.5), (b"set prv.key 00", 0.3), (b"\r", 1.0)])
    assert "the node would refuse" in text
    assert _history(home, "A1B2C3D4")[-1]["command"] == "region"


def test_enter_lists_the_commands_greys_what_the_firmware_lacks_and_says_why(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"\r", 0.8), (b"get stats", 0.5), (b"\r", 0.8)])
    assert "COMMANDS" in text and "greyed: need a newer build than ar-10" in text
    assert "get stats  (needs ar-11)" in text and "needs ar-11; the version is unknown" in text
    assert _history(home, "A1B2C3D4")[-1]["command"] == "region"      # nothing sent


def test_a_choice_command_asks_for_its_value_and_sends_it(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"\r", 0.8), (b"set autoreply <", 0.5), (b"\r", 0.8), (DOWN, 0.3),
                                 (b"\r", 0.8), (b"y", 1.5)], prepare=_ver("A1B2C3D4", "ar-11"))
    assert "SET AUTOREPLY" in text and "stops this repeater answering" in text
    assert _history(home, "A1B2C3D4")[-1]["command"] == "set autoreply off"


def test_a_text_command_shows_examples_and_sends_what_was_typed(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"\r", 0.8), (b"region put", 0.5), (b"\r", 0.8), (b"se-jkp *", 0.3),
                                 (b"\r", 1.5)], prepare=_ver("A1B2C3D4", "ar-11"))
    assert "Examples:" in text
    assert _history(home, "A1B2C3D4")[-1]["command"] == "region put se-jkp *"


def test_the_palette_filters_verbs_and_commands_and_runs_statistics_into_sparklines(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b":", 0.6), (b"stat 24", 0.5), (b"\r", 2.5)])
    assert "PALETTE" in text and "statistics 24 h" in text
    assert "STATISTICS" in text and "Beacon: sampled" in text
    assert re.search(r"BATT\s+[▁▂▃▄▅▆▇█]{5,}", text) and "NOISE" in text
    assert "stats (Beacon)" in json.dumps(json.loads((home / "devices.json").read_text())) or "get stats" in text


def test_esc_cancels_a_running_job_and_the_bar_says_how(tmp_path):
    text, home = walk(tmp_path, [(b"c", 0.5), (b"ver", 0.3), (b"\r", 1.2), (ESC, 1.5)], wait=6)
    assert "Esc cancels" in text and re.search("[█░]{10,}", text)
    assert "cancelled; what landed is kept" in text


ALIVE = """from mccontrol import actions
def _alive(store, **_k):
    key = "4FD099CC" + "A" * 56
    return [{"node": key[:8], "key": key, "name": "SE-JKG-MAST", "version": "lou-20", "state": "online",
             "known_as": None, "added": False, "alive": {"state": "online", "region": "se-jkp"}}]
actions.discover_alive = _alive"""


def test_d_finds_your_nodes_from_alive_with_no_region_asked_and_adopts_them(tmp_path):
    text, home = walk(tmp_path, [(b"d", 2.0), (b"\r", 1.0)], pre=ALIVE)
    assert "Find the nodes" not in text and "FOUND 1: ADOPT WHICH?" in text and "se-jkp" not in text
    assert "1 device(s) remembered" in text
    d = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}["4FD099CC"]
    assert d["name"] == "SE-JKG-MAST" and d["region"] == "" and d["key"] == "4FD099CC" + "A" * 56 and d["book_at"] == {"name": 1}


def test_the_palette_discovers_a_region_and_adopts_what_is_new_with_its_name(tmp_path):
    text, home = walk(tmp_path, [(b"\x10", 0.5), (b"discover a region", 0.4), (b"\r", 0.5), (b"\x7f" * 3 + b"JKG", 0.3),
                                 (b"\r", 2.0), (b"\r", 1.0)])
    assert "FOUND 3: ADOPT WHICH?" in text and "B1C2D3E4" in text
    assert "1 device(s) remembered" in text
    devices = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}
    assert devices["B1C2D3E4"]["name"] == "SE-JKG-Uplands"


def test_n_reads_names_and_versions_and_r_refreshes_the_fleet(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (DOWN, 0.3), (b"n", 2.0), (b"r", 2.0)])
    assert "1 of 1 gave a version; 1 named" in text
    assert "refreshed 1 of 3 from Beacon" in text
    devices = {d["node"]: d for d in json.loads((home / "devices.json").read_text())}
    assert devices["9E8F7A6B"]["name"] == "SE-JKG-Valley-9e8f" and devices["A1B2C3D4"]["fleet"]["battery_mv"]


def test_k_shows_the_provisioning_lines_and_g_replaces_the_key_after_a_confirm(tmp_path):
    text, home = walk(tmp_path, [(b"k", 0.6)], cols=100)
    public = re.search(r"set cmd\.pubkey ([0-9A-F]{64})", text).group(1)
    assert "set cmd on" in text and "Not registered with the broker yet" in text
    before = (home / "key.seed").read_text()
    text, home = walk(tmp_path / "g", [(b"k", 0.6), (b"g", 0.6), (b"y", 0.8)])
    assert "Every repeater provisioned with the current key" in text and "key created" in text
    assert public and (home / "key.seed").read_text() != before


def test_register_publishes_the_key_and_the_status_tile_says_so(tmp_path):
    text, _ = walk(tmp_path, [(b"k", 0.6), (b"r", 1.5)], env={"MCCONTROL_FAKE_REGISTER": "ok"})
    assert "registered: ok" in text and re.search(r"REG\s+20\d\d-", text)


def test_setup_saves_the_broker_and_the_test_shows_each_step(tmp_path):
    erase = b"\x7f" * 20
    text, home = walk(tmp_path, [(b":", 0.5), (b"setup", 0.4), (b"\r", 0.6), (erase + b"127.0.0.2", 0.3),
                                 (curses_key("KEY_F2"), 0.8), (b":", 0.5), (b"test the", 0.4), (b"\r", 2.5)])
    assert "CONTROL BROKER" in text and "broker saved" in text
    assert json.loads((home / "config.json").read_text())["broker"] == "127.0.0.2"
    assert "TEST" in text and "FAIL connect and sign in" in text and re.search(r"LINK\s+FAIL", text)


def test_s_opens_setup_and_tls_goes_off_and_on_and_anything_else_is_refused(tmp_path):
    from mccontrol import apiclient, store as _store
    from mccontrol.api import serve, stop

    def api_tls(home):
        server, url = serve(_store.Store(home))
        try:
            return apiclient.Client(url).config()["tls"]
        finally:
            stop(server)
    f2, erase = curses_key("KEY_F2"), b"\x7f" * 5
    tls = [(b"S", 0.6), (b"\t\t" + erase, 0.3)]
    text, home = walk(tmp_path / "a", tls + [(b"maybe", 0.3), (f2, 0.6), (b"\t\t" + erase + b"off", 0.3), (f2, 0.8)])
    assert "CONTROL BROKER" in text and "TLS on 8883 is the command plane" in text
    assert "tls is on or off" in text and "broker saved" in text and api_tls(home) is False
    text, home = walk(tmp_path / "b", tls + [(b"TRUE", 0.3), (f2, 0.8)],
                      prepare=lambda home: _store.Store(home).save_config(port=1883, tls=False))
    assert "broker saved" in text and api_tls(home) is True


def curses_key(name):
    return {"KEY_F2": b"\x1bOQ"}[name]


def test_command_sets_run_with_their_value_and_are_saved_and_removed(tmp_path):
    script = dict(SCRIPT, **{"A1B2C3D4": [0, "OK"]})
    text, home = walk(tmp_path, [(DOWN, 0.3), (b":", 0.5), (b"run a", 0.4), (b"\r", 0.6), (b"\r", 0.6),
                                 (b"se-jkp", 0.3), (b"\r", 4.0)], script=script, wait=0.1)
    assert "{arg}" in text and "every step answered ok" in text
    assert [h["command"] for h in _history(home, "A1B2C3D4")][-4:] == ["region put se-jkp *", "region allowf se-jkp",
                                                                        "region save", "region"]
    text, home = walk(tmp_path / "save", [(b":", 0.5), (b"save a", 0.4), (b"\r", 0.6), (b"probe", 0.3), (b"\r", 0.6),
                                          (b"ver", 0.3), (b"\t", 0.2), (b"get name", 0.3), (curses_key("KEY_F2"), 0.8),
                                          (b":", 0.5), (b"remove a", 0.4), (b"\r", 0.6), (b"add-scope", 0.3), (b"\r", 0.8)])
    sets = json.loads((home / "config.json").read_text())["sets"]
    assert "saved probe: 2 steps" in text and "removed add-scope" in text
    assert sets == {"probe": ["ver", "get name"], "add-scope": []}            # [] is a removed set


def test_alt_digit_sends_the_shortcut_and_an_unset_one_says_so(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"\x1b2", 1.5), (b"\x1b9", 0.8)])
    assert _history(home, "A1B2C3D4")[-1]["command"] == "ver"
    assert "Alt+9 is not set" in text


def test_help_opens_on_the_boards_keys_and_follows_into_its_own_topics(tmp_path):
    text, _ = walk(tmp_path, [(b"?", 0.6), (b"\r", 0.6), (b"\x7f", 0.6), (b"\t" * 2, 0.3), (b"\r", 0.6)])
    assert "MONOLITH KEYS" in text and "Help contents: index" in text      # the keys, from help/Monolith/keys.txt
    assert "THE BOARD" in text and "DEVICES is the device directory" in text   # its first link: the board's own screen
    assert "HELP: CONTENTS" in text and "Backspace goes back" in text       # back, then its third link


def test_h_shows_history_e_edits_and_del_forgets_after_a_confirm(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b"h", 0.6), (ESC, 0.4), (b"e", 0.6), (b"\x7f" * 10 + b"Meadow2", 0.3),
                                 (b"\r", 0.3), (b"\r", 0.3), (b"\r", 0.8)])
    assert "HISTORY MEADOW" in text and "2026-10-07 11:00  region" in text
    assert "saved" in text and "Meadow2" in json.loads(json.dumps([d["name"] for d in json.loads((home / "devices.json").read_text())]))
    text, home = walk(tmp_path / "f", [(b"\x1b[3~", 0.6), (b"y", 0.8)])
    assert "FORGET DEVICE" in text and "forgot Far" in text
    assert "C4D5E6F7" not in (home / "devices.json").read_text()


def test_a_zero_byte_in_what_a_node_said_does_not_stop_the_screen(tmp_path):
    def odd(home):
        devices = json.loads((home / "devices.json").read_text())
        next(d for d in devices if d["name"] == "Far").update(ver="v1\x00x", name="Fa\x00r")
        (home / "devices.json").write_text(json.dumps(devices))
    text, _home_ = walk(tmp_path, [(b"o", 0.5)], prepare=odd)
    assert "Fa r" in text and "embedded null" not in text


def test_a_name_and_a_command_take_letters_outside_ascii(tmp_path):
    text, home = walk(tmp_path, [(b"e", 0.6), (b"\x7f" * 10 + "Fagerslätt".encode(), 0.3), (b"\r", 0.3), (b"\r", 0.3), (b"\r", 0.8),
                                 (b":", 0.4), ("väst".encode(), 0.4), (b"\x1b", 0.4), (b"c", 0.4), ("set name Öst".encode(), 0.4)])
    assert "Fagerslätt" in [d["name"] for d in json.loads((home / "devices.json").read_text())]
    assert "väst" in text and "set name Öst" in text
    text, _home_ = walk(tmp_path / "line", [(b"\t" * 3, 0.4), ("set name Räv".encode(), 0.4)])
    assert "set name Räv" in text


def test_e_makes_the_name_a_node_gave_itself_the_owners_when_it_is_typed(tmp_path):
    def own(home):
        devices = json.loads((home / "devices.json").read_text())
        next(d for d in devices if d["name"] == "Far")["book_at"] = {"name": 1}
        (home / "devices.json").write_text(json.dumps(devices))
    for typed, owners in ((b"", False), (b"Far", True)):
        keys = [(b"e", 0.6)] + ([(typed, 0.3)] if typed else []) + [(b"\r", 0.3), (b"\r", 0.3), (b"\r", 0.8)]
        text, home = walk(tmp_path / f"t{owners}", keys, prepare=own)
        d = next(d for d in json.loads((home / "devices.json").read_text()) if d["node"] == "C4D5E6F7")
        assert "The node calls itself Far." in text and "saved" in text
        assert d["name"] == "Far" and (d["book_at"]["name"] > 1) is owners


def test_o_sorts_columns_pick_and_p_swaps_the_phosphor(tmp_path):
    text, home = walk(tmp_path, [(b"o", 0.5), (b"p", 0.5), (b":", 0.5), (b"columns", 0.4), (b"\r", 0.6), (b" ", 0.2),
                                 (b"\r", 0.8)])
    assert "by region" in text and "green phosphor" in text
    assert json.loads((home / "config.json").read_text())["columns"] == ["sent", "batt", "seen", "ver", "result"]


def test_a_phosphor_the_api_cannot_keep_is_not_shown_either():
    from mccontrol.apiclient import ApiError
    from mccontrol.ui.Monolith.board import Board

    class Refusing:
        def set_config(self, **_changes):
            raise ApiError("unavailable", "the API is not answering", 503)
    board = object.__new__(Board)                                   # no terminal: only what swap_palette touches
    board.client, board.palette, board.colors, board.toasts = Refusing(), "amber", "as drawn", []
    board.swap_palette()
    assert board.palette == "amber" and board.colors == "as drawn"
    assert [(text, role) for _t, text, role in board.toasts] == [("the API is not answering", "alert")]


def test_the_phosphor_is_kept_and_the_next_start_is_drawn_in_it(tmp_path):
    from mccontrol import store as _store
    text, _home = walk(tmp_path / "a", [(b"p", 0.5), (b"q", 0.5)])
    assert "mccontrol  amber" in text and "green phosphor" in text and EXITED[0]
    kept = json.loads((tmp_path / "a" / "home" / "config.json").read_text())["ui_settings"]
    assert kept == {"Monolith": {"palette": "green"}}

    def again(home):                                                # the next start, on what the first left
        _store.Store(home).save_config(ui_settings=kept)
    walk(tmp_path / "b", [], prepare=again)
    assert "mccontrol  green" in walk.screen and b"\x1b[32m" in walk.raw    # the green pair from the start
    walk(tmp_path / "c", [], prepare=lambda home: _store.Store(home).save_config(ui_settings={"Monolith": {"palette": "plaid"}}))
    assert "mccontrol  amber" in walk.screen and b"\x1b[32m" not in walk.raw  # not one of ours: amber


def _click(x, y):
    """An SGR (1006) mouse report, press then release, as xterm sends it; zero-based."""
    return f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m".encode()


def test_a_click_moves_the_cursor_and_presses_a_hint(tmp_path):
    text, _ = walk(tmp_path, [(_click(5, 4), 0.6), (_click(1, 23), 0.8)])
    assert "STATS MEADOW" in text                               # row 4 is the second device
    assert "PALETTE" in text                                    # the first hint is the palette


def test_q_quits(tmp_path):
    walk(tmp_path, [(b"q", 1.0)])
    assert EXITED == [True]


def test_tab_to_the_device_tile_and_enter_reads_a_read_again(tmp_path):
    def prepare(home):
        devs = json.loads((home / "devices.json").read_text())
        next(d for d in devs if d["node"] == "A1B2C3D4")["reads"] = {"get autoreply": {"reply": "> on", "at": "2026-10-07 11:00:00", "seq": 1}}
        (home / "devices.json").write_text(json.dumps(devs))
    text, home = walk(tmp_path, [(DOWN, 0.3), (TAB, 0.4), (b"\r", 1.5)], prepare=prepare)
    assert "get autoreply" in text and "1 of 1 answered" in text
    assert _history(home, "A1B2C3D4")[-1]["command"] == "get autoreply"


def _days_ago(days):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))


def _known(home):
    """A prepare hook: Meadow has answered get autoreply and a read the table does not know,
    and was told its tx delay. The dates are a few days back from today, so the ages the tile
    shows keep one digit, and the columns their width, whenever the suite runs."""
    devs = json.loads((home / "devices.json").read_text())
    next(d for d in devs if d["node"] == "A1B2C3D4")["reads"] = {
        "get autoreply": {"reply": "> on #test-jkg 'test' max 8 hops, direct flood, mode flood, private off",
                          "at": _days_ago(3), "seq": 1},
        "neighbors": {"reply": "> 2 neighbours", "at": _days_ago(3), "seq": 2}}
    (home / "devices.json").write_text(json.dumps(devs))
    with (home / "history" / "A1B2C3D4.jsonl").open("a") as f:
        f.write(json.dumps({"at": _days_ago(2), "command": "set txdelay 0.7", "topic": "t", "code": 0,
                            "code_name": "ok", "reply": "OK", "note": ""}) + "\n")


def test_the_stats_tile_shows_what_is_known_with_its_age_and_a_new_answer_lands_in_it(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3)], cols=120, rows=40, prepare=_known)
    screen = walk.screen
    assert "STATS MEADOW" in screen
    for label, value in (("tx delay", "0.7"), ("autoreply", "on"), ("autoreply hops", "8"), ("autoreply mode", "flood"),
                         ("regions", r"\* F"), ("neighbors", "> 2 neighbours")):
        assert re.search(rf"{label}\s+{value}\s+.*\d+ d", screen), label
    assert screen.index("tx delay") < screen.index("autoreply hops") < screen.index("regions") < screen.index("neighbors")
    text, home = walk(tmp_path / "ver", [(DOWN, 0.3), (b"c", 0.5), (b"ver", 0.3), (b"\r", 1.5)], cols=120, rows=40)
    assert re.search(r"firmware\s+esp32s3-v1\.17\S*…\s+unsigned now", walk.screen)  # the reply lands as a fact, cut


def test_q_while_a_job_runs_cancels_it_and_quits(tmp_path):
    text, home = walk(tmp_path, [(b"c", 0.5), (b"ver", 0.3), (b"\r", 1.2), (b"q", 2.0)], wait=6)
    assert "Esc cancels" in text and EXITED == [True]


class Counting:
    """A client stand-in that answers the reads a cursor move makes and counts every call."""

    def __init__(self):
        self.calls = []

    def facts(self, node):
        self.calls.append(("facts", node))
        return {"node": node, "facts": [], "raw": []}

    def history(self, node, limit=None):
        self.calls.append(("history", node))
        return {"node": node, "history": []}

    def __getattr__(self, name):
        def call(*a, **k):
            self.calls.append((name, a))
            raise AssertionError(f"a cursor move called {name}")
        return call


def test_moving_the_cursor_asks_only_for_the_new_devices_facts_and_history():
    from mccontrol.ui.Monolith.board import Board
    board = Board.__new__(Board)
    board.client = Counting()
    board.devices = [{"node": n, "tagged": False} for _name, n, _r in NODES]
    board.cursor, board.focus, board.shown_node, board.read_cursor = 0, "devices", NODES[0][1], 0
    for _ in range(3):
        assert board.step(curses.KEY_DOWN) == "nav"
    assert board.client.calls == [("facts", NODES[1][1]), ("history", NODES[1][1]),
                                  ("facts", NODES[2][1]), ("history", NODES[2][1])]   # the third move hits the end


def test_without_a_utf8_locale_the_board_draws_in_ascii(tmp_path):
    walk(tmp_path, [(DOWN, 0.3)], env={"LANG": "C", "LC_ALL": "C"})
    screen = walk.screen
    assert "+--" in screen and "| " in screen and "DEVICES" in screen and "Meadow" in screen
    assert not set(screen) & set("╭╮╰╯│─▁▂▃▄▅▆▇█◆◉●↵␣")
    hints = screen.splitlines()[-1]
    assert "Enter cmds" in hints and "Space tag" in hints and "Encmds" not in hints and "Sptag" not in hints
    walk(tmp_path / "click", [(_click(hints.index("cmds"), 23), 0.8)], env={"LANG": "C", "LC_ALL": "C"})
    assert "COMMANDS" in walk.screen                # the hit box is where cmds is painted


def test_a_resize_reflows_the_board_from_80x24_to_120x40(tmp_path):
    walk(tmp_path, [((120, 40), 1.0)])
    screen = walk.screen.splitlines()
    assert "CLOCK" in walk.screen and len(screen) == 40 and max(len(line) for line in screen) > 100


def test_q_during_a_job_nothing_can_cut_short_says_it_waits():
    from mccontrol.ui.Monolith import board as _board
    said = []

    class Client:
        def wait_job(self, job_id, on_progress=None, poll=0.2):
            on_progress({"id": job_id, "verb": "test", "cancellable": False})
            return {"status": "done"}

    b = _board.Board.__new__(_board.Board)
    b.client, b.draw, b.key, b.focus = Client(), lambda: None, lambda timeout: ord("q"), "devices"
    b.toast = lambda text, role="base": said.append(text)
    try:
        b.wait("test", {"id": "1"})
    except _board.Quit:
        pass
    assert said == ["waiting for the broker test to finish, then quitting"]


def test_the_launcher_lists_monolith_and_starts_it_on_a_live_api(tmp_path, monkeypatch, capsys):
    from mccontrol import cli, launch
    from mccontrol.ui import Monolith
    monkeypatch.setenv("MCCONTROL_HOME", str(tmp_path))
    assert cli.main(["--ui", "Nothing"]) == 2
    assert launch.interfaces()["Monolith"] == Monolith.DESCRIPTION and Monolith.DESCRIPTION in capsys.readouterr().err
    assert cli.main([]) == 2                                    # the default is Monolith: no terminal under pytest
    assert "Monolith needs a terminal" in capsys.readouterr().err
    assert cli.main(["--ui", "Monolith"]) == 2                  # the real run: no terminal under pytest
    assert "Monolith needs a terminal" in capsys.readouterr().err
    seen = []
    monkeypatch.setattr(Monolith, "run", lambda client: seen.append(client.devices()["devices"]) or 0)
    assert cli.main([]) == 0 and seen == [[]]                   # kept as the default, run over the API


def test_esc_closes_a_window_at_once(tmp_path):
    """Key to redraw: Esc written to the pty until the overlay's title is gone from the
    screen, five times, under an inherited ESCDELAY of a second (which must not win). The aim
    is under 30 ms (measured 25.7, of which 25 is ESCDELAY; 97 before). The best of five must
    be under 50 ms -- the old 97 fails it -- and every one under 250 ms, room for a loaded
    machine."""
    times = []
    for i in range(5):
        walk(tmp_path / str(i), [(DOWN, 0.3), (b"h", 0.6)], timed=(ESC, "HISTORY MEADOW"), env={"ESCDELAY": "1000"})
        times.append(walk.latency)
    print(f"Esc to the overlay gone: {', '.join(f'{t * 1000:.1f}' if t else '-' for t in times)} ms")
    assert all(t is not None and t < 0.250 for t in times) and min(times) < 0.050
    walk(tmp_path / "slow", [(DOWN, 0.3), (b"h", 0.6)], timed=(ESC, "HISTORY MEADOW"),
         env={"ESCDELAY": "1000", "MCCONTROL_ESCDELAY": "300"})
    assert 0.250 < walk.latency < 1.0                       # the escape hatch for a slow link is taken


def test_the_esc_delay_is_25_ms_unless_mccontrol_escdelay_says_otherwise():
    from mccontrol.ui.Monolith import escdelay
    assert escdelay({}) == 25 and escdelay({"ESCDELAY": "1000"}) == 25
    assert escdelay({"MCCONTROL_ESCDELAY": "150"}) == 150 and escdelay({"MCCONTROL_ESCDELAY": "fast"}) == 25


INPUT = TAB * 3                     # devices -> stats -> results -> the command line


def test_the_command_line_sends_and_the_reply_scrolls_up_above_it(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (INPUT, 0.4), (b"ver", 0.3), (ENTER, 1.5), (b"q?:", 0.3)])
    assert "Meadow ▶ Tab: type a command" in text and "Meadow ▶ ver_" in text
    screen = walk.screen.splitlines()
    feed = [line for line in screen if "SEND ver" in line or "> esp32s3" in line or "Meadow ▶" in line]
    assert len(feed) == 3 and "SEND ver" in feed[0] and "> esp32s3" in feed[1] and "Meadow ▶ q?:_" in feed[2]
    assert screen.index(feed[0]) < screen.index(feed[1]) < screen.index(feed[2])      # oldest up, the line last
    assert re.search(r"↵ send\s+↑↓ recall\s+Esc leave", screen[-1])                 # its own hints
    assert _history(home, "A1B2C3D4")[-1]["command"] == "ver" and not EXITED[0]      # q was typed, not quit


def test_the_command_line_says_a_refusal_inline_asks_before_a_caution_and_recalls(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (INPUT, 0.4), (b"set prv.key 00", 0.3), (ENTER, 1.0),
                                 (b"region denyf *", 0.3), (ENTER, 0.8), (b"n", 0.8), (UP, 0.3), (UP, 0.3)])
    assert re.search(r"✗ set prv\.key 00: the node would", walk.screen)
    assert "CONFIRM" in text and "- region denyf *: not sent" in walk.screen
    assert "Meadow ▶ set prv.key 00_" in walk.screen                                 # Up, Up: the one before
    assert [h["command"] for h in _history(home, "A1B2C3D4")] == ["region"]          # nothing sent


def test_the_command_line_sends_to_the_tagged_esc_leaves_it_and_a_click_focuses_it(tmp_path):
    text, home = walk(tmp_path, [(DOWN, 0.3), (b" ", 0.3), (b" ", 0.3), (INPUT, 0.4), (b"get name", 0.3), (ENTER, 2.0),
                                 (ESC, 0.4)])
    assert "2 tagged ▶ get name_" in text and "2 of 2 answered" in text
    assert _history(home, "9E8F7A6B")[-1]["command"] == "get name"
    assert re.search(r":\s+menu", walk.screen.splitlines()[-1])                     # the board's hints again
    walk(tmp_path / "click", [(_click(50, 21), 0.6), (b"ver", 0.3)])
    assert "Far ▶ ver_" in walk.screen


def _sent(home, node, at, command, reply, code=0):
    with (home / "history" / f"{node or 'all'}.jsonl").open("a") as f:
        f.write(json.dumps({"at": at, "command": command, "topic": "meshcore/JKG/all/cmd" if node is None else "t",
                            "code": code, "code_name": "ok" if code == 0 else "not-allowed", "reply": reply,
                            "note": "" if node else "2 of 2 answered"}) + "\n")


def _histories(home):
    _sent(home, "9E8F7A6B", "2026-10-08 10:00:00", "get ver", "> louie-magic-fw-1.2")
    _sent(home, "9E8F7A6B", "2026-10-08 10:00:01", "get tx.delay", "> 0.5")
    _sent(home, None, "2026-10-07 12:00:00", "get name", None, code=None)
    _sent(home, "C4D5E6F7", "2026-10-06 09:00:00", "set txdelay 9", None, code=14)


def test_the_history_tile_has_a_block_per_device_newest_first_in_the_sketch_format(tmp_path):
    walk(tmp_path, [], prepare=_histories)
    screen = walk.screen.splitlines()
    assert "HISTORY" in screen[15] and "DEVICES" in screen[1]               # 80x24: under the directory
    rows = [line[2:42].rstrip() for line in screen[16:22]]
    assert rows == ["9e8f7a │ > get ver", "       │ < louie-magic-fw-1.2", "       │ > get tx.delay",
                    "       │ < 0.5", "JKG*   │ > get name", "       │ < 2 of 2 answered"]
    walk(tmp_path / "b", [(DOWN, 0.3), (b"c", 0.5), (b"ver", 0.3), (ENTER, 1.5)], prepare=_histories)
    rows = [line[2:42].rstrip() for line in walk.screen.splitlines()[16:22]]
    assert rows[:4] == ["a1b2c3 │ > region", "       │ < * F", "       │ > ver", "       │ < esp32s3-v1.17.1-ar-11-observ…"]
    walk(tmp_path / "c", [], cols=120, rows=40, prepare=_histories)          # the third column: all of it
    assert re.search(r"c4d5e6 │ > set txdelay 9\s+│\n.*│ < refused not-allo…", walk.screen)      # a refusal, cut to the tile


def test_the_history_tile_scrolls_and_the_status_is_no_taller_than_its_lines(tmp_path):
    walk(tmp_path, [(TAB * 4, 0.4), (DOWN * 3, 0.4)], prepare=_histories)
    rows = [line[2:42].rstrip() for line in walk.screen.splitlines()[16:22]]
    assert "↑↓ scrolls" in walk.screen and "◉ HISTORY" in walk.screen
    assert rows[:3] == ["9e8f7a │ < 0.5", "JKG*   │ > get name", "       │ < 2 of 2 answered"]   # whose, again
    walk(tmp_path / "wide", [], cols=120, rows=40, prepare=_histories)
    screen = walk.screen.splitlines()
    status = next(i for i, line in enumerate(screen) if "STATUS" in line)
    assert "JOBS" in screen[status + art.STATUS_ROWS] and "╰" in screen[status + art.STATUS_ROWS + 1]
    assert "HISTORY" in screen[status + art.STATUS_ROWS + 2]


def _forged(home):
    """A prepare hook: Meadow answered ver twice, once signed and once forged, and get
    rxdelay unsigned (an r1)."""
    with (home / "history" / "A1B2C3D4.jsonl").open("a") as f:
        for at, command, reply, verified in (("2026-10-09 10:00:00", "ver", "> real-fw", True),
                                             ("2026-10-09 11:00:00", "ver", "> forged-fw", False),
                                             ("2026-10-09 12:00:00", "get rxdelay", "> 0.3", None)):
            f.write(json.dumps({"at": at, "command": command, "topic": "t", "code": 0, "code_name": "ok",
                                "reply": reply, "verified": verified, "note": ""}) + "\n")


def test_a_forged_answer_is_no_fact_and_history_says_bad_signature_and_an_unsigned_fact_is_marked(tmp_path):
    walk(tmp_path, [(DOWN, 0.3)], cols=200, rows=60, prepare=_forged)
    screen = walk.screen
    assert re.search(r"firmware\s+real-fw\s+\d+ d", screen) and "forged-fw  " not in screen.split("HISTORY")[0]
    assert re.search(r"rx delay\s+0\.3\s+unsigned \d+ [hd]", screen) and "dim: unsigned" in screen
    assert "│ < BAD SIGNATURE forged-fw" in screen
    raw = walk.raw.decode("utf-8", "replace")
    assert "BAD SIGNATURE" in raw
    walk(tmp_path / "narrow", [(DOWN, 0.3)], prepare=_forged)                  # 80x24: no room, the footer says it
    assert "dim: unsigned" in walk.screen and "unsigned 2" not in walk.screen


def test_a_value_cut_to_its_tile_ends_in_an_ellipsis(tmp_path):
    from mccontrol.ui.Monolith import art as _art
    assert _art.cut("louie-magic-fw-1.2", 18) == "louie-magic-fw-1.2" and _art.cut("louie-magic-fw-1.2", 17) == "louie-magic-fw-1…"
    walk(tmp_path, [], prepare=_histories)
    assert "│ < louie-magic-fw-1.2" in walk.screen                                  # it fits at 80x24
    walk(tmp_path / "c", [], cols=120, rows=40, prepare=_histories)
    assert "< refused not-allo…" in walk.screen
    walk(tmp_path / "ascii", [], cols=120, rows=40, prepare=_histories, env={"LANG": "C", "LC_ALL": "C"})
    assert "< refused not-allo~" in walk.screen


def test_after_a_verb_the_history_asks_only_for_the_devices_it_sent_to():
    from mccontrol.ui.Monolith.board import Board
    calls = []

    class Client:
        def history(self, node, limit=None):
            calls.append(node)
            note = "broadcast" if node == "N0001" else ""
            return {"node": node, "history": [{"at": "2026-10-10 10:00:00", "command": "ver", "code": 0, "reply": "> v",
                                               "verified": True, "note": note}] if node in sent else []}

        def broadcast_history(self, limit=None):
            calls.append("broadcasts")
            return {"node": None, "history": []}
    board = Board.__new__(Board)
    board.client, board.last_hist, board.hist_cache, board.broadcasts = Client(), 0.0, {}, {}
    board.devices = [{"node": f"N{i:04}", "last_sent": None, "last_result": None} for i in range(50)]
    sent = set()
    board.load_history(force=True)
    assert len(calls) == 51                                     # the first: every device and the broadcasts
    calls.clear()
    board.load_history(force=True)
    assert calls == []                                          # a verb that sent nothing asks nothing
    sent.add("N0007")
    board.devices[7] = dict(board.devices[7], last_sent="2026-10-10 10:00:00", last_result="ok")
    board.load_history(force=True)
    assert calls == ["N0007"] and board.blocks[0][0] == "n0007"
    calls.clear()
    sent.add("N0001")
    board.devices[1] = dict(board.devices[1], last_sent="2026-10-10 10:00:01", last_result="ok")
    board.load_history(force=True)
    assert calls == ["N0001", "broadcasts"]                     # a broadcast: its region's block too
    calls.clear()
    board.last_hist -= 31
    board.load_history()
    assert len(calls) == 51                                     # the 30 s cadence: everything again


def test_a_reply_of_several_lines_stays_on_its_row(tmp_path):
    """A region map is several lines; drawn as is, curses would carry it onto the rows below."""
    script = dict(SCRIPT, **{"A1B2C3D4": [0, "> * F\n se-jkp F"]})
    walk(tmp_path, [(DOWN, 0.3), (b"c", 0.5), (b"region", 0.3), (ENTER, 1.5)], script=script)
    feed = [line[46:78] for line in walk.screen.splitlines()[16:22]]
    assert "  Meadow         > * F  se-jkp F" in feed             # the results row: the break is a space
