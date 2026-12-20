"""Collect two supported public calendar feeds and publish verified display snapshots."""

import argparse
import base64
from datetime import date, datetime, timedelta
import gzip
import json
import re
import urllib.error
import urllib.request

from .calendar import ROOT, UTC, backup_snapshot, digest, encode, private_snapshot_request, retry_transient, safe_failure_code, stamp, write_json
from .forex_factory import IMPACTS, clean_text, source_value

PREVIOUS_VERSION = "economic-calendar-feeds-v2.0.0"
VERSION = "economic-calendar-feeds-v2.1.0"
PREVIOUS_PRIMARY = "https://showmytrades.com/api/public/calendar/v1?impact=all&days=30"
PRIMARY = "https://showmytrades.com/api/public/calendar/v1?currency=USD,GBP,JPY&impact=all&days=30"
FALLBACK = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
PREFIX = "raw/calendar-feeds/"
POINTER = "staged/calendar-feeds/latest.json"
PUBLIC = "public/data/forex-factory"
FILES = ("calendar.json", "sources.json.gz", "manifest.json")
MAX_AGE = timedelta(hours=6)
CURRENCIES = {"USD", "GBP", "JPY"}


def instant(value):
    if not isinstance(value, str):
        raise ValueError("invalid calendar timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("calendar timestamp requires offset")
    return result.astimezone(UTC)


def vn_day(value):
    return (value + timedelta(hours=7)).date()


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "ECO-economic-calendar/1.0 (+https://eco.tnmp.cloud/)"})

    def load():
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.url != url or response.headers.get_content_type() != "application/json":
                raise ValueError("unexpected calendar feed response")
            raw = response.read(2_000_001)
            if not raw or len(raw) > 2_000_000:
                raise ValueError("invalid calendar feed size")
            return raw
    return retry_transient(load)


def event(provider, source_id, title, currency, impact, scheduled, day, masked, actual, forecast, previous):
    if currency not in CURRENCIES or impact not in IMPACTS or not title or not source_id:
        raise ValueError("invalid calendar event")
    # A stable, provider-scoped integer that fits JavaScript's exact integer range.
    event_id = int(digest(f"{provider}:{source_id}".encode())[:12], 16) + 1
    return {
        "id": event_id, "provider": provider, "title": title, "currency": currency,
        "impact": impact, "source_day": day.isoformat(),
        "scheduled_at": None if masked else stamp(scheduled), "time_label": masked,
        "expects_actual": any(value is not None for value in (actual, forecast, previous)),
        "actual": actual, "forecast": forecast, "previous": previous,
        "previous_initial": None, "source_path": None,
    }


def parse_primary(raw, now):
    body = json.loads(raw)
    generated = instant(body["generated_at"])
    server = instant(body["server_time_iso"])
    start, end = instant(body["from"]), instant(body["to"])
    if (abs((now - server).total_seconds()) > 1800 or not timedelta(0) <= server - generated <= timedelta(minutes=30)
            or end - start < timedelta(days=30) or not start <= server <= end):
        raise ValueError("invalid or outdated ShowMyTrades calendar window")
    rows = body["events"]
    if not isinstance(rows, list) or not rows or body["count"] != len(rows):
        raise ValueError("incomplete ShowMyTrades calendar response")
    events = []
    for row in rows:
        if row["currency"] not in CURRENCIES:
            continue
        when = instant(row["time"])
        if type(row["ts"]) is not int or row["ts"] != int(when.timestamp()) or not start <= when <= end:
            raise ValueError("ShowMyTrades event timestamp mismatch")
        status = row["status"]
        if status not in {"scheduled", "moved", "tentative"}:
            raise ValueError("unknown ShowMyTrades event status")
        masked = "All Day" if row["impact"] == "holiday" else "Tentative" if status == "tentative" else None
        day = when.date() if masked else vn_day(when)
        events.append(event("showmytrades", clean_text(row["id"], 180), clean_text(row["title"], 180),
                            row["currency"], row["impact"], when, day, masked,
                            source_value(row["actual"]), source_value(row["forecast"]), source_value(row["previous"])))
    if not events:
        raise ValueError("ShowMyTrades calendar has no requested currencies")
    unique(events)
    return events, start, end


def parse_fallback(raw, now):
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty Forex Factory weekly feed")
    events = []
    dates = []
    for row in rows:
        when = instant(row["date"])
        title = clean_text(row["title"], 180)
        currency, impact = row["country"], row["impact"].lower()
        masked = "All Day" if impact == "holiday" else None
        day = date.fromisoformat(row["date"][:10]) if masked else vn_day(when)
        dates.append(when)
        if currency not in CURRENCIES:
            continue
        # The weekly export has no Actual field and no stable event identifier.
        if (masked and day < vn_day(now)) or (not masked and when < now):
            continue
        source_id = f"{currency}:{title}:{stamp(when)}"
        events.append(event("forex-factory-feed", source_id, title, currency, impact, when,
                            day, masked, None, source_value(row["forecast"]), source_value(row["previous"])))
    if min(dates) > now + timedelta(days=7) or max(dates) < now - timedelta(days=7):
        raise ValueError("outdated Forex Factory weekly feed")
    if not events:
        raise ValueError("Forex Factory feed has no upcoming events")
    unique(events)
    return events, now, max(dates)


def unique(events):
    if len({row["id"] for row in events}) != len(events):
        raise ValueError("duplicate or colliding calendar event identifiers")


def merge_history(previous, incoming, start, now):
    cutoff = vn_day(now) - timedelta(days=30)
    current = {row["id"]: row for row in incoming}
    past = []
    for old in previous:
        row = {**old, "provider": old.get("provider", "forex-factory-html")}
        day = date.fromisoformat(row["source_day"])
        if day < cutoff or row["currency"] not in CURRENCIES:
            continue
        if row["id"] in current:
            new = current[row["id"]]
            if (row.get("provider") == new["provider"] and row["scheduled_at"] == new["scheduled_at"]
                    and row["actual"] is not None and new["actual"] is None):
                current[row["id"]] = {**new, "actual": row["actual"]}
            continue
        elapsed = (instant(row["scheduled_at"]) < start if row["scheduled_at"] else day < vn_day(start))
        # Never carry forward a stale future schedule or a cancelled event.
        if elapsed:
            past.append(row)
        elif row["actual"] is not None and row["scheduled_at"] and instant(row["scheduled_at"]) <= now:
            match = next((new for new in current.values() if
                          (new["currency"], new["title"], new["scheduled_at"]) ==
                          (row["currency"], row["title"], row["scheduled_at"])), None)
            if match is None:
                past.append(row)
            elif match["actual"] is None:
                # Preserve the original observed result and its provenance.
                del current[match["id"]]
                past.append(row)
    result = past + list(current.values())
    unique(result)
    return sorted(result, key=lambda row: (row["source_day"], row["scheduled_at"] or "", row["id"]))


def read_public(root):
    public = root / PUBLIC
    pointer_path = public / "latest.json"
    if not pointer_path.exists():
        return None
    pointer = json.loads(pointer_path.read_bytes())
    release = pointer["release_id"]
    if not re.fullmatch(r"ff-calendar-[a-f0-9]{20}", release) or pointer["url"] != f"/data/forex-factory/releases/{release}/calendar.json":
        raise ValueError("invalid prior calendar pointer")
    raw = (public / "releases" / release / "calendar.json").read_bytes()
    if digest(raw) != pointer["sha256"]:
        raise ValueError("prior calendar checksum mismatch")
    return json.loads(raw)


def read_capture(request, optional=False):
    raw = request("GET", POINTER)
    if raw is None and optional:
        return None
    if raw is None:
        raise ValueError("calendar capture unavailable")
    pointer = json.loads(raw)
    release = pointer["release_id"]
    if not re.fullmatch(r"ff-calendar-[a-f0-9]{20}", release):
        raise ValueError("invalid capture release")
    expected = {PREFIX + release + "/" + filename for filename in FILES}
    receipts = pointer["private_backup"]
    if len(receipts) != 3 or {item["object_key"] for item in receipts} != expected:
        raise ValueError("invalid capture receipt")
    files = {}
    for receipt in receipts:
        body = request("GET", receipt["object_key"])
        if body is None or digest(body) != receipt["sha256"] or receipt["readback_verified"] is not True:
            raise ValueError("capture checksum mismatch")
        files[receipt["object_key"].rsplit("/", 1)[1]] = body
    data = json.loads(files["calendar.json"])
    manifest = json.loads(files["manifest.json"])
    sources = json.loads(gzip.decompress(files["sources.json.gz"]))
    source = data["source"]
    version = data["calendar_version"]
    expected_primary = PRIMARY if version == VERSION else PREVIOUS_PRIMARY
    if (version not in {VERSION, PREVIOUS_VERSION} or data["release_id"] != release
            or source["url"] != {"showmytrades": expected_primary, "forex-factory-feed": FALLBACK}.get(source["provider"])
            or (version == VERSION and any(row["currency"] not in CURRENCIES for row in data["events"]))
            or digest(encode({key: data[key] for key in ("coverage_start", "coverage_end", "events")})) != data["content_sha256"]
            or digest(files["calendar.json"]) != manifest["calendar_sha256"]
            or digest(base64.b64decode(sources[source["url"]], validate=True)) != source["sha256"]):
        raise ValueError("capture lineage mismatch")
    unique(data["events"])
    return {**data, "private_backup": receipts}


def collect(root=ROOT):
    request = private_snapshot_request()
    previous = read_capture(request, optional=True) or read_public(root)
    raws = {}
    try:
        raw = fetch(PRIMARY)
        retrieved_at = datetime.now(UTC)
        events, start, end = parse_primary(raw, retrieved_at)
        provider, url = "showmytrades", PRIMARY
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, KeyError, TypeError) as error:
        primary_failure = safe_failure_code(error)
        raw = fetch(FALLBACK)
        retrieved_at = datetime.now(UTC)
        events, start, end = parse_fallback(raw, retrieved_at)
        provider, url = "forex-factory-feed", FALLBACK
        print(json.dumps({"primary_failure": primary_failure, "fallback": provider}))
    raws[url] = base64.b64encode(raw).decode()
    combined = merge_history(previous["events"] if previous else [], events, start, retrieved_at)
    if not combined:
        raise ValueError("empty combined calendar")
    content = {
        "coverage_start": min(row["source_day"] for row in combined),
        "coverage_end": max(row["source_day"] for row in combined),
        "events": combined,
    }
    source = {"provider": provider, "url": url, "sha256": digest(raw), "charset": "utf-8",
              "retrieved_at": stamp(retrieved_at), "media_type": "application/json"}
    content_hash = digest(encode(content))
    release_id = "ff-calendar-" + digest(encode({"source": source, "content": content_hash}))[:20]
    data = {**content, "calendar_version": VERSION, "release_id": release_id,
            "content_sha256": content_hash, "source": source}
    folder = root / "data/raw/calendar-feeds" / release_id
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / "calendar.json", data, immutable=True)
    (folder / "sources.json.gz").write_bytes(gzip.compress(encode(raws), mtime=0))
    write_json(folder / "manifest.json", {"calendar_sha256": digest((folder / "calendar.json").read_bytes()),
                                          "source": source}, immutable=True)
    receipts = backup_snapshot(folder, prefix="calendar-feeds")
    pointer = encode({"release_id": release_id, "private_backup": receipts})
    request("PUT", POINTER, pointer)
    if request("GET", POINTER) != pointer:
        raise ValueError("capture pointer readback mismatch")
    return {"release_id": release_id, "provider": provider, "rows": len(combined),
            "current_feed_rows": len(events), "actuals": sum(row["actual"] is not None for row in combined)}


def publish(root=ROOT):
    public = root / PUBLIC
    started = datetime.now(UTC)
    try:
        data = read_capture(private_snapshot_request())
        if data["calendar_version"] != VERSION:
            raise ValueError("calendar capture must use current currency scope")
        captured = instant(data["source"]["retrieved_at"])
        if not timedelta(0) <= started - captured <= MAX_AGE:
            raise ValueError("calendar capture is stale")
        prior = read_public(root)
        if prior and captured < instant(prior["source"]["retrieved_at"]):
            raise ValueError("calendar capture predates last release")
        if (prior and prior["calendar_version"] == VERSION and prior["content_sha256"] == data["content_sha256"]
                and prior["source"]["provider"] == data["source"]["provider"]):
            release = prior["release_id"]
            status = json.loads((public / "status.json").read_bytes())
            if (status.get("outcome") == "ok" and status.get("release_id") == release
                    and timedelta(0) <= captured - instant(status["last_success_at"]) < timedelta(hours=3)):
                return {"release_id": release, "provider": data["source"]["provider"], "unchanged": True}
        else:
            release = data["release_id"]
            published = {**data, "revision_of": prior["release_id"] if prior else None}
            report = public / "releases" / release / "calendar.json"
            write_json(report, published, immutable=True)
            write_json(public / "latest.json", {"release_id": release, "sha256": digest(report.read_bytes()),
                                                "content_sha256": data["content_sha256"],
                                                "url": f"/data/forex-factory/releases/{release}/calendar.json"})
        write_json(public / "status.json", {"outcome": "ok", "release_id": release,
                                             "last_success_at": data["source"]["retrieved_at"],
                                             "provider": data["source"]["provider"]})
        return {"release_id": release, "provider": data["source"]["provider"]}
    except Exception as exc:
        write_json(public / "status.json", {"outcome": "error", "last_attempt_at": stamp(started),
                                             "failure_stage": "private_capture", "failure_code": safe_failure_code(exc)})
        raise


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("collect", "publish"))
    mode = cli.parse_args().mode
    try:
        print(json.dumps(collect() if mode == "collect" else publish()))
    except Exception as exc:
        if mode == "collect":
            write_json(ROOT / PUBLIC / "status.json", {"outcome": "error", "last_attempt_at": stamp(datetime.now(UTC)),
                                                     "failure_stage": "collection", "failure_code": safe_failure_code(exc)})
        raise SystemExit(safe_failure_code(exc)) from None
