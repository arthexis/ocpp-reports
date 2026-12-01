# Dashboard access and account management

## Native dashboard API v1 (Android / webOS)

Use an explicitly provisioned dashboard instance with `auth_mode: integrated`,
`auth_tenant`, a private initialized `auth_database`, and a restrictive
`source_ids` allowlist. The existing per-instance Nginx template preserves
HTTPS and forwards requests to the loopback application; only integrated mode
disables the *redundant* Nginx Basic challenge, because the application enforces
its own session, tenant and role authorization. Instances with `auth_mode: basic`
retain their Nginx Basic challenge and are not native-bearer endpoints.
Never remove Basic Auth from the legacy dashboard site to enable API access.

The native client must use verified HTTPS. It can authenticate with the existing
`POST /login` form (including same-origin `Origin` header), retain the secure
session cookie temporarily, and exchange it using
`POST /api/v1/session/rotate` with that cookie and the same `Origin`.
The exchange returns `access_token`, `token_type: bearer`, and `expires_in`;
the original session token is invalidated. Use
`Authorization: Bearer <access_token>` for subsequent `GET /api/v1/*` calls.
The bearer can also be rotated over HTTPS; rotation never extends the original
12-hour session lifetime. On expiry, authenticate again. Do not store passwords
or bearer tokens in logs, URLs, or plain-text configuration. The exchange is
not a refresh-token grant. Browser dashboard login remains unchanged.

API transaction pages use the existing SQLite warehouse projection with
`page` (1-based, 20 records per page) and `view=all|success|failed`.
The configured instance source allowlist is applied in SQL before pagination
or counts. OpenAPI is exposed at `/api/v1/openapi.json` subject to the
same dashboard authorization when integrated login is enabled.

## Dashboard account management

Use `ocpp-reports accounts` to manage integrated dashboard accounts. Authentication
databases are resolved in this order: an explicit `--database`, the
`OCPP_REPORTS_AUTH_DATABASE` environment variable, then the unique database
referenced by integrated dashboard instances in
`/etc/ocpp-reports/dashboards.json`. Without an inventory, an existing
`/var/lib/ocpp-reports/dashboard-auth.sqlite` may be used. If there is
more than one configured database, specify `--database`; the command never
guesses which database to use.

```sh
sudo ocpp-reports accounts tenants
sudo ocpp-reports accounts list
sudo ocpp-reports accounts create --username admin --tenant administration --role admin
sudo ocpp-reports accounts update --username admin --reset-password
```

The `tenants` command lists tenant IDs declared for the selected authentication
database and those attached to provisioned accounts, including tenants with
no users yet. Roles remain scoped to one tenant per user; a dashboard
instance still authenticates only against its configured `auth_tenant`.
Password entry is interactive; never pass passwords on command lines.

### Account management from the dashboard

On an integrated-login dashboard, accounts with the `admin` role can open
**Usuarios con acceso → Administrar**. Select a user from the list to edit that account.
The page supports creating accounts with `admin` or `operator` roles, changing
a user's role or enabled state, setting a new password, and permanently deleting
an account after explicit confirmation. Username identifiers remain immutable.
A password must have 12–1024 characters and is entered and confirmed in the
browser; password hashes and session tokens are never displayed.

All web mutations are limited to the administrator's **current login tenant**
(even on the central `administration` dashboard, where the read-only directory
can display other tenants). Changes revoke the affected user's sessions
immediately; operations are audited without password contents. Operators, basic
users and legacy Basic Auth cannot access the management routes. Web admins
cannot disable, demote or delete themselves; use **Cambiar contraseña** for
your own password. The last active admin in a tenant cannot be removed.
Forms use HTTPS, same-origin validation and session-bound CSRF protection.

CLI account administration remains available for recovery and initial setup.
