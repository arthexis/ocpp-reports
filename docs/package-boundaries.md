# Package boundaries

Internal implementation packages are now `contracts`, `warehouse`, `replication`, and `reports`. Previous flat import paths are compatibility modules and must remain until a separate public-interface deprecation audit.

| Boundary | Canonical modules | Legacy aliases |
| --- | --- | --- |
| Producer contract | `contracts.csms_export`, `contracts.export` | `csms_export`, `export` |
| Warehouse | `warehouse.ingestion`, `warehouse.transactions`, `warehouse.queries` | `ingest`, `transaction_projection`, `warehouse_queries` |
| Replication | `replication.collector`, `replication.forwarder` | `collector`, `forwarder` |
| Reporting | `reports.builder`, `reports.rendering`, `reports.csv_profiles` | `reporting`, `rendering`, `csv_profiles` |

The CLI, systemd entrypoints, CSMS read-only export contract, SQLite warehouse and replication schemas, and four immutable installation roles are unchanged.

The legacy interfaces, distinct vendor CSV formatting behaviors and explicit migration controls remain supported compatibility surfaces.

CI acceptance requires Python 3.11/3.13, role matrix (terminal/satellite/watchtower/control) and existing fixture-based report equivalence tests. New package-identity checks ensure old imports delegate to canonical implementations.

## Canonical ownership

- `contracts.csms_export.validate_export` validates all producer pages, including those subsequently converted to Pydantic `ExportPage` models. Both file and warehouse ingestion use this entry point.
- `warehouse.schema` creates the local evidence schema and `warehouse.collector_schema` creates remote collector tables. No collector DDL is embedded in the request handler; existing on-disk structures remain unchanged.
- Internal implementations use canonical imports for export contracts, warehouse transaction queries and report rendering; legacy flat entry points remain for external callers.
- `reports.builder.build_report_from_database` validates via `validation.validate_summary` rather than invoking the CSV renderer as a side effect.
- `test_canonical_architecture.py` checks package boundaries and schema idempotency alongside prior legacy import-identity regression tests.

Preserve these interfaces and recovery contracts.

## Compatibility and recovery safeguards

| Candidate | Decision | Evidence / reason |
| --- | --- | --- |
| vendor CSV `profiles.render_vendor_csv` vs `reports.csv_profiles.render_vendor` | Consolidate formatting primitives, retain both interfaces | Both are reachable from `reports.builder.render`; ISO vs local-space timestamps and different SOC keys represent distinct supported output contracts. Golden tests enforce exact output. |
| Flat module wrappers from Increment 3 | Retain | Existing public imports and script/tests reference them. Do not remove until cross-repository caller audit. |
| Historical `generate` vs `run` CLI | Retain | Distinct historical-file and warehouse workflows. Deleting one changes documented usage. |
| Historical SQLite schemas and source conversion tool | Retain | Required for audit/rollback ; no deletion or automatic cutover. |
| Warehouse/collector replication schema and triggers | Retain | Durable event, transaction and cursor contracts; not tombstones. |
| Role-specific Ansible/systemd configuration | Retain | Four deployment roles remain supported and should not be changed during code cleanup. |
| Duplicated vendor CSV header, writer setup, timezone conversion | Consolidated | Moved into `reports.vendor_common`; no public output or CLI change. |
