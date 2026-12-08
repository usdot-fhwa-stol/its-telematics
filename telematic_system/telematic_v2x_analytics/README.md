# V2X Analytics

Ingests V2X messages (SPaT, MAP, SDSM, ...) into InfluxDB 3 for analysis. Optional: runs under the
`v2x_analytics` compose profile and uses the InfluxDB 3 instance of the `rsu_integration` profile.

## Ingest service (`v2x_ingest`)

At startup it creates the raw database (or updates its retention), then polls each source every
`V2X_INGEST_POLL_INTERVAL` seconds. Each message type runs in its own thread; downloads are capped
at `V2X_INGEST_WORKERS` in total. An InfluxDB auth error stops the service (exit 1);
`docker stop` ends it between file batches.

**ODE S3 source.** Reads the ODE Kafka S3 sink archive
(`s3://<bucket>/<archive>/compact/topic.<Topic>/year=/month=/day=/hour=/`) for the message types in
`V2X_INGEST_MSG_TYPES`, and writes one row per message, undecoded, to table `v2x_message`:

| | |
|---|---|
| tags | `source` (`ode`), `msg_type`, `archive`, `topic`, `partition` |
| fields | `payload` (MessageFrame hex), `origin_ip`, `offset`, `ingested_ms` |
| time | `odeReceivedAt` (ns), with `offset % 1e6` in the sub-ms digits so rows don't overwrite |

- On a fresh start it reads back `V2X_RAW_RETENTION` (older data would be deleted on arrival).
- The names of files read are saved in the `v2x_ingest_state` volume, so a restart only reads new
  files; the last 2 hours are re-listed for files the sink writes late. Delete the volume to read
  the retention window again; rewritten rows are identical.
- `ingested_ms` is when the row was written, for finding late or backfilled rows.
- AWS credentials follow the standard AWS SDK order: `V2X_AWS_ACCESS_KEY_ID` /
  `V2X_AWS_SECRET_ACCESS_KEY` if set, then the profile in `V2X_AWS_CONFIG_DIR`, then the EC2
  instance role.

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
