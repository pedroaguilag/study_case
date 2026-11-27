"""Generate small JSONL event objects and upload them to AWS S3."""

from __future__ import annotations

import json
import os
import random
import string
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

MIN_FILE_BYTES = 2 * 1024
MAX_FILE_BYTES = 16 * 1024
EVENT_TYPES = ("order_placed", "payment_authorized", "item_shipped", "return_requested")


def utc_dates(today: date | None = None) -> list[date]:
    """Return today and the previous two days, in UTC calendar dates."""
    current = today or datetime.now(timezone.utc).date()
    return [current - timedelta(days=offset) for offset in (2, 1, 0)]


def _event(event_date: date, rng: random.Random) -> dict[str, Any]:
    seconds = rng.randrange(24 * 60 * 60)
    occurred_at = datetime.combine(event_date, time(), timezone.utc) + timedelta(seconds=seconds)
    details = "".join(rng.choice(string.ascii_letters + string.digits + " ") for _ in range(rng.randint(20, 120)))
    return {
        "event_id": str(uuid.UUID(int=rng.getrandbits(128))),
        "event_type": rng.choice(EVENT_TYPES),
        "event_timestamp": occurred_at.isoformat().replace("+00:00", "Z"),
        "product_id": f"sku_{rng.randrange(10000, 99999)}",
        "quantity": rng.randint(1, 5),
        "sales_channel": rng.choice(("web", "mobile_app", "marketplace")),
        "details": details,
    }


def build_file(event_date: date, rng: random.Random) -> bytes:
    """Build one JSONL file with a random byte size in the required range."""
    # Eight records leave room for padding while keeping the smallest allowed
    # file size reachable on every run.
    events = [_event(event_date, rng) for _ in range(8)]
    encoded = "".join(json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n" for event in events).encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise RuntimeError(f"Base event records exceed maximum file size: {len(encoded)} bytes")
    # Pick the target after encoding the records so it can never be smaller
    # than the required event payload.
    target = rng.randint(max(MIN_FILE_BYTES, len(encoded)), MAX_FILE_BYTES)
    delta = target - len(encoded)
    # Padding uses only ASCII alphanumeric characters, so one character adds
    # exactly one byte to the compact JSON representation.
    events[-1]["details"] += "".join(rng.choice(string.ascii_letters) for _ in range(delta))
    encoded = "".join(json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n" for event in events).encode("utf-8")

    if not MIN_FILE_BYTES <= len(encoded) <= MAX_FILE_BYTES:
        raise RuntimeError(f"Generated file has invalid size: {len(encoded)} bytes")
    return encoded


def generate_and_upload() -> int:
    """Generate configured files and upload them to the configured bucket."""
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError("Install generator/requirements.txt to upload to S3") from exc

    bucket = os.environ.get("S3_BUCKET")
    if not bucket:
        raise ValueError("S3_BUCKET is required")
    prefix = os.environ.get("S3_PREFIX", "events").strip("/")
    files_per_day = int(os.environ.get("FILES_PER_DAY", "20"))
    if files_per_day < 1:
        raise ValueError("FILES_PER_DAY must be at least 1")

    rng = random.Random()
    client_kwargs: dict[str, Any] = {
        "region_name": os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
    }
    client = boto3.client(
        "s3",
        **client_kwargs,
    )

    uploaded = 0
    for event_date in utc_dates():
        for _ in range(files_per_day):
            body = build_file(event_date, rng)
            key = f"{prefix + '/' if prefix else ''}event_date={event_date.isoformat()}/{uuid.uuid4().hex}.jsonl"
            client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/x-ndjson")
            print(f"Uploaded s3://{bucket}/{key} ({len(body)} bytes)")
            uploaded += 1
    return uploaded


def main() -> None:
    print(f"Uploaded {generate_and_upload()} event files")


if __name__ == "__main__":
    main()
