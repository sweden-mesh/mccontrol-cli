from mccontrol import firmware

AR10 = "esp32s3-v1.17.1-ar-10-observer-42f48ce9"
AR11 = "esp32s3-v1.17.1-ar-11-observer-2c079ed7"


def test_the_revision_is_read_from_the_tag():
    assert firmware.revision(AR10) == 10 and firmware.revision(AR11) == 11
    assert firmware.revision("MeshCore v1.16.0.37-observer-9670035") is None
    assert firmware.revision("") is None and firmware.revision(None) is None
    assert firmware.revision("x-ar-123-y") == 123


def test_ar10_admits_the_old_allowlist_and_nothing_newer():
    for c in ("set autoreply on", "set autoreply.hops 8", "get autoreply", "get autoreply.channel",
              "trigger test", "trigger test a1b2c3d4 S", "trigger private " + "AB" * 32,
              "get txdelay", "get af", "get radio", "get repeat", "get flood.max.unscoped"):
        assert firmware.admits(AR10, c), c
    for c in ("region", "region put se-jkp *", "ver", "get name", "get stats", "set txdelay 0.5",
              "reboot", "neighbors", "get radio.rxgain", "get radio foo", "set autoreplyx 1"):
        assert not firmware.admits(AR10, c), c


def test_ar11_is_the_deny_list_and_the_boundary_is_at_eleven():
    assert firmware.admits(AR11, "region put se-jkp *") and firmware.admits(AR11, "ver") and firmware.admits(AR11, "get stats")
    assert not firmware.admits(AR11, "set repeat off") and not firmware.admits(AR11, "erase")
    assert firmware.entry_for(AR10)[0] == "ar-10" and firmware.entry_for(AR11)[0] == "ar-11"
    assert firmware.entry_for("v1.17.1-lou-15-arrc-x")[0] == "lou-14"   # newer than the table: the newest row
    assert firmware.entry_for("v1.17.1-ar-9-x")[0] == "ar-10"           # older: the oldest row


def test_an_unknown_version_is_treated_as_the_oldest():
    assert firmware.admits(None, "get autoreply") and not firmware.admits(None, "ver")
    assert firmware.admits("MeshCore v1.16.0.37-observer", "trigger test")
    assert not firmware.admits("", "region")


def test_needs_names_the_oldest_build_that_admits():
    assert firmware.needs("get autoreply") == "ar-10"
    assert firmware.needs("ver") == "ar-11" and firmware.needs("region") == "ar-11" and firmware.needs("get stats") == "ar-11"
    assert firmware.needs("erase") is None


LOU_AR = "esp32s3-v1.17.1-lou-14-ar-observer-1a2b3c4d"
LOU_RC = "esp32s3-v1.17.1-lou-14-rc-observer-1a2b3c4d"
LOU_ARRC = "esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d"
AR13 = "esp32s3-v1.17.1-ar-13-observer-16a05810"


def test_lou_is_read_before_ar():
    # An ar-only image carries -ar- after its revision; read first, the hash would be it.
    assert firmware.revision(LOU_AR) == 14 and firmware.revision("x-v1.17.1-lou-14-ar-9f04c21b") == 14
    assert firmware.revision(LOU_ARRC) == 14 and firmware.revision(AR13) == 13
    assert firmware.revision("x-lou-x-ar-13-y") is None
    assert firmware.entry_for(LOU_AR)[0] == "lou-14" and firmware.entry_for(AR13)[0] == "ar-13"
    assert firmware.speaks_v2(LOU_RC)


def test_the_features_come_from_ver():
    assert firmware.features(LOU_AR) == "ar" and firmware.features(LOU_RC) == "rc"
    assert firmware.features(LOU_ARRC) == "arrc"
    assert firmware.features("nrf52840-v1.17.1-lou-14-ar-1a2b3c4d") == "ar"
    assert firmware.features(AR13) == "arrc" and firmware.features(None) == "arrc"   # before lou-14: both
    assert firmware.features("x-v1.17.1-lou-14-rcar-1a2b") == ""        # not a combination
    assert firmware.features("x-v1.17.1-lou-14-1a2b3c4d") == ""         # no token
    base = "esp32s3-v1.19.0-lou-25-base-observer-1a2b3c4d"               # lou-25: none of the three
    assert firmware.features(base) == "base" and firmware.revision(base) == 25
    assert not any(firmware.has(base, code) for code in ("as", "ar", "rc"))
    assert firmware.has(LOU_ARRC, "ar") and firmware.has(LOU_ARRC, "rc") and not firmware.has(LOU_RC, "ar")
    assert not firmware.has("x-lou-14-asar-1", "rc") and firmware.has("x-lou-14-asar-1", "as")


def test_admits_by_features():
    for c in ("trigger test", "trigger test a1b2c3d4 S", "trigger private " + "AB" * 32,
              "set autoreply on", "set autoreply.region se-jkp", "get autoreply", "get autoreply.legacy"):
        assert firmware.admits(LOU_ARRC, c), c
        assert not firmware.admits(LOU_RC, c), c          # rc without ar: refused, so hidden
    for c in ("get stats", "region", "ver", "cmd ping", "set ota.auto on", "get autoreplyx"):
        assert firmware.admits(LOU_RC, c) == firmware.admits(LOU_ARRC, c), c
    assert firmware.admits(LOU_RC, "get stats") and firmware.admits(LOU_RC, "region put se-jkp *")
    # An ar-only image has no plane: nothing travels to it.
    assert not any(firmware.admits(LOU_AR, c) for c in ("ver", "get stats", "trigger test"))


def test_utf8_in_a_command_arrives_with_lou_17_and_an_unknown_version_is_ascii_only():
    assert firmware.admits_utf8("esp32s3-v1.18.0-lou-17-arrc-observer-1a2b3c4d")
    assert not firmware.admits_utf8("esp32s3-v1.18.0-lou-16-arrc-observer-7f153bc")
    assert not firmware.admits_utf8("esp32s3-v1.17.0-ar-10-observer-8530d4bb")
    assert not firmware.admits_utf8(None)


def test_a_release_candidates_revision_is_not_the_feature_rc():
    """`lou-20rc` (operator 2026-11-23): revision 20, and the features are the token after it."""
    arrc = "esp32s3-v1.18.0-lou-20rc-arrc-observer-1d365aba"
    assert firmware.revision(arrc) == 20 and firmware.features(arrc) == "arrc"
    assert firmware.speaks_mcc3(arrc) and firmware.relays(arrc) and not firmware.mesh_only(arrc)
    only_ar = "nrf52840-v1.18.0-lou-20rc-ar-a8ab24d0"
    assert firmware.features(only_ar) == "ar" and not firmware.has(only_ar, "rc")
    second = "nrf52840-v1.18.0-lou-20rc2-rc-a8ab24d0"
    assert firmware.revision(second) == 20 and firmware.features(second) == "rc" and firmware.mesh_only(second)
    assert firmware.features("nrf52840-v1.18.0-lou-20-rc-9ccbb597") == "rc"      # the release, as before


def test_a_version_as_an_alive_names_it_reads_like_vers_answer():
    short = "lou-20rc-arrc-observer-60407864"
    assert firmware.revision(short) == 20
    assert firmware.features(short) == "arrc"
    assert firmware.relays(short) is True
    assert firmware.mesh_only("lou-20rc-rc-1f80c095") is True
    assert firmware.mesh_only(short) is False


def test_a_node_added_by_key_with_no_version_and_no_region_takes_mcc3():
    from mccontrol import actions
    key = "B" * 64
    assert actions.scheme({"node": "BBBBBBBB", "key": key, "region": ""}) == "mcc3"
    assert actions.scheme({"node": "BBBBBBBB", "key": key, "region": "JKG"}) == "old"
    assert actions.scheme({"node": "BBBBBBBB", "key": "BBBBBBBB", "region": ""}) == "old"
    assert actions.scheme({"node": "BBBBBBBB", "key": key, "region": "", "ver": "v1.18.0-lou-19-arrc-observer-1a2b3c4d"}) == "old"


def test_a_setting_with_a_value_arrives_with_its_name():
    lou20 = "nrf52-v1.18.0-lou-20-rc-1a2b3c4d"
    lou21 = "nrf52-v1.18.0-lou-21-rc-1a2b3c4d"
    for c in ("set announce.low 3600", "set announce.critical 0", "get announce.low", "get announce.critical"):
        assert firmware.arrived_in(c) == 21, c
        assert not firmware.admits(lou20, c) and firmware.admits(lou21, c), c
    assert firmware.arrived_in("set announce.lowx 1") == 0       # the name ends at a space or a dot
    assert firmware.arrived_in("get relay.guest") == 21 and firmware.arrived_in("get relay") == 20
    assert firmware.arrived_in("set relay  any") == 21 and firmware.arrived_in("ver") == 0


def test_at_arrives_in_lou_23_and_holds_only_what_the_image_admits():
    new, old = "esp32s3-v1.18.0-lou-23-asarrc-observer-1a2b3c4d", "esp32s3-v1.18.0-lou-22-asarrc-observer-1a2b3c4d"
    for c in ("at", "at cancel 3", "at 1900000000 reboot"):
        assert firmware.admits(new, c) and not firmware.admits(old, c), c
    assert firmware.arrived_in("at 1900000000 get advert.spread") == 23
    rc = "esp32s3-v1.18.0-lou-23-asrc-observer-1a2b3c4d"
    assert firmware.admits(new, "at 1900000000 set autoreply on")
    assert not firmware.admits(rc, "at 1900000000 set autoreply on")
    assert firmware.admits(rc, "at 1900000000 get stats")


def test_an_at_holding_an_autoreply_command_names_the_missing_feature():
    rc = "esp32s3-v1.18.0-lou-23-asrc-observer-1a2b3c4d"
    assert firmware.lacks(rc, "at 1900000000 set autoreply on") == "ar"
    assert firmware.lacks(rc, "at 1900000000 get stats") is None


def test_an_observers_short_alive_version_is_not_mesh_only():
    # lou-22 and later carry an Observer's version in its alive as `o-lou-...` (MqttControlV3.h);
    # read as mesh only, every lou-23 Observer was refused over MQTT (LOUTEST, 2026-12-20).
    short = "o-lou-23rc2-asarrc-915d25df"
    assert firmware.mesh_only(short) is False
    assert firmware.revision(short) == 23 and firmware.relays(short)
    assert firmware.mesh_only("lou-23rc2-asarrc-915d25df") is True


def test_a_gdpr_image_is_an_observer_build_not_mesh_only():
    # lou-24's gdpr images name -gdpr and no -observer in `ver` and in the alive (no `o-` prefix);
    # read as mesh only, a gdpr node with Wi-Fi was filed as mesh only (F21 T-06).
    for v in ("esp32s3-v1.19.0-lou-24-asarrc-gdpr-1a2b3c4", "lou-24-asarrc-gdpr-1a2b3c4",
              "lou-24rc6-asarrc-gdpr-1a2b3c4"):
        assert firmware.mesh_only(v) is False, v
        assert firmware.revision(v) == 24 and firmware.has(v, "rc") and firmware.relays(v), v
    assert firmware.mesh_only("nrf52840-v1.19.0-lou-24-asarrc-1a2b3c4") is True
