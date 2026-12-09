# Guarded historical summary metadata refresh

This separate maintenance operation reads an original Arthexis archive and matches existing imported summary projections by exact archive tag, source, charger, connector, retained primary key, original OCPP identity, dates and meters. No transaction is inserted or deleted. Rejected starts remain excluded from bulk CSV. For incomplete sessions, archived final SoC is deliberately withheld because no actual stop boundary is proven. Original archive observations and CSMS data remain unchanged. Recycled OCPP IDs in previously deduplicated rows do not override the retained primary key; conflicting metadata on duplicate signatures aborts.

Run as an authorized administrator with existing access to both databases. Preview using:

```sh
python3 scripts/refresh_legacy_arthexis_metadata.py --legacy-db /private/archive.sqlite --warehouse /var/lib/ocpp-reports/warehouse.sqlite --source-id EXACT_SOURCE --cp EXACT_CHARGER --archive-tag primary
```

Use `--archive-tag failover-2025` for the independently verified older archive. Review counts and privacy/scope before separately approving `--apply --expect-preview TOKEN --backup /private/new-backup.sqlite`. The token is sensitive operational evidence; do not publish it. A stale preview or conflicting source/metadata aborts. Apply uses the existing update changefeed, retains source and forwarding cursors, and preserves original observations. Re-running the original importer is not an enrichment mechanism. Verify exact replication and CSV acceptance. No new service, schema or credential is introduced.
