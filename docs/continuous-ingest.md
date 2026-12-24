# Continuous local warehouse ingestion

`ocpp-reports ingest --source page.json --database reports.sqlite` remains a finite, offline import.

On a host with the **ocpp-csms Python package installed in the same Python environment**, run:

```sh
ocpp-reports ingest --follow --data-dir /path/to/csms/schemas/8 --database /var/lib/ocpp-reports/reports.sqlite --interval 5
```

The data directory is the CSMS evidence directory expected by `ocpp_csms.export_contract.export_contract`. The consumer calls the producer's public export contract, never queries or modifies the CSMS database itself. It catches up by source cursor before polling, and persists a Reports-owned `connector_state` projection for warehouse-only readers. `observed_at` is the producer snapshot timestamp; `synced_at` is local receipt time. Power and energy fields are **latest known samples**, not live guaranteed measurements or session totals.

This command runs in the foreground; supervise it with systemd (`Restart=always`) if desired. Managed installation supervises ingestion and dashboard according to role. The process exits visibly on malformed export, cursor mismatch or unavailable producer; restart resumes from the committed cursor. For local ingestion, the CSMS Python package must be importable from the Reports environment. Packaging and cross-venv deployment compatibility require validation on the customer vendor host before enabling this in production.

`ocpp_reports.follow.current_connectors(database)` exposes a read-only warehouse query. Consumers must interpret stale `observed_at` separately from last-known connector status. Connector status updates without event cursor progress are supported via producer snapshots. See [replication and freshness](replication-freshness.md) for remote forwarding and collection.

## Idle polls and freshness

Continuous follow retains the 5-second default observation cadence. After the
warehouse, source binding and connector replication triggers are initialized,
an empty current-cursor page with an unchanged connector projection and ratings
is checked entirely using a read-only SQLite connection. It does not update
the source's ingestion time, connector export/sync timestamps, or enqueue a
replication sequence. The already-bound forwarder likewise reads only and
does not contact the collector if its queue is empty.

New immutable events, configuration evidence, meter samples, transaction
observations, rating changes and actual connector or connection changes still
take the atomic ingestion path. The charger activity clock comes from the
producer's last received inbound charger evidence (`charger.last_seen`),
not the export timestamp. This is projected and replicated as
`last_activity_at`. The dashboard still uses the independent 180-second
source and charger activity windows and a 5-second browser refresh; status
notification and meter observation clocks remain independent. A quiet source
with no charger or new evidence can have an old durable receipt even if its
ingest process is healthy; check process/transport readiness separately.
No new receipt is fabricated solely to keep an indicator green.
