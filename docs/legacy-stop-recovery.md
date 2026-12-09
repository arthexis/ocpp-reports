# Historical StopTransaction recovery (#343)

Use only reviewed retained Arthexis archive PKs. The utility reads the primary charger log and matching connector logs, correlates accepted StartTransaction call/results, validates exact StopTransaction timestamp/register/RFID, and requires Transaction.End register and SoC evidence from the same original ID and connector. Duplicate calls must agree. A missing CALLRESULT is explicitly recorded; it is not invented. Device event time and original log receipt wall time are separate. Logs are identified by SHA-256 and line references, with no raw RFID or OCPP message ID in the receipt.

The orphan audit is read-only: repeated accepted start identities cannot inherit another ID's consumption. No deletion, aliasing or reimport. Explicitly review the archive/log scope and candidate IDs. Preview:
```sh
python3 scripts/recover_legacy_arthexis_stops.py --legacy-db ARCHIVE --warehouse WAREHOUSE --logs LOG_DIRECTORY --source-id SOURCE --cp CHARGER --recover PK1 PK2 --orphans PK3
```
Apply only with separate authorization, a fresh matching preview token and a new backup path inside a private directory (mode 0700): add `--apply --expect-preview TOKEN --backup BACKUP`. The original archive, logs, original observations, source cursors and unselected identities remain unchanged. The existing SQLite update trigger emits normal replication receipts. Verify source and Collector projections and both CSV profiles before closing the incident. No deployed software change is necessary to run this standalone maintenance script.
The earlier historical metadata refresh is not a reimport tool and deliberately refuses changed original boundary fields; do not rerun it over recovered stop projections. The new utility supports idempotent re-preview of the exact recovered projections.
