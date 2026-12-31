# V2X Analytics

Ingests V2X messages (SPaT, MAP, TIM, BSM, PSM, SDSM) into InfluxDB 3, computes metrics from
them and publishes their Grafana dashboards. Optional: runs under the `v2x_analytics` compose
profile, which also starts InfluxDB 3 Core.

## Data flow

```mermaid
flowchart LR
    s3[("S3 bucket<br/>(ODE archive, ...)")]

    subgraph v2x["v2x_analytics profile (optional)"]
        ingest["v2x_ingest"]
        metrics["v2x_metrics"]
        dashboards["v2x_dashboards"]
    end

    subgraph telematics["ITS Telematics (existing)"]
        rsu["rsu_management_service"]
        influx3[("InfluxDB 3 Core")]
        grafana["Grafana"]
        units["Vehicle and infrastructure<br/>NATS bridges"]
        messaging["NATS and<br/>messaging_server"]
        influx[("InfluxDB<br/>messaging profile")]
        web["Web app"]
        mysql[("MySQL")]
    end

    s3 -- "V2X message files" --> ingest
    ingest -- "raw messages" --> influx3
    influx3 -- "raw messages" --> metrics
    metrics -- "metrics" --> influx3
    dashboards -- "dashboards<br/>(panel SQL)" --> grafana
    influx3 -- "panel SQL queries" --> grafana
    rsu -- "RSU data" --> influx3
    units --> messaging --> influx --> grafana
    web -- "users, events" --> mysql
    rsu -- "RSU registrations" --> mysql
    web -- "single sign-on" --> grafana
```

Arrows show the direction the data moves. V2X Analytics adds containers next to the existing
services and changes none of them. It shares the InfluxDB 3 Core instance with
`rsu_management_service`, in its own databases (`raw_v2x_message` for the raw messages), and reads
the admin token from the same `secrets/influx_admin_token.txt`. It does not use MySQL or the web
app yet.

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
  codec/             J2735 decoding
    codec.py         J2735Codec: MessageFrame hex or bytes -> plain Python data
    convert.py       turns asn1tools' decoded values into that plain data
    message_ids.py   which message type each messageId stands for
    spec.py          builds and loads the compiled J2735 spec file (python -m v2x_analytics.codec)
  metrics/           metrics service (python -m v2x_analytics.metrics)
    framework.py     reads raw messages, decodes them and runs the metric modules
    modules/         one folder per metric module
  dashboards/        dashboards service (python -m v2x_analytics.dashboards): publishes the modules' Grafana dashboards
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

- The keys of files read are saved in the `v2x_ingest_state` volume, so a restart only reads new
  files.
- With no saved progress (the first run, or after the volume is deleted) it reads the files of the
  last `V2X_RAW_RETENTION`; older data would be deleted on arrival. Nothing in InfluxDB is cleared,
  and rows written again are identical.
- `ingested_ms` is when the row was written, for finding late or backfilled rows.
- AWS credentials follow the standard AWS SDK order: `V2X_AWS_ACCESS_KEY_ID` /
  `V2X_AWS_SECRET_ACCESS_KEY` if set, then the profile in `V2X_AWS_CONFIG_DIR`, then the EC2
  instance role.

How a bucket is organised and how its files are read is described by a **layout**, chosen with
`V2X_S3_LAYOUT`.

### Layout `ode`: ODE Kafka S3 sink archive

The ODE backs up each Kafka topic to S3 through its S3 sink. One topic per message type;
`V2X_INGEST_MSG_TYPES` chooses the types to ingest (default `SPAT,MAP,SDSM`):

| Message type | ODE topic |
|---|---|
| `SPAT` | `OdeSpatJson` |
| `MAP` | `OdeMapJson` |
| `TIM` | `OdeTimJson` |
| `BSM` | `OdeBsmJson` |
| `PSM` | `OdePsmJson` |
| `SDSM` | `OdeSdsmJson` |

Each topic is in UTC hour folders:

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

## J2735 codec (`v2x_analytics.codec`)

Decodes J2735 (2024) MessageFrames from UPER into plain Python data, with `asn1tools`. It is a
library used by the services that need the content of a message; the ingestor stores messages
undecoded. It decodes every message type of the 2024 edition (message ids 18 to 50, and the test
messages 240 to 255; the list is in `codec/message_ids.py`).

```python
from v2x_analytics.codec import J2735Codec, J2735DecodeError
codec = J2735Codec()
frame = codec.decode("00201e0f...")      # hex, or the bytes themselves
```

The result can be passed to `json.dumps` as it is. For the PSM in `test/data/codec/psm.hex`:

```json
{"messageId": 32,
 "value": ["PersonalSafetyMessage",
           {"basicType": "aPEDESTRIAN", "secMark": 54243, "msgCnt": 1, "id": "ffa2ac54",
            "position": {"lat": 389563695, "long": -771497701, "elevation": -4096},
            "speed": 0, "heading": 28800, "propulsion": ["human", "onFoot"],
            "useState": [32, 9], "crossRequest": true, "crossState": true}]}
```

| ASN.1 | Decoded as | In the example |
|---|---|---|
| SEQUENCE | dict; OPTIONAL members that are absent are left out | `position` |
| SEQUENCE OF | list | |
| CHOICE | `[alternative name, value]` | `propulsion` |
| BIT STRING | `[integer value, number of bits]` | `useState` |
| OCTET STRING | lowercase hex | `id` |
| ENUMERATED | its name | `basicType` |
| open type (`MessageFrame.value`, Part II of a BSM or CCM) | `[type name, value]`; hex if its id is not listed in `message_ids.py` | `value` |

- Values are as sent, in J2735 units (`lat` in 1/10 microdegree, and so on); nothing is scaled.
- A CHOICE alternative from a newer edition than the spec file decodes as `[null, null]`.
- A message is decoded by its definition in the `.asn` files the spec file was built from, and
  is returned under that definition's type name. The test messages (ids 240 to 255) come out as
  `TestMessage00` to `TestMessage15`: a message sent under one of those ids, a CARMA
  MobilityOperation for example, is returned as `TestMessage0x`, with the content the
  `TestMessage0x` definition in those files gives it.
- Any message that is not in the J2735 files needs its schema: put its definition in the `.asn`
  files and build the spec file again; for a new message id, also add the id to
  `codec/message_ids.py`. A message with an id that is not listed keeps its content as hex.
- Data that is not a decodable message (not hex, cut short, corrupt) raises `J2735DecodeError`, so
  a caller can skip that message and carry on. So does a message with a value outside the range
  the standard gives it; the error names the field.
- Decoding is pure Python: on real intersection data roughly 2,000 SDSM, 4,000 SPaT or 1,300 MAP
  messages a second per core (`test/profile_codec.py`). Use one codec per worker process for more.

### The J2735 spec file

The J2735 ASN.1 is SAE-licensed, so it is not in this repo or in the image. Build the compiled
spec once from your own copy of the `.asn` files, keep it outside the repo, and set
`V2X_J2735_SPEC` to its path (default `/j2735/J2735_2024.pkl`):

```bash
python -m v2x_analytics.codec <folder with the .asn files> J2735_2024.pkl --edition 2024
```

- The folder holds the `.asn` files as SAE ships them; nothing in them needs editing.
- Checked with the 2024 and 2020 editions. `--edition` only labels the file: the spec holds the
  messages of the `.asn` files it was built from, so a 2020 spec refuses a message added later
  (an SDSM, for example).
- The file is one line of JSON (edition, build date, `asn1tools` version, hash of the sources;
  also in `J2735Codec().info`) followed by the spec as a Python pickle.
- It only loads under the `asn1tools` version that built it: rebuild it when `requirements.txt`
  changes that version.
- Loading a pickle runs code from the file. Only use a file you built yourself, mount it
  read-only, and set `V2X_J2735_SPEC_SHA256` to the `file_sha256` the build prints: the file is
  then refused, before any of the pickle is read, if it has changed.

## Metrics service (`v2x_metrics`)

Computes metrics from the raw messages and writes them to the `v2x_metrics` database, one table
per metric. It reads the raw messages in 5-minute windows, decodes them in
`V2X_METRICS_WORKERS` processes, drops repeats, gives each message a site and passes it to the
metric modules in `V2X_METRICS_MODULES` (`all`, the default, or a list of names).

- The first run computes the whole raw retention. After that a window is computed again only
  when it has new raw rows (live data, a late file, a backfill); table `metrics_progress` holds
  the row count each window had, so there are no state files. It also holds which modules (and
  module versions) computed the window, so enabling a metric computes the retention for it.
- Every metric row has the tags `source`, `msg_type`, `site` and, where the message has one,
  `sender_id`.
- Sites come from `sites.yaml` in `V2X_CONFIG_DIR` (see `config/sites.example.yaml`); a sender
  that isn't listed gets `unassigned:<sender id>`. The same folder holds the compiled J2735 spec.
  Fill in `sites.yaml` before the first run: windows that are already computed keep the old site
  names, and a late file can then count their messages under both names.
- Only the message types the enabled modules use are read and decoded, so `V2X_METRICS_MODULES`
  also sets how much work the service does.
- A window that is computed again overwrites its rows: a module takes each row's time from the
  messages, so the same messages always give the same rows.

| Module | Table | Result |
|---|---|---|
| `example` | `example` | messages per minute, per source, type and site; the template for new metrics |
| `message_rate` | `message_rate` | messages and bytes per second per sender; rates, silences, message size and throughput are computed from it in queries |
| `latency` | `latency` | per message: receive time minus the message's own timestamp, and its change from the sender's previous message (SDSM, SPaT, BSM, PSM) |

The receive time is stamped by the ODE host, so latency and clock drift are relative to that
host's clock: keep it synced (the ODE host on AWS is synced with the Amazon Time Sync Service).

**Adding a metric**: copy `v2x_analytics/metrics/modules/example/` to a new folder, as its
docstring describes. Nothing else changes: every folder in `modules/` is found by its `name`.

## Dashboards (`v2x_dashboards`)

Each metric's Grafana dashboard is a folder of SQL files next to its code, a query pack:

```
modules/message_rate/dashboard/dashboard.yaml                  title, and the table the filters list from
modules/message_rate/dashboard/10_rate/10_rate_over_time.sql   one section per folder, one panel per file
```

A panel file is its query, with an optional first line of settings
(`-- title: ... | type: table | unit: s | w: 24 | h: 8`). `type` is `timeseries` (default),
`stats`, `barchart`, `stackedbars` or `table`; `v2x_analytics/dashboards/panels.py` says what each
expects from its query. `$filters` in the query stands for the dashboard's time range and its
Source, Site and Message type filters (`$site_filters` leaves the message type out), which every
dashboard gets, with the datasource, default range and layout, from
`v2x_analytics/dashboards/builder.py`. The filters select one value each: one stream at a time.
A pack can let some filters take several values and All with `multi: [site, msg_type]` in its
`dashboard.yaml` (Message delivery: sites and message types, one line per message type; Latency:
message types, aggregated for the site), and add filters of its own on tag columns of its table
with `filters: {column: Label}`. Panels that share steps of a query keep them in one file whose
name starts with `_` (not a panel) and take it in with `$include(_file.sql)`.

`v2x_dashboards` runs once at each start of the stack. It builds the dashboards and publishes
them through Grafana's API, with the InfluxDB datasource, into the folder "V2X Analytics" of the
default organisation; Grafana's image and service are not changed. It publishes over changes made
in Grafana, so save a changed dashboard as a copy.

Long time ranges: InfluxDB 3 Core reads at most 432 data files in one query, which is about
three days of a table, and less right after a first load of several days. Over that, the
dashboard's filters come back empty and its panels show a query error. Choose a shorter range,
or raise the limit with `INFLUXDB3_QUERY_FILE_LIMIT` on the `influxdb3-core` service (InfluxDB's
documentation notes that a higher limit needs more memory).

## Run

```bash
# in telematic_system/, with the settings in .env (see sample.env, "V2X Analytics")
docker compose --profile v2x_analytics up -d influxdb3-core v2x_ingest v2x_metrics grafana v2x_dashboards
docker logs -f v2x_ingest
```

The dashboards need Grafana running: `v2x_dashboards` waits up to 5 minutes for it, then publishes
and exits. `grafana` is the tool's existing service, which starts its MySQL database with it;
leave it out of the command if it is already up.

## Tests

```bash
cd telematic_system/telematic_v2x_analytics
pip install -r requirements.txt pytest
pip install datafusion pyarrow numpy   # for the clock drift test, which is skipped without them
python -m pytest
python test/profile_ingest.py   # msg/s, download concurrency and hot spots on synthetic data
python test/profile_codec.py <ODE sink .json.gz files>   # decode msg/s per message type; needs V2X_J2735_SPEC
python test/profile_metrics.py <ODE sink .json.gz files> # metrics service: time per window, decode workers
python test/profile_dashboards.py                        # seconds per dashboard query on the real metrics database
```

The codec tests use a stand-in ASN.1 module (`test/data/codec/fake_j2735.asn`); two more run on
the real spec when `V2X_J2735_SPEC` is set.
