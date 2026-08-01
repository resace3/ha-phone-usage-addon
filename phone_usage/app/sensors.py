"""Publishes a handful of summary sensors into Home Assistant.

Only summaries go to HA — raw events stay in this add-on's database. HA's state
machine is for current values, not for tens of thousands of rows.
"""

import json
import os
import urllib.error
import urllib.request

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
CORE_API = "http://supervisor/core/api"


def _set_state(entity_id, state, attributes):
    if not SUPERVISOR_TOKEN:
        return False, "no supervisor token"
    body = json.dumps({"state": state, "attributes": attributes}).encode("utf-8")
    req = urllib.request.Request(
        f"{CORE_API}/states/{entity_id}",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {SUPERVISOR_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300, str(resp.status)
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - never let sensor publishing break ingest
        return False, str(e)


def publish(summary, top_apps, status):
    results = {}

    results["screen_time"] = _set_state(
        "sensor.phone_screen_time_today",
        summary["screen_on_minutes"],
        {
            "unit_of_measurement": "min",
            "friendly_name": "Phone screen time today",
            "icon": "mdi:cellphone",
            "date": summary["date"],
        },
    )

    results["unlocks"] = _set_state(
        "sensor.phone_unlocks_today",
        summary["unlocks"],
        {
            "friendly_name": "Phone unlocks today",
            "icon": "mdi:lock-open-variant",
            "glances_without_unlock": summary["glances_without_unlock"],
            "screen_wakes": summary["screen_wakes"],
        },
    )

    results["notifications"] = _set_state(
        "sensor.phone_notifications_today",
        summary["notification_interruptions"],
        {"friendly_name": "Phone notifications today", "icon": "mdi:bell-ring"},
    )

    results["switches"] = _set_state(
        "sensor.phone_app_switches_today",
        summary["app_switches"],
        {"friendly_name": "Phone app switches today", "icon": "mdi:swap-horizontal"},
    )

    top = top_apps[0] if top_apps else None
    results["top_app"] = _set_state(
        "sensor.phone_top_app_today",
        (top["pkg"] if top else "none")[:255],
        {
            "friendly_name": "Phone top app today",
            "icon": "mdi:trophy",
            "minutes": top["minutes"] if top else 0,
            "top_apps": top_apps[:10],
        },
    )

    results["ingest"] = _set_state(
        "sensor.phone_usage_last_ingest",
        status.get("last_batch_at") or 0,
        {
            "friendly_name": "Phone usage last ingest",
            "icon": "mdi:database-import",
            "events_stored": status.get("events"),
            "daily_rows": status.get("daily"),
            "db_bytes": status.get("db_bytes"),
            "devices": status.get("devices"),
        },
    )

    return {k: v[0] for k, v in results.items()}
