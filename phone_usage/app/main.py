"""Phone Usage Collector add-on.

Two HTTP servers:
  * 8099 — ingest + query, bearer-token authenticated. This is the port the
           phone talks to (over the tailnet).
  * 8098 — the same query API plus a status page, served through Home
           Assistant Ingress, which does its own authentication.
"""

import hmac
import html
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sensors
from store import Store

LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

TOKEN = os.environ.get("PU_TOKEN", "")
DB_PATH = os.environ.get("PU_DB", "/config/phone_usage.db")
RETENTION_DAYS = int(os.environ.get("PU_RETENTION_DAYS", "90"))
PUBLISH_SENSORS = os.environ.get("PU_PUBLISH_SENSORS", "true").lower() == "true"

logging.basicConfig(
    level=LOG_LEVELS.get(os.environ.get("PU_LOG_LEVEL", "info"), logging.INFO),
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phone_usage")

STORE = Store(DB_PATH)

MAX_BODY = 32 * 1024 * 1024  # 32 MB — a full backfill batch is well under 1 MB


def today():
    return time.strftime("%Y-%m-%d")


class Handler(BaseHTTPRequestHandler):
    require_token = True
    server_version = "PhoneUsage/0.1"

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ---------- helpers ----------

    def _send(self, code, obj, content_type="application/json"):
        if content_type == "application/json":
            body = json.dumps(obj).encode("utf-8")
        else:
            body = obj.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _token_ok(self):
        if not TOKEN:
            return False
        # compare_digest, not ==: a short-circuiting comparison leaks the
        # token prefix through response timing.
        # Compare bytes: compare_digest raises TypeError on non-ASCII str, so
        # a header with one stray Unicode byte would 500 instead of 401.
        supplied = self.headers.get("Authorization", "").encode("utf-8", "ignore")
        expected = ("Bearer " + TOKEN).encode("utf-8")
        return hmac.compare_digest(supplied, expected)

    def _authorised(self):
        """Reads: Ingress is already authenticated by Home Assistant."""
        return True if not self.require_token else self._token_ok()

    def _authorised_write(self):
        """Writes: always require the token, on every port.

        Ingress authenticates the *user*, but any logged-in HA account could
        otherwise inject fabricated usage data into the store.
        """
        return self._token_ok()

    # ---------- routes ----------

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path not in ("/v1/events", "/v1/events/batch"):
            return self._send(404, {"error": "not found"})
        if not self._authorised_write():
            return self._send(401, {"error": "unauthorised"})

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._send(413, {"error": "bad content length"})

        try:
            # utf-8-sig tolerates a leading BOM; identical to utf-8 otherwise.
            payload = json.loads(self.rfile.read(length).decode("utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            return self._send(400, {"error": f"bad json: {e}"})

        try:
            result = STORE.ingest(payload)
        except Exception as e:  # noqa: BLE001
            log.exception("ingest failed")
            return self._send(500, {"error": str(e)})

        log.info(
            "ingested batch %s/%s: %d events (%d new), %d daily rows",
            payload.get("batch_index"),
            payload.get("batch_total"),
            result["events_in"],
            result["events_new"],
            result["daily_in"],
        )

        # Only publish on the final batch of a run. A 10-batch backfill was
        # firing 10 threads x 6 HTTP calls at the Core API for one answer.
        index = payload.get("batch_index")
        total = payload.get("batch_total")
        is_last = not isinstance(index, int) or not isinstance(total, int) or index >= total - 1
        if PUBLISH_SENSORS and is_last:
            threading.Thread(target=self._publish, daemon=True).start()

        return self._send(200, {"status": "ok", **result})

    def _publish(self):
        publish_sensors()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if path == "/v1/health":
            return self._send(200, {"status": "ok"})

        if path == "/":
            if self.require_token and not self._authorised():
                return self._send(401, {"error": "unauthorised"})
            return self._send(200, self._status_page(), "text/html; charset=utf-8")

        if not self._authorised():
            return self._send(401, {"error": "unauthorised"})

        if path == "/v1/status":
            return self._send(200, STORE.status())

        if path == "/v1/summary":
            return self._send(200, STORE.summary(qs.get("date", [today()])[0]))

        if path == "/v1/timeline":
            return self._send(200, STORE.timeline(qs.get("date", [today()])[0]))

        if path == "/v1/apps":
            if qs.get("window", [""])[0] == "current":
                return self._send(200, STORE.current_apps(int(qs.get("limit", ["25"])[0])))
            if "date" in qs:
                begin, end = STORE.day_bounds(qs["date"][0])
            else:
                days = int(qs.get("days", ["7"])[0])
                end = int(time.time() * 1000)
                begin = end - days * 86400000
            limit = int(qs.get("limit", ["25"])[0])
            return self._send(200, {"apps": STORE.apps(begin, end, limit)})

        return self._send(404, {"error": "not found"})

    def _status_page(self):
        s = STORE.status()
        summ = STORE.summary(today())
        apps = STORE.current_apps(8)["apps"]
        # Package names originate off-device. Escaping them is the difference
        # between a status page and a stored-XSS sink inside the HA frontend.
        rows = "".join(
            f"<tr><td>{html.escape(a['pkg'])}</td>"
            f"<td style='text-align:right'>{a['minutes']}</td></tr>"
            for a in apps
        ) or "<tr><td colspan='2'>no data yet</td></tr>"
        last = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["last_batch_at"] / 1000))
            if s.get("last_batch_at")
            else "never"
        )
        return f"""<!doctype html><meta charset="utf-8">
<title>Phone Usage</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;max-width:44rem}}
table{{border-collapse:collapse;width:100%;margin:1rem 0}}
td,th{{padding:.4rem .6rem;border-bottom:1px solid #8884;text-align:left}}
.k{{color:#888}}
</style>
<h2>Phone usage</h2>
<p class="k">Last ingest: {last}</p>
<table>
<tr><th>Events stored</th><td style="text-align:right">{s['events']}</td></tr>
<tr><th>Daily rows</th><td style="text-align:right">{s['daily']}</td></tr>
<tr><th>Batches received</th><td style="text-align:right">{s['batches']}</td></tr>
<tr><th>Database size</th><td style="text-align:right">{round(s['db_bytes']/1048576,2)} MB</td></tr>
<tr><th>Devices</th><td style="text-align:right">{len(s['devices'])}</td></tr>
</table>
<h3>Today &mdash; {summ['date']}</h3>
<table>
<tr><th>Screen on</th><td style="text-align:right">{summ['screen_on_minutes']} min</td></tr>
<tr><th>Unlocks</th><td style="text-align:right">{summ['unlocks']}</td></tr>
<tr><th>Glances (no unlock)</th><td style="text-align:right">{summ['glances_without_unlock']}</td></tr>
<tr><th>Notifications</th><td style="text-align:right">{summ['notification_interruptions']}</td></tr>
<tr><th>App switches</th><td style="text-align:right">{summ['app_switches']}</td></tr>
</table>
<h3>Top apps &mdash; current daily bucket</h3>
<table><tr><th>App</th><th style="text-align:right">Minutes</th></tr>{rows}</table>
<p class="k">Android's daily buckets do not start at midnight, so this window may have opened yesterday.</p>
<p class="k">Raw events kept {RETENTION_DAYS} days; daily totals kept indefinitely.</p>
"""


class IngressHandler(Handler):
    require_token = False


def publish_sensors():
    try:
        sensors.publish(
            STORE.summary(today()),
            STORE.current_apps(10)["apps"],
            STORE.status(),
        )
    except Exception:  # noqa: BLE001
        log.exception("sensor publish failed")


def sensor_loop():
    """Republish the summary sensors on a timer.

    States created through the Core REST API are ephemeral: they have no
    backing integration, so Home Assistant drops them on every restart.
    Publishing only after an ingest meant the sensors stayed missing until
    the next sync — up to three hours — silently breaking anything that
    referenced them. The first pass is delayed so HA has finished starting.
    """
    time.sleep(60)
    while True:
        if PUBLISH_SENSORS:
            publish_sensors()
        time.sleep(300)


def purge_loop():
    while True:
        time.sleep(6 * 3600)
        try:
            removed = STORE.purge(RETENTION_DAYS)
            if removed:
                log.info("purged %d raw events older than %d days", removed, RETENTION_DAYS)
        except Exception:  # noqa: BLE001
            log.exception("purge failed")


def serve(port, handler_cls):
    httpd = ThreadingHTTPServer(("0.0.0.0", port), handler_cls)
    httpd.serve_forever()


def main():
    log.info("database: %s", DB_PATH)
    log.info("retention: %d days of raw events", RETENTION_DAYS)
    if not TOKEN:
        log.warning("no token configured — ingest will reject every request")

    threading.Thread(target=purge_loop, daemon=True).start()
    threading.Thread(target=sensor_loop, daemon=True).start()
    threading.Thread(target=serve, args=(8098, IngressHandler), daemon=True).start()
    log.info("ingest listening on :8099, ingress UI on :8098")
    serve(8099, Handler)


if __name__ == "__main__":
    main()
