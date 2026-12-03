# Central diagnostic archives

OCPP CSMS retains ownership of GetDiagnostics requests and charger-facing HTTPS uploads. OCPP Reports owns satellite-to-Collector archive transfer, immutable central copies and authenticated operator downloads at `diagnose.example.com`.

## Satellite

Deploy Reports with the `satellite` role (or `control` with local ingest enabled). Configure the existing Forwarder endpoint, source ID, and bearer token using the Forwarder configuration procedure. The Reports diagnostic synchronization timer uses the same credential file, without adding a second secret or a second replication cursor.

The one-shot service runs as the configured local Reports operator so that CSMS owner-only diagnostic request records remain protected. **The Reports operator must be the same account with read access to the locally installed CSMS diagnostics metadata and uploads.** No permissions on those files are widened by the Reports deployment.

The timer invokes `ocpp-reports diagnose forward` every five minutes. It discovers the active CSMS installation, reads only attributed request records and regular, non-symlink archive files, and uploads them using HTTPS and the existing source bearer token. Each acknowledgement is verified by SHA-256. Delivered identities are recorded durably; interrupted transfers are retried without forwarding duplicate records.

The timer is a separate, bounded one-shot unit, not a second long-running process. Failures never advance the JSON replication cursor or call CSMS controls. The five-minute cadence provides a simple retry backoff without accumulating jobs. Review `systemctl status ocpp-reports-diagnostics-forward.timer` and `journalctl -u ocpp-reports-diagnostics-forward.service` for health.

## Watchtower

Deploy Reports with the `watchtower` role. The diagnostics-only HTTPS host is enabled automatically when `diagnose.example.com` resolves in DNS (or its certificate already exists); no diagnostics-specific environment flag is needed. Certbot provisions the diagnostics certificate with an nginx HTTP-01 webroot challenge when missing. Ensure DNS points at this host and inbound TCP 80 is reachable. Full dashboard and Collector HTTPS exposure remains explicitly controlled by `OCPP_REPORTS_NGINX_ENABLED=true` and its own prerequisites. The diagnostics hostname defaults to `diagnose.example.com`; override with `OCPP_REPORTS_DIAGNOSTICS_HOSTNAME`. Its cert and key can be provided through `OCPP_REPORTS_DIAGNOSTICS_TLS_CERT` and `OCPP_REPORTS_DIAGNOSTICS_TLS_KEY`. `diagnose serve` does not issue certificates; the Ansible HTTPS deployment handles certificate issuance.

The Collector accepts a bounded 100 MiB archive with a per-source bearer token at `POST /api/diagnostics`. The body is not part of the JSON warehouse replication feed. The central archive index is Reports-owned at `/var/lib/ocpp-reports/diagnostics`.

Use the operator CLI on Watchtower:

```sh
sudo ocpp-reports diagnose serve --cp CP001
sudo ocpp-reports diagnose serve --cp CP001 --status
sudo ocpp-reports diagnose serve --cp CP001 --revoke
```

If multiple satellites have the same CP ID, pass `--source SOURCE_ID` when publishing. The generated username is the CP ID and its password rotates with each `serve` invocation. Revocation deletes publication credentials and copies, never stored original archives. The nginx host includes only Reports-managed location snippets and returns 404 otherwise.

## Migration and safety

1. Configure and deploy the Watchtower Reports Collector before any satellite begins forwarding files.
2. Configure TLS certificates and enable Reports nginx. Reports removes the **known old CSMS diagnostics virtual host** only when its contents match the expected CSMS template; it refuses to overwrite an unrelated site.
3. Deploy the satellite Reports changes and verify an archive is acknowledged and listed at Watchtower.
4. Merge and deploy the CSMS removal PR to eliminate the obsolete CSMS CLI and deployment surface.
5. Revoke any old credentials from the retired CSMS sharing site and review inaccessible legacy published copies for retention cleanup. The new Reports publication credentials are independent.

CSMS expiration of an upload capability is different from archive retention. Expired original upload URLs are retired while received archives remain locally for up to thirty days, allowing offline forwarding. After that interval, copies already delivered to Watchtower remain available according to Reports' archive retention policy. Central archive retention and field-tested deletion policy should be configured before unattended high-volume operation.

No process writes to CSMS SQLite, reconstructs OCPP events, or changes charger session state.

## Direct charger upload to the Collector (explicit mode)

The existing Collector HTTPS host also accepts an upload-only capability for a
known charger. This is separate from satellite archive forwarding and the
operator download host. A CSMS operator invokes the private pipe-only Reports capability helper
before sending GetDiagnostics. The helper uses the existing protected
forwarder configuration under the authorized Reports identity; CSMS does not
read the permanent source token. An operator without direct access may use
its existing noninteractive sudo authorization as ocpp-reports; no ACL or
new credential is installed. The Collector verifies the source bearer, rejects held or
unknown sources/chargers, and binds the request to the source and CP on the
server. Duplicate CP IDs at different sites remain independent.

* Reserve: POST /api/diagnostics/requests with source_id, cp and a random
  32-hex request_id. A retry of the same pending reservation is idempotent.
  The returned upload_path is relative to the existing Collector TLS origin.
* Upload: POST or PUT to that capability path, raw or single-file multipart,
  including a bounded vendor filename suffix. No permanent bearer goes to the
  charger. The URL expires after two hours and permits one publication.
* Status/revoke: authenticated GET/DELETE /api/diagnostics/requests/REQUEST_ID
  with source_id query parameter. Status contains only a nonsecret request ID,
  bound identity, state and, once durable, SHA-256 and byte count. An OCPP
  Uploaded notification is not a Collector receipt.

Body limit 100 MiB; archive structure/CRC read without extraction, expanded
limit 256 MiB, 4096 members; ZIP, tar and tar.gz supported. Pending reservations
are bounded to four per source and 64 per rolling day; eight simultaneous
uploads globally. Expired IDs are retained as non-reusable tombstones. Named
direct-upload partials older than two hours are cleaned on reservation;
unnamed staging files disappear on process exit. The archive index and receipt
commit together; a retry after interrupted publication verifies the immutable
digest before reuse. No change to the warehouse cursor or existing forwarding
protocol. Source credential rotation invalidates outstanding capabilities
when the new collector config is loaded. Keep bearer URLs out of operator
output, OCPP evidence and proxy access/error logs.

Deploy Collector support first; the CSMS local destination remains default.
Direct upload depends on charger DNS, routing and CA trust. It does not fix
offline private receiver trust and must never trigger insecure fallback.

## Integrated dashboard viewer

Authenticated administrators can open **Diagnósticos** from the charger detail on the Reports dashboard. The list is scoped to the exact source and CP, shows the received archive inventory and direct-upload reservation states, and links to a bounded text preview or original attachment. Received archives and pending/expired/revoked reservations are separate evidence; a reservation is not a durable archive. Legacy forwarded archives have no exact reservation correlation. The dashboard uses the existing Reports service account and session/tenant permissions; no diagnostic publication password, upload capability, source bearer, or new filesystem permission is needed. Operators and legacy Basic Auth do not gain access. A non-administration dashboard must have an explicit source allowlist even for administrators.

ZIP, TAR and TAR.GZ previews validate archive limits and never extract files; selected text members are limited to 128 KiB of preview and search is confined to that preview. Unsupported or invalid archives remain downloadable as attachments when the immutable indexed file exists. No archive contents are executed or rendered as HTML. The original publication CLI remains independent. Correlation with OCPP notifications, automatic findings and sending requests are separate future work.


### OCPP evidence and receipt correlation

The dashboard now presents a separate paginated chronology of GetDiagnostics
and DiagnosticsStatusNotification observations, scoped by exact source and CP,
with local-event precedence over replicated copies. Newly captured inbound
notifications require CSMS support for the optional allowlisted
`diagnostic_status` field (companion CSMS PR #410). Earlier exported events
without that field remain unknown; no historical event or cursor is rewritten.
No upload URL, capability, filename from the wire response, raw event payload,
or token is exposed. A charger-reported Uploaded is not confirmation of receipt.
A direct reservation's receipt links only to its exact indexed original
(source, CP, SHA-256 and size), and the file must still exist. A missing or
inconsistent file is shown as unavailable.

For OCPP 1.6, notifications do not carry the reservation ID. The viewer shows
a candidate only when the event falls inside exactly one stored reservation's
two-hour validity window; the match is explicitly temporal and does not prove
causation (local/non-Collector requests may also exist). Overlapping windows
are ambiguous and are not assigned. Forwarded archives without a direct
reservation remain separate; no filename or timestamp heuristic declares
an exact receipt.


### Bounded automatic findings (P3)

Opening an archive automatically classifies explicit error/warning/failure
signals in supported UTF-8 text prefixes using local deterministic rules
(NTP/time synchronization, DNS, TLS/certificates, OCPP, network, general).
This is a triage aid, not a vendor-specific parser, root-cause diagnosis or
health certificate. Healthy informational messages and zero-error counters
are not findings. The counts are matched lines, not distinct incidents.
Each finding group links to up to three original member/line references,
with a short surrounding context in the same authenticated viewer; findings
do not copy raw log lines into a separate summary or persistent index.
Coverage reports files, bytes and lines examined, skipped or truncated data.
The analyzer reads at most 16 text members, 128 KiB per member, 1 MiB total
and 4096 characters per line for matching, with no extraction or external
service calls. Archive structural validation remains bounded by the existing
upload constraints. Binary/non-UTF-8 text is omitted. No matches does not
prove health. Reopening the summary is explicit on member/search navigation
to avoid rescanning the archive during ordinary browsing. No new persistent
service, cache, schema or dependency is needed.

### Native read-only diagnostic API (Controller P4.1)

GET /api/v1/diagnostics requires explicit source_id and charger_id; page and
event_page are independently bounded (1–1000, default 1). The response schema
is ocpp-reports/diagnostic-history/v1. GET /api/v1/diagnostics/analysis also
requires sha256 and returns ocpp-reports/diagnostic-analysis/v1. Both reuse
the same diagnostic administrator, tenant and source checks as the HTML
viewer, including existing revocable dashboard sessions. They are read-only
and no-store. The native payload excludes raw logs, filenames, upload
URLs, credentials and arbitrary archive member contents. Analysis references
are numeric member and line indices, not log text. Archive identity remains
source/charger/digest; the caller cannot supply a file path. No new credential,
service or write operation is introduced. This API is not a Watchtower
admission grant; Controller integration must separately verify the selected
node, operator authorization and configured source binding.
