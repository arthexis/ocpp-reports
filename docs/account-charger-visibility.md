# Account-level charger visibility

An unrestricted tenant administrator can set charger visibility when creating or
editing a dashboard account. Choose all authorized chargers or an explicit
selection. Each entry shows its location (when assigned) and the stable
source/charger pair. A charger name alone is not an identity.

The existing dashboard source allowlist remains an outer boundary. Account
selection can only narrow that boundary. Existing accounts retain their
previous access after the additive, idempotent authentication-store migration.

A null scope means all chargers allowed by the dashboard; an explicit empty
selection means no chargers. Account changes are transactional and revoke
existing login sessions. The selection applies on the server before transaction
pagination and aggregation, including RFID history, connector projections and
API results. Charger-specific pages and downloads require an authorized pair.

A scoped administrator retains charger-level read permissions for permitted
chargers, but cannot manage other users, edit shared site metadata, inspect
global event groups or inspect source-wide diagnostics. At least one
unrestricted administrator is needed to manage accounts. The existing web
self-edit restrictions remain in force.

## Local CLI

Inspect a scope (JSON output, null means unrestricted):

```sh
ocpp-reports accounts charger-scope --tenant administration --username operator-a
```

Replace it with an explicit selection from a JSON file containing an array of
[source ID, charger ID] pairs. Supply the collector warehouse to validate
identities. An empty array denies all charger data.

```sh
ocpp-reports accounts charger-scope --tenant administration --username operator-a \
  --warehouse /var/lib/ocpp-reports/warehouse.sqlite --selection selection.json
```

Restore unrestricted access with --all. The CLI is a privileged local path;
the dashboard source allowlist still applies on every request. Changes revoke
sessions and record an audit action. Restricting the last unrestricted active
administrator is refused.

Upgrade every integrated dashboard sharing the authentication database before
assigning restricted scopes. Older binaries do not enforce the new column;
before rollback, fence those older readers or disable affected accounts.
