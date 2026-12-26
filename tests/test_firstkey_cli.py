"""`mccontrol firstkey` (W-45b-3), through the local API: the steps over a fake companion, the
questions asked, what is remembered, and refusals before anything is sent. Never the real home: MCCONTROL_HOME is a tmp dir."""
import builtins
import getpass

import pytest

from mccontrol import cli, mesh, store as _store

NODE = "a1b2c3d4" + "5e" * 28
PASSWORD = "s3cret-admin-pw"


class Comp:
    def __init__(self, result="admin", replies=None):
        self.result, self.replies, self.sent, self.logins = result, dict(replies or {}), [], 0
        self.opened = self.closed = False

    async def open(self):
        self.opened = True

    async def close(self):
        self.closed = True

    async def login(self, key, password):
        self.logins += 1
        return {"result": self.result, "flood": True, "timeout": 0}

    async def cli(self, key, text):
        self.sent.append(text)
        for verb, reply in self.replies.items():
            if text.startswith(verb):
                return {"reply": reply, "others": [{"pubkey_prefix": "beefbeefbeef", "text": "hej"}]}
        return {"reply": "OK", "others": []}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MCCONTROL_HOME", str(tmp_path / "home"))
    st = _store.Store()
    st.create_key()
    st.save_config(companion="serial:/dev/ttyUSB0")
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": PASSWORD)
    return st


def use(monkeypatch, comp, answers=("y",)):
    monkeypatch.setattr(mesh, "open_companion", lambda spec: comp)
    it = iter(answers)
    monkeypatch.setattr(builtins, "input", lambda *a: next(it))


def test_an_observer_image_gets_its_key_and_a_reboot_on_a_yes(home, monkeypatch, capsys):
    comp = Comp(replies={"set cmd on": "OK - reboot to apply"})
    use(monkeypatch, comp, answers=("y", "y"))
    assert cli.main(["firstkey", NODE, "--name", "Meadow"]) == 0
    assert comp.sent == [f"set cmd.pubkey {home.public_key().upper()}", "set cmd on", "reboot"]
    d = home.device("A1B2C3D4")
    assert d["name"] == "Meadow" and d["key"].lower() == NODE and not d.get("mesh_only")
    assert home.history("A1B2C3D4")[-1]["command"] == "first key set, via admin"
    out = capsys.readouterr().out
    assert "reboot sent" in out and "also fetched from your companion" in out and "hej" in out
    assert PASSWORD not in out and comp.opened and comp.closed


def test_the_reboot_is_asked_separately_and_a_no_keeps_it_running(home, monkeypatch, capsys):
    comp = Comp(replies={"set cmd on": "OK - reboot to apply"})
    use(monkeypatch, comp, answers=("y", "n"))
    assert cli.main(["firstkey", NODE]) == 0
    assert "reboot" not in comp.sent and "not rebooted" in capsys.readouterr().out


def test_a_plain_ok_marks_the_node_mesh_only(home, monkeypatch):
    use(monkeypatch, Comp(), answers=("n",))
    assert cli.main(["firstkey", NODE, "--yes"]) == 0
    assert home.device("A1B2C3D4")["mesh_only"] is True


def test_a_refusal_stops_at_that_step_with_the_firmwares_line(home, monkeypatch, capsys):
    comp = Comp(replies={"set cmd.pubkey": "Err - the admin password is still the default"})
    use(monkeypatch, comp, answers=("y", "n"))
    assert cli.main(["firstkey", NODE]) == 1
    out = capsys.readouterr().out
    assert "Err - the admin password is still the default" in out and "change it first" in out
    assert comp.sent == [f"set cmd.pubkey {home.public_key().upper()}"] and home.device("A1B2C3D4") is None


def test_no_on_the_airtime_question_sends_nothing(home, monkeypatch):
    comp = Comp()
    use(monkeypatch, comp, answers=("n",))
    assert cli.main(["firstkey", NODE]) == 2 and comp.logins == 0 and not comp.opened


def test_a_plain_network_companion_is_refused_before_anything(home, monkeypatch, capsys):
    home.save_config(companion="tcp:192.168.1.33:5001")
    comp = Comp()
    use(monkeypatch, comp, answers=("n",))
    assert cli.main(["firstkey", NODE, "--yes"]) == 1
    assert "serial, Bluetooth" in capsys.readouterr().err and comp.logins == 0 and not comp.opened


def test_a_guest_login_says_so_and_counts_the_try(home, monkeypatch, capsys):
    use(monkeypatch, Comp(result="guest"), answers=("n",))
    assert cli.main(["firstkey", NODE, "--yes"]) == 1
    assert "guest" in capsys.readouterr().out


def test_without_a_name_the_node_is_added_unnamed(home, monkeypatch):
    use(monkeypatch, Comp(), answers=("y", ""))                            # go on; no reboot
    assert cli.main(["firstkey", NODE]) == 0
    d = home.device("A1B2C3D4")
    assert d["name"] == "" and "name" not in (d.get("book_at") or {})      # its id is not a name you gave it
