# Private IOCharger evidence (review only)

Use a disposable, isolated collector copy and synthetic records. Do not connect
the adapter to an untrusted client. The stdio process authenticates as one
operator at launch via its environment. Every client with its stdin inherits
that scope. There is no public upload endpoint. Do not grant execute to a
shared client. Keep the database, staging area and backups outside web roots.

An authenticated operator stages a single acquisition using OS access. Use a
dedicated owner-only directory (0700), regular files (0600), and a random
secret of at least 32 bytes injected as REPORTS_HISTORY_TOKEN. Provision
token.sha256 with its lowercase SHA-256 hex digest, without hashing a newline.
Stage the exact archive as DIGEST.tar and an independently verified acquisition
receipt as DIGEST.json. DIGEST is the SHA-256 of the original compressed or
uncompressed bytes. The operator must verify exclusive charger origin, units,
clock and sentinel from independent evidence before attesting. A digest alone
cannot prove charger origin. Never infer the target from member names.

Synthetic receipt example, replacing DIGEST with the computed value

    {"source_id":"src","charge_point_id":"cp","sha256":"DIGEST",
     "acquisition_id":"synthetic","time":"unix-seconds-UTC","meter":"Wh","soc_unknown":255}

The initial strict profile accepts regular non-executable .syn and .dat members
in simple TAR or gzip, up to 2048 members, 256 KiB each, 32 MiB before and
after decompression. PAX, sparse files, directories and links are refused.
JSON field names are shown in tests/test_history_archive.py. This dialect is
synthetic and still requires independent device-format verification. No sync
meaning is inferred. Unknown SoC is -1 or 255 as attested. Member names are
hashed. RFID, VIN, reason text and raw samples are never copied.

    ocpp-reports history --database COPY --stage PRIVATE --source-id src --charge-point-id cp --sha256 DIGEST

Preview is the default dry run. Use --action validate for the same validation
and disposition report. Invalid records block the entire write. For synthetic
acceptance append --action import --preview HASH using the returned preview
value. Repeat the exact request to recover its receipt. Use --action rollback
with the original hash to remove only that batch. Preserve the private backup
and receipt. A later batch matched to an earlier one stays evidence-only after
rollback and must be reviewed independently.

    ocpp-reports history-mcp --database COPY --stage PRIVATE

history_preview and history_validate take source_id, charge_point_id and
sha256. An isolated trusted process with --enable-execute also exposes
history_import and history_rollback requiring preview. No tool accepts paths.

The io- namespace identifies physical intervals with source, charger, connector
and both meter readings. Reused positive numbers are flagged but never form
keys. Missing positive IDs and zero energy are held. Only new positive sessions
appear in paginated dashboard transactions and both bulk charger CSV profiles.
Overlapping authoritative evidence suppresses the historical projection on
read. Numeric transaction details, summary/v1 and live totals remain unchanged.
Review query cost on a representative synthetic collector before deployment.

## Private interface export and controlled recovery

For a JSON download preserve the original bytes in DIGEST.interface.json.
Add "format" set to "interface-json" and "sources" set to the ordered
list of source IDs to DIGEST.json. The first must equal source_id. The
entire list must match the exact charger handover in COPY.lineage.json.
Never create a handover from the archive itself. For a standalone pair use
only the canonical source. The envelope requires integer code 0 or 200,
string message, and a data array. Use startSoC and stopSoC. Both TimeStr
values must include an ISO offset and agree with epoch seconds within one
second. No date repair. Matching uses both endpoint tolerances of one second
and exact Wh registers on the same connector. The digest covers all fields
even though sensitive fields are discarded. Zero energy remains evidence only.

1. Have an authorized custodian transfer directly between private environments
   over an existing authenticated channel. Exchange only the opaque acquisition
   receipt, byte count and SHA-256 separately. Verify both ends before staging.
   Do not print or forward customer content, passwords or tokens.
2. On an isolated SQLite backup plus its verified lineage sidecar, run validate
   and preview. Compare counts, new_energy_wh and digest to the acquisition
   reconciliation. Stop on unexpected results, ambiguity or missing lineage.
3. Require review of the exact green commit, explicit release coordination and
   a restore-tested backup before any live action. Freeze lineage changes.
   Re-preview against the intended database. Abort if the plan changes.
4. Apply once using the reviewed preview token. Verify both scoped charger CSV
   profiles, zero-energy exclusion, totals, unchanged producer rows and cursors.
   On mismatch use rollback with the original token before reverting the app.
   Recheck CSV and authoritative rows. Keep the receipt and backup private.
   Never restore over newer replicated evidence without separate reconciliation.

## Minimized interface handoff

Run history_sanitize.stage_copy on the acquisition host under the owner
account with the protected source path, a fresh 0700 directory, independently
verified original SHA-256, canonical source and charger. It exclusively creates
a 0600 DIGEST.sanitized.json. Each raw_sha256 covers the original UTF-8 object
bytes, including internal whitespace. The output contains integer scalar
fields, normalized offset timestamps and sample counts only. Do not transfer
the original, any filenames from the device or secrets.

Use an authenticated private file channel limited to that single derivative
and a dedicated staging directory. Stop if unavailable. Compare the returned
receipt against an independent acquisition record and the destination digest.
Use the receipt fields format (interface-json-sanitized), transformation
(io-scalar-v1), original_sha256, sha256 (derivative), count plus the usual
acquisition_id, source_id, charge_point_id, sources, time, meter and soc_unknown
fields in the private manifest. Only the authorized custodian may set attested
to true after verifying both digests and the transformation. This is a trusted
operator attestation, not a signature. The CLI takes the derivative digest.

Plan for at least one full database copy per attempt plus WAL growth and
safety margin. Benchmark on an isolated full-size replica before release.
Check journal mode, disk space, backup duration, WAL growth, restore integrity,
writer latency and a concurrent commit during copying. The online backup and
quick_check run outside BEGIN IMMEDIATE. A changed handover, scoped transaction evidence or batch receipt aborts
the write. Unrelated producer commits can proceed. Roll back by batch only. Preserve failed
attempt backups privately and review before retrying. If writers are continuous,
schedule a coordinated quiet window. Do not stop replication automatically.
Lock acquisition waits up to 500 ms. A two-second cooperative SQL and row
budget applies to insertion, excluding kernel I/O stalls and final fsync.

The importer's own backup fixes a read snapshot only when WAL is already
active. It releases the reader before checking the copy and revalidating
the relevant evidence. The private receipt includes page count and peak WAL
bytes. The copy stops on a 512 MiB WAL ceiling, insufficient free space,
page regression or the existing five-minute limit. Offline rollback-journal
databases retain unpinned copying. No journal mode is changed. A continuously
written rollback-journal database requires a separate recovery plan.
