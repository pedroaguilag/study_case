# S3 to Snowflake study case

An incremental event ingestion assessment project. The source is an AWS S3 bucket. Docker Compose runs Apache Airflow with LocalExecutor, Postgres for Airflow metadata, and a one-shot event generator. 

## Repository layout

```text
.
├── dags/                       # Incremental S3-to-Snowflake ingestion DAG
├── generator/                  # Event-file generator and its Docker image
│   ├── Dockerfile
│   ├── requirements.txt
│   └── src/generator/
├── tests/                      # Generator unit tests
├── docker-compose.yaml         # Airflow, Postgres, and generator
├── Dockerfile.airflow          # Airflow image with Amazon and Snowflake providers
├── airflow-requirements.txt
├── .env.example                # Environment template; copy to ignored .env
└── README.md
```

## Configure AWS access

Create or use an AWS IAM identity dedicated to this assessment. It needs `s3:ListBucket` on the source bucket and `s3:GetObject` and `s3:PutObject` on the configured prefix. Do not use root credentials. For example, replace `<bucket-name>` in this policy with your bucket name and attach it to the identity:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<bucket-name>"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject"],
      "Resource": "arn:aws:s3:::<bucket-name>/operational-events/*"
    }
  ]
}
```

Copy the template and edit `.env` with your bucket, region, and AWS access key pair:

```bash
cp .env.example .env
```

Set `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`, and `S3_BUCKET` in `.env`. `AWS_DEFAULT_REGION` must be the region where the S3 bucket lives. Set `S3_PREFIX` if you want a different object prefix. `.env` is ignored by Git; never commit it or share its contents. The same credentials are used by Airflow and the generator.

## Start Airflow

Prerequisites: Docker Desktop (or Docker Engine) with Docker Compose v2.14 or newer. Airflow containers need at least 4 GB of Docker memory; 8 GB is more comfortable on macOS.

```bash
docker compose down --remove-orphans
docker compose build
docker compose up airflow-init
docker compose up -d
```

Airflow is available at [http://localhost:8080](http://localhost:8080) (`airflow` / `airflow` by default).

### How Airflow connects to AWS

Compose passes the AWS values from `.env` into the Airflow containers and builds an Airflow connection named `aws_default` in the `AIRFLOW_CONN_AWS_DEFAULT` environment variable:

- Connection type: `aws`
- Login: `AWS_ACCESS_KEY_ID`
- Password: `AWS_SECRET_ACCESS_KEY`
- Extra: `{"region_name": "<AWS_DEFAULT_REGION>"}`

The DAG uses `S3Hook` with the connection ID from `S3_AWS_CONN_ID`, which defaults to `aws_default`. Airflow reads this environment-defined connection when a task runs. Environment-defined connections do not appear in **Admin → Connections** or in `airflow connections list`, so you do not need to create `aws_default` in the UI. The Snowflake connection is still configured separately in the UI.

There is no custom S3 `endpoint_url`; boto3 connects to AWS's regional S3 endpoint using the configured region. If you change AWS credentials or region in `.env`, recreate the Airflow services so they receive the new values:

```bash
docker compose up -d --force-recreate airflow-webserver airflow-scheduler
```

Before triggering the DAG, configure the `snowflake_default` connection in Airflow under **Admin → Connections**, with connection type **Snowflake**. Set Login to your Snowflake username, Password to your PAT, and Extra to your Snowflake account settings, including `account`, `warehouse`, `database`, `role`, and `authenticator: "snowflake"`. Set Schema to `INGESTION` (or the schema you created). Keep Snowflake credentials in the Airflow connection; do not add them to `.env.example` or commit them.

The DAG `s3_to_snowflake_events` runs hourly and can also be triggered manually in the Airflow UI. It lists JSONL objects under the configured S3 prefix, skips objects whose ETag is already recorded as successful, validates file size and event fields, inserts accepted rows into `RAW_EVENTS`, and merges deduplicated event IDs into `CURATED_EVENTS`. Invalid individual records are written to `EVENT_REJECTS`; file metadata and processing outcomes are tracked in `INGESTION_MANIFEST`. Failed files remain eligible for retry on the next run.

## Generate files in AWS S3

To build and run the local generator image, use the same AWS settings in `.env`:

```bash
docker compose --profile generator run --build --rm generator
```

This uploads 20 files per day for the last three UTC dates (60 files total) under `s3://$S3_BUCKET/$S3_PREFIX/`. Each date has an `event_date=YYYY-MM-DD/` key prefix and filenames are random UUIDs.

The generator image is also published as `peadroaguilag/s3-events-generator`. To run the registry image directly against AWS, use the tag you pushed:

```bash
docker pull peadroaguilag/s3-events-generator:v1.0.0
docker run --rm --env-file .env peadroaguilag/s3-events-generator:v1.0.0
```

Replace `v1.0.0` with your published tag. The `.env` file supplies the bucket, prefix, region, and AWS credentials to the container. The generator uses AWS's standard endpoint; it does not accept a custom S3 endpoint.


## Generator configuration

The generator creates JSON Lines ecommerce events with an ID, type, timestamp, product ID, quantity, sales channel, and variable random text in `details`. Each generated file is checked to be between 2 KiB and 16 KiB before upload.

| Variable | Required/default | Purpose |
| --- | --- | --- |
| `AWS_ACCESS_KEY_ID` | Required | AWS IAM access key ID |
| `AWS_SECRET_ACCESS_KEY` | Required | AWS IAM secret access key |
| `AWS_DEFAULT_REGION` | Required in `.env`; example `eu-central-1` | Region of the S3 bucket |
| `S3_BUCKET` | Required | Destination bucket |
| `S3_PREFIX` | `operational-events` | Object key prefix |
| `S3_AWS_CONN_ID` | `aws_default` | Airflow AWS connection ID |
| `FILES_PER_DAY` | `20` | Files to generate per UTC date |

## Stop the stack

```bash
docker compose down
```

To also remove the local Airflow metadata database volume:

```bash
docker compose down -v
```

## Checks

```bash
python3 -m unittest discover -s tests -v
```

## Design notes

- Source filenames carry no business meaning; date partitioning is expressed in the S3 key prefix.
- **Event payload:** Each JSONL line is one ecommerce event object with `event_id` (UUID), `event_type` (`order_placed`, `payment_authorized`, `item_shipped`, or `return_requested`), `event_timestamp` (UTC ISO 8601), `product_id` (SKU-like string), `quantity` (positive integer), `sales_channel` (`web`, `mobile_app`, or `marketplace`), and `details` (variable random text). The DAG validates these required fields and allowed event/channel values before loading a record. For example:

  ```json
  {"event_id":"a9f39d26-924a-4e98-8d23-9222a3ed2ccf","event_type":"order_placed","event_timestamp":"2026-11-26T12:34:56Z","product_id":"sku_48321","quantity":2,"sales_channel":"web","details":"Sample event details"}
  ```

- **File construction and size:** `build_file` creates eight ecommerce event records, serializes them as compact UTF-8 JSON Lines, then measures the encoded byte count. It chooses an inclusive target between the larger of the 2 KiB minimum and the current size, and the 16 KiB maximum. It pads the final record's `details` field with exactly the remaining number of ASCII letters. Since each added letter is one UTF-8 byte, the final serialized file reaches the selected size exactly. The generator checks the final byte count is within 2–16 KiB before uploading; if the unpadded records already exceed 16 KiB, it fails instead of uploading an invalid file.
- **Parallel file processing:** The DAG first ensures its Snowflake tables exist, then discovers JSONL files under the configured S3 prefix and filters out successful `(key, ETag)` pairs from the manifest. Airflow's dynamic task mapping (`process_file.expand(file_info=pending)`) creates one task instance per pending S3 object, so files can be processed independently and in parallel. The DAG's `max_active_tasks=8` caps its concurrent task instances at eight, while `max_active_runs=1` prevents overlapping runs of this DAG. Actual concurrency can be lower if the LocalExecutor or host has fewer available resources. Each task handles one whole file, validates its size and records, then writes accepted and rejected rows and its manifest status to Snowflake.
- The generator is a one-shot container that writes directly to AWS S3.
- AWS credentials are provided at runtime and should never be committed.
