import json
from datetime import datetime, timedelta
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from eco.calendar import UTC
from eco.calendar_feeds import FALLBACK, PRIMARY, PUBLIC, collect, merge_history, parse_fallback, parse_primary, publish


class CalendarFeedsTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 16, 50, tzinfo=UTC)

    def primary(self, **changes):
        when = self.now + timedelta(minutes=15)
        row = dict(id="event-1", time=when.isoformat(), ts=int(when.timestamp()),
                   currency="USD", impact="high", title="Example",
                   status="scheduled", actual="", forecast="1%", previous="2%")
        row.update(changes)
        return dict(generated_at=self.now.isoformat(), server_time_iso=self.now.isoformat(),
                    **{"from": (self.now - timedelta(hours=6)).isoformat(),
                       "to": (self.now + timedelta(days=30)).isoformat()},
                    count=1, events=[row])

    def parse(self, body):
        return parse_primary(json.dumps(body), self.now)

    def test_primary_value_and_vietnam_day(self):
        body = self.primary(actual="0")
        body["events"] += [{**body["events"][0], "id": "other", "currency": "EUR"}]
        body["count"] = 2
        events, _, _ = self.parse(body)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["actual"], "0")
        self.assertEqual(events[0]["source_day"], "2026-12-22")
        self.assertEqual(events[0]["provider"], "showmytrades")

    def test_tentative_and_bad_timestamp(self):
        events, _, _ = self.parse(self.primary(status="tentative"))
        self.assertIsNone(events[0]["scheduled_at"])
        self.assertEqual(events[0]["time_label"], "Tentative")
        with self.assertRaises(ValueError):
            self.parse(self.primary(ts=0))

    def test_reject_duplicate_and_stale_window(self):
        body = self.primary()
        body["events"] *= 2
        body["count"] = 2
        with self.assertRaises(ValueError):
            self.parse(body)
        body = self.primary()
        body["server_time_iso"] = (self.now - timedelta(hours=1)).isoformat()
        with self.assertRaises(ValueError):
            self.parse(body)

    def test_fallback_explicit_offset_and_missing_actual(self):
        row = dict(title="Example", country="USD", impact="High",
                   date="2026-12-21T12:05:00-05:00", forecast="1%", previous="")
        events, _, _ = parse_fallback(json.dumps([row, {**row, "country": "AUD"}]), self.now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source_day"], "2026-12-22")
        self.assertIsNone(events[0]["actual"])
        self.assertIsNone(events[0]["previous"])
        with self.assertRaises(ValueError):
            parse_fallback(json.dumps([{**row, "date": "2026-12-21T12:05:00"}]), self.now)

    def test_keep_actual_and_discard_stale_future(self):
        when = self.now - timedelta(minutes=10)
        body = self.primary(time=when.isoformat(), ts=int(when.timestamp()), actual="0")
        old, start, _ = self.parse(body)
        future, _, _ = self.parse(self.primary(id="removed"))
        new, _, _ = self.parse(self.primary(time=when.isoformat(), ts=int(when.timestamp())))
        old_other = {**old[0], "id": old[0]["id"] + 1, "currency": "EUR"}
        merged = merge_history(old + future + [old_other], new, start, self.now)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["actual"], "0")
        self.assertEqual(merge_history(old, [], start, self.now), old)


    def test_collect_falls_back_and_publishes_verified_snapshot(self):
        objects = {}

        def request(method, key, body=b""):
            if method == "PUT":
                objects[key] = body
            return objects.get(key)

        def fetch(url):
            if url == PRIMARY:
                raise HTTPError(url, 403, "blocked", {}, None)
            self.assertEqual(url, FALLBACK)
            when = datetime.now(UTC) + timedelta(hours=1)
            return json.dumps([dict(title="Example", country="USD", impact="High",
                                    date=when.isoformat(), forecast="0", previous="1")]).encode()

        with TemporaryDirectory() as folder, patch("eco.calendar_feeds.fetch", fetch), \
                patch("eco.calendar_feeds.private_snapshot_request", return_value=request), \
                patch("eco.calendar.private_snapshot_request", return_value=request):
            root = Path(folder)
            captured = collect(root)
            self.assertEqual(captured["provider"], "forex-factory-feed")
            self.assertEqual(captured["actuals"], 0)
            published = publish(root)
            self.assertEqual(published["release_id"], captured["release_id"])
            pointer_path = root / PUBLIC / "latest.json"
            pointer = pointer_path.read_bytes()
            data = json.loads((root / "public" / json.loads(pointer)["url"].lstrip("/")).read_bytes())
            self.assertEqual(data["events"][0]["forecast"], "0")
            self.assertTrue(publish(root)["unchanged"])
            key = next(key for key in objects if key.endswith("sources.json.gz"))
            objects[key] = b"tampered"
            with self.assertRaises(ValueError):
                publish(root)
            self.assertEqual(pointer_path.read_bytes(), pointer)


if __name__ == "__main__":
    unittest.main()
