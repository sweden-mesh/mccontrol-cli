import datetime
import re

from mccontrol import directory

NOW = datetime.datetime(2026, 10, 7, 12, 0, 0)


def test_relative_times_are_short_and_say_never():
    assert directory.relative(None, NOW) == "-"
    assert directory.relative("2026-10-07 11:59:30", NOW) == "now"
    assert directory.relative("2026-10-07 11:15:00", NOW) == "45 min"
    assert directory.relative("2026-10-07 09:00:00", NOW) == "3 h"
    assert directory.relative("2026-10-04 12:00:00", NOW) == "3 d"
    assert directory.relative("garbage", NOW) == "?"


def _devs():
    return [{"name": "UGO", "node": "B1C2D3E4", "region": "JKG", "last_sent": "2026-10-07 11:00:00", "last_result": "ok"},
            {"name": "", "node": "A1B2C3D4", "region": "JKG", "last_sent": None, "last_result": None},
            {"name": "Far", "node": "C4D5E6F7", "region": "GOT", "last_sent": "2026-10-06 11:00:00", "last_result": "refused: not-allowed"}]


def test_sorting_by_name_region_and_last_sent():
    assert [d["node"] for d in directory.sorted_devices(_devs(), "name")] == ["C4D5E6F7", "B1C2D3E4", "A1B2C3D4"]
    assert [d["node"] for d in directory.sorted_devices(_devs(), "region")] == ["C4D5E6F7", "B1C2D3E4", "A1B2C3D4"]
    assert [d["node"] for d in directory.sorted_devices(_devs(), "last sent")] == ["B1C2D3E4", "C4D5E6F7", "A1B2C3D4"]


def test_a_row_lays_out_the_columns_and_fits_the_width():
    r = directory.row(_devs()[1], 38, NOW)
    assert r.startswith("(unnamed)          A1B2C3D4 JKG  -")
    assert len(r) == 37
    r = directory.row(_devs()[2], 90, NOW)
    assert re.search(r"C4D5E6F7 GOT  1 d\s{20,}refused: not-allowed", r)    # blank Batt, Seen and Ver between
    assert directory.header(38).startswith("Name")


def test_the_footer_counts_tags():
    assert directory.tag_footer(0, 0) == "no devices"
    assert directory.tag_footer(0, 1) == "1 device"
    assert directory.tag_footer(0, 3) == "3 devices"
    assert directory.tag_footer(2, 3) == "2 of 3 tagged"


def test_tagging_a_region():
    assert directory.by_region(_devs(), "jkg") == [0, 1]
    assert directory.by_region(_devs(), "GOT") == [2]
    assert directory.by_region(_devs(), "") == []


def test_the_fleet_columns_show_battery_in_volts_and_the_age_of_the_last_status():
    d = dict(_devs()[1], fleet={"battery_mv": 4261, "seen": (NOW - datetime.timedelta(minutes=12)).isoformat(), "firmware": "x"})
    r = directory.row(d, 100, NOW)
    assert "A1B2C3D4 JKG  -       4.26  12 m" in r
    assert directory.header(100).split()[4:6] == ["Batt", "Seen"]
    assert "   " in directory.row(_devs()[1], 100, NOW)         # no fleet data: blank, never a guess


def test_the_version_column_is_short_and_sorts():
    assert directory.version_short("esp32s3-v1.17.1-ar-10-observer-42f48ce9") == "1.17.1-ar-10"
    assert directory.version_short("MeshCore v1.16.0.37-observer-9670035") == "1.16.0.37"
    assert directory.version_short(None) == ""
    devs = [dict(_devs()[0], ver="v1.17.1-ar-10"), dict(_devs()[1], ver="v1.16.0"), _devs()[2]]
    assert [d.get("ver") for d in directory.sorted_devices(devs, "version")] == ["v1.16.0", "v1.17.1-ar-10", None]
    assert "1.17.1-ar-10" in directory.row(devs[0], 100, NOW)


def test_a_device_not_heard_from_in_seven_days_is_marked_and_one_never_asked_is_not():
    fresh = dict(_devs()[0], last_sent=(NOW - datetime.timedelta(days=10)).isoformat(),
                 last_heard=(NOW - datetime.timedelta(days=2)).isoformat())
    old = dict(_devs()[0], last_sent=(NOW - datetime.timedelta(days=10)).isoformat(),
               last_heard=(NOW - datetime.timedelta(days=8)).isoformat())
    never_heard = dict(_devs()[0], last_sent=(NOW - datetime.timedelta(hours=1)).isoformat(), last_heard=None)
    never_asked = dict(_devs()[0], last_sent=None, last_heard=None)
    beacon_saw = dict(old, fleet={"battery_mv": 4000, "seen": (NOW - datetime.timedelta(days=1)).isoformat()})
    assert not directory.stale(fresh, NOW) and directory.stale(old, NOW)
    assert directory.stale(never_heard, NOW) and not directory.stale(never_asked, NOW)
    assert not directory.stale(beacon_saw, NOW)
    assert directory.row(old, 60, NOW).startswith(old["name"][:16] + " ?")
    assert " ?" not in directory.row(fresh, 60, NOW)[:18]


def test_the_chosen_columns_decide_what_a_narrow_row_shows():
    d = dict(_devs()[0], ver="v1.17.1-ar-10", last_result="ok")
    assert directory.chosen(["ver", "sent"]) == ["sent", "ver"]            # COLUMNS order, not the asking order
    assert directory.chosen(["bogus"]) == list(directory.COLUMNS)           # nothing valid: all
    narrow = directory.row(d, 38, NOW, columns=["ver"])
    assert "1.17.1-ar" in narrow and "GOT" not in narrow       # 37 columns: nine of the version fit
    assert directory.header(38, ["ver"]).split() == ["Name", "Node", "Ver"]
    wide = directory.row(d, 100, NOW)
    assert "JKG" in wide and "1.17.1-ar-10" in wide and wide.rstrip().endswith("ok")
