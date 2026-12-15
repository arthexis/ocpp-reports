# Installation and role configuration

## Deployment Python preflight

The application requires Python **3.11 or newer**. Before Ansible changes
installation state, it verifies a compatible interpreter with `venv` and
`ensurepip`. The system default `python3` is preferred when supported;
otherwise it tries `python3.13`, `python3.12`, then `python3.11`.
To select a particular runtime (for example on Ubuntu 22.04):

```sh
OCPP_REPORTS_PYTHON=/usr/bin/python3.11 ./deploy.sh --watchtower
```

Install the matching venv package first (for example `python3.11-venv`).
An unsupported explicit override fails rather than silently falling back.
Release, dependency and wheel-building virtual environments all use the
selected interpreter. Reusable environments are isolated by Python minor
version, and incompatible or incomplete ones cause an explicit failure rather
than being silently reused or deleted. Existing valid immutable releases remain
unchanged; a no-op redeploy is not forced to rebuild environments.

You can check host selection without deploying:

```sh
python3 ansible/python_preflight.py
```

## Control ingestion and collector

The `control` role enables local CSMS ingestion by default. It discovers the
active `ocpp-csms.service` data directory and verifies a read-only export before
starting ingestion into `/var/lib/ocpp-reports/warehouse.sqlite`. The CSMS
service must be active and readable during deployment. Set
`OCPP_REPORTS_LOCAL_INGEST_ENABLED=false` explicitly when opting out; apply the
same setting on later deployments to retain that opt-out. Watchtower local
ingestion remains opt-in or preserves a previously enabled installation.

Control also runs the collector with an initially empty, protected
`/etc/ocpp-reports/collector.toml` source mapping when none exists. An empty
mapping accepts no external sources; existing mappings are never replaced.
An operator can authorize sources by adding their IDs and tokens. The collector
listens on loopback. External forwarding additionally
requires an explicitly configured HTTPS reverse proxy and verified endpoint;
installing the role alone does not expose it externally. Local ingestion and
the collector use the same warehouse. `ocpp-reports status` checks that warehouse
by default; `OCPP_REPORTS_DATABASE` overrides the path.

## Watchtower HTTPS setup (customer)

HTTPS exposure is opt-in for watchtower and control installations; satellite and terminal installations do not publish these services. Set `OCPP_REPORTS_NGINX_ENABLED=true` only when the target host owns the configured Dashboard and Collector endpoints. Diagnostics HTTPS is separately controlled by `OCPP_REPORTS_DIAGNOSTICS_NGINX_ENABLED`.

The installer installs `nginx`, `certbot`, `python3-certbot-nginx`, `acl`, and `apache2-utils` (provides `htpasswd`) when publishing HTTPS. It does not invent or rotate passwords, replication tokens, or Let's Encrypt accounts.

Before the first public exposure, ensure DNS points to the server and issue certificates for the two independent names:

```sh
sudo certbot certonly --nginx -d collector.example.com
sudo certbot certonly --nginx -d customer.example.com
sudo certbot certificates
```

The diagnostic hostname uses its independent certificate, managed by the diagnostics deployment. If the Nginx Certbot plugin is missing on an older installation, install `python3-certbot-nginx` first.

Provision the Dashboard login once (interactive password prompt; do not put the password on the command line):

```sh
sudo htpasswd -c /etc/ocpp-reports/dashboard.htpasswd admin
sudo chown root:www-data /etc/ocpp-reports/dashboard.htpasswd
sudo chmod 0640 /etc/ocpp-reports/dashboard.htpasswd
```

Only use `-c` when creating the file. For subsequent users, omit it to preserve existing credentials. Also provision the Collector token mapping in `/etc/ocpp-reports/collector.toml`, with a matching token in each satellite's `/etc/ocpp-reports/forwarder.toml`; keep these files protected.

Deploy and verify on the watchtower:

```sh
./deploy.sh --watchtower
sudo nginx -t
curl -i https://collector.example.com/api/replication
curl -I https://customer.example.com/
```

For an unauthenticated GET, Collector should return **403** (Nginx allows only POST to `/api/replication`) and Dashboard should return **401** with the Basic Auth challenge. Both must pass TLS hostname validation without `curl -k`. These responses verify HTTPS routing and access control, *not* successful replication; on the satellite, verify `forward_cursors` advances and compare the Collector's acknowledged source cursor.

If deployment rejects HTTPS prerequisites, look for the exact missing path in Ansible output. Required files include the fullchain and private key for both names, the diagnostic certificate, `/etc/ocpp-reports/dashboard.htpasswd`, and `/etc/ocpp-reports/collector.toml`. Do not disable TLS verification to bypass a missing certificate.

## Private Watchtower enrollment handoff

On the Collector host, the Reports command
`ocpp-reports collector enrollment-config --allow-source gway-003` is intended
for an approved Watchtower SSH key restricted by a forced command. The request
must arrive as `enrollment-config gway-003`. Add a separate `--allow-source`
for each approved node. The command returns the canonical forwarder TOML for
one existing source from the same Collector configuration used for ingestion.

Use the installed Reports executable's absolute path in the forced command.
Disable forwarding, PTYs and user initialization for this key with the
OpenSSH `restrict` authorized-key option. Run the command under an identity
that can read the protected Collector configuration. If a restricted sudo
rule is needed, permit only the exact command and arguments and preserve only
`SSH_ORIGINAL_COMMAND` for that rule. Keep the Collector file permissions
private and keep the command's stdout out of logs. On Watchtower, configure
the root-owned `gway-collector-enrollment` SSH alias with the Collector's
reachable address, pinned host key and approved identity.
