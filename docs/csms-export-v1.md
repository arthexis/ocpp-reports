# CSMS export v1 consumer contract

Source of truth: `ocpp_csms.export_contract` on CSMS `main` (the producer is already merged). This document describes the intended **command output**, not a direct database interface. Local ingestion uses the supported read-only producer integration; offline consumers use exported JSON.

## Envelope and page
`schema: "ocpp-csms/export/v1"`, `data.source_id` (persistent string), `data.cursor: {after,next,more}`, `data.events`, `data.energy`, `data.transactions`, `data.status`, and `data.exported_at` (UTC producer observation time). Other envelope keys are preserved by the producer and should be accepted by the consumer.

`after` is exclusive; event IDs ascend, need not be consecutive, and `next` is the last event ID or `after` on an empty page. `more` indicates another event was visible. Consumer cursors are per source; advance only after durable successful ingestion. Event identity: `(source_id,id)`. Transaction identity: `(source_id,charger_id,transactions[].id)`. Snapshot updates replace prior versions rather than adding their energy. Energy sample identity includes `(source_id,source_event_id,sample_index)` for the current producer shape.

## Units, time, quality
`energy_wh` is Wh, `power_w` is W. Display conversion to kWh/kW belongs to Reports. Unknown is null, not zero. `exported_at`, charger `*_event_at`, CSMS `*_received_at`, and Reports import/generation timestamps have distinct meanings. Additive evidence metadata normalizes timezone-aware event timestamps to UTC and maps invalid, missing or naive timestamps to null. Transaction summary timestamps are normalized to UTC or null by the producer (merged CSMS #268).

Transaction snapshot additive fields: `start_event_at`, `start_received_at`, `stop_event_at`, `stop_received_at`, `meter_sample_times` (payload/sample indexes and event/receive times), and `quality` booleans `active`, `incomplete`, `missing_meter`. Do not assume `recovered`, `inferred` or `corrected` are present in the current producer. Existing snapshot fields remain backward-compatible.

## Compatibility and known gaps
Accept additive unknown keys, reject unsupported major schema versions, malformed cursor shapes, impossible cursor regressions and invalid field types before committing any state. Replays must be idempotent. The producer has no separate transaction-change cursor; Reports replication has its own journal and acknowledgment.

Event-page transaction snapshots and status use a single SQLite read snapshot. The current CSMS design (issue #244, superseding earlier recovery proposals) treats SQLite OCPP evidence as authoritative and preserves incomplete transactions without synthesizing StopTransaction or recovery transitions. A late real StopTransaction is a new event and its transaction snapshot is exported on the event cursor. Query-time inferred boundaries are not source events; they must not be exported or treated as proof of completion. No separate transaction-change cursor is planned. Backup rollback with unchanged source ID and cursor reuse is not yet detectable; do not claim reset safety without an explicit producer protocol.

## Contract fixtures
Fixtures under `tests/fixtures/csms_export_v1/` are **sanitized contract illustrations**, not captured field output or proof of deployment. Replace/verify against the merged producer's actual JSON before declaring the contract frozen. Keep stable deterministic values and avoid real RFIDs or customer identifiers. Validate one active page, a later stop page, and an empty page with no cursor progress.

## Current transaction projection

`ocpp_reports.transaction_projection.current_transactions(reports_db, source_id=None)` reads only Reports-owned SQLite and returns one latest observed transaction snapshot per `(source_id, charger_id, transaction_id)`, with source and observation provenance. Higher export page cursor wins; within the same cursor, the latest distinct stored observation wins. Replaying an older page cannot overwrite a later cursor's snapshot. All original observations remain stored for audit; energy from different revisions is never summed. The projection does not declare a transaction physically complete or make a report period final. This read-only projection supports warehouse-backed generation.

Current v1 cannot reliably detect same-source backup rollback with reused event IDs. That limitation must be handled by an explicit producer reset protocol in a separate change, not inferred from an empty page.

## Offline report generation

After importing export pages into a Reports-owned SQLite database, use:

```sh
ocpp-reports generate --source reports.sqlite3 --source-id fixture-source-a \
  --since 2026-01-01T00:00:00Z --until 2026-01-02T00:00:00Z \
  --timezone UTC --format csv --output report.csv
```

`--source-id` is optional only when the database contains exactly one source with observations. The command reads Reports SQLite without modifying it; the existing JSON-page `--source` path is unchanged. The generated revision is a digest of selected current observations and their stable evidence fingerprints, excluding volatile import timestamps. A late StopTransaction produces a new revision; missing Wh remains null, never zero. Non-completed/active transactions remain partial. This is not yet a guarantee of source completeness or a multi-source warehouse report.

## Generate from Reports-owned SQLite

`ocpp-reports generate --source reports.sqlite3 --source-id SOURCE --since 2026-01-01T00:00:00Z --until 2026-01-02T00:00:00Z --output report.json` reads the current transaction projection, not the producer's database. `--format csv` uses the shared CSV renderer. JSON export-page generation remains supported. Source selection is required if the database has multiple sources; empty-source selection must be explicit. The report counts each latest transaction once, keeps unknown energy null, and uses a deterministic revision based on selected evidence. Reporting periods are half-open. This projection does not imply that an incomplete transaction has ended.

## Event shape and mapping

| CSMS export/v1 | Reports summary/v1 | Policy |
| --- | --- | --- |
| data.source_id | source_id | preserve unchanged |
| transactions[].id + charger_id | transactions[].id + charger_id | composite transaction identity |
| connector_id, rfid, state, active | same | nullable where producer permits; redact RFID for external outputs |
| started_at, stopped_at | same | offset-aware timestamps; producer uses receipt time for export transaction snapshots |
| energy_wh | energy_wh | Wh, not kWh; preserve null; reject negative deltas or classify missing, never clamp to zero |
| energy[].power_w | no direct transaction field | instantaneous W sample; do not confuse with Wh |
| energy[].energy_wh | no direct transaction field | meter register Wh sample, **not** a per-session energy delta |
| events[].at | source event time | received timestamp in producer event rows |
| cursor.after/next/more | ingestion provenance | cursor page evidence, not report period revision |
| data.status | no summary field | current appliance status, not historical period health |

CSMS `report/v1` is a separate operational report with different selection and energy units; it is **not** the B2 export input. Reporting intervals are half-open `[since, until)`, in UTC after IANA-local calendar boundary resolution.



`event_record` emits `id`, `at`, `charger_id`, `kind`, `action`, and optional `connector_id`, `transaction_id`, `rfid` or action-specific status fields. It does **not** emit raw `payload`, `direction`, or `occurred_at` under those names. The sanitized fixture mirrors this normalized event shape.

## Cursor ingestion invariants

Reports imports CSMS `ocpp-csms/export/v1` pages using one event cursor per `source_id`. Each page is validated, and its events, energy samples, transaction observations, current projection and cursor are committed together. Replays must not advance or rewind a cursor; transaction energy snapshots replace earlier snapshots rather than being summed.

## Acceptance cases

1. **Pagination and sparse IDs:** `more=true` permits a subsequent page; event IDs may have gaps, and an empty terminal page leaves the cursor unchanged.
2. **Late or out-of-order event time:** event arrival/cursor position determines observation precedence, not the charger event timestamp. A genuine late stop can update the current transaction projection.
3. **Same-source rollback:** an event ID reused with different payload is rejected. **A reset or restored producer with identical/absent historical IDs cannot always be detected**; the v1 protocol does not carry a source generation identifier or guarantee reset detection. Do not claim lossless recovery. Operator intervention/new source identity or a future contract revision is needed.
4. **Read-only reports:** generating a report from Reports SQLite must not mutate evidence, projections, or cursor. `run` must not perform implicit ingestion.
5. **Restart/retry:** successive ingestion calls use fresh database connections; previously committed pages can be replayed without duplicating evidence or energy.
6. **Transaction identity:** current projections are keyed by `(source_id, charger_id, transaction_id)`, so equal transaction IDs at different charge points do not collide.
