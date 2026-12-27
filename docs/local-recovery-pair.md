# Local satellite recovery contract

The owner API in replication.recovery snapshots the explicitly selected
forwarder state first, then the local warehouse. Acknowledgements may lag
during capture. The recovered acknowledgement must refer to committed change
history for that same evidence identity. The warehouse ingest cursor is checked
against the ingested events, never against the replication sequence.

The caller reviews the node binding, keeps migrations, resets and replacement
out of the operation and supplies private directories and a monotonic deadline.
The API never initializes a missing database, changes cursor values, queries a
remote collector or starts a service. A missing acknowledgement table requires explicit
before_first_ack=True. An existing table without its row is ambiguous and
rejected. Dormant WALs missing auxiliary files require a separate owner
path. Ordinary SQLite readers can participate in shared-memory locking. The returned hashes are required for isolated replay.
Discard any unpublished partial staging through the caller's own cleanup.

This is a local pair. A restore is not permission to release a forwarder.
Compare the recovered CSMS evidence lineage and head with local ingestion and
confirm the downstream acknowledgement before live activation. A different
identity, rollback or missing history requires the collector maintenance path.
