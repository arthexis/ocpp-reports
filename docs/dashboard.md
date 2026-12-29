# Dashboard configuration and operation

Run `ocpp-reports ingest --follow --data-dir /path/to/csms/schemas/8 --database /var/lib/ocpp-reports/reports.sqlite` separately, then:

```sh
ocpp-reports serve --database /var/lib/ocpp-reports/reports.sqlite --host 127.0.0.1 --port 8080
```

Open http://127.0.0.1:8080/ locally. The dashboard reads **only** Reports-owned SQLite, using a read-only connection. It does not import CSMS Python modules or contact chargers. It displays last-known connector state separately from source ingestion freshness, plus transactions and administrative source cursors. Recent events appear only on each charger's detail page. Filter by source or charger. A JSON read-only endpoint is available at `/api/snapshot`.

Security: `serve` rejects non-loopback binds. A bare local instance is not a public endpoint. Managed HTTPS and integrated or Basic authentication are configured explicitly; see [access and accounts](operator-accounts.md). The main dashboard updates data in place every 5 seconds without reloading the page; no WebSockets. Charger and connector detail pages refresh state and session rows at the same interval while leaving expanded events and historical energy charts intact. Browser polling is distinct from the CSMS-to-warehouse ingestion cadence. A local dashboard does not require forwarder or collector.

Verify the selected instance and its warehouse using read-only status, scope and freshness checks.

## Customer source boundaries

Run one loopback process per customer against the same collector warehouse:

```sh
ocpp-reports serve --database /var/lib/ocpp-reports/warehouse.sqlite --port 8080 \
  --title 'Customer B OCPP Reports' --source-id source-b --source-id source-c
ocpp-reports serve --database /var/lib/ocpp-reports/warehouse.sqlite --port 8082 \
  --title 'Customer A OCPP Reports' --source-id source-a
```

Repeated `--source-id` arguments are an enforced allowlist for the HTML page,
JSON API, local records, replicated records and source cursors. URL filters can
only narrow that scope; another source returns 403. Without these arguments,
the backwards-compatible operator dashboard shows all sources. Bind only to
loopback and use independent HTTPS virtual hosts and password files.

Provision `/etc/ocpp-reports/dashboards.json` (root-owned, mode 0640) to make
these instances persistent across Watchtower/control deployment:

```json
[
  {"name": "dashboard", "title": "Customer B OCPP Reports",
   "hostname": "customer-b.example.com", "port": 8080,
   "source_ids": ["source-b", "source-c"],
   "htpasswd": "/etc/ocpp-reports/dashboard.htpasswd"},
  {"name": "dashboard-client-a", "title": "Customer A OCPP Reports",
   "hostname": "customer-a.example.com", "port": 8082,
   "source_ids": ["source-a"],
   "htpasswd": "/etc/ocpp-reports/dashboard-client-a.htpasswd"}
]
```

For an operator dashboard that includes **every current and future ingested source**,
add a third independent instance to the same inventory (retain the Customer A and
Customer B entries):

```json
{"name": "dashboard-admin", "title": "Operator Administration",
 "hostname": "customer.example.com", "port": 8083,
 "source_ids": "*",
 "timezones": ["America/Monterrey", "UTC"],
 "htpasswd": "/etc/ocpp-reports/dashboard-admin.htpasswd"}
```

The first `timezones` entry sets the default for this dashboard. The
The existing admin inventory must be updated explicitly;
a code deployment alone does not modify its persistent `dashboards.json`.

The literal `"*"` is an explicit **all-sources** scope. The dashboard runs
without `--source-id` filters and therefore automatically includes newly
ingested sources. Customer dashboards must continue using nonempty source-ID
arrays; `[]`, omitted `source_ids`, and other wildcard strings are invalid.
The admin dashboard must have its **own** authentication file, independent of
the customer password files. All dashboards share the existing collector
warehouse, without separate ingestion or replication credentials.

Before deployment, point the DNS record at Watchtower, obtain the hostname
certificate, and provision the admin credentials interactively:

```sh
sudo certbot certonly --nginx -d customer.example.com
sudo install -o root -g www-data -m 0640 /dev/null /etc/ocpp-reports/dashboard-admin.htpasswd
sudo htpasswd -B /etc/ocpp-reports/dashboard-admin.htpasswd admin
sudo ansible-playbook -i localhost, ansible/dashboard-instances.yml
```

Validate admin access to all sources and both customer scopes (including the
snapshot API); after another source starts forwarding, it must appear only in
the admin dashboard unless explicitly added to a customer allowlist.
The `"*"` scope is privileged: do not assign it to a customer-facing instance.

Provision certificates at `/etc/letsencrypt/live/<hostname>/` and each password
file first. The dashboard playbook does not generate credentials or certificates.
Existing base-unit regeneration cannot remove the source restrictions because
these are persistent systemd overrides. Apply only dashboard services/proxies:

```sh
sudo ansible-playbook -i localhost, ansible/dashboard-instances.yml
```

The playbook is also included in Watchtower/control deployments when the inventory
exists. Adding a new instance does not change collector credentials or source
identities. Removing an inventory entry does not delete an existing instance;
explicitly disable its service and Nginx site when retiring it. Keep the persistent
ACME webroot `/var/www/ocpp-reports-dashboard-acme` available for renewal.

## Dashboard users

Nginx HTTP Basic authentication provides per-dashboard user/password access;
there are no application accounts, roles or self-service signup. Anyone in a
dashboard's password file can view all sources allowed by that dashboard.
A username can exist in both files with independent passwords. Collector bearer
credentials are separate and must never be used as dashboard passwords.

On the customer host, add a user or change their password interactively:

```sh
sudo htpasswd -B /etc/ocpp-reports/dashboard-client-a.htpasswd USERNAME
sudo htpasswd -B /etc/ocpp-reports/dashboard.htpasswd USERNAME
```

Do not use `-c` on existing files (it erases other users), or `-b` (it puts the
password in process arguments). For initial file creation use `sudo install -o
root -g www-data -m 0640 /dev/null PATH`, then `htpasswd -B PATH USERNAME`.
Remove access with `sudo htpasswd -D PATH USERNAME`; list only usernames with
`sudo cut -d: -f1 PATH`. Nginx reads the file on requests; no reload is needed.
Browsers cache Basic credentials, so test with a private window after changes.


## Daily operator workflow

The dashboard summarizes physical connectors and stations separately; C0 is a station projection, not an extra charging connector. Source freshness, charger activity and last-known connector state are different evidence. Unknown observations are not live measurements. Filters narrow the selected dashboard scope. The main dashboard pages 10 sessions; charger/connector histories and native API transaction pages use 20.

Open the charger name or connector number to see scoped details. Active session links open the transaction directly. Unknown or forbidden detail identities return 404. Last receipt means the latest recorded OCPP event for that exact charger; last Heartbeat means the latest recorded Heartbeat, not source ingestion freshness.

### Energy and RFID

The charger chart shows 7 or 30 local calendar days including today, with station and connector views of completed-session energy. Physical connectors above zero contribute once; C0 is not added again. Missing observations do not establish zero consumption. RFID cards show counts of sessions with positive final energy, energy and recent activity. Open a card for scoped history; Otros represents sessions without RFID. The cumulative energy period selector starts at the first measurement in the chosen period, not a fabricated zero. Responsive tables omit lower-priority columns without changing scope.

### Transaction detail

Details include start/end, duration, RFID, energy, available SoC endpoints and maximum reported current. Current is a measured maximum, not a nominal rating or inference from power. Timeline energy, power and SoC use actual available measurements; missing channels remain missing. See [measurement history](meter-telemetry-rollout.md).

### Registered events

The charger view exposes events for the exact source and charger, 10 groups per page. Heartbeats are grouped by local calendar day; eligible contiguous routine statuses may group, faults and lifecycle evidence remain distinct. Expand for at most 50 sanitized entries at a time. No raw payloads, manufacturer free text, RFID or credentials are exposed. The scoped endpoint is `/api/v1/charger-event-group` and requires connector visibility; global `/api/event-group` and `/api/v1/event-group` require EVENTS_VIEW/admin. Source and tenant restrictions apply to each request. The main dashboard does not render event groups.

## Descargar CSV por cargador y elegir formato por dashboard

La vista de cargador (`/chargers/{source_id}/{charger_id}`) incluye **Descargar CSV** junto a **Dashboard**. El enlace descarga las **todas las sesiones registradas** para la identidad exacta `(source_id, charger_id)` y, en el origen actual, sus históricos vinculados y autorizados, no solo las 20 sesiones de la página actual. La exportación es de solo lectura, deduplica por identidad con prioridad local frente a réplicas Collector, mantiene las sesiones abiertas y de energía cero y deja vacíos los datos que no se midieron. El nombre de archivo contiene origen y cargador. La zona horaria corresponde a la selección válida del dashboard.

La vista individual de sesión también incluye **Descargar CSV** en la misma barra de acciones. El archivo usa el mismo perfil, zona horaria y encabezados que el CSV del cargador, con una sola fila para la identidad exacta `(source_id, charger_id, transaction_id)`. No incluye otras sesiones ni la serie de mediciones; conserva valores ausentes y requiere permiso de lectura de sesiones. El nombre incluye el identificador de sesión.

Cada instancia en `/etc/ocpp-reports/dashboards.json` puede definir `"csv_profile": "vendor"` (por defecto para Porsche, Audi y cualquier instancia existente) o `"csv_profile": "vendor-csv"` (variante histórica ISO). Las descargas por cargador y por transacción usan estas diez columnas: `Ubicación, CONECTOR, FECHA INICIO, FECHA FINAL, WH INICIO, WH FINAL, WH USADOS, % INICIAL, % FINAL, RFID`. `vendor` usa fechas locales con espacio y campos `battery_start_pct/battery_stop_pct`; `vendor-csv` usa fechas ISO con offset y `soc_start/soc_end`. No se infieren porcentajes ausentes ni se reemplazan por cero.

Ejemplo: una instancia Porsche puede tener `"csv_profile": "vendor"` y otra Audi `"csv_profile": "vendor-csv"` sin afectar sus filtros `source_ids`, puertos, hostname, login o zona horaria. Si no se configura, ambas usan `vendor`. La plantilla Ansible convierte el campo a `serve --csv-profile`, verifica que sea un valor conocido y mantiene la selección del lado del servidor: los parámetros de la URL **no pueden cambiar el perfil**. El CSV conserva las mismas barreras de autenticación de la vista de conectores y no expone registros de otras fuentes.

## Read-only dashboard benchmark

Run on the watchtower using its installed warehouse (or explicitly select a copy):

```bash
ocpp-reports benchmark --iterations 100 --warmup 5 --output benchmark.json
ocpp-reports benchmark --database /path/to/warehouse.sqlite --iterations 30 --json
```

The command checks the installed collector database when `--database` is omitted.
It runs sequential in-process FastAPI requests without opening a listening port
or needing dashboard credentials. It includes dashboard default, second
transaction page, station connector view, snapshot API, and a direct
SQL-backed snapshot query. The "charger_filter" scenario refers to the
**station connector view**, not a source/charger search filter.

Results report p50, p95, p99, max and mean time per scenario (milliseconds),
with a separate Python peak-memory probe for HTTP routes; SQL query results
have no memory probe. The JSON result records database size and row counts.
Use distinct output filenames for successive baselines; `--output` refuses
to overwrite an existing file.

This is a low-concurrency baseline, **not** an external HTTP load test.
Run against a copy of the warehouse if even repeated read queries could
interfere with production operations. The database is opened read-only;
no schema changes or migrations are performed.

## Moving a charger to a different satellite

A serial number or matching location alone does not establish continuity. On the
collector, use the local operator CLI to link observed pairs with the same
charger ID after verifying the physical handover. Preview, apply and read back:

```sh
ocpp-reports lineage --database /path/warehouse.sqlite --charger CP1 --current node-b --historical node-a
ocpp-reports lineage --database /path/warehouse.sqlite --charger CP1 --current node-b --historical node-a --apply
ocpp-reports lineage --database /path/warehouse.sqlite
```

Repeat --historical for additional origins in priority order. Preview reports the
proposed links, physical connector session count and matching duplicates. Check
them against the source records. Back up the current sidecar before changing it.
The operator needs write access to the warehouse directory. The command replaces
`warehouse.sqlite.lineage.json` atomically (0640, inherited directory group).
Ensure the dashboard service can read that group. Keep this file alongside
warehouse backups. To undo a link, preview the same exact arguments with
--remove, then repeat with --remove --apply. No service restart is necessary.
Remove a prior link before changing the current origin or reusing a source pair.

The dashboard and v1 connector views use the configured current station even
when stale. Its cumulative registers, status, power and freshness remain its own.
Explicit source filters, archived device URLs and /api/snapshot retain source
evidence. Current device pages and bulk CSV include authorized archived sessions.
Each transaction and event links to its original source. Equal transaction IDs
alone never suppress history. Matching closed sessions with the same connector,
start and end instants and both meter registers are counted once across origins,
preferring the current source. Missing boundaries stay distinct. Account and
instance restrictions apply before grouping. An account lacking access to the
current pair retains its historical view without seeing the current station.
