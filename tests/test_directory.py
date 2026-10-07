import datetime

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
    assert "C4D5E6F7 GOT  1 d                 refused: not-allowed" in r     # blank Batt and Seen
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
