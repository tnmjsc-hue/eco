import gzip
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from eco import forex_factory as ff


START = date(2026, 11, 26)
END = date(2026, 11, 27)
MIDNIGHT = int(datetime(2026, 11, 26, tzinfo=ff.UTC).timestamp())


def page(**updates):
    event = {
        "id": 123, "currency": "USD", "name": "Example &amp; test",
        "impactName": "high", "dateline": MIDNIGHT + 1800, "timeMasked": False,
        "timeLabel": "12:30am", "date": "Nov 26, 2026", "hasDataValues": True,
        "leaked": False, "actual": "0", "forecast": "2.5%", "previous": "1%",
        "revision": "1.3%", "soloUrl": "/calendar/42-example",
    }
    event.update(updates)
    days = [
        {"date": "Thu <span>Nov 26</span>", "dateline": MIDNIGHT, "events": [event]},
        {"date": "Fri <span>Nov 27</span>", "dateline": None, "events": []},
    ]
    return (
        "<script>window.calendarSettings = {timezone_name: 'UTC'};\n"
        "window.calendarComponentStates[1] = {\ndays: "
        + json.dumps(days)
        + ', time: "ignored"};</script><tr data-event-id="123"></tr>'
    ).encode()


class ForexFactoryTests(TestCase):
    def test_units_zero_revision_utc_and_untimed(self):
        event, = ff.parse_calendar(page(), "utf-8", START, END)
        self.assertEqual(event["title"], "Example & test")
        self.assertEqual(event["actual"], "0")
        self.assertEqual(event["forecast"], "2.5%")
        self.assertEqual(event["previous"], "1.3%")
        self.assertEqual(event["previous_initial"], "1%")
        self.assertEqual(event["scheduled_at"], "2026-11-26T00:30:00Z")
        masked, = ff.parse_calendar(page(timeMasked=True, timeLabel="Tentative", leaked=True), "utf-8", START, END)
        self.assertIsNone(masked["scheduled_at"])
        self.assertIsNone(masked["actual"])
        self.assertEqual(masked["source_day"], "2026-11-26")
        self.assertEqual(masked["time_label"], "Tentative")

    def test_rejects_partial_range_and_mismatched_html(self):
        with self.assertRaisesRegex(ValueError, "date coverage"):
            ff.parse_calendar(page(), "utf-8", START, START)
        with self.assertRaisesRegex(ValueError, "visible calendar"):
            ff.parse_calendar(page().replace(b'event-id="123"', b'event-id="456"'), "utf-8", START, END)
        with self.assertRaisesRegex(ValueError, "outside its calendar day"):
            ff.parse_calendar(page(dateline=MIDNIGHT + 86400), "utf-8", START, END)

    def test_revision_unchanged_replay_and_failed_backup_leave_good_pointer(self):
        event, = ff.parse_calendar(page(), "utf-8", START, END)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / "public/data/forex-factory"
            with (
                patch.object(ff, "fetch_calendar", return_value=(b"raw html", "utf-8")),
                patch.object(ff, "parse_calendar", return_value=[event]) as parser,
                patch.object(ff, "backup_snapshot", return_value=[]) as backup,
            ):
                first = ff.run_batch(root, START)
                pointer_bytes = (output / "latest.json").read_bytes()
                pointer = json.loads(pointer_bytes)
                first_release = (root / ("public" + pointer["url"]))
                body = first_release.read_bytes()
                self.assertEqual(ff.digest(body), pointer["sha256"])
                self.assertEqual(ff.run_batch(root, START), first)
                self.assertEqual(backup.call_count, 1)

                parser.return_value = [{**event, "actual": "8.4%"}]
                backup.side_effect = ValueError("R2 PUT: HTTP 500")
                with self.assertRaisesRegex(ValueError, "r2_http_500"):
                    ff.run_batch(root, START)
                self.assertEqual((output / "latest.json").read_bytes(), pointer_bytes)
                self.assertEqual(json.loads((output / "status.json").read_bytes())["outcome"], "error")

                backup.side_effect = None
                second = ff.run_batch(root, START)
                self.assertNotEqual(first["release_id"], second["release_id"])
                self.assertEqual(first_release.read_bytes(), body)
                updated = json.loads((output / "releases" / second["release_id"] / "calendar.json").read_bytes())
                self.assertEqual(updated["revision_of"], first["release_id"])

    def test_private_capture_readback_and_freshness(self):
        now = datetime.now(ff.UTC)
        day = (now + timedelta(hours=7)).date()
        start, end = day - timedelta(days=30), day + timedelta(days=30)
        raw = b"calendar html"
        raw_hash = ff.digest(raw)
        key = ff.CAPTURE_PREFIX + raw_hash + ".html.gz"
        zipped = gzip.compress(raw)
        metadata = {
            "calendar_version": ff.VERSION, "url": ff.range_url(start, end), "charset": "utf-8",
            "retrieved_at": ff.stamp(now), "coverage_start": start.isoformat(), "coverage_end": end.isoformat(),
            "raw_sha256": raw_hash, "gzip_sha256": ff.digest(zipped), "key": key,
        }
        storage = {ff.CAPTURE_POINTER: ff.encode(metadata), key: zipped}
        with patch.object(ff, "private_snapshot_request", return_value=lambda method, name: storage.get(name)):
            self.assertEqual(ff.load_private_capture(now), (raw, "utf-8", ff.stamp(now), start, end))
            with self.assertRaisesRegex(ValueError, "freshness"):
                ff.load_private_capture(now + timedelta(hours=7))
            storage[key] = b"corrupted"
            with self.assertRaisesRegex(ValueError, "checksum"):
                ff.load_private_capture(now)

    def test_private_capture_published_with_original_retrieval_time(self):
        event, = ff.parse_calendar(page(), "utf-8", START, END)
        captured_at = "2026-11-26T03:30:00Z"
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(ff, "load_private_capture", return_value=(b"raw html", "utf-8", captured_at, START, END)),
                  patch.object(ff, "parse_calendar", return_value=[event]),
                  patch.object(ff, "backup_snapshot", return_value=[]),
                  patch.object(ff, "fetch_calendar") as direct):
                ff.run_batch(root, START, prefer_private_capture=True)
                direct.assert_not_called()
            status = json.loads((root / "public/data/forex-factory/status.json").read_bytes())
            self.assertEqual(status["last_success_at"], captured_at)
