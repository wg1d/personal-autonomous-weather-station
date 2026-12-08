"""
Project: Personal Autonomous Weather Station
File: backend/paws/paws_server/notify.py

Description:
The notifications on the phone. Every hour, at 5 minutes past the hour,
the systemd timer paws-notify.timer runs:

    python -m paws_server.notify

which looks at the health of the station and sends a notification
through ntfy, the notification server installed on the home server:

- when a problem appears: no measurement for SILENT_AFTER, a low
  battery, a silent air sensor, a failed backup;
- when it disappears again.

Each problem is sent once when it starts and once when it ends, never
again in between: the problems already sent are kept in
data/notifications.json. The settings chosen in the Station tab of the
dashboard, in data/notification_settings.json, turn all the
notifications off, or those of the health of the station. Between QUIET_HOURS, nothing is sent and
nothing is kept: at 7:05, the problems still there are sent, and those
that came and went in the night are never sent.

Settings (environment variables, in ~/paws/station.env on the server):
PAWS_DATA_DIR, the data folder; PAWS_NTFY_URL, the address of ntfy;
PAWS_NTFY_TOPIC, the secret name of the topic the phone subscribes to.
Without them, nothing is sent.

This module does not import the dashboard: loading Dash takes about 5 s
on the server, for a check that runs every hour. The limits that
both use are therefore written here again, and a test checks that they
stay the same.

Dependencies: Python standard library.
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup, database

# No measurement for this long: the station is silent (STALE_AFTER of
# the dashboard)
SILENT_AFTER = timedelta(hours=2)
# Below this voltage, in V, the battery is low: about 5 % of its charge
# left (BATTERY_LOW_V of the dashboard)
BATTERY_LOW_V = 3.6
# The air sensor is silent when this many last rows have no temperature:
# one missing row can be a single failed reading, which the firmware
# already retries
SENSOR_SILENT_ROWS = 2
# No notification from 22:00 to 7:00, local time of the server
QUIET_HOURS = (22, 7)

# The problems already sent, so that each is sent only once
STATE_FILE = "notifications.json"
# The settings chosen in the dashboard, and their values when none was
# chosen yet: "enabled" turns all the notifications on or off, "health"
# those of the health of the station
SETTINGS_FILE = "notification_settings.json"
DEFAULT_SETTINGS = {"enabled": True, "health": True}

# The title of the notification of each problem, and the one sent when
# it ends
TITLES = {
    "silent": "Station silencieuse",
    "battery": "Batterie faible",
    "sensor": "Capteur d'air muet",
    "backup": "Sauvegarde échouée",
}
ENDED = {
    "silent": "La station envoie de nouveau ses mesures.",
    "battery": "La batterie est de nouveau chargée.",
    "sensor": "Le capteur d'air répond de nouveau.",
    "backup": "La dernière sauvegarde a réussi.",
}


def format_age(age):
    """Writes a duration in words: "2 h 15 min", or "3 jours"."""
    minutes = int(age.total_seconds() // 60)
    if minutes < 48 * 60:
        return f"{minutes // 60} h {minutes % 60:02d} min"
    return f"{minutes // (24 * 60)} jours"


def problems(connection, data_dir, now):
    """The problems of the station at this moment: {name: message}, the
    names being those of TITLES; empty when all is well."""
    found = {}
    last = database.last_row(connection)
    if last is None:
        return found
    age = now - datetime.fromisoformat(last["timestamp"])
    if age > SILENT_AFTER:
        found["silent"] = (f"Aucune mesure reçue depuis {format_age(age)}. "
                           "Vérifiez la station.")
    # The last measurement of the battery, even if newer rows lack it
    battery = database.last_row(connection, "battery_v")
    if battery is not None and battery["battery_v"] < BATTERY_LOW_V:
        voltage = f"{battery['battery_v']:.2f}".replace(".", ",")
        found["battery"] = (f"{voltage} V : la station risque de "
                            "s'arrêter bientôt.")
    rows = database.last_rows(connection, SENSOR_SILENT_ROWS)
    if len(rows) == SENSOR_SILENT_ROWS \
            and all(row["temperature_c"] is None for row in rows):
        found["sensor"] = ("Les dernières mesures n'ont ni température, ni "
                           "humidité, ni pression.")
    status = backup.last_status(data_dir)
    if status is not None and not status["ok"]:
        found["backup"] = ("La sauvegarde de la nuit a échoué : voir "
                           "l'onglet Données.")
    return found


def load_settings(data_dir):
    """The settings of the notifications: those saved by the dashboard,
    completed with DEFAULT_SETTINGS for the ones never saved."""
    try:
        saved = json.loads((data_dir / SETTINGS_FILE).read_text())
    except (OSError, ValueError):
        saved = {}
    return {**DEFAULT_SETTINGS, **saved}


def save_settings(data_dir, settings):
    """Saves the settings chosen in the dashboard."""
    (data_dir / SETTINGS_FILE).write_text(json.dumps(settings))


def is_quiet(local_now):
    """True between QUIET_HOURS, when no notification is sent."""
    start, end = QUIET_HOURS
    return local_now.hour >= start or local_now.hour < end


def messages(found, sent):
    """The notifications to send, as (title, message) pairs: the problems
    found that were not sent yet, and the end of those sent that are no
    longer found."""
    started = [(TITLES[name], text) for name, text in found.items()
               if name not in sent]
    ended = [(f"Résolu : {TITLES[name]}", ENDED[name]) for name in sent
             if name not in found]
    return started + ended


def send(url, topic, title, message):
    """Sends a notification to ntfy. The JSON form of ntfy is used rather
    than its HTTP headers: headers only take plain ASCII, and the titles
    have accents."""
    body = json.dumps({"topic": topic, "title": title, "message": message,
                       "tags": ["sunflower"]}).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30):
        pass


def run(data_dir, url, topic, now, local_now):
    """Checks the station and sends what is new; returns the (title,
    message) pairs sent."""
    if is_quiet(local_now):
        return []
    state_path = data_dir / STATE_FILE
    settings = load_settings(data_dir)
    if not (settings["enabled"] and settings["health"]):
        # Turned off: nothing is sent, and the problems already sent are
        # forgotten, so that turning on again sends the problems of that
        # moment, and no end of a problem never seen
        state_path.write_text("[]")
        return []
    try:
        sent = json.loads(state_path.read_text())
    except (OSError, ValueError):
        sent = []
    # database.connect() also gives SQLite the functions that the
    # queries of database.py call
    connection = database.connect(data_dir / "measurements.db")
    try:
        found = problems(connection, data_dir, now)
    finally:
        connection.close()
    to_send = messages(found, sent)
    for title, message in to_send:
        send(url, topic, title, message)
    # Written once all is sent: if ntfy did not answer, the same
    # notifications are tried again an hour later
    state_path.write_text(json.dumps(sorted(found)))
    return to_send


def main():
    url = os.environ.get("PAWS_NTFY_URL")
    topic = os.environ.get("PAWS_NTFY_TOPIC")
    if not url or not topic:
        print("PAWS_NTFY_URL or PAWS_NTFY_TOPIC missing: nothing sent")
        return
    data_dir = Path(os.environ.get("PAWS_DATA_DIR", "data"))
    now = datetime.now(timezone.utc)
    for title, message in run(data_dir, url, topic, now,
                              datetime.now()):
        print(f"{title}: {message}")


if __name__ == "__main__":
    sys.exit(main())
