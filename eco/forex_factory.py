"""Fetch and publish verified Forex Factory calendar snapshots without changing macro inputs."""

import argparse
from datetime import date, datetime, time, timedelta
import gzip
import html
import io
import json
from pathlib import Path
import re
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .calendar import ROOT, UTC, backup_snapshot, digest, encode, private_snapshot_request, retry_transient, safe_failure_code, stamp, write_json

SOURCE = "https://calendar.forexfactory.com/calendar"
VERSION = "forex-factory-calendar-v1.0.0"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
IMPACTS = {"low", "medium", "high", "holiday"}
HASH = r"[a-f0-9]{64}"
RELEASE = r"ff-calendar-[a-f0-9]{20}"
MAX_BODY_BYTES = 8_000_000
CAPTURE_PREFIX = "staged/forex-factory/"
CAPTURE_POINTER = CAPTURE_PREFIX + "latest.json"
MAX_CAPTURE_AGE = timedelta(hours=6)


class ForexFactoryError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def range_url(start, end):
    def part(day):
        return f"{MONTHS[day.month - 1].lower()}{day.day}.{day.year}"
    return f"{SOURCE}?range={part(start)}-{part(end)}"


def fetch_calendar(url):
    request = urllib.request.Request(url, headers={"User-Agent": "ECO-economic-calendar/1.0 (+https://eco.tnmp.cloud/)"})

    def load():
        with urllib.request.urlopen(request, timeout=25) as response:
            if response.url != url or response.headers.get_content_type() != "text/html":
                raise ForexFactoryError("unexpected_response", "unexpected Forex Factory response")
            body = response.read(MAX_BODY_BYTES + 1)
            if not body or len(body) > MAX_BODY_BYTES:
                raise ForexFactoryError("invalid_body_size", "Forex Factory response size invalid")
            return body, response.headers.get_content_charset() or "utf-8"

    return retry_transient(load)


def clean_text(value, limit):
    if not isinstance(value, str):
        raise ForexFactoryError("invalid_event_text", "invalid event text")
    value = " ".join(html.unescape(value).split())
    if len(value) > limit:
        raise ForexFactoryError("event_text_limit", "event text exceeded limit")
    return value


def source_value(value):
    value = clean_text(value, 80)
    return None if value in {"", "—", "-"} else value


def parse_calendar(body, charset, start, end):
    page = body.decode(charset)
    anchor = re.search(r"window\.calendarComponentStates\[1\]\s*=\s*\{\s*days:\s*(?=\[)", page)
    if not anchor:
        raise ForexFactoryError("calendar_state_missing", "Forex Factory calendar state missing")
    days, _ = json.JSONDecoder().raw_decode(page, anchor.end())
    day_count = (end - start).days + 1
    if len(days) != day_count:
        raise ForexFactoryError("date_coverage_mismatch", "Forex Factory date coverage mismatch")
    zone_match = re.search(r"timezone_name:\s*'([A-Za-z0-9_+/-]+)'", page)
    try:
        source_zone = ZoneInfo(zone_match[1]) if zone_match else None
    except ZoneInfoNotFoundError:
        source_zone = None
    events = []
    ids = set()
    for offset, entry in enumerate(days):
        day = start + timedelta(days=offset)
        month = MONTHS[day.month - 1]
        if not re.fullmatch(rf"[A-Za-z]{{3}} <span>{month} {day.day}</span>", entry["date"]):
            raise ForexFactoryError("date_coverage_mismatch", "Forex Factory date coverage mismatch")
        utc_day = datetime.combine(day, time.min, UTC)
        for row in entry["events"]:
            event_id = row["id"]
            currency = row["currency"]
            title = clean_text(row["name"], 180)
            impact = row["impactName"]
            event_epoch = row["dateline"]
            masked = row["timeMasked"]
            expects_actual = row["hasDataValues"]
            if (type(event_id) is not int or event_id <= 0 or event_id in ids
                    or not re.fullmatch(r"[A-Z]{3}|All", currency)
                    or impact not in IMPACTS or not title
                    or type(masked) is not bool or type(expects_actual) is not bool or type(row["leaked"]) is not bool
                    or (not masked and type(event_epoch) is not int)):
                raise ForexFactoryError("invalid_event", "invalid or duplicate Forex Factory event")
            # Day header epochs are display metadata. Only the timed event epoch
            # defines the instant. Masked times keep the source's labelled date.
            scheduled_at = None
            if not masked:
                instant = datetime.fromtimestamp(event_epoch, UTC)
                same_day = (instant.astimezone(source_zone).date() == day if source_zone else
                            utc_day - timedelta(hours=14) <= instant < utc_day + timedelta(hours=36))
                if not same_day:
                    raise ForexFactoryError("event_outside_day", "Forex Factory event epoch is outside its calendar day")
                scheduled_at = stamp(instant)
            if row["date"] != f"{month} {day.day}, {day.year}":
                raise ForexFactoryError("event_date_mismatch", "Forex Factory event date does not match its calendar day")
            ids.add(event_id)
            actual = source_value(row["actual"])
            previous = source_value(row["previous"])
            revised = source_value(row["revision"])
            solo = row["soloUrl"]
            events.append({
                "id": event_id,
                "title": title,
                "currency": currency,
                "impact": impact,
                "source_day": day.isoformat(),
                "scheduled_at": scheduled_at,
                "time_label": clean_text(row["timeLabel"], 48) if masked else None,
                "expects_actual": expects_actual,
                "actual": None if row["leaked"] else actual,
                "forecast": source_value(row["forecast"]),
                "previous": revised if revised is not None else previous,
                "previous_initial": previous if revised is not None and revised != previous else None,
                "source_path": solo if re.fullmatch(r"/calendar/[0-9]+-[a-z0-9-]+", solo) else None,
            })
    table_ids = re.findall(r'<tr\b[^>]*\bdata-event-id="(\d+)"', page)
    if not events or len(table_ids) != len(events) or {int(event_id) for event_id in table_ids} != ids:
        raise ForexFactoryError("visible_rows_mismatch", "embedded state did not match visible calendar rows")
    return events


def capture_to_private_storage():
    """Collect on a machine with normal access to the source, before hosted publication."""
    today = (datetime.now(UTC) + timedelta(hours=7)).date()
    start, end = today - timedelta(days=30), today + timedelta(days=30)
    url = range_url(start, end)
    raw, charset = fetch_calendar(url)
    retrieved_at = stamp(datetime.now(UTC))
    events = parse_calendar(raw, charset, start, end)
    raw_hash = digest(raw)
    key = CAPTURE_PREFIX + raw_hash + ".html.gz"
    zipped = gzip.compress(raw, mtime=0)
    request = private_snapshot_request()
    existing = request("GET", key)
    if existing is None:
        request("PUT", key, zipped)
    # Different gzip implementations can produce different bytes for the same HTML.
    stored = request("GET", key)
    if not stored or digest(gzip.decompress(stored)) != raw_hash:
        raise ForexFactoryError("capture_readback", "Private capture checksum mismatch")
    metadata = {
        "calendar_version": VERSION, "url": url, "charset": charset,
        "retrieved_at": retrieved_at, "coverage_start": start.isoformat(),
        "coverage_end": end.isoformat(), "raw_sha256": raw_hash,
        "gzip_sha256": digest(stored), "key": key,
    }
    prior_bytes = request("GET", CAPTURE_POINTER)
    if prior_bytes:
        previous = json.loads(prior_bytes)
        if previous["retrieved_at"] > retrieved_at:
            raise ForexFactoryError("capture_older", "Private capture would move backward")
    pointer = encode(metadata)
    request("PUT", CAPTURE_POINTER, pointer)
    if request("GET", CAPTURE_POINTER) != pointer:
        raise ForexFactoryError("capture_readback", "Private capture pointer readback failed")
    return {"retrieved_at": retrieved_at, "rows": len(events), "actuals": sum(e["actual"] is not None for e in events)}


def load_private_capture(now):
    request = private_snapshot_request()
    pointer = request("GET", CAPTURE_POINTER)
    if pointer is None:
        raise ForexFactoryError("capture_missing", "Private capture is unavailable")
    metadata = json.loads(pointer)
    raw_hash = metadata["raw_sha256"]
    start = date.fromisoformat(metadata["coverage_start"])
    end = date.fromisoformat(metadata["coverage_end"])
    retrieved_at = datetime.fromisoformat(metadata["retrieved_at"].replace("Z", "+00:00"))
    if (metadata["calendar_version"] != VERSION or not re.fullmatch(HASH, raw_hash)
            or metadata["key"] != CAPTURE_PREFIX + raw_hash + ".html.gz"
            or metadata["url"] != range_url(start, end) or (end - start).days != 60):
        raise ForexFactoryError("capture_invalid", "Private capture metadata is invalid")
    if not timedelta(0) <= now - retrieved_at <= MAX_CAPTURE_AGE:
        raise ForexFactoryError("capture_stale", "Private capture is outside its freshness window")
    expected_day = (retrieved_at + timedelta(hours=7)).date()
    if start != expected_day - timedelta(days=30):
        raise ForexFactoryError("capture_invalid", "Private capture date coverage is invalid")
    zipped = request("GET", metadata["key"])
    if not zipped or digest(zipped) != metadata["gzip_sha256"]:
        raise ForexFactoryError("capture_readback", "Private capture gzip checksum mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(zipped)) as stream:
        raw = stream.read(MAX_BODY_BYTES + 1)
    if not raw or len(raw) > MAX_BODY_BYTES or digest(raw) != raw_hash:
        raise ForexFactoryError("capture_readback", "Private capture raw checksum mismatch")
    return raw, metadata["charset"], stamp(retrieved_at), start, end


def read_latest(public):
    file = public / "latest.json"
    if not file.exists():
        return None
    pointer = json.loads(file.read_bytes())
    release = pointer["release_id"]
    if (not re.fullmatch(RELEASE, release) or not re.fullmatch(HASH, pointer["sha256"])
            or not re.fullmatch(HASH, pointer["content_sha256"])
            or pointer["url"] != f"/data/forex-factory/releases/{release}/calendar.json"):
        raise ForexFactoryError("invalid_pointer", "invalid Forex Factory publication pointer")
    body = (public / "releases" / release / "calendar.json").read_bytes()
    if digest(body) != pointer["sha256"]:
        raise ForexFactoryError("invalid_pointer_checksum", "Forex Factory publication checksum mismatch")
    data = json.loads(body)
    if data["calendar_version"] != VERSION or data["content_sha256"] != pointer["content_sha256"]:
        raise ForexFactoryError("invalid_pointer_version", "Forex Factory publication version mismatch")
    return pointer


def run_batch(root=ROOT, today=None, prefer_private_capture=False):
    started = datetime.now(UTC)
    today = today or (started + timedelta(hours=7)).date()
    start, end = today - timedelta(days=30), today + timedelta(days=30)
    public = root / "public/data/forex-factory"
    stage = "verify_previous"
    try:
        last = read_latest(public)
        url = range_url(start, end)
        stage = "fetch"
        if prefer_private_capture:
            try:
                capture = load_private_capture(datetime.now(UTC))
                if last:
                    previous = json.loads((public / "releases" / last["release_id"] / "calendar.json").read_bytes())
                    previous_at = previous["source"]["retrieved_at"]
                    status_path = public / "status.json"
                    if status_path.exists():
                        prior_status = json.loads(status_path.read_bytes())
                        if prior_status.get("release_id") == last["release_id"]:
                            previous_at = max(previous_at, prior_status.get("last_success_at") or previous_at)
                    if capture[2] < previous_at:
                        raise ForexFactoryError("capture_older", "Private capture predates the published release")
                raw, charset, retrieved_at, start, end = capture
                url = range_url(start, end)
            except ForexFactoryError as exc:
                if exc.code not in {"capture_missing", "capture_stale", "capture_older"}:
                    raise
                raw, charset = fetch_calendar(url)
                retrieved_at = stamp(datetime.now(UTC))
        else:
            raw, charset = fetch_calendar(url)
            retrieved_at = stamp(datetime.now(UTC))
        stage = "parse"
        events = parse_calendar(raw, charset, start, end)
        content = {"coverage_start": start.isoformat(), "coverage_end": end.isoformat(), "events": events}
        content_hash = digest(encode(content))
        if last and content_hash == last["content_sha256"]:
            release_id = last["release_id"]
        else:
            stage = "prepare_backup"
            source = {"url": url, "sha256": digest(raw), "charset": charset, "retrieved_at": retrieved_at,
                      "media_type": "text/html"}
            revision_of = last["release_id"] if last else None
            run_id = digest(encode({"source": source, "content": content_hash, "revision_of": revision_of}))[:20]
            release_id = f"ff-calendar-{run_id}"
            folder = root / "data/raw/forex-factory" / release_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "calendar.html.gz").write_bytes(gzip.compress(raw, mtime=0))
            write_json(folder / "calendar.json", content, immutable=True)
            write_json(folder / "manifest.json", {"calendar_version": VERSION, "source": source,
                                                   "raw_compression": "gzip",
                                                   "raw_gzip_sha256": digest((folder / "calendar.html.gz").read_bytes()),
                                                   "content_sha256": content_hash}, immutable=True)
            stage = "verify_backup"
            backup = backup_snapshot(folder, prefix="forex-factory")
            stage = "publish"
            report = {**content, "calendar_version": VERSION, "release_id": release_id, "source": source,
                      "content_sha256": content_hash, "revision_of": revision_of, "private_backup": backup}
            report_file = public / "releases" / release_id / "calendar.json"
            write_json(report_file, report, immutable=True)
            write_json(public / "latest.json", {"release_id": release_id, "sha256": digest(report_file.read_bytes()),
                                                "content_sha256": content_hash,
                                                "url": f"/data/forex-factory/releases/{release_id}/calendar.json"})
        stage = "report_status"
        write_json(public / "status.json", {"outcome": "ok", "release_id": release_id,
                                          "last_success_at": retrieved_at})
        return {"release_id": release_id, "rows": len(events), "actuals": sum(e["actual"] is not None for e in events)}
    except Exception as exc:
        reason = exc.code if isinstance(exc, ForexFactoryError) else safe_failure_code(exc)
        write_json(public / "status.json", {"outcome": "error", "last_attempt_at": stamp(started),
                                          "failure_stage": stage, "failure_code": reason})
        raise ValueError(f"Forex Factory refresh failed during {stage}: {reason}") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--today", type=date.fromisoformat, help="Override the Vietnam calendar date")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture", action="store_true", help="Collect a verified raw snapshot into private R2 staging")
    mode.add_argument("--prefer-private-capture", action="store_true", help="Use a fresh verified R2 capture before attempting the source")
    args = parser.parse_args()
    if args.capture:
        print(json.dumps(capture_to_private_storage()))
    else:
        print(json.dumps(run_batch(today=args.today, prefer_private_capture=args.prefer_private_capture)))
