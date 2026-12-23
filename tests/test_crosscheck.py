"""The firmware's verdicts and the tool's tables agree, line for line.

`tests/data/command-verdicts-ar-11.txt` is written by the firmware's own host test
(`test_mqtt_control`, `CrossCheck.EveryKnownCommandsVerdictIsWritten`) from
`mqttCtrlCommandAllowed`; it is copied here at each release (U25). A line that disagrees
with `denylist.refusal` or `firmware.admits(ar-11)` is a drift to fix on one side or the
other, never to paper over."""
import pathlib

from mccontrol import denylist, firmware

FIXTURE = pathlib.Path(__file__).parent / "data" / "command-verdicts-ar-11.txt"


def test_the_firmwares_verdicts_match_the_denylist_and_the_ar_11_row():
    lines = [l.strip() for l in FIXTURE.read_text().splitlines() if l.strip()]
    assert len(lines) > 100
    mismatches = []
    for line in lines:
        verdict, command = line.split("|", 1)
        # the deny list mirrors the newest firmware; a verb admitted later is that row's
        ours = denylist.refusal(command) is None and firmware.arrived_in(command) <= 11
        admits = firmware.admits("esp32s3-v1.17.1-ar-11-x", command)
        if ours != (verdict == "allowed") or admits != (verdict == "allowed"):
            mismatches.append((command, verdict, "tool allows" if ours else "tool refuses", "ar-11 admits" if admits else "ar-11 refuses"))
    assert mismatches == [], mismatches


def _check(fixture, version):
    lines = [l.strip() for l in (pathlib.Path(__file__).parent / "data" / fixture).read_text().splitlines() if l.strip()]
    assert len(lines) > 100
    wrong = [(c, v) for v, c in (l.split("|", 1) for l in lines)
             if firmware.admits(version, c) != (v == "allowed")]
    assert wrong == [], wrong


def test_lou_14_arrc_matches_the_firmwares_verdicts():
    """`command-verdicts-lou-14-arrc.txt` is the firmware's `command-verdicts.txt` (fork/observer,
    test_mqtt_control, an image with auto-reply), copied at lou-14."""
    _check("command-verdicts-lou-14-arrc.txt", "esp32s3-v1.17.1-lou-14-arrc-observer-1a2b3c4d")


def test_lou_14_rc_matches_the_firmwares_verdicts():
    """`command-verdicts-lou-14-rc.txt` is the firmware's `command-verdicts-rc.txt`: the same
    commands in an image without auto-reply, where its triggers and settings are refused."""
    _check("command-verdicts-lou-14-rc.txt", "esp32s3-v1.17.1-lou-14-rc-observer-1a2b3c4d")


def test_lou_19_arrc_matches_the_firmwares_verdicts():
    """`command-verdicts-lou-19-arrc.txt` is the firmware's `command-verdicts.txt` copied at
    lou-19, where `ota update` is admitted."""
    _check("command-verdicts-lou-19-arrc.txt", "esp32s3-v1.18.0-lou-19-arrc-observer-1a2b3c4d")


def test_lou_19_rc_matches_the_firmwares_verdicts():
    _check("command-verdicts-lou-19-rc.txt", "esp32s3-v1.18.0-lou-19-rc-observer-1a2b3c4d")


def test_lou_20_arrc_matches_the_firmwares_verdicts():
    """Copied at lou-20rc, where the plane's settings are `cmd.*` and relaying is `relay`."""
    _check("command-verdicts-lou-20-arrc.txt", "esp32s3-v1.18.0-lou-20rc-arrc-observer-1a2b3c4d")


def test_lou_20_rc_matches_the_firmwares_verdicts():
    _check("command-verdicts-lou-20-rc.txt", "esp32s3-v1.18.0-lou-20rc-rc-observer-1a2b3c4d")


def test_lou_21_arrc_matches_the_firmwares_verdicts():
    """Copied at lou-21 (fork/observer 3dbcfc5e): `advert`, `advert.zerohop`, a whole `time <epoch>` and `filter` admitted."""
    _check("command-verdicts-lou-21-arrc.txt", "esp32s3-v1.18.0-lou-21-arrc-observer-1a2b3c4d")


def test_lou_21_rc_matches_the_firmwares_verdicts():
    _check("command-verdicts-lou-21-rc.txt", "esp32s3-v1.18.0-lou-21-rc-observer-1a2b3c4d")


def test_lou_22_asarrc_matches_the_firmwares_verdicts():
    """Copied at lou-22rc (feature/lou22-observer ec4d4d0e): MeshCore 1.19's read-only password is denied."""
    _check("command-verdicts-lou-22-asarrc.txt", "esp32s3-v1.18.0-lou-22rc-asarrc-observer-1a2b3c4d")


def test_lou_22_asrc_matches_the_firmwares_verdicts():
    _check("command-verdicts-lou-22-asrc.txt", "esp32s3-v1.18.0-lou-22rc-asrc-observer-1a2b3c4d")


def test_lou_23_asarrc_matches_the_firmwares_verdicts():
    """Copied from the `at` work branch (feature/l23-3-at): `at` alone, `at cancel <counter>`, and
    `at <epoch> <command>` with the held command judged as itself, less what `at` may never hold."""
    _check("command-verdicts-lou-23-asarrc.txt", "esp32s3-v1.18.0-lou-23rc-asarrc-observer-1a2b3c4d")


def test_lou_23_asrc_matches_the_firmwares_verdicts():
    """Without auto-reply an `at` may not hold its triggers or settings either."""
    _check("command-verdicts-lou-23-asrc.txt", "esp32s3-v1.18.0-lou-23rc-asrc-observer-1a2b3c4d")


def test_lou_24_asarrc_matches_the_firmwares_verdicts():
    """Copied from lou-lib f5fd757 (L24-72): `get config`, every page of it and held in `at`, denied."""
    _check("command-verdicts-lou-24-asarrc.txt", "esp32s3-v1.19.0-lou-24rc6-asarrc-observer-1a2b3c4d")


def test_lou_24_asrc_matches_the_firmwares_verdicts():
    _check("command-verdicts-lou-24-asrc.txt", "esp32s3-v1.19.0-lou-24rc6-asrc-observer-1a2b3c4d")


def test_lou_22_refuses_every_at():
    lines = [l.strip() for l in (pathlib.Path(__file__).parent / "data" / "command-verdicts-lou-23-asarrc.txt").read_text().splitlines() if l.strip()]
    ats = [c for _v, c in (l.split("|", 1) for l in lines) if c.lower() == "at" or c.lower().startswith("at ")]
    assert len(ats) > 20
    assert [c for c in ats if firmware.admits("esp32s3-v1.18.0-lou-22-asarrc-observer-1a2b3c4d", c)] == []


def test_the_deny_list_matches_the_newest_firmware_line_for_line():
    lines = [l.strip() for l in (pathlib.Path(__file__).parent / "data" / "command-verdicts-lou-24-asarrc.txt").read_text().splitlines() if l.strip()]
    wrong = [(c, v) for v, c in (l.split("|", 1) for l in lines)
             if (denylist.refusal(c) is None) != (v == "allowed")]
    assert wrong == [], wrong
