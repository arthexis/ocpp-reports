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
