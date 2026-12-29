"""Read-only, hermetic lifecycle, screen and sound transition contracts."""
from datetime import datetime, timedelta, timezone
import json
import pytest

from ocpp_reports.lcd_hook import (short_location, minutes_since, fresh_soc,
                                   project, transitions, one_cycle)

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)


def data(c1="Charging", c0="Available", tx=True, stop=None, reason=None):
    observed = (NOW - timedelta(minutes=37)).isoformat()
    items = [
        {"source_id": "abc", "charger_id": "ABB", "connector_id": 0,
         "status": c0, "location": "Porsche Monterrey",
         "status_observed_at": observed},
        {"source_id": "abc", "charger_id": "ABB", "connector_id": 1,
         "status": c1, "location": "Porsche Monterrey",
         "status_observed_at": observed, "transaction_id": 9 if tx else None},
    ]
    transaction = {
        "source_id": "abc", "charger_id": "ABB", "connector_id": 1, "id": 9,
        "started_at": observed, "stopped_at": stop.isoformat() if stop else None,
        "reason": reason,
        "soc": 78, "soc_provenance": "ocpp-meter-values",
        "soc_observed_at": (NOW - timedelta(seconds=30)).isoformat(),
    }
    return {"sources": [{"source_id": "abc", "last_ingested_at": NOW.isoformat()}],
            "connectors": items, "transactions": [transaction]}


def test_location_abbreviation_and_elapsed():
    assert minutes_since((NOW - timedelta(minutes=37)).isoformat(), NOW) == "037"
    assert short_location("Porsche Monterrey", "037") == "P Monterrey 037m"
    assert len(short_location("Longer Secondword", "999")) <= 16
    assert short_location("Three Very Long Words", "003").endswith(" 003m")
    assert minutes_since(None, NOW) == "---"


def test_charging_and_verified_soc():
    frames, states = project(data(), now=NOW)
    assert len(frames) == 1
    assert frames[0]["line1"] == "P Monterrey 037m"
    assert frames[0]["line2"] == "Charging 78%"
    assert states["abc|ABB|1"]["state"] == "Charging"


def test_stale_soc_suppressed():
    session = data()
    session["transactions"][0]["soc_observed_at"] = (NOW - timedelta(minutes=5)).isoformat()
    assert project(session, now=NOW)[0][0]["line2"] == "Charging"


def test_connectors_fault_do_not_generate_station_alarm():
    frames, states = project(data(c1="Faulted", c0="Available"), now=NOW)
    assert frames == []
    assert states["abc|ABB|1"]["state"] == "Faulted"
    before = {"abc|ABB|1": {"state": "Charging", "tx": 9}}
    assert transitions(before, states) == []  # ABB C1 fault with healthy C0


def test_station_fault_visible_and_alertable():
    frames, states = project(data(c1="Faulted", c0="Faulted"), now=NOW)
    assert [f["line2"] for f in frames] == ["Faulted"]
    assert transitions({"abc|ABB|0": {"state": "Available", "tx": None}}, states) == [
        ("abc|ABB|0", "warning")]


def test_emergency_stop_visible_even_with_c0_available():
    stop = NOW - timedelta(seconds=10)
    frames, states = project(data(c1="Available", c0="Available",
                                  stop=stop, reason="EmergencyStop"), now=NOW)
    assert [f["line2"] for f in frames] == ["EmergencyStop"]
    assert frames[0]["until"] == (stop + timedelta(seconds=120)).isoformat()
    assert states["abc|ABB|0"]["state"] == "EmergencyStop"


def test_complete_120_seconds_not_offline_artifact():
    stop = NOW - timedelta(seconds=119)
    frames, states = project(data(c1="Available", tx=False, stop=stop), now=NOW)
    assert [f["line2"] for f in frames] == ["Complete"]
    assert frames[0]["line1"] == "P Monterrey 035m"  # fixed end-start duration
    frames, _ = project(data(c1="Available", tx=False,
                             stop=NOW-timedelta(seconds=121)), now=NOW)
    assert frames == []


def test_stale_ingestion_disables_outputs_without_false_complete():
    session = data()
    session["sources"][0]["last_ingested_at"] = (NOW - timedelta(minutes=10)).isoformat()
    assert project(session, now=NOW) == ([], {})


def test_sounds_exactly_once_per_status_transition():
    current = {"a": {"state": "Charging", "tx": 9},
               "b": {"state": "Preparing", "tx": None}}
    assert transitions(None, current) == []
    assert transitions(current, current) == []
    after = {"a": {"state": "Complete", "tx": 9, "audible": True},
             "b": {"state": "Charging", "tx": 10, "audible": True}}
    assert transitions(current, after) == [("a", "ok"), ("b", "ok")]


def test_periodic_refresh_never_replays_sound(tmp_path, monkeypatch):
    from ocpp_reports import lcd_hook
    monkeypatch.setattr(lcd_hook, "snapshot", lambda *args, **kw: data())
    calls = []
    def fake_run(args, **kw):
        calls.append(args)
        return type("Result", (), {"returncode": 0})()
    state = tmp_path / "hook.json"
    assert one_cycle(tmp_path / "no-db-access", state, lcd="lcd", sound="sound", run=fake_run, now=NOW)["frames"] == 1
    assert one_cycle(tmp_path / "no-db-access", state, lcd="lcd", sound="sound", run=fake_run, now=NOW)["transitions"] == 0
    assert len(calls) == 2
    assert [item[1] for item in calls] == ["reports", "reports"]


def test_send_failure_has_no_sound_and_does_not_replay(tmp_path, monkeypatch):
    from ocpp_reports import lcd_hook
    monkeypatch.setattr(lcd_hook, "snapshot", lambda *args, **kw: data())
    state = tmp_path / "hook.json"
    with pytest.raises(RuntimeError):
        one_cycle(tmp_path / "db", state, lcd="lcd", sound="sound",
                  run=lambda *a, **kw: type("Result", (), {"returncode": 1})(), now=NOW)
    assert json.loads(state.read_text())["schema"] == 1


def test_multiple_charges_have_distinct_carousel_entries():
    sample = data()
    sample["connectors"].append({
        "source_id": "abc", "charger_id": "ABB", "connector_id": 2,
        "status": "Preparing", "location": "Audi Valle",
        "status_observed_at": (NOW - timedelta(minutes=4)).isoformat(),
        "transaction_id": None,
    })
    frames, states = project(sample, now=NOW)
    assert len(frames) == 2
    assert [item["line1"] for item in frames] == [
        "P Monterrey 037m", "A Valle 004m"]
    assert len({item["id"] for item in frames}) == 2
    assert states["abc|ABB|1"]["state"] == "Charging"
    assert states["abc|ABB|2"]["state"] == "Preparing"


def test_second_worker_cannot_duplicate_sounds(tmp_path):
    import fcntl
    from ocpp_reports.lcd_hook import run_worker
    path = tmp_path / "hook.json"
    with open(str(path) + ".lock", "w") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            run_worker(tmp_path / "unused.sqlite", path, once=True)

def test_verified_stop_supersedes_last_known_charging_state():
    sample = data(c1="Charging", stop=NOW - timedelta(seconds=10))
    frames, states = project(sample, now=NOW)
    assert len(frames) == 1
    assert frames[0]["line2"].startswith("Complete")
    assert states["abc|ABB|1"]["state"] == "Complete"


def test_new_session_does_not_show_prior_session_complete():
    sample = data(c1="Charging", stop=NOW - timedelta(seconds=10))
    sample["connectors"][1]["transaction_id"] = 10
    sample["transactions"].append({
        "source_id": "abc", "charger_id": "ABB", "connector_id": 1, "id": 10,
        "started_at": (NOW - timedelta(minutes=2)).isoformat(),
        "stopped_at": None,
    })
    frames, states = project(sample, now=NOW)
    assert len(frames) == 1
    assert frames[0]["line2"].startswith("Charging")
    assert states["abc|ABB|1"]["tx"] == 10


@pytest.mark.parametrize("charge_sounds", [False, True])
def test_worker_distinguishes_charge_boundaries_without_replaying(
    tmp_path, monkeypatch, charge_sounds,
):
    from ocpp_reports import lcd_hook

    # A first snapshot, then a true start, a refresh, and a verified stop.
    snapshots = iter([
        data(c1="Preparing", tx=False),
        data(),
        data(),
        data(c1="Available", tx=False, stop=NOW - timedelta(seconds=10)),
        data(c1="Available", tx=False, stop=NOW - timedelta(seconds=10)),
    ])
    monkeypatch.setattr(lcd_hook, "snapshot", lambda *args, **kw: next(snapshots))
    monkeypatch.setattr(lcd_hook, "transaction_timeline", lambda *args, **kw: {"points": []})
    state = tmp_path / "state.json"
    calls = []

    def fake_run(args, **kw):
        if args[0] == "sound":
            # Output happens only after the durable marker for the transition.
            calls.append((args, lcd_hook.read_state(state)["abc|ABB|1"]["state"]))
        return type("Result", (), {"returncode": 0})()

    counts = [one_cycle(tmp_path / "db", state, lcd="lcd", sound="sound",
                        run=fake_run, now=NOW, charge_sounds=charge_sounds)["transitions"]
              for _ in range(5)]
    assert counts == [0, 1, 0, 1, 0]
    assert [name for _, name in calls] == ["Charging", "Complete"]
    if not charge_sounds:
        assert [argv for argv, _ in calls] == [["sound", "ok"], ["sound", "ok"]]
        return

    expected_signature = [[587.33, .085, .035], [739.99, .085, .045], [659.25, .14, .2]]
    expected_tails = [
        [[659.25, .075, .025], [880, .12, .14]] * 2
        + [[659.25, .075, .025], [880, .15, 0]],
        [[659.25, .085, .025], [440, .14, .14]] * 2
        + [[659.25, .085, .025], [440, .18, 0]],
    ]
    for (argv, _), tail in zip(calls, expected_tails, strict=True):
        assert argv[:3] == ["sound", "play", "--sequence"]
        assert len(argv) == 4
        assert json.loads(argv[3]) == {
            "format": "gway-piano-v1", "notes": expected_signature + tail,
        }


def test_charge_sequences_do_not_override_other_cues():
    from ocpp_reports.lcd_hook import _sound_argv

    for state, cue in [("Preparing", "notice"), ("Faulted", "warning"),
                       ("Unavailable", "warning"), ("EmergencyStop", "error")]:
        assert _sound_argv("sound", state, cue, charge_sounds=True) == ["sound", cue]


def test_rejected_charge_sequence_is_not_retried_or_replaced(tmp_path, monkeypatch, capsys):
    from ocpp_reports import lcd_hook

    snapshots = iter([data(c1="Preparing", tx=False), data(), data()])
    monkeypatch.setattr(lcd_hook, "snapshot", lambda *args, **kw: next(snapshots))
    monkeypatch.setattr(lcd_hook, "transaction_timeline", lambda *args, **kw: {"points": []})
    calls = []

    def fake_run(args, **kw):
        calls.append(args[:3])
        return type("Result", (), {"returncode": int(args[0] == "sound")})()

    for _ in range(3):
        one_cycle(tmp_path / "db", tmp_path / "state.json", lcd="lcd", sound="sound",
                  run=fake_run, now=NOW, charge_sounds=True)
    assert [argv for argv in calls if argv[0] == "sound"] == [
        ["sound", "play", "--sequence"]
    ]
    assert "sound forwarding unconfirmed (no fallback/retry)" in capsys.readouterr().err
