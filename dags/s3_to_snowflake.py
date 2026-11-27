"""Incrementally ingest JSONL event files from S3 into Snowflake."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import pendulum
from airflow.decorators import dag, task
from airflow.providers.amazon.aws.hooks.s3 import S3Hook
from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

LOG = logging.getLogger(__name__)

S3_BUCKET = os.getenv("S3_BUCKET", "")
S3_PREFIX = os.getenv("S3_PREFIX", "operational-events").strip("/")
S3_CONN_ID = os.getenv("S3_AWS_CONN_ID", "aws_default")
SNOWFLAKE_CONN_ID = os.getenv("SNOWFLAKE_CONN_ID", "snowflake_default")

MIN_FILE_BYTES = 2 * 1024
MAX_FILE_BYTES = 16 * 1024
SUCCESS_STATUSES = ("SUCCESS", "SUCCESS_WITH_REJECTS")
EVENT_TYPES = {"order_placed", "payment_authorized", "item_shipped", "return_requested"}
SALES_CHANNELS = {"web", "mobile_app", "marketplace"}

CREATE_RAW_EVENTS = """
CREATE TABLE IF NOT EXISTS RAW_EVENTS (
    EVENT_ID VARCHAR NOT NULL,
    EVENT_TYPE VARCHAR NOT NULL,
    EVENT_TIMESTAMP TIMESTAMP_TZ NOT NULL,
    PRODUCT_ID VARCHAR NOT NULL,
    QUANTITY NUMBER(10, 0) NOT NULL,
    SALES_CHANNEL VARCHAR NOT NULL,
    DETAILS VARCHAR NOT NULL,
    SOURCE_FILE_KEY VARCHAR NOT NULL,
    SOURCE_ETAG VARCHAR,
    SOURCE_LAST_MODIFIED TIMESTAMP_TZ,
    INGESTED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP()
)
"""

CREATE_CURATED_EVENTS = """
CREATE TABLE IF NOT EXISTS CURATED_EVENTS (
    EVENT_ID VARCHAR NOT NULL,
    EVENT_TYPE VARCHAR NOT NULL,
    EVENT_TIMESTAMP TIMESTAMP_TZ NOT NULL,
    PRODUCT_ID VARCHAR NOT NULL,
    QUANTITY NUMBER(10, 0) NOT NULL,
    SALES_CHANNEL VARCHAR NOT NULL,
    DETAILS VARCHAR NOT NULL,
    SOURCE_FILE_KEY VARCHAR NOT NULL,
    SOURCE_ETAG VARCHAR,
    INGESTED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP(),
    PRIMARY KEY (EVENT_ID)
)
"""

CREATE_MANIFEST = """
CREATE TABLE IF NOT EXISTS INGESTION_MANIFEST (
    SOURCE_FILE_KEY VARCHAR NOT NULL,
    ETAG VARCHAR,
    FILE_SIZE NUMBER(19, 0),
    LAST_MODIFIED TIMESTAMP_TZ,
    STATUS VARCHAR NOT NULL,
    ROW_COUNT NUMBER(19, 0) DEFAULT 0,
    REJECT_COUNT NUMBER(19, 0) DEFAULT 0,
    ERROR_MESSAGE VARCHAR,
    PROCESSED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP(),
    PRIMARY KEY (SOURCE_FILE_KEY)
)
"""

CREATE_REJECTS = """
CREATE TABLE IF NOT EXISTS EVENT_REJECTS (
    SOURCE_FILE_KEY VARCHAR NOT NULL,
    SOURCE_ETAG VARCHAR,
    LINE_NUMBER NUMBER(19, 0) NOT NULL,
    RAW_RECORD VARCHAR,
    ERROR_MESSAGE VARCHAR NOT NULL,
    REJECTED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP()
)
"""

INSERT_RAW = """
INSERT INTO RAW_EVENTS (
    EVENT_ID, EVENT_TYPE, EVENT_TIMESTAMP, PRODUCT_ID, QUANTITY,
    SALES_CHANNEL, DETAILS, SOURCE_FILE_KEY, SOURCE_ETAG, SOURCE_LAST_MODIFIED
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

INSERT_REJECT = """
INSERT INTO EVENT_REJECTS (
    SOURCE_FILE_KEY, SOURCE_ETAG, LINE_NUMBER, RAW_RECORD, ERROR_MESSAGE
) VALUES (%s, %s, %s, %s, %s)
"""

MERGE_CURATED = """
MERGE INTO CURATED_EVENTS AS target
USING (
    SELECT EVENT_ID, EVENT_TYPE, EVENT_TIMESTAMP, PRODUCT_ID, QUANTITY,
           SALES_CHANNEL, DETAILS, SOURCE_FILE_KEY, SOURCE_ETAG, INGESTED_AT
    FROM RAW_EVENTS
    WHERE SOURCE_FILE_KEY = %s AND SOURCE_ETAG = %s
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY EVENT_ID ORDER BY INGESTED_AT DESC, EVENT_TIMESTAMP DESC
    ) = 1
) AS source
ON target.EVENT_ID = source.EVENT_ID
WHEN MATCHED AND source.INGESTED_AT >= target.INGESTED_AT THEN UPDATE SET
    EVENT_TYPE = source.EVENT_TYPE,
    EVENT_TIMESTAMP = source.EVENT_TIMESTAMP,
    PRODUCT_ID = source.PRODUCT_ID,
    QUANTITY = source.QUANTITY,
    SALES_CHANNEL = source.SALES_CHANNEL,
    DETAILS = source.DETAILS,
    SOURCE_FILE_KEY = source.SOURCE_FILE_KEY,
    SOURCE_ETAG = source.SOURCE_ETAG,
    INGESTED_AT = source.INGESTED_AT
WHEN NOT MATCHED THEN INSERT (
    EVENT_ID, EVENT_TYPE, EVENT_TIMESTAMP, PRODUCT_ID, QUANTITY,
    SALES_CHANNEL, DETAILS, SOURCE_FILE_KEY, SOURCE_ETAG, INGESTED_AT
) VALUES (
    source.EVENT_ID, source.EVENT_TYPE, source.EVENT_TIMESTAMP,
    source.PRODUCT_ID, source.QUANTITY, source.SALES_CHANNEL, source.DETAILS,
    source.SOURCE_FILE_KEY, source.SOURCE_ETAG, source.INGESTED_AT
)
"""

UPSERT_MANIFEST = """
MERGE INTO INGESTION_MANIFEST AS target
USING (
    SELECT %s AS SOURCE_FILE_KEY, %s AS ETAG, %s AS FILE_SIZE,
           %s AS LAST_MODIFIED, %s AS STATUS, %s AS ROW_COUNT,
           %s AS REJECT_COUNT, %s AS ERROR_MESSAGE
) AS source
ON target.SOURCE_FILE_KEY = source.SOURCE_FILE_KEY
WHEN MATCHED THEN UPDATE SET
    ETAG = source.ETAG,
    FILE_SIZE = source.FILE_SIZE,
    LAST_MODIFIED = source.LAST_MODIFIED,
    STATUS = source.STATUS,
    ROW_COUNT = source.ROW_COUNT,
    REJECT_COUNT = source.REJECT_COUNT,
    ERROR_MESSAGE = source.ERROR_MESSAGE,
    PROCESSED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    SOURCE_FILE_KEY, ETAG, FILE_SIZE, LAST_MODIFIED, STATUS,
    ROW_COUNT, REJECT_COUNT, ERROR_MESSAGE, PROCESSED_AT
) VALUES (
    source.SOURCE_FILE_KEY, source.ETAG, source.FILE_SIZE, source.LAST_MODIFIED,
    source.STATUS, source.ROW_COUNT, source.REJECT_COUNT,
    source.ERROR_MESSAGE, CURRENT_TIMESTAMP()
)
"""


def _snowflake_hook() -> SnowflakeHook:
    return SnowflakeHook(snowflake_conn_id=SNOWFLAKE_CONN_ID)


def _upsert_manifest(
    cursor: Any,
    *,
    file_key: str,
    etag: str | None,
    size: int,
    last_modified: datetime | None,
    status: str,
    row_count: int = 0,
    reject_count: int = 0,
    error_message: str | None = None,
) -> None:
    cursor.execute(
        UPSERT_MANIFEST,
        (file_key, etag, size, last_modified, status, row_count, reject_count, error_message),
    )


def _validate_event(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("Each JSONL record must be a JSON object")

    required = ("event_id", "event_type", "event_timestamp", "product_id", "quantity", "sales_channel", "details")
    missing = [field for field in required if field not in record]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")

    for field in ("event_id", "event_type", "product_id", "sales_channel", "details"):
        if not isinstance(record[field], str) or not record[field].strip():
            raise ValueError(f"{field} must be a non-empty string")
    if record["event_type"] not in EVENT_TYPES:
        raise ValueError(f"Unsupported event_type: {record['event_type']}")
    if record["sales_channel"] not in SALES_CHANNELS:
        raise ValueError(f"Unsupported sales_channel: {record['sales_channel']}")
    if isinstance(record["quantity"], bool) or not isinstance(record["quantity"], int) or record["quantity"] < 1:
        raise ValueError("quantity must be a positive integer")

    timestamp_value = record["event_timestamp"]
    if not isinstance(timestamp_value, str):
        raise ValueError("event_timestamp must be an ISO 8601 string")
    try:
        event_timestamp = datetime.fromisoformat(timestamp_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("event_timestamp must be an ISO 8601 string") from exc
    if event_timestamp.tzinfo is None:
        raise ValueError("event_timestamp must include a timezone")

    return {
        "event_id": record["event_id"],
        "event_type": record["event_type"],
        "event_timestamp": event_timestamp.astimezone(timezone.utc),
        "product_id": record["product_id"],
        "quantity": record["quantity"],
        "sales_channel": record["sales_channel"],
        "details": record["details"],
    }


@dag(
    dag_id="s3_to_snowflake_events",
    description="Incrementally load small JSONL event files from S3 into Snowflake",
    start_date=pendulum.datetime(2026, 11, 1, tz="UTC"),
    schedule="@hourly",
    catchup=False,
    max_active_runs=1,
    max_active_tasks=8,
    default_args={"owner": "data-platform", "retries": 2},
    tags=["s3", "snowflake", "incremental-ingestion"],
)
def s3_to_snowflake_events():
    @task
    def ensure_tables() -> None:
        sf_hook = _snowflake_hook()
        for statement in (CREATE_RAW_EVENTS, CREATE_CURATED_EVENTS, CREATE_MANIFEST, CREATE_REJECTS):
            sf_hook.run(statement)
        LOG.info("Verified raw, curated, manifest, and reject tables in the Snowflake connection schema")

    @task
    def discover_files() -> list[dict[str, Any]]:
        if not S3_BUCKET:
            raise ValueError("S3_BUCKET must be configured")
        client = S3Hook(aws_conn_id=S3_CONN_ID).get_conn()
        manifest_rows = _snowflake_hook().get_records(
            "SELECT SOURCE_FILE_KEY, ETAG FROM INGESTION_MANIFEST WHERE STATUS IN ('SUCCESS', 'SUCCESS_WITH_REJECTS')"
        )
        processed = {(key, etag) for key, etag in manifest_rows}

        pending: list[dict[str, Any]] = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=f"{S3_PREFIX}/" if S3_PREFIX else ""):
            for item in page.get("Contents", []):
                key = item["Key"]
                if not key.endswith(".jsonl"):
                    continue
                etag = item.get("ETag", "").strip('"')
                if (key, etag) in processed:
                    continue
                pending.append(
                    {
                        "key": key,
                        "etag": etag,
                        "size": item["Size"],
                        "last_modified": item["LastModified"].astimezone(timezone.utc).isoformat(),
                    }
                )

        LOG.info("Discovered %d new or changed object(s) in s3://%s/%s", len(pending), S3_BUCKET, S3_PREFIX)
        return pending

    @task
    def process_file(file_info: dict[str, Any]) -> dict[str, Any]:
        file_key = file_info["key"]
        discovered_etag = file_info.get("etag") or None
        discovered_size = int(file_info["size"])
        discovered_modified = datetime.fromisoformat(file_info["last_modified"])

        client = S3Hook(aws_conn_id=S3_CONN_ID).get_conn()
        sf_hook = _snowflake_hook()
        conn = None
        actual_etag = discovered_etag
        actual_size = discovered_size
        actual_modified = discovered_modified

        try:
            response = client.get_object(Bucket=S3_BUCKET, Key=file_key)
            actual_etag = response.get("ETag", "").strip('"') or discovered_etag
            actual_size = int(response.get("ContentLength", discovered_size))
            actual_modified = response.get("LastModified", discovered_modified)
            actual_modified = actual_modified.astimezone(timezone.utc) if actual_modified.tzinfo else actual_modified.replace(tzinfo=timezone.utc)

            # Recheck the manifest in case this object was processed after discovery.
            already_processed = sf_hook.get_first(
                "SELECT 1 FROM INGESTION_MANIFEST WHERE SOURCE_FILE_KEY = %s AND ETAG = %s AND STATUS IN ('SUCCESS', 'SUCCESS_WITH_REJECTS')",
                parameters=(file_key, actual_etag),
            )
            if already_processed:
                return {"key": file_key, "status": "SKIPPED", "rows": 0, "rejected": 0}

            if not MIN_FILE_BYTES <= actual_size <= MAX_FILE_BYTES:
                raise ValueError(f"Object size {actual_size} is outside the allowed {MIN_FILE_BYTES}-{MAX_FILE_BYTES} byte range")

            body_stream = response["Body"]
            try:
                body = body_stream.read()
            finally:
                body_stream.close()
            if len(body) != actual_size:
                raise ValueError(f"Read {len(body)} bytes but S3 metadata reports {actual_size}")
            text = body.decode("utf-8")

            valid_rows: list[dict[str, Any]] = []
            rejected_rows: list[tuple[str, str, int, str, str]] = []
            for line_number, line in enumerate(text.splitlines(), start=1):
                try:
                    event = _validate_event(json.loads(line))
                    valid_rows.append(event)
                except (json.JSONDecodeError, ValueError) as exc:
                    rejected_rows.append((file_key, actual_etag or "", line_number, line, str(exc)))

            conn = sf_hook.get_conn()
            conn.autocommit(False)
            with conn.cursor() as cursor:
                if valid_rows:
                    cursor.executemany(
                        INSERT_RAW,
                        [
                            (
                                event["event_id"],
                                event["event_type"],
                                event["event_timestamp"],
                                event["product_id"],
                                event["quantity"],
                                event["sales_channel"],
                                event["details"],
                                file_key,
                                actual_etag,
                                actual_modified,
                            )
                            for event in valid_rows
                        ],
                    )
                    cursor.execute(MERGE_CURATED, (file_key, actual_etag))
                if rejected_rows:
                    cursor.executemany(INSERT_REJECT, rejected_rows)

                status = "SUCCESS_WITH_REJECTS" if rejected_rows else "SUCCESS"
                _upsert_manifest(
                    cursor,
                    file_key=file_key,
                    etag=actual_etag,
                    size=actual_size,
                    last_modified=actual_modified,
                    status=status,
                    row_count=len(valid_rows),
                    reject_count=len(rejected_rows),
                )
            conn.commit()
            LOG.info(
                "Processed %s: %d accepted event(s), %d rejected record(s)",
                file_key,
                len(valid_rows),
                len(rejected_rows),
            )
            return {"key": file_key, "status": status, "rows": len(valid_rows), "rejected": len(rejected_rows)}
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            LOG.exception("Failed to process s3://%s/%s", S3_BUCKET, file_key)
            try:
                failure_conn = sf_hook.get_conn()
                try:
                    failure_conn.autocommit(False)
                    with failure_conn.cursor() as cursor:
                        _upsert_manifest(
                            cursor,
                            file_key=file_key,
                            etag=actual_etag,
                            size=actual_size,
                            last_modified=actual_modified,
                            status="FAILED",
                            error_message=str(exc)[:4000],
                        )
                    failure_conn.commit()
                finally:
                    failure_conn.close()
            except Exception:
                LOG.exception("Could not record failure in INGESTION_MANIFEST for %s", file_key)
            raise
        finally:
            if conn is not None:
                conn.close()

    ready = ensure_tables()
    pending = discover_files()
    ready >> pending
    process_file.expand(file_info=pending)


s3_to_snowflake_events()
