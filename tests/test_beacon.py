"""The Beacon client against answers in the shape of Beacon 2.0.3 (`tests/data/beacon-fake.json`,
every node, id, position, time and reading in it is made up): no network."""
import pathlib

import pytest

from mccontrol import beacon, store as _store

FAKE = str(pathlib.Path(__file__).parent / "data" / "beacon-fake.json")
OID = "2dbb8990-2a6a-4fb8-adef-8a581498a803"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MCCONTROL_FAKE_BEACON", FAKE)
    s = _store.Store(tmp_path / "home")
    s.add_device("Meadow", "A1B2C3D4", "JKG")
    s.add_device("Ridge", "1D5E6F7A", "JKG")
    s.add_device("Hillside", "C4D5E6F7", "JKG")      # known to Beacon, never published a status
    s.add_device("Nobody", "00000000", "JKG")        # not known to Beacon at all
    return s


def test_one_nodes_read_resolves_and_caches_every_observer_id_in_the_region(store):
    assert beacon.observer_for(store, store.device("meadow")) == OID
    cached = {d["node"]: d.get("observer_id") for d in store.devices()}
    assert cached["A1B2C3D4"] == OID and cached["1D5E6F7A"] == "e8d7412b-be4a-449b-a04c-6dbaa343cf75"
    assert cached["C4D5E6F7"] is None and cached["00000000"] is None
    with pytest.raises(beacon.BeaconError, match="never published"):
        beacon.observer_for(store, store.device("hillside"))
    with pytest.raises(beacon.BeaconError, match="does not know"):
        beacon.observer_for(store, store.device("nobody"))


def test_the_cached_id_is_used_without_a_read(store, monkeypatch):
    beacon.observer_for(store, store.device("meadow"))
    monkeypatch.setenv("MCCONTROL_FAKE_BEACON", "/nonexistent")
    assert beacon.observer_for(store, store.device("meadow")) == OID


def test_stats_carry_the_sample_and_its_age_never_a_bare_number(store):
    sample = beacon.stats(store, store.device("meadow"), now=1790801234.567 + 125)
    assert sample["stats"]["battery_mv"] == 4261 and sample["stats"]["noise_floor"] == -114
    assert sample["age_secs"] == 125 and sample["model"] == "Heltec V3"
    lines = beacon.stat_lines(sample)
    assert lines[0].startswith("sampled 2 min ago  Heltec V3")
    assert "battery            4261 mV" in lines
    assert any(l.startswith("uptime             17 d 7 h") for l in lines)


def test_telemetry_is_bucketed_and_the_bounds_are_checked(store):
    points = beacon.telemetry(store, store.device("meadow"), "24h", "6h")
    assert len(points) == 5 and points[0]["batteryMv"] == 3967
    lines = beacon.telemetry_lines(points)
    assert lines[0].startswith("dd hh:mm") and len(lines) == 6 and "3967" in lines[1] and len(lines[1]) <= 38
    with pytest.raises(beacon.BeaconError, match="range"):
        beacon.telemetry(store, store.device("meadow"), "1h", "6h")


def test_an_unreachable_beacon_is_an_error_with_the_url_in_it(store, monkeypatch):
    monkeypatch.delenv("MCCONTROL_FAKE_BEACON")
    store.save_config(beacon_url="http://127.0.0.1:9/api/v1")
    monkeypatch.setattr(beacon, "TIMEOUT_SECS", 1)
    with pytest.raises(beacon.BeaconError, match="unreachable at http://127.0.0.1:9/api/v1"):
        beacon.observer_for(store, store.device("ridge"), refresh=True)


def test_age_text():
    assert beacon.age_text(30) == "30 s ago" and beacon.age_text(600) == "10 min ago"
    assert beacon.age_text(7200) == "2 h ago" and beacon.age_text(300000) == "3 d ago"
