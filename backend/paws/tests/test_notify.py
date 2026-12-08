"""Tests of the notifications on the phone."""

import json
from datetime import datetime, timezone

import pytest

from paws_server import backup, dashboard, database, notify
from paws_server.protocol import parse_rows

HEADER = ("timestamp,time_valid,temperature_c,humidity_pct,pressure_hpa,"
          "battery_v,battery_ma\n")
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
DAY = datetime(2026, 12, 8, 11, 0)        # local time, out of the quiet hours


def make_data(tmp_path, rows, backup_ok=True):
    connection = database.connect(tmp_path / "measurements.db")
    database.insert_rows(connection, parse_rows(HEADER + rows))
    connection.close()
    (tmp_path / backup.STATUS_FILE).write_text(json.dumps(
        {"time": "2026-12-08T03:30:00+01:00", "ok": backup_ok,
         "remote": None, "error": None if backup_ok else "no network"}))
    return tmp_path


HEALTHY = ("2026-12-08T09:30:00Z,1,8.1,90.0,1015.0,4.12,-44.0\n"
           "2026-12-08T09:45:00Z,1,8.3,89.0,1015.1,4.12,-44.0\n")


@pytest.fixture
def sent(monkeypatch):
    # The notifications are kept here instead of being sent to ntfy
    sent = []
    monkeypatch.setattr(notify, "send", lambda url, topic, title, message:
                        sent.append((title, message)))
    return sent


def test_the_limits_are_the_ones_of_the_dashboard():
    assert notify.SILENT_AFTER == dashboard.STALE_AFTER
    assert notify.BATTERY_LOW_V == dashboard.BATTERY_LOW_V


def test_a_healthy_station_has_no_problem(tmp_path):
    data_dir = make_data(tmp_path, HEALTHY)
    connection = database.connect(data_dir / "measurements.db")
    assert notify.problems(connection, data_dir, NOW) == {}


def test_each_problem_is_found(tmp_path):
    # The last row is 3 hours old, without the air sensor, with a low
    # battery; the backup failed
    data_dir = make_data(tmp_path,
                         "2026-12-08T06:45:00Z,1,,,,3.55,-44.0\n"
                         "2026-12-08T07:00:00Z,1,,,,3.55,-44.0\n",
                         backup_ok=False)
    connection = database.connect(data_dir / "measurements.db")
    found = notify.problems(connection, data_dir, NOW)
    assert sorted(found) == ["backup", "battery", "sensor", "silent"]
    assert found["silent"].startswith("Aucune mesure reçue depuis 3 h 00 min")
    assert found["battery"].startswith("3,55 V")


def test_one_missing_reading_is_not_a_silent_sensor(tmp_path):
    data_dir = make_data(tmp_path, HEALTHY +
                         "2026-12-08T10:00:00Z,1,,,,4.12,-44.0\n")
    connection = database.connect(data_dir / "measurements.db")
    assert "sensor" not in notify.problems(connection, data_dir, NOW)


def test_a_problem_is_sent_once_then_its_end(tmp_path, sent):
    data_dir = make_data(tmp_path, HEALTHY, backup_ok=False)
    notify.run(data_dir, "url", "topic", NOW, DAY)
    notify.run(data_dir, "url", "topic", NOW, DAY)
    assert [title for title, _ in sent] == ["Sauvegarde échouée"]
    # The next backup succeeds: its end is sent, once
    make_data(tmp_path, "", backup_ok=True)
    notify.run(data_dir, "url", "topic", NOW, DAY)
    notify.run(data_dir, "url", "topic", NOW, DAY)
    assert [title for title, _ in sent] == [
        "Sauvegarde échouée", "Résolu : Sauvegarde échouée"]


def test_nothing_is_sent_in_the_night(tmp_path, sent):
    data_dir = make_data(tmp_path, HEALTHY, backup_ok=False)
    for hour in (22, 3, 6):
        notify.run(data_dir, "url", "topic", NOW,
                   datetime(2026, 12, 8, hour, 30))
    assert sent == []
    # At 7:05, the problem still there is sent
    notify.run(data_dir, "url", "topic", NOW, datetime(2026, 12, 8, 7, 5))
    assert [title for title, _ in sent] == ["Sauvegarde échouée"]


def test_a_failed_sending_is_tried_again(tmp_path, monkeypatch):
    data_dir = make_data(tmp_path, HEALTHY, backup_ok=False)

    def unreachable(url, topic, title, message):
        raise OSError("ntfy does not answer")
    monkeypatch.setattr(notify, "send", unreachable)
    with pytest.raises(OSError):
        notify.run(data_dir, "url", "topic", NOW, DAY)
    # Nothing was kept as sent: the next run sends it
    sent = []
    monkeypatch.setattr(notify, "send", lambda url, topic, title, message:
                        sent.append(title))
    notify.run(data_dir, "url", "topic", NOW, DAY)
    assert sent == ["Sauvegarde échouée"]


def test_settings_have_defaults_and_are_saved(tmp_path):
    assert notify.load_settings(tmp_path) == notify.DEFAULT_SETTINGS
    notify.save_settings(tmp_path, {"enabled": False})
    assert notify.load_settings(tmp_path) == {"enabled": False,
                                              "health": True}


def test_turned_off_sends_nothing_then_the_problems_of_the_moment(
        tmp_path, sent):
    data_dir = make_data(tmp_path, HEALTHY, backup_ok=False)
    notify.run(data_dir, "url", "topic", NOW, DAY)
    for settings in ({"enabled": False}, {"health": False}):
        notify.save_settings(data_dir, settings)
        notify.run(data_dir, "url", "topic", NOW, DAY)
    # Turned off: no "Résolu" for a problem it no longer looks at
    assert [title for title, _ in sent] == ["Sauvegarde échouée"]
    # Turned on again: the problem still there is sent again
    notify.save_settings(data_dir, {})
    notify.run(data_dir, "url", "topic", NOW, DAY)
    assert [title for title, _ in sent] == ["Sauvegarde échouée"] * 2


def test_the_test_button_tells_how_it_went(monkeypatch, sent):
    assert dashboard.notify_test_text(None, "topic") == (
        "Notifications non configurées sur le serveur.")
    assert dashboard.notify_test_text("url", "topic").startswith(
        "Message envoyé à ")
    assert sent[-1][0] == "PAWS"

    def unreachable(url, topic, title, message):
        raise OSError("ntfy does not answer")
    monkeypatch.setattr(notify, "send", unreachable)
    assert dashboard.notify_test_text("url", "topic") == (
        "Le serveur de notifications ne répond pas.")
