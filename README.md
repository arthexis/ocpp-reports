# OCPP Reports

Independent, offline-first reporting for OCPP CSMS. Reports owns its warehouse and presentation; CSMS owns charge-point communication and evidence. Reports does not issue charger commands.

## Operator guides

- [Installation and role configuration](docs/installation.md) — runtime, roles, TLS and service setup.
- [Deployment profiles](docs/m4-deployment.md) — terminal, satellite, control and watchtower configuration.
- [Generate and deliver reports](docs/operator-reporting.md) — CLI, CSV, timezones and explicit delivery.
- [Dashboard](docs/dashboard.md) — charger, connector, session, RFID, energy and event views.
- [Dashboard access and accounts](docs/operator-accounts.md) and [authentication](docs/dashboard-authentication.md) — source scope, roles and recovery.
- [Replication and freshness](docs/replication-freshness.md), [collector readiness](docs/collector-readiness.md) and [continuous ingest](docs/continuous-ingest.md).
- [Collector maintenance and recovery](docs/collector-maintenance.md) — coordinated hold, backup, reset and release.
- [Central diagnostics](docs/central-diagnostics.md), [historical dates](docs/historical-transaction-dates.md), [SoC refresh](docs/soc-metadata-refresh.md) and [legacy import](docs/legacy-arthexis-one-shot.md) — bounded maintenance, not routine actions.

## Maintainer references

- [Architecture](docs/architecture.md) and [CSMS export contract](docs/csms-export-v1.md).
- [Development and validation](docs/development.md), [deployment validation](docs/deployment-validation-contract.md) and [package boundaries](docs/package-boundaries.md).
