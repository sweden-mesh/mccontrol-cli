"""The tool's copy of the firmware's deny list (MqttControlLogic.h, 2026-10-08). Each
group here has a twin in the firmware's test_mqtt_control; the lists must agree."""
import pytest

from mccontrol import actions, denylist, envelope


def travels(command):
    return denylist.refusal(command) is None


def test_the_tuning_writes_and_every_harmless_read_travel():
    for c in ("set txdelay 0.5", "set rxdelay 0", "set af 9", "set cad on", "set int.thresh 1",
              "set flood.max 8", "set flood.max.unscoped 2", "set autoreply.delay 60",
              "get radio", "get radio.rxgain", "get af.anything", "get name", "get public.key",
              "get mqtt1.server", "get cmd", "region", "region put se-jkp *",
              "trigger test", "trigger private " + "AB" * 32, "ver", "reboot", "clkreboot",
              "neighbors", "neighbor.remove A1B2C3D4", "board", "memory", "clear stats",
              "ota check", "clock", "clock sync", "gps on", "powersaving off", "sensor get gps",
              "set name Foo", "set mqtt1.preset meshat.se", "set mqtt2.server x", "set mqtt2.password y",
              "set mqtt.presets 2", "set mqtt.iata GOT", "set mqtt.interval 10"):
        assert travels(c), c


def test_each_denied_group_is_refused_with_a_reason():
    cases = {
        "set prv.key 00": "identity", "set public.key 00": "identity",
        "set cmd off": "control plane", "set cmd.slot 2": "control plane",
        "set cmd.pubkey 00": "control plane", "get cmd.pubkey": "command key",
        "set wifi.pwd x": "credential", "get wifi.ssid": "network", "password x": "credential",
        "get guest.password": "credential", "set alert.psk 00": "credential",
        "get bridge.secret": "credential", "get snmp.community": "credential",
        "get mqtt.owner": "ownership", "set owner.info x": "ownership", "get tls.x": "TLS",
        "get prv.key": "private key", "get prv.keyx": "secret", "set passwordx y": "secret",
        "get mqtt1.password": "slot", "get mqtt6.token": "slot", "get mqtt3.username x": "slot",
        "erase": "destructive", "start webconfig": "SoftAP", "start ota ap": "SoftAP",
        "poweroff": "no way back", "shutdown": "no way back",
        "set bootloader.ver 2": "destructive",
        "set lat 57.78": "position", "get lon": "position", "set role repeater": "role",
        "set repeat off": "kill switch", "set repeat on": "kill switch",
        "set freq 869.6": "radio", "set radio.rxgain 1": "radio", "set tx 20": "radio",
        "set extra.sf 1": "radio", "set dutycycle 10": "radio", "tempradio 869 62.5 8 8": "radio",
        "alert test": "transmission",
        "set advert.interval 1": "airtime", "set flood.advert.interval 1": "airtime",
        "time 12": "clock", "time 1900000000 x": "clock", "log": "serial", "stats-core": "serial", "stats-radio-diag": "serial",
    }
    for command, word in cases.items():
        why = denylist.refusal(command)
        assert why and word in why, (command, why)


def test_the_boundary_rule_and_the_verbs():
    assert travels("set txdelay 1") and not travels("set tx 1")            # tx vs txdelay
    assert travels("set latency 1") and not travels("set lat.x 1")
    assert not travels("reboot now") and not travels("ota check x") and not travels("ota")
    assert not travels("clear") and travels("clear stats")
    # lou-21 (L21-I8): the advert, exactly, under the node's own limit of one per 30 minutes
    assert travels("advert") and travels("advert.zerohop")
    assert not travels("advert now") and not travels("advertx") and not travels("advert.zerohop x")
    assert not travels("floodscan") and not travels("setx autoreply on") and not travels("regionx put se")
    assert denylist.refusal("set") == "names no setting" and denylist.refusal("get") == "names no setting"
    assert "|" in denylist.refusal("region def a|* b|*")


def test_a_refused_command_is_not_signed_and_the_reason_is_in_the_error(tmp_path):
    from mccontrol import store as _store
    store = _store.Store(tmp_path / "home")
    store.create_key()
    store.add_device("MAST", "A1B2C3D4", "JKG")
    with pytest.raises(envelope.EnvelopeError, match="would refuse 'set repeat off': denied: the remote kill switch"):
        actions.send(store, "set repeat off", device=store.device("mast"), dry_run=True)


def test_cautions_cover_what_the_deny_list_newly_admits():
    assert "restarts" in actions.caution("reboot")
    assert "slot 1" in actions.caution("set mqtt1.server mqtt.example")
    assert "region" in actions.caution("set mqtt.iata GOT")
    assert "renames" in actions.caution("set name Foo")
    assert actions.caution("set txdelay 0.5") is None
    assert actions.caution("set repeat off") is None          # denied outright; nothing to ask


def test_ota_update_travels_bare_to_one_node_and_never_as_a_broadcast():
    assert denylist.refusal("ota update") is None
    assert denylist.refusal("ota update now") is not None
    assert denylist.refusal("ota updatex") is not None
    assert "one node at a time" in denylist.broadcast_refusal("  OTA   update ")
    assert denylist.broadcast_refusal("ota check") is None
    assert denylist.broadcast_refusal("region put se-jkp *") is None


def test_reboot_travels_to_one_node_and_never_as_a_broadcast():
    assert denylist.refusal("reboot") is None
    assert "one node at a time" in denylist.broadcast_refusal(" Reboot ")
    assert denylist.broadcast_refusal("reboot now") is None        # denied outright, not a verb
    assert denylist.broadcast_refusal("clkreboot") is None


# -- `at`: a held command (lou-23, the firmware's AtLogic.h) ---------------------------------

def test_at_lists_and_cancels():
    assert denylist.refusal("at") is None
    assert denylist.refusal("AT") is None
    assert denylist.refusal("at cancel 17") is None
    assert denylist.at_form("at cancel 17") == ("cancel", 17)


def test_at_holds_what_the_deny_list_admits_and_nothing_else():
    assert denylist.refusal("at 1900000000 reboot") is None
    assert denylist.refusal("at 1900000000 set txdelay 0.5") is None
    assert denylist.at_form("at 1900000000 set txdelay 0.5") == ("hold", 1900000000, "set txdelay 0.5")
    assert denylist.refusal("at 1900000000 set prv.key 00").startswith("the held command: denied")
    assert denylist.refusal("at 1900000000 erase").startswith("the held command: denied")


def test_at_never_holds_a_transmission_the_clock_itself_rekey_or_a_ping():
    for inner in ("trigger test", "advert", "advert.zerohop", "clock sync", "time 1900000000",
                  "at 1900000001 ver", "rekey 00", "cmd ping", "TRIGGER test"):
        why = denylist.refusal(f"at 1900000000 {inner}")
        assert why and why.startswith("denied: at cannot hold"), (inner, why)
    # whole words: a setting that only begins with one is judged as itself
    assert denylist.refusal("at 1900000000 get advert.interval") is None


def test_an_at_the_node_cannot_read_is_refused():
    for bad in ("at 1900000000", "at cancel", "at cancel x", "at cancel 1 2", "at x ver",
                "at 99999999999 ver", "at 4294967296 ver", "at 123456789012 ver", "at +2h ver",
                "at 1900000000x ver", "at cancel 3x"):
        assert denylist.at_form(bad) == ("bad",), bad
        assert denylist.refusal(bad).startswith("not an at"), bad
    assert denylist.at_form("at 4294967295 ver") == ("hold", 4294967295, "ver")
    assert denylist.at_form("atx") is None and denylist.refusal("atx") is not None
    assert denylist.at_form("at.x") is None


def test_at_inner():
    assert denylist.at_inner("at  1900000000   get  stats") == "get stats"
    assert denylist.at_inner("at cancel 3") is None
    assert denylist.at_inner("get stats") is None


def test_send_turns_a_relative_at_into_the_epoch_before_the_deny_list_judges_it(tmp_path):
    from mccontrol import store as _store
    store = _store.Store(tmp_path / "home")
    store.create_key()
    store.add_device("MAST", "A1B2C3D4", "JKG")
    with pytest.raises(envelope.EnvelopeError, match=r"would refuse 'at [0-9]{10} set repeat off': the held command: denied"):
        actions.send(store, "at +2h set repeat off", device=store.device("mast"), dry_run=True)
