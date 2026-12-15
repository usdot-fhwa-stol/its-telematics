# V2X Analytics

Ingests V2X messages (SPaT, MAP, SDSM, ...) into InfluxDB 3 for analysis. Optional: runs under the
`v2x_analytics` compose profile and uses the InfluxDB 3 instance of the `rsu_integration` profile.

## How it fits into ITS Telematics

```mermaid
flowchart LR
    s3[("S3 bucket<br/>(ODE archive, ...)")]

    subgraph v2x["v2x_analytics profile (optional)"]
        ingest["v2x_ingest"]
        metrics["v2x_metrics<br/>(later PR)"]
        dashboards["v2x_dashboards<br/>(later PR)"]
    end

    subgraph telematics["ITS Telematics (existing)"]
        rsu["rsu_management_service"]
        influx3[("InfluxDB 3 Core<br/>rsu_integration profile")]
        grafana["Grafana"]
        units["Vehicle and infrastructure<br/>NATS bridges"]
        messaging["NATS and<br/>messaging_server"]
        influx[("InfluxDB<br/>messaging profile")]
        web["Web app"]
        mysql[("MySQL")]
    end

    s3 -- "V2X message files" --> ingest
    ingest -- "raw messages" --> influx3
    rsu -- "RSU data" --> influx3
    influx3 -. "raw messages" .-> metrics
    metrics -. "metrics" .-> influx3
    dashboards -. "dashboards<br/>(panel SQL)" .-> grafana
    influx3 -. "panel SQL queries" .-> grafana
    units --> messaging --> influx --> grafana
    web -- "users, events" --> mysql
    rsu -- "RSU registrations" --> mysql
    web -- "single sign-on" --> grafana
```

Arrows show the direction the data moves. V2X Analytics adds containers next to the existing
services and changes none of them. It shares the InfluxDB 3 Core instance with
`rsu_management_service`, in its own databases (`raw_v2x_message` for the raw messages), and reads
the admin token from the same `secrets/influx_admin_token.txt`. It does not use MySQL or the web
app yet. Dashed parts come with later PRs: the metrics service computes metrics from the raw
messages, and each metric's dashboard is a set of SQL queries that Grafana runs on InfluxDB 3.

### Planned: full integration

Not built yet. The goal is for V2X Analytics to run as part of ITS Telematics instead of next to
it:

```mermaid
flowchart LR
    subgraph sources["Data sources"]
        ode[("ODE S3 archive")]
        mobile[("Mobile app uploads<br/>(S3)")]
        rsus["RSUs"]
    end

    subgraph telematics["ITS Telematics"]
        rsu["rsu_management_service"]
        nats["NATS"]
        ingest["v2x_ingest"]
        influx3[("InfluxDB 3 Core")]
        metrics["v2x_metrics"]
        dashboards["v2x_dashboards"]
        grafana["Grafana"]
        web["Web app"]
        mysql[("MySQL")]
    end

    ode --> ingest
    mobile --> ingest
    rsus --> rsu --> nats --> ingest
    ingest -- "raw messages" --> influx3
    influx3 -- "raw messages" --> metrics
    metrics -- "metrics" --> influx3
    dashboards -- "dashboards<br/>(panel SQL)" --> grafana
    influx3 -- "panel SQL queries" --> grafana
    web -- "users, sites,<br/>data sources" --> mysql
    mysql -- "sites,<br/>data sources" --> metrics
    web -- "single sign-on" --> grafana
```

| | Now | Planned |
|---|---|---|
| Deployment | optional `v2x_analytics` profile | part of the normal services |
| Sources | ODE archive in S3 | ODE archive, mobile app uploads, live RSU messages through NATS |
| Sites and data sources | files and `.env` settings | a page in the web app, stored in MySQL |
| Dashboards | opened in Grafana | opened from the web app, with its login |

## Package layout

```
v2x_analytics/
  ingest/            ingest service (python -m v2x_analytics.ingest)
    s3.py            S3 ingestor: polling, progress, parallel downloads, writing rows
    layouts/         one module per data source: where its files are and how to read them
      ode.py
  common/            shared by every service
    config.py        settings from the environment
    influx.py        InfluxDB 3 client and batched writer
test/
  data/              sample files for the tests
```

## Ingest service (`v2x_ingest`)

At startup it creates the raw database (or updates its retention), then polls each source every
`V2X_INGEST_POLL_INTERVAL` seconds. Each stream of files (for the ODE, each message type) runs in
its own thread; downloads are capped at `V2X_INGEST_WORKERS` in total. An InfluxDB auth error stops
the service (exit 1); `docker stop` ends it between file batches.

### S3 source

The S3 ingestor reads any bucket that holds V2X messages in files. It walks the bucket hour by
hour and writes one row per message, undecoded, to table `v2x_message`:

| | |
|---|---|
| tags | `source`, `msg_type`, and the layout's tags |
| fields | `payload` (MessageFrame hex), the layout's fields, `ingested_ms` |
| time | receive time (ns), with the record's number in the sub-ms digits so rows don't overwrite |

- On a fresh start it reads back `V2X_RAW_RETENTION` (older data would be deleted on arrival).
- The keys of files read are saved in the `v2x_ingest_state` volume, so a restart only reads new
  files. Delete the volume to read the retention window again; rewritten rows are identical.
- `ingested_ms` is when the row was written, for finding late or backfilled rows.
- AWS credentials follow the standard AWS SDK order: `V2X_AWS_ACCESS_KEY_ID` /
  `V2X_AWS_SECRET_ACCESS_KEY` if set, then the profile in `V2X_AWS_CONFIG_DIR`, then the EC2
  instance role.

How a bucket is organised and how its files are read is described by a **layout**, chosen with
`V2X_S3_LAYOUT`.

### Layout `ode`: ODE Kafka S3 sink archive

The ODE backs up each Kafka topic to S3 through its S3 sink. One topic per message type
(`V2X_INGEST_MSG_TYPES`: `SPAT` is `OdeSpatJson`, `MAP` is `OdeMapJson`, and so on), in UTC hour
folders:

```
s3://<V2X_S3_BUCKET>/<V2X_S3_ARCHIVE>/compact/
  topic.OdeSpatJson/
    year=2026/month=12/day=08/hour=12/
      topic.OdeSpatJson+0+100.json.gz        topic.<Topic>+<partition>+<start offset>.json.gz
      topic.OdeSpatJson+0+104.json.gz
  topic.OdeMapJson/
    ...
```

Each file is gzip with one JSON object per line, one per message:

```json
{"asn1": "0013...", "odeReceivedAt": "2026-12-08T12:00:01.000Z", "originIp": "10.0.0.1"}
```

| In the file | In `v2x_message` |
|---|---|
| `asn1` (J2735 MessageFrame, hex) | field `payload` |
| `odeReceivedAt` | row time |
| `originIp` | field `origin_ip` |
| start offset in the file name + line number (the Kafka offset) | field `offset`, and the record's number in the time |
| topic, partition, archive | tags `topic`, `partition`, `archive`; `source` is `ode` |

The sink can write a file after its hour has passed, so the last 2 hours are listed again on each
poll. A sample file is in `test/data/ode/`.

### Adding a layout

Add a module in `v2x_analytics/ingest/layouts/` with a subclass of `S3Layout` (`ingest/s3.py`)
and register it in `layouts/__init__.py`. The layout answers four questions; the ingestor does
the rest:

| Method | Question |
|---|---|
| `keys(s3, bucket, hour)` | Which files hold the messages of this hour? |
| `lines(body)` | How is a downloaded file split into records? (default: gzip, one per line) |
| `file_tags(key)` | Which tags do the rows of this file share? |
| `records(key, lines)` | For each record: receive time, number, message type, payload, extra fields |

## Run

```bash
# in telematic_system/, with the settings in .env (see sample.env, "V2X Analytics")
docker compose --profile rsu_integration --profile v2x_analytics up -d v2x_ingest
docker logs -f v2x_ingest
```

## Tests

```bash
cd telematic_system/telematic_v2x_analytics
pip install -r requirements.txt pytest
python -m pytest
python test/profile_ingest.py   # msg/s, download concurrency and hot spots on synthetic data
```
