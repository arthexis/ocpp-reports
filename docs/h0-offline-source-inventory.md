# Offline historical evidence inventory

Only the supported legacy SQLite importer is an approved conversion workflow; other historical formats require independent review. Do not start historical applications.

## Safe offline acquisition checklist

For each historical source, obtain an authorized **copy** of a backup or export. Record the source appliance/deployment identity, approximate period, artifact name, checksum, size, acquisition timestamp, and backup format. Avoid RFID, account/customer data, credentials, access tokens and raw sensitive payloads in shared fixtures.

For SQLite copies, inspect using a standalone SQLite reader with `mode=ro` and `PRAGMA query_only=ON`. Record `PRAGMA user_version`, `sqlite_master` table/view names, `PRAGMA table_info` for candidate transaction/event/meter tables, `django_migrations` if present, table counts and min/max timestamps where columns exist. Do **not** invoke application migrations, create schema objects, run `VACUUM`, or open the original database for writes. For active WAL-mode sources, acquire a consistent snapshot first.

For PostgreSQL backups, identify whether the artifact is plain SQL, custom-format `pg_dump`, directory or tar archive; record dump metadata without starting Arthexis. A verified isolated restore may be required for row-level extraction later; never restore into or connect to production as a default. Preserve the backup unmodified.

For JSON exports, validate root structure and inspect a sanitized sample with native IDs, time fields, units and nullable energy. Do not invent stable transaction keys for files that omit them.

See [legacy import](legacy-arthexis-one-shot.md).
