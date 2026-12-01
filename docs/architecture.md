# Reporting architecture

CSMS owns OCPP communication and source evidence. Reports owns its warehouse, ingestion and replication cursors, projections, presentation and optional outbox. Reports never writes CSMS evidence or sends charger commands. Local ingestion uses the supported read-only export producer; offline ingestion consumes versioned JSON pages.

Keep source, charger, connector and transaction identities distinct. Reporting periods are timezone-aware and half-open. Event, receipt, import and generation times differ. Unknown measurements remain null; nominal ratings and session endpoints are not substitute measurements. Report revisions derive from evidence and configuration; delivery also distinguishes recipient and channel.

Managed installation supports supervised ingest, forwarding, collector and dashboard processes according to role. Dashboard and native API enforce source and tenant authorization. External systemd timers support scheduled reports.

See [export contract](csms-export-v1.md), [installation](installation.md), [replication](replication-freshness.md), [recovery](collector-maintenance.md) and [package boundaries](package-boundaries.md).
