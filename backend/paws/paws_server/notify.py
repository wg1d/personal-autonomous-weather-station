"""
Project: Personal Autonomous Weather Station
File: backend/paws/paws_server/notify.py

Description:
The notifications on the phone. Every hour, at 5 minutes past the hour,
the systemd timer paws-notify.timer runs:

    python -m paws_server.notify

which sends notifications through ntfy, the notification server
installed on the home server:

- the health of the station, when a problem appears: no measurement for
  SILENT_AFTER, a low battery, a silent air sensor, a failed backup; and
  when it disappears again;
- a fast fall of the pressure, which often comes before rain and wind;
- at set hours and days: the clothes for the day, in the morning, and
  the windscreen, in the evening, when frost is possible.

Each problem is sent once when it starts and once when it ends, never
again in between; a fall of the pressure once, until it stops; the
notifications at set hours once a day. What was sent is kept in
data/notifications.json. The settings chosen in the Station tab of the
dashboard, in data/notification_settings.json, turn each kind on or
off, and give the hour and the days of those at set hours. Between QUIET_HOURS, nothing is sent and
nothing is kept: at 7:05, the problems still there are sent, and those
that came and went in the night are never sent.

Settings (environment variables, in ~/paws/station.env on the server):
PAWS_DATA_DIR, the data folder; PAWS_NTFY_URL, the address of ntfy;
PAWS_NTFY_TOPIC, the secret name of the topic the phone subscribes to.
Without them, nothing is sent.

This module only imports the dashboard for the clothes and the
windscreen, whose advice it already computes: loading Dash takes about
5 s on the server, which is fine twice a day, not at each check. The
limits of the health and of the pressure are therefore written here
again, and a test checks that they stay the same as the dashboard's.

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
# A fall of the pressure of at least this much in PRESSURE_SPAN, in hPa,
# is fast: "pluie et vent probables"; from PRESSURE_STORM_HPA, "risque de
# tempête" (the scale of PRESSURE_OUTLOOK of the dashboard, after the
# Met Office)
PRESSURE_FALL_HPA = 3.5
PRESSURE_STORM_HPA = 6.0
PRESSURE_SPAN = timedelta(hours=3)

# The problems already sent, so that each is sent only once
STATE_FILE = "notifications.json"
# The settings chosen in the dashboard, and their values when none was
# chosen yet: "enabled" turns all the notifications on or off, each
# other key one kind; the hour and the days (0 for Monday) of the
# notifications at set hours
SETTINGS_FILE = "notification_settings.json"
WORKING_DAYS = [0, 1, 2, 3, 4]
EVERY_DAY = [0, 1, 2, 3, 4, 5, 6]
DEFAULT_SETTINGS = {
    "enabled": True,
    "health": True,
    "pressure": True,
    "clothes": True, "clothes_hour": 7, "clothes_days": WORKING_DAYS,
    "windscreen": True, "windscreen_hour": 18,
    "windscreen_days": EVERY_DAY,
}
# The notifications at set hours
SCHEDULED = ("clothes", "windscreen")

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


def pressure_fall(connection, now):
    """How much the pressure fell over PRESSURE_SPAN, in hPa (negative
    when it rose), from the last measurement and the one closest to
    PRESSURE_SPAN before it; None without them, or when the last one is
    older than SILENT_AFTER."""
    last = database.last_row(connection, "pressure_hpa")
    if last is None:
        return None
    measured = datetime.fromisoformat(last["timestamp"])
    if now - measured > SILENT_AFTER:
        return None
    before = database.row_near(
        connection, (measured - PRESSURE_SPAN).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if before is None or before["pressure_hpa"] is None:
        return None
    return before["pressure_hpa"] - last["pressure_hpa"]


def pressure_message(fall):
    """The notification of a fast fall of the pressure: (title, message)."""
    meaning = ("risque de tempête" if fall >= PRESSURE_STORM_HPA
               else "pluie et vent probables")
    drop = f"{fall:.1f}".replace(".", ",")
    return ("Pression en chute rapide",
            f"-{drop} hPa en 3 h : {meaning} dans les prochaines heures.")


def is_due(settings, kind, local_now):
    """True when a notification at set hours is on, and this is its hour
    and one of its days."""
    return (settings[kind] and local_now.hour == settings[f"{kind}_hour"]
            and local_now.weekday() in settings[f"{kind}_days"])


def scheduled_message(kind, connection, now, location):
    """The notification at set hours of a kind, (title, message), or None
    when it has nothing to say: no frost possible for the windscreen, no
    measurement for the clothes. Its text is the one of the Conseils tab
    of the dashboard, imported only here (see above)."""
    from . import dashboard
    if kind == "clothes":
        return dashboard.clothes_notification(connection, now, location)
    return dashboard.windscreen_notification(connection, now)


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


def load_state(data_dir):
    """What was already sent: {"problems": the names of the problems sent
    and not ended, "pressure": whether a fall of the pressure was sent and
    goes on, "sent_on": {kind: the last day a notification at set hours
    was sent}}."""
    state = {"problems": [], "pressure": False, "sent_on": {}}
    try:
        state.update(json.loads((data_dir / STATE_FILE).read_text()))
    except (OSError, ValueError, TypeError):
        pass
    return state


def run(data_dir, url, topic, now, local_now, location=None, altitude=0):
    """Checks the station and sends what is new; returns the (title,
    message) pairs sent. location is (latitude, longitude) of the station,
    for the sun in the advice on the clothes, or None; altitude, in
    metres, for the pressure at sea level that the forecast reads."""
    if is_quiet(local_now):
        return []
    settings = load_settings(data_dir)
    state = load_state(data_dir)
    to_send = []
    # database.connect() also gives SQLite the functions that the
    # queries of database.py call
    connection = database.connect(data_dir / "measurements.db", altitude)
    try:
        # The health. Turned off, the problems already sent are
        # forgotten, so that turning on again sends the problems of that
        # moment, and no end of a problem never seen
        found = {}
        if settings["enabled"] and settings["health"]:
            found = problems(connection, data_dir, now)
            to_send += messages(found, state["problems"])
        state["problems"] = sorted(found)
        # The pressure: sent once when it starts to fall fast, again only
        # after it stopped
        fall = pressure_fall(connection, now)
        falling = (settings["enabled"] and settings["pressure"]
                   and fall is not None and fall >= PRESSURE_FALL_HPA)
        if falling and not state["pressure"]:
            to_send.append(pressure_message(fall))
        state["pressure"] = falling
        # The notifications at set hours, once a day
        today = local_now.date().isoformat()
        for kind in SCHEDULED:
            if settings["enabled"] and is_due(settings, kind, local_now) \
                    and state["sent_on"].get(kind) != today:
                message = scheduled_message(kind, connection, now, location)
                if message is not None:
                    to_send.append(message)
                state["sent_on"][kind] = today
    finally:
        connection.close()
    for title, message in to_send:
        send(url, topic, title, message)
    # Written once all is sent: if ntfy did not answer, the same
    # notifications are tried again an hour later
    (data_dir / STATE_FILE).write_text(json.dumps(state))
    return to_send


def main():
    url = os.environ.get("PAWS_NTFY_URL")
    topic = os.environ.get("PAWS_NTFY_TOPIC")
    if not url or not topic:
        print("PAWS_NTFY_URL or PAWS_NTFY_TOPIC missing: nothing sent")
        return
    data_dir = Path(os.environ.get("PAWS_DATA_DIR", "data"))
    # The position of the station, for the sun, and its altitude, for the
    # pressure at sea level (as in main.py)
    altitude = float(os.environ.get("PAWS_ALTITUDE_M", "0"))
    latitude = os.environ.get("PAWS_LATITUDE")
    longitude = os.environ.get("PAWS_LONGITUDE")
    location = (None if latitude is None or longitude is None
                else (float(latitude), float(longitude)))
    now = datetime.now(timezone.utc)
    for title, message in run(data_dir, url, topic, now, datetime.now(),
                              location, altitude):
        print(f"{title}: {message}")


if __name__ == "__main__":
    sys.exit(main())
