# Reports recovery evidence

Build group-reports-replay.py with the offline Box P2.3 release tool.
Record each durable starting cursor before replay. Replay through the
normal ingestion API in a disposable warehouse, close writers, then run
verify_warehouse with the restored database, independently authenticated
CSMS export witnesses and the starting cursor map keyed by hashed source ID.
Use a complete isolated SQLite generation with all committed WAL data.

The verifier checks source coverage, starting boundaries, final positions,
event counts and the ocpp-events-v1 stream digest against CSMS. It reads
canonical immutable event payloads in ID order, allowing sparse IDs.
Supply its output together with independently measured warehouse and auth
digests to the existing Box validator. A mismatch defers publication.
The helper does not perform replay or verify every derived report table.
It never advances a cursor or starts a service.
