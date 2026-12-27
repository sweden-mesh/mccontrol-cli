"""The letters a terminal sends as several bytes, as the three interfaces read them."""
from types import SimpleNamespace

import pytest

from mccontrol import actions, envelope, mcc3
from mccontrol.apiclient import CHARACTER, character, on_screen, typed
from mccontrol.store import Store


class Window:
    """Gives the bytes in turn, then nothing: what curses' window does once its limit has passed."""

    def __init__(self, *keys):
        self.keys, self.limits = list(keys), []

    def getch(self):
        return self.keys.pop(0) if self.keys else -1

    def timeout(self, ms):
        self.limits.append(ms)


@pytest.mark.parametrize("letter", ["å", "Ö", "é", "\u0119", "€", "\uffee", "🏠", "\u200d"])
def test_a_letter_is_read_whole_and_typed(letter):
    first, *rest = letter.encode()
    window, back = Window(*rest, ord("x")), []
    key = character(first, window, back.append)
    assert typed(key) == letter and key >= CHARACTER and window.keys == [ord("x")] and back == []
    assert window.limits[0] > 0 and window.limits[-1] == -1          # it waits as before afterwards


@pytest.mark.parametrize("sent,left,put_back", [
    ([0xE5], [], []),                                # å from a terminal that sends Latin-1
    ([0xE5, 10], [], [10]),                          # and Enter after it: Enter still counts
    ([0xC3, 259], [], [259]),                        # an arrow key
    ([0xA5, 98], [98], []), ([0xC1, 0x81], [0x81], []), ([0xFF, 98], [98], []),       # no letter begins so
    ([0xE0, 0x80, 0x80], [], []), ([0xED, 0xA0, 0x80], [], []),                       # not a letter
    ([0xC2, 0x9B], [], []),                          # a control character
])
def test_bytes_that_are_no_letter_type_nothing(sent, left, put_back):
    window, back = Window(*sent[1:]), []
    key = character(sent[0], window, back.append)
    assert key == sent[0] and typed(key) == "" and window.keys == left and back == put_back


def test_a_row_on_the_screen_holds_no_control_character():
    assert on_screen("> * F\r\n se\x00-jkp\x1b[2J \x9b👩\u200d🔧 å") == "> * F   se -jkp [2J  👩\u200d🔧 å"


def test_only_letters_are_typed():
    assert [typed(k) for k in (31, 32, 126, 127, 128, 255, 259, 511, -1, -97)] == ["", " ", "~"] + [""] * 7


def test_no_road_brings_a_nodes_control_characters_in(tmp_path, monkeypatch):
    owner, node = "11" * 32, "22" * 32
    fields = {"boot": 1, "sequence": 1, "uptime": 1, "clock": 1, "last_counter": 1, "interval": 900, "flags": 0, "mesh": 0,
              "fingerprint": "00000000", "via": 0, "version": "v\x1b1", "region": "", "name": "Fa\x1bgers\x00lätt"}
    keys = mcc3.node_keys(node, envelope.public_key_hex(owner))
    opened = mcc3.open_alive(keys, mcc3.seal_alive(keys, fields))
    assert (opened["name"], opened["version"]) == ("Fagerslätt", "v1")

    store = Store(tmp_path)
    store.add_device("", "4FD099CC" + "A" * 56, "", key="4FD099CC" + "A" * 56)
    monkeypatch.setattr(actions, "send", lambda _s, _c, device=None, **_k: (
        0, 0, {device["node"]: SimpleNamespace(ok=True, reply="> Fa\x1bgers\x00lätt", code=0)}, 0))
    actions.refresh_names(store, store.devices())
    assert store.device("4FD099CC")["name"] == "Fagerslätt"


def test_a_name_from_a_node_loses_its_control_characters():
    assert mcc3.printable("Fager\x1b[2Jsl\x00ätt\r\n\u202e\x9b") == "Fager[2Jslätt"
    assert mcc3.printable("Lou 👩\u200d🔧🏠") == "Lou 👩\u200d🔧🏠"
