# Commons deployment configuration runbook

How the Commons Compose and Nginx configuration is set up, validated, checked and rolled back.

**What this runbook is not.** It doesn't authorize changes to the running production server. Deployment automation, staging provisioning and live rollback exercises belong to separate tasks. Follow your team's change approval before running anything here against production.

Findings behind this runbook: [deployment-audit.md](deployment-audit.md). Image tags and promotion: [image-tagging.md](image-tagging.md) and [release-promotion.md](release-promotion.md).

## First installation on a dedicated host

Start from a clean shell in the standard checkout. Use a local Docker daemon
and the same checkout, Compose project and deployment user for every run.
This command publishes the standard ports, pulls or builds missing images,
prepares the upload directory (it may adjust ownership of the mount root),
initializes or migrates PostgreSQL and starts services. Confirm host isolation,
firewall policy and backups first. It never imports MongoDB or resets data.

On an **empty host**, choose the environment and public Hub hostname.

```sh
./scripts/setup-commons.sh standard init-env \
  --environment staging \
  --host staging-earthquake.up.edu.ph
```

The sender UI CORS setting defaults to `rs.local:3000`. Use `--client-host`
only if browsers access the sender UI at another HTTP host or port.
Event metadata uses the Hub hostname by default. If the events come from
another SeisComP server, supply its hostname with `--event-source`.

This writes a private (0600) `.env` once. It generates independent database and
signing secrets, derives the HTTPS and API addresses, and selects the managed
Nginx directory. Back up this file securely. For an existing installation,
restore the original file, credentials, database images and storage paths.
The helper refuses to overwrite a file. You can still configure
`.env.example` manually, including supplying secrets from your own process.

- **Images** — the generated `EHUB_RELEASE` defaults to `dev` for development
  and `staging` for staging. Use `--release dev` for an explicitly selected
  development build if the staging pair has yet to be promoted. Production
  requires an explicit approved selection. A missing tag fails visibly.
  PostgreSQL/PostGIS, WSTunnel and Nginx retain their compatible defaults.
  Ringserver, GeoServe and Certbot use their existing default tags.
- **GeoServe** — provide Git and Internet access for a new installation or
  supply compatible prebuilt images and restored data. Review the default
  sibling data path in [GeoServe](#geoserve) before deploying.
- **Site settings** — review mail, uploads and FDSNWS. The example WSTunnel
  path keeps the public tunnel route disabled. Configure bastion keys and
  known hosts before enabling the route. The deployment host must resolve
  the site and trust its issuer for the final HTTPS checks.
- **TLS** — use the default provided mode or add `--acme-email ops@example.org`
  to **init-env** only when public issuance is authorized. That selects
  HTTP-01 in `.env`. The subsequent deploy can request a live certificate.

| Workflow | Operator input |
| --- | --- |
| Private staging (default) | Keep `EHUB_TLS_MODE=provided`. Install `fullchain.pem` and its matching unencrypted `privkey.pem` under `https_data/certbot/conf/live/<EHUB_TLS_CERT_NAME>/`. The directory name defaults to the public hostname. Install the private CA in the operator trust store. |
| Public HTTP-01 | Explicitly set `EHUB_TLS_MODE=http-01` and `EHUB_ACME_EMAIL`. Only select this with approval to accept the ACME terms and request a real certificate. Confirm public DNS and inbound TCP 80 first. A local challenge probe checks routing, not Internet reachability. |

```sh
./scripts/setup-commons.sh standard deploy
```

A valid matching pair skips issuance. Public first issuance loads an HTTP-only
challenge server and probes a random file before calling Certbot. After database
setup, the command starts the application, tests the rendered configuration
with `nginx -t`, starts or reloads the proxy and verifies HTTPS, API readiness
and a GeoServe lookup. Existing running services are preserved. Use the
release upgrade procedure for changing deployed images.

### Recovery and renewal

- **Missing inputs or conflicts** — correct all reported settings, paths,
  Docker permissions or port owners. Avoid sharing raw Compose output or logs
  containing credentials. Check `docker compose ps -a` locally.
- **Issuance failed** — keep the challenge configuration and certificate
  state. Check DNS, firewall, webroot permissions, email and CA limits before
  rerunning deploy. An existing HTTPS config blocks bootstrap. Restore the
  matching certificate or renew it in place instead of deleting the config.
- **Database failure** — keep the volume. Check the original credentials,
  database health and migration history. If the backend is running with
  pending migrations, schedule downtime, back up the database, stop only
  `ehub-backend` with `docker compose stop ehub-backend`, run
  `./scripts/setup-commons.sh standard migrate-schema`, then rerun deploy.
- **Nginx or readiness failure** — check the certificate chain, upstream
  names, trusted origin and GeoServe dataset. Use the individual commands in
  section 5 to diagnose the failing step. A failed config test leaves the
  previous render in place. Rerun deploy after correcting the cause.

Have the host scheduler run the following from this checkout under the same
deployment account and alert on nonzero exit. Public mode renews only the
configured Certbot lineage. In provided mode, install the replacement pair
through the private issuer first. Each successful invocation checks the pair,
tests Nginx and reloads it, including when Certbot reports no change. Renewal isolates
the proxy and Certbot definitions before Compose expands database or application
settings. It still needs a syntactically valid `.env`, the original project
name, managed edge paths and matching hostname.

```sh
./scripts/setup-commons.sh standard renew
```

## 1. Files

| File | Purpose |
| --- | --- |
| `docker-compose.yml` | Production stack (`earthquake.up.edu.ph`, Let's Encrypt certificates). |
| `docker-compose.dep-test.yml` | Deployment-test stack (`ehub.local`, self-signed certificate). |
| `.env.example` | Every variable the Compose files read, with placeholder values. Copy it to `.env` on the host. Never commit a filled-in copy. |
| `https_data/nginx.d/nginx.conf` | Production Nginx config. |
| `https_data/nginx.dep-test.d/nginx.dep-test.conf` | Deployment-test Nginx config. |
| `https_data/certbot/conf/` | Shared TLS settings (`options-ssl-nginx.conf`, `ssl-dhparams.pem`). Certbot writes certificates here on the host; they are git-ignored. |
| `wstunnel-restrictions.yaml` | Which reverse tunnels `wstunnel-server` accepts. |
| `ringserver-configs/entrypoint.sh` | Ringserver start-up; creates `ring.conf`, `ring/` and `auth/` on first run (git-ignored). |
| `bastion/` | Host-side tunnel scripts; the backend runs them over SSH. |
| `.github/workflows/ci.yml`, `.github/scripts/` | Static validation that runs on pull requests (section 6). |

Files a host may add that git ignores: `.env`, `.dep-test.env`, `https_data/nginx*.d/*.local*` (host-specific Nginx overrides), `backend-uploads/`, `bastion/ssh/`, and the certbot and ringserver runtime files.

## 2. Deployment prerequisites

On the Docker host, before the first `docker compose up`:

1. Docker Engine with the Compose v2 plugin (`docker compose`), Bash, and Python 3 on Linux or WSL for the setup tools.
2. Ports 80 and 443 (Nginx) and 16000 (ringserver) are free and open as required. Port 7001 (WSTunnel, host network) must be reachable from the Docker bridge. See the firewall note in the [README](../README.md#wstunnel-troubleshooting-map).
3. The subnet for the stack is available on the host. Standard Compose uses `172.21.0.0/16`, and dep-test uses `172.24.0.0/24`.
4. Select the stack’s own PostgreSQL volume. The setup script creates it on first install and reuses it on later runs. Section 10 covers the legacy MongoDB source.
5. Check Git access, disk space and GeoServe network prerequisites below. The default data root is `../hazdev-geoserve-ws/data`.
6. SeisComP's FDSN web service listens on the host at port 8080. Nginx proxies `/fdsnws/` to `host.docker.internal:8080`.
7. Unless using explicit HTTP-01 bootstrap, a TLS certificate exists for the site name in the Nginx config, under `https_data/certbot/conf/live/<domain>/`. Nginx doesn't start without it.
8. For tunnel enrollment complete the bastion host setup with `sudo ./bastion/setup-host.sh` (see the [README](../README.md#reverse-ssh-bastion-registry)).
9. `.env` is filled in from `.env.example` (section 3), including the image selection and preflight in section 4.

## 3. Environment variables

`.env.example` is the complete list, and CI fails if a Compose file reads a variable that isn't in it. The names are grouped below; values are never documented here. Variables marked **secret** must be generated for each environment and never shared between environments.

| Group | Variables | Notes |
| --- | --- | --- |
| Deployment identity | `EHUB_DEPLOYMENT_ENV` | Required. Use `development` for local runs, `staging` on staging, and `production` on production. |
| Image inputs | `EHUB_RELEASE`, `EHUB_APP_TAG`, `EHUB_BACKEND_IMAGE`, `EHUB_FRONTEND_IMAGE`, `EHUB_RINGSERVER_IMAGE` | See section 4. |
| Backend database | `PG_DATABASE`, `PG_USER`, `PG_PASSWORD` (**secret**); optional `JOB_LOCK_CLEANUP_ENABLED`, `JOB_LOCK_CLEANUP_INTERVAL_MIN` | `ehub-postgres` creates the database and user from these on the first start of an empty volume only (section 10). The Compose files set `PG_HOST` and `PG_PORT` themselves. |
| Reverse geolocation | `GEOSERVE_HOST`, `GEOSERVE_PORT`, `TZ` | |
| Event enrichment | `FDSNWS_DATASELECT_URL`, `FDSNWS_NETWORK`, `FDSNWS_LOCATION`, `FDSNWS_CHANNEL`, `FDSNWS_WINDOW_SECONDS`, `ONLINE_STATION_REFINEMENT_DELAY_MS`, `RECORDING_AVAILABILITY_GRACE_PERIOD_MS`, `RECORDING_AVAILABILITY_RETRY_DELAY_MS`, `RECORDING_AVAILABILITY_MAX_ATTEMPTS`, `EVENT_SOURCE_CATALOG`, `EVENT_SOURCE_SERVER`, `EVENT_SOURCE_SEISCOMP_VERSION`, `ENRICHMENT_CRON`, `ENRICHMENT_MIN_AGE_HOURS`, `MAX_ENRICHMENT_ATTEMPTS`, `ENRICHMENT_BATCH_SIZE`, `ENRICHMENT_RUN_ON_STARTUP`, `ENRICHMENT_STARTUP_DELAY_MS`, `ENRICHMENT_LOCK_TTL_MS`, `USGS_REQUEST_TIMEOUT_MS`, `PUPPETEER_EXECUTABLE_PATH` | |
| Site hosts | `W3_CLIENT_PROD_HOST`, `CLIENT_PROD_HOST`, `BACKEND_PROD_HOST`, `BACKEND_PROD_PORT`; deployment test only: `W3_CLIENT_DEV_HOST`, `CLIENT_DEV_HOST`, `CLIENT_DEV_PORT`, `BACKEND_DEV_PORT` | The backend builds its CORS origins from these. |
| Ringserver | `RINGSERVER_HOST`, `RINGSERVER_PORT` | |
| Signing keys | `ACCESS_TOKEN_PRIVATE_KEY_WEB`, `REFRESH_TOKEN_PRIVATE_KEY_WEB`, `ACCESS_TOKEN_PRIVATE_KEY_DEVICE`, `ACCESS_TOKEN_PRIVATE_KEY_BRGY`, `REFRESH_TOKEN_PRIVATE_KEY`, `REFRESH_TOKEN_PRIVATE_KEY_BRGY`, `PASSWORD_RESET_TOKEN_KEY`, `ACCESS_TOKEN_PRIVATE_KEY` (all **secret**) | Rotating a key logs out, or invalidates, everything it signed. |
| Token lifetimes | `JWT_WEB_EXPIRY`, `REFRESH_TOKEN_WEB_EXPIRY`, `JWT_EXPIRY`, `JWT_DEVICE_EXPIRY`, `JWT_BRGY_EXPIRY`, `REFRESH_TOKEN_EXPIRY`, `REFRESH_TOKEN_DEVICE_EXPIRY`, `REFRESH_TOKEN_BRGY_EXPIRY`, `PASSWORD_RESET_TOKEN_EXPIRY` | |
| Accounts and reports | `USERNAME_MIN_LENGTH`, `USERNAME_MAX_LENGTH`, `USERNAME_ALLOWED_PATTERN`, `COMMENTS_DEFAULT_STATUS`, `REPORT_POST_RATE_LIMIT_WINDOW_MS`, `REPORT_POST_RATE_LIMIT_MAX` | |
| Uploads | `UPLOAD_DIR`, `UPLOAD_PUBLIC_PATH`, `UPLOAD_HOST_DIR` | The backend refuses to start in production without `UPLOAD_DIR`. `UPLOAD_HOST_DIR` is the host directory mounted there. |
| Email | `EMAIL_TRANSPORT`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_SECURE`, `EMAIL_USER`, `EMAIL_PASS` (**secret**), `EMAIL_FROM`, `EMAIL_LOGO_URL`, `EMAIL_LOGO_PATH`, `EMAIL_LOGO_PUBLIC_FILE`, `EMAIL_FRONTEND_PUBLIC_DIR` | |
| Alerts | `ALERT_EMAIL_ADMIN_TO`, `EMAIL_ALERT_ADMIN_TO`, `ALERT_EMAIL_THREAD_KEY`, `ALERT_EMAIL_THREAD_DOMAIN`, `RSHAKE_ALERT_SHARED_SECRET` (**secret**), `RSHAKE_ALERT_DEVICE_SECRET_BYTES` | |
| Tunnel enrollment | `TUNNEL_REGISTER_SCRIPT`, `TUNNEL_REVOKE_SCRIPT`, `TUNNEL_RESOLVE_SCRIPT`, `TUNNEL_SCRIPT_TIMEOUT_MS`, `TUNNEL_REGISTRY_FILE`, `TUNNEL_BASTION_HOST`, `TUNNEL_BASTION_PORT`, `TUNNEL_BASTION_HOST_KEY`, `TUNNEL_PORT_RANGE_START`, `TUNNEL_PORT_RANGE_END`, `TUNNEL_WSS_URL`, `TUNNEL_WSS_PATH_PREFIX` (**secret** path), `WSTUNNEL_SERVER_VERSION` | `TUNNEL_WSS_PATH_PREFIX` must match the Nginx tunnel location on the host. |
| Tunnel script SSH | `TUNNEL_SCRIPT_EXEC_MODE`, `TUNNEL_SCRIPT_SSH_HOST`, `TUNNEL_SCRIPT_SSH_PORT`, `TUNNEL_SCRIPT_SSH_USER`, `TUNNEL_SCRIPT_SSH_KEY_PATH`, `TUNNEL_SCRIPT_SSH_KNOWN_HOSTS_PATH`, `TUNNEL_SCRIPT_SSH_STRICT_HOST_KEY`, `TUNNEL_SCRIPT_SSH_REMOTE_PREFIX` | Key files live in git-ignored `bastion/ssh/`. |
| Remote actions | `TUNNEL_REMOTE_ACTION_EXEC_MODE`, `TUNNEL_REMOTE_ACTION_TARGET_SSH_HOST`, `TUNNEL_REMOTE_ACTION_RELAY_SSH_REMOTE_PREFIX`, `TUNNEL_REMOTE_ACTION_SSH_HOST`, `TUNNEL_REMOTE_ACTION_SSH_USER`, `TUNNEL_REMOTE_ACTION_SSH_KEY_PATH`, `TUNNEL_REMOTE_ACTION_SSH_KNOWN_HOSTS_PATH`, `TUNNEL_REMOTE_ACTION_SSH_STRICT_HOST_KEY`, `TUNNEL_REMOTE_ACTION_TIMEOUT_MS`, `TUNNEL_REMOTE_ACTIONS_OPERATOR_PUBLIC_KEY`, `TUNNEL_OPERATOR_SSH_PUBLIC_KEY` | |
| Frontend runtime | `REACT_APP_*` browser overrides listed in `.env.example` | The frontend writes its public runtime settings at startup. The defaults are same-origin `/api`, `/fdsnws`, and `/ringserver/datalink`. Keep signing keys and credentials server-side. |
| Geoserve database (production file only) | `DATALOAD_DIR`, `DB_ADMIN_USER`, `DB_ADMIN_PASSWORD` (**secret**), `DB_LOAD_TYPE`, `DB_NAME`, `DB_USER`, `DB_PASS` (**secret**), `DB_SCHEMA`, `DB_ADMIN_DSN`, `PGDATA`, `POSTGRES_PASSWORD` (**secret**) | Geoserve's own database, separate from the backend's (`PG_*`). The bind target follows `PGDATA`. Keep existing paths stable. |
| Geoserve web service (production file only) | `DB_DSN`, `DB_USER`, `DB_PASS`, `DB_SCHEMA` | |
| Compose itself | `COMPOSE_PROJECT_NAME` | Optional; see section 5. |

Variables exported in your shell override `.env`. Run Compose from a clean shell on the server.

## 4. Image inputs

For each application the full image override takes precedence, followed by
the existing `EHUB_APP_TAG` and then `EHUB_RELEASE`. Both tags select the
frontend and backend together. A release tag does not retag other repositories.
Shell exports override file settings. Standard deployment checks the selected
backend's local registry digest against the legacy MongoDB list. A locally
built backend without a registry digest needs a published image first.

The setup command pulls missing tags and reuses cached images. It leaves
running containers intact on a rerun. To adopt a newer build follow the
upgrade procedure. Record the resolved digests for repeatability, since
moving tags can change between installations. Release and promotion checks
remain separate from first installation.

| Component | Standard Compose without an override or shared tag | Dep-test without an override or shared tag |
| --- | --- | --- |
| Backend and migration job | Set a shared tag or backend image. The legacy backend at `:latest` is incompatible. | `earthquake-hub-backend:dev` |
| Frontend | `earthquake-hub-frontend:latest` | `earthquake-hub-frontend:dev` |
| Ringserver | `receiver-ringserver:latest` | `receiver-ringserver:latest` |

All three images are in `ghcr.io/upri-earthquake/`. Only `EHUB_RINGSERVER_IMAGE` overrides ringserver. A production default of `:stable` requires an approved, compatible release pair.

Preview the staging selection on the host and compare both registry digests with the pair recorded during [promotion](release-promotion.md). These checks read image metadata. They do not pull layers or start services.

```bash
docker compose --env-file .env config --images
bash .github/scripts/check-backend-image.sh --compose docker-compose.yml .env
docker buildx imagetools inspect ghcr.io/upri-earthquake/earthquake-hub-frontend:staging
```

For dep-test use `--compose docker-compose.dep-test.yml .dep-test.env`. The Compose preflight uses Python 3 and resolves a tag with Buildx before checking the digest against known legacy backend images. At startup the migration job must succeed and the API must serve `GET /ready`. Follow section 10 for database and volume setup.

For production upgrades and repeatable replays, set the full image references from the release record. The existing offline release check, `bash .github/scripts/check-backend-image.sh .env`, requires a pinned backend override. Pin both components to reproduce a staging run after its tags move.

## 5. Staging isolation

The Compose files assume one stack per Docker host. Run staging on its own VM; don't run it beside production. The table shows what has to be separate and why.

| Item | Production today | Staging |
| --- | --- | --- |
| Project name | No `name:` in the Compose files, so it comes from the checkout directory name. | Set `COMPOSE_PROJECT_NAME`, for example `ehub-staging`. **Don't** add or change a project name on the production host: Compose would treat the running containers as a different project, and the fixed container names would then conflict. |
| Container names | Fixed: `nginx-proxy`, `ehub-frontend`, `ehub-backend`, `ehub-postgres`, `ringserver`, `wstunnel-server`, and `mongodb` with the `legacy-mongodb` profile. Scripts and docs use these names. | They can only exist once per Docker host, which is one reason staging needs its own VM. |
| Host ports | 80, 443, 16000, and 7001 (`wstunnel-server` uses host networking); `127.0.0.1:27017` with the `legacy-mongodb` profile. PostgreSQL publishes `127.0.0.1:5432`. | Separate VM. Restrict access with the VM's firewall. |
| Network | `earthquake-hub-network`, subnet `172.21.0.0/16`, fixed IPs. Dep-test uses `earthquake-hub-network-dep-test` on `172.24.0.0/24`. | Staging still uses a separate VM. Run standard Compose and dep-test one at a time on a local host because they share published ports. |
| Data | External volume `ehub-postgres-data` (and the legacy `earthquake-hub-mongodb-data`), `UPLOAD_HOST_DIR`, `ringserver-configs/{ring.conf,ring,auth}`, `../hazdev-geoserve-ws/data/`, `bastion/ssh/`. | Staging's own copies. Never mount production volumes or directories. Copying production data (it holds user accounts) needs separate approval. |
| Secrets | `.env`, `bastion/ssh/` keys, certificates, ringserver `auth/`, the Nginx tunnel path secret. | Generate new values. Separate signing keys stop staging tokens from working on production and the other way round. |
| Image inputs | Use the recorded production digests. | Set `EHUB_APP_TAG=staging` and verify the promoted pair (section 4). |
| Site name and TLS | `earthquake.up.edu.ph` and its certificate path are written into `https_data/nginx.d/nginx.conf`. | Use the rendered configuration below with a staging site name, certificate, and FDSNWS upstream. |
| Outgoing effects | Email, Google Analytics, sensor alert emails, USGS and FDSN queries. | Point email at a test inbox (for example Mailpit), leave `REACT_APP_GA_MEASUREMENT_ID` empty unless staging has a dedicated test property, and set `ALERT_EMAIL_ADMIN_TO` to a team address, so staging never contacts real users. |

### First staging edge and certificate

Set these values in the standard host `.env`. Retain the environment-specific
inputs from the release record and use a separate GeoServe data directory.

```dotenv
EHUB_DEPLOYMENT_ENV=staging
PUBLIC_SITE_HOST=staging-earthquake.up.edu.ph
PUBLIC_SITE_ORIGIN=https://${PUBLIC_SITE_HOST}
EHUB_NGINX_CONFIG_DIR=./https_data/nginx.generated
EHUB_FDSNWS_UPSTREAM=host.docker.internal:8080
```

The renderer uses the tracked Nginx configuration as the routing reference
and writes a private `https_data/nginx.generated/nginx.conf`. Use
`EHUB_TLS_CERT_NAME` only when the certificate directory differs from the site
name. A real `TUNNEL_WSS_PATH_PREFIX` enables the tunnel route in the rendered
edge. With the example value, the route remains disabled.

For a network-restricted staging site, place the certificate and key under
`https_data/certbot/conf/live/<site>/` using the team's approved certificate
issuance and distribution process. Confirm DilNet/VPN access controls before
publishing the bindings. When public HTTP-01 challenges are explicitly
supported, the initial edge can serve only ACME challenges on port 80.
These individual troubleshooting commands assume the selected PostgreSQL
volume already exists. For a fresh host use `standard deploy`, which prepares
it before the first Nginx run.

```sh
./scripts/setup-commons.sh standard bootstrap-edge
docker compose up -d --no-deps nginx-proxy
docker compose run --rm certbot certonly --webroot -w /var/www/certbot -d <site>
```

Select the application images in `.env` before running Compose. The setup
preflight rejects malformed digest references and stale TLS renders on staging
or production. On an initialized host, start the app
and validate the new Nginx config before restarting or reloading the edge.

```sh
./scripts/setup-commons.sh standard render-edge
./scripts/setup-commons.sh standard preflight
./scripts/setup-commons.sh standard init
docker compose up -d --wait ringserver geoserve-ws wstunnel-server ehub-frontend
# Use exec when the bootstrap container already owns the edge address.
if [ -n "$(docker compose ps --status running -q nginx-proxy)" ]; then
  docker compose exec -T nginx-proxy nginx -t
else
  docker compose run --rm --no-deps nginx-proxy nginx -t
fi
docker compose up -d --wait nginx-proxy
docker compose exec nginx-proxy nginx -s reload
./scripts/setup-commons.sh standard verify --origin https://<site>
```

For managed renewals, schedule `./scripts/setup-commons.sh standard renew` as described above.
The health verification uses the host's normal TLS trust. It checks fresh
browser config, API readiness, and a GeoServe place lookup. Verify SSE,
DataLink, FDSNWS, and host services during acceptance.

### GeoServe

Commons previously built images from a sibling source checkout. The
[GitHub project](https://github.com/usgs/hazdev-geoserve-ws) is archived.
For missing default images, `standard deploy` fetches a fixed revision of
[USGS GeoServe](https://code.usgs.gov/ghsc/hazdev/hazdev-geoserve-ws/-/tree/029df631c89c525609f775aa4746ddb245865d7c)
into a temporary checkout. The database and JSON API use the two targets in
`scripts/Dockerfile.geoserve`. Public base images avoid the upstream private
documentation build dependencies. The local web image serves the API only.

The current Commons build uses PostGIS on PostgreSQL 17. **Keep the
matching database image with any existing pgdata**, including older
PostgreSQL 13 installations. If the default DB image is missing and pgdata
is populated, deployment stops. Restore the matching image or set
`EHUB_GEOSERVE_DB_IMAGE` and `EHUB_GEOSERVE_WS_IMAGE` to compatible registry
references. Changing the server major version requires a planned migration.

`EHUB_GEOSERVE_DATA_DIR` defaults to `../hazdev-geoserve-ws/data`. A clean
install creates `dataload/` and `pgdata/`. No manual sibling checkout is
needed. The upstream PHP installer downloads datasets from
[USGS ScienceBase](https://www.sciencebase.gov/catalog/item/5a6f547de4b06e28e9caca43)
into temporary storage on first initialization. Allow outbound HTTPS and
enough temporary and persistent disk space. The load can take many minutes.
The service waits for PostgreSQL TCP readiness and the final check queries
an actual place near the test coordinates. A populated database skips
first-start initialization. Keep the original `PGDATA` setting and credentials.
The bind target follows that setting to support the legacy `postgresqsl`
spelling and the current `postgresql` path.

Use `docker compose ps -a` and `docker compose exec geoserve-db pg_isready -h 127.0.0.1`
to check progress. Older images can print credentials during initialization.
Keep logs private. If an import was interrupted, preserve pgdata, check
ScienceBase access and inspect the existing tables before restoring a
compatible backup or completing the incremental import. Never use a full
load as an automated retry. For source build failures, check that Git can
fetch the revision in `scripts/commons_install.py` and Docker can pull the
base images and reach Debian package repositories. Prebuilt overrides
skip the source build. Dep-test retains the optional `geoserve` profile.

### Integration checks after startup

Run `./scripts/setup-commons.sh standard check-integrations` to repeat the
advisory checks printed after deploy. Run on the Docker host. A failed probe
is marked unconfirmed and leaves services untouched. An observed listener or
process alone cannot establish end-to-end delivery.

| Check | What to complete or investigate |
| --- | --- |
| DataLink | Check the ringserver stream list. Compare the latest timestamp for an enrolled station with the sender and confirm authenticated writes in its connection logs. An existing stream may be historical. |
| AuthServer | Check for a configured AuthServer URL and a nonempty ringserver token file. Verify the backend URL and current credentials with a known station. Never paste tokens into logs. |
| SeedLink | The probe sends HELLO on ringserver's published port. Confirm fresh waveforms on a subscribed SeisComP station. |
| SeisComP picks and events | Check both messaging proxy systemd units on the host. See [proxy setup](../seiscomp-scripts/README.md). Match recent pick and event IDs against the hub and investigate rejected posts locally. |
| FDSNWS | Check the HTTPS event service version. Verify the host service, configured upstream and a known event query. |
| WSTunnel | A host TCP listener is one prerequisite. Follow the [bastion guide](../bastion/README.md), configure the managed route and restrictions, then verify an authorized enrolled device can connect. |

The checks do not submit data, enroll devices, authenticate with station
credentials or change host services.

## 6. Validation commands

CI runs three read-only scripts on pull requests and pushes to `dev`, `staging`, and `main`. After candidate images are published, manually dispatch CI with both pinned app images to exercise a disposable dep-test first install, repeat install, readiness, and event read. Run the static checks locally before opening a pull request:

```bash
bash .github/scripts/validate-compose.sh   # CI job "Compose config"
bash .github/scripts/validate-nginx.sh     # CI job "Nginx syntax"
bash .github/scripts/validate-static.sh    # CI job "Static checks"
```

| Script | What it checks |
| --- | --- |
| `validate-compose.sh` | Checks both rendered stacks, shared tags, component overrides, digest pins, backend environment parity and readiness. Both backends must depend on healthy PostgreSQL, with setup jobs outside Compose startup. |
| `validate-nginx.sh` | `nginx -t` on both config directories, in the image `docker-compose.yml` uses, with a throwaway certificate and placeholder upstream hosts, and no network. |
| `validate-static.sh` | LF line endings in git. The executable bit on `bastion/` and `ringserver-configs/` scripts. `bash -n` and shellcheck. Python and YAML syntax. No committed `.env` files, private keys, or real tunnel path secret. |

Local requirements: Bash, Docker with Compose v2.17+, and OpenSSL. Shellcheck runs from Docker if it isn't installed. The YAML check needs Python 3 with PyYAML, or yq, and is skipped locally if neither is present. On Windows, use Git Bash.

None of the three scripts read `.env`, use credentials, pull application images, or contact a server.

On a server, these read-only checks use the server's real `.env`:

```bash
bash .github/scripts/check-backend-image.sh --compose docker-compose.yml .env
docker compose config --quiet                 # prints nothing when the file and .env are valid
docker exec nginx-proxy nginx -t
```

`docker compose config` without `--quiet` prints the resolved secrets. Don't paste its output anywhere.

## 7. Expected health checks

Compose checks PostgreSQL connectivity and backend readiness. Run the following checks after each staging deployment or upgrade. Replace `<site>` with the site name, and `<PG_USER>` and `<PG_DATABASE>` with the values in `.env`.

| Service | Check | Expected |
| --- | --- | --- |
| All | `docker compose ps -a` | Long-running services `running`; `ehub-postgres` and `ehub-backend` `(healthy)`. `certbot` exits, because it only runs on demand. |
| `ehub-postgres` | `docker exec ehub-postgres pg_isready -h 127.0.0.1 -U <PG_USER> -d <PG_DATABASE>` | `accepting connections` |
| `nginx-proxy` | `docker exec nginx-proxy nginx -t`, then `curl -sI https://<site>/robots.txt` | "syntax is ok", then HTTP 200 |
| `ehub-frontend` | `curl -s -o /dev/null -w '%{http_code}\n' https://<site>/` | `200` |
| `ehub-backend` | `curl -fsS https://<site>/api/ready` | HTTP 200 with `ready: true` and `database`, `migrations`, and `schema` all `ok` |
| `ringserver` | `curl -s https://<site>/ringserver/id` | The ringserver ID text |
| `wstunnel-server` | `bastion-tunnel CHECK_WSTUNNEL --compose-dir <commons> --remote-port <port>` | See the [README](../README.md#wstunnel-troubleshooting-map); a plain HTTP request to port 7001 returns 400, as expected |
| FDSN web service (host) | `curl -s https://<site>/fdsnws/event/1/version` | A version string |
| `geoserve-ws`, `geoserve-db` | `docker compose ps` and the backend log | `running`; no geoserve errors in the backend log |

A 503 from `/api/ready` identifies a database, migration, or schema problem. Inspect the response and `docker compose logs --tail 50 ehub-backend` before accepting the deployment.

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `nginx: [emerg] host not found in upstream "ehub-backend"` | Nginx looks up upstream names at start, and the container isn't running. | Start the frontend and backend first, then `docker compose up -d nginx-proxy`. |
| Nginx exits with `cannot load certificate` | No certificate for the configured site name. | Issue the certificate, or fix the path in the Nginx config on the host. |
| 413 on report image upload | Nginx's default 1 MB request limit is lower than the app's 5 MB limit (audit F1). | Pending an approved config change. |
| 502 on `/api/` | Backend crashed or is still starting. | `docker logs ehub-backend`. A common cause is `UPLOAD_DIR must be configured when NODE_ENV=production`. |
| `external volume "ehub-postgres-data" not found` | New host. | `docker volume create ehub-postgres-data`. Only do this on a host that has no data yet. |
| `required variable PG_PASSWORD is missing a value` | `.env` lacks a `PG_*` value. | Fill in `PG_DATABASE`, `PG_USER` and `PG_PASSWORD` (section 3). |
| Standard Compose reports that a backend service has neither an image nor a build context | No backend selection is configured. | Set `EHUB_RELEASE`, `EHUB_APP_TAG` or `EHUB_BACKEND_IMAGE` and repeat the preflight in section 4. |
| Schema setup fails with `Missing script: "db:pg:migrate"` | The selected backend image predates PostgreSQL. | Select a PostgreSQL backend image and rerun schema setup. |
| `up --wait` fails and `/ready` reports pending migrations | Schema setup has not run for this image. | Stop the backend, run `migrate-schema` for the chosen stack, then start it again. |
| `password authentication failed for user …` | `PG_USER` or `PG_PASSWORD` changed after the volume was first created; they only apply to an empty volume. | Restore the original values in `.env`, or change the password inside PostgreSQL (`ALTER USER`) to match. |
| Backend log: `relation "…" does not exist` | Migrations didn't run: the schema setup step was skipped, or the selected image expects a newer schema. | Stop the backend, then run `./scripts/setup-commons.sh standard migrate-schema` and check its output. |
| `Pool overlaps with other one on this address space` | An existing Docker network overlaps the stack subnet. | Use `docker network ls` and `docker network inspect` to identify the overlap. Remove a leftover network only after confirming that it has no containers and is no longer needed. |
| `The container name "/ehub-backend" is already in use` | A second project, or a changed project name, on the same host. | Use the original checkout directory and project name. |
| Ringserver: `permission denied` or `/bin/bash^M: bad interpreter` | `entrypoint.sh` lost its executable bit, or was checked out with CRLF. | CI checks both. On the host: `git config core.autocrlf false`, then `git checkout -- ringserver-configs/entrypoint.sh` and `chmod +x` it. |
| Compose warns `The "X" variable is not set` | `.env` is missing a variable. | Compare with `.env.example`. |
| GeoServe build fails | Source or base image unavailable. | Check upstream access or select compatible prebuilt images. |
| Tunnel `Permission denied (publickey)`, or sender 404/504/429 errors | Bastion SSH or WSTunnel setup. | Follow the [README checklist](../README.md#new-server-tunnel-setup-checklist) and [troubleshooting map](../README.md#wstunnel-troubleshooting-map). |

## 9. Restoring a known-good configuration and pinned images

Use this when a configuration or image change has to be undone. Exercising it on staging belongs to the automated deployment task.

### Before any change: record the baseline

Store the record outside the repository directory, where only operators can read it. Don't paste `.env` contents into tickets or chat.

```bash
cd <commons checkout>
git rev-parse HEAD                                   # configuration commit
git status --short                                   # local edits that git doesn't hold
for c in ehub-frontend ehub-backend ringserver nginx-proxy ehub-postgres geoserve-db geoserve-ws wstunnel-server; do
  img="$(docker inspect --format '{{.Image}}' "$c")"
  echo "$c $img $(docker image inspect --format '{{json .RepoDigests}}' "$img")"
done
mkdir -p -m 700 ~/ehub-backups
install -m 600 .env ~/ehub-backups/env-$(date +%Y%m%d-%H%M)   # private copy of .env
docker compose exec -T ehub-backend npm run --silent db:pg:status   # applied migrations
(umask 077; docker exec ehub-postgres pg_dump -U <PG_USER> -d <PG_DATABASE> -Fc \
  > ~/ehub-backups/pg-$(date +%Y%m%d-%H%M).dump)              # database backup
```

The database backup holds user accounts. Keep it with the same care as `.env`.

Also copy any `https_data/nginx.d/*.local*` override and any local edit to the tracked Nginx config, because git doesn't hold the real tunnel path secret.

### Roll back

1. **Configuration.** Check out the recorded commit: `git checkout <commit>`, or a release tag once tags exist. If the release changed `.env`, restore the private `.env` copy.
2. **Images.** Set `EHUB_FRONTEND_IMAGE`, `EHUB_BACKEND_IMAGE` and `EHUB_RINGSERVER_IMAGE` in `.env` to the recorded `image@sha256:` references. Never use a moving tag such as `latest`.
3. **Validate before applying:** `docker compose config --quiet`, and for an Nginx-only change, `docker exec nginx-proxy nginx -t`.
4. **Apply** to the affected services only:
   - Images or `.env`: `docker compose pull <services>`, then `docker compose up -d <services>`.
   - Nginx config only: `docker exec nginx-proxy nginx -s reload`.
5. **Verify** with section 7 and record what was restored and why.

Rolling back configuration and images does not roll back data. If a release changed the database or the upload directory, restoring it needs a backup taken before the release. An older backend image runs against a newer schema only if the newer migrations kept it compatible; otherwise undo them first (section 10) or restore the database backup.

## 10. Backend database (PostgreSQL)

The backend stores its data in PostgreSQL 18 with PostGIS 3.6 (`postgis/postgis:18-3.6`), in the `ehub-postgres` service (`ehub-postgres-dep-test` in the deployment-test file). The database is reachable only on the Compose network. Schema and rules: the backend's `POSTGRES.md` and `DB_SCHEMA.md`.

### First install and normal startup

From the Commons directory, configure `.dep-test.env` or `.env` first. Select the same candidate application images in both stacks when checking a rollout.

```bash
# Quick pre-deployment check
./scripts/setup-commons.sh dep-test init
docker compose --env-file .dep-test.env -f docker-compose.dep-test.yml \
  up -d --wait nginx-proxy-dep-test ringserver-dep-test

# Standard Commons, after stopping dep-test
./scripts/setup-commons.sh standard init
docker compose up -d --wait nginx-proxy ringserver geoserve-db geoserve-ws wstunnel-server
```

Set `EHUB_DEPLOYMENT_ENV` before setup. For existing deployments, move
`REACT_APP_GA_MEASUREMENT_ID_DEV` to `REACT_APP_GA_MEASUREMENT_ID` only if
analytics should be enabled on that host. Use `REACT_APP_BACKEND` or
`REACT_APP_RINGSERVER_WS` for explicit dep-test overrides. Recreate the
frontend container after changing runtime settings. Test the same frontend
digest in dep-test and with standard Commons staging and production-like
settings. Record the compatible Commons revision, backend and frontend
digests, and previous working revision and digests for rollback.

Run the startup command only after setup succeeds. `init` prepares the upload directory, creates or reuses the stack's PostgreSQL volume, waits for PostgreSQL, and runs Knex from the selected backend image. It checks upload access as the image's default user. It changes only the directory itself when permissions need repair. Review existing nested file permissions separately if a restored mount uses a different owner.

For a routine restart, repeat only the applicable Compose startup command. For a backend image upgrade, follow the upgrade procedure below. If startup fails with pending migrations, stop the backend, run schema setup, then retry `up --wait`.

Dep-test verifies the app path through nginx, the backend, PostgreSQL, and ringserver. Check GeoServe, WSTunnel, and host integrations in standard Commons. The app startup command leaves the legacy MongoDB service and on-demand Certbot outside this run.

When moving from a revision with startup helpers, run `down` with the old Compose file before switching revisions. If you have already switched, use the applicable command below to remove the old helper containers as orphans. Run these from the same Compose project used to start the stack. The external database volumes are retained.

```bash
docker compose --env-file .dep-test.env -f docker-compose.dep-test.yml \
  --profile legacy-mongodb down --remove-orphans

docker compose --profile legacy-mongodb down --remove-orphans
```

### Operations

Run these from the Commons checkout. Use `exec` on the running backend rather than `docker compose run`: a `run` container would request the backend's fixed IP, which the running backend already holds.

| Task | Command |
| --- | --- |
| Migration status | `docker compose exec ehub-backend npm run db:pg:status` |
| Undo the last migration batch | `docker compose exec ehub-backend npm run db:pg:rollback`. Only as part of an approved rollback: a `down` migration can drop tables and their data. |
| SQL shell | `docker exec -it ehub-postgres psql -U <PG_USER> -d <PG_DATABASE>` |
| Backup | See section 9. |
| Restore a backup | With `ehub-backend` stopped, replace the database with an empty one and restore into it:<br>`docker exec ehub-postgres dropdb -U <PG_USER> <PG_DATABASE>`<br>`docker exec ehub-postgres createdb -U <PG_USER> <PG_DATABASE>`<br>`docker exec -i ehub-postgres pg_restore -U <PG_USER> -d <PG_DATABASE> --no-owner --exit-on-error < <file>.dump`<br>Don't restore over the existing database with `pg_restore --clean`: it only drops what the backup contains, so tables a newer migration added stay behind, and the next upgrade fails with `relation "…" already exists`. |
| Test data (**deployment test only**) | `docker compose -f docker-compose.dep-test.yml exec -e NODE_ENV=development earthquake-hub-backend-dep-test node scripts/seed-dev-data.js`. It adds test accounts with a known password, so **never** run it on production. The script refuses `NODE_ENV=production`; the override is only for test stacks. |

`deploymentTesting/mongodb/import_data.sh` loads test data into MongoDB only; it doesn't apply to the PostgreSQL backend.

### Upgrading the backend image

Use this to move a running host from one PostgreSQL backend image to a newer one. The first move from MongoDB is the production cutover ([below](#moving-production-off-mongodb)), not this.

The API is down from step 2 until step 5 passes, so plan a maintenance window. The site's pages still load; their data requests fail until then. Replace `<PG_USER>` and `<PG_DATABASE>` with the values in `.env`.

1. **Record and pin.** Record the baseline (section 9, "Before any change"), including the current `EHUB_BACKEND_IMAGE`. Set `EHUB_BACKEND_IMAGE` in `.env` to the candidate's recorded reference, then check and pull it:

   ```bash
   bash .github/scripts/check-backend-image.sh
   docker compose config --quiet
   docker compose pull ehub-backend
   ```

2. **Stop writes.** `docker compose stop ehub-backend`. The backend is the only service that writes to `ehub-postgres`, and its scheduled jobs run inside it, so nothing writes to the database after this.
3. **Back up, then prove the backup restores.** Take the backup with no writes in flight, and restore it into a scratch database:

   ```bash
   (
     set -e
     umask 077
     backup=$(mktemp ~/ehub-backups/pg-XXXXXXXX.dump)
     scratch=ehub_restore_check_$$
     docker exec ehub-postgres pg_dump -U <PG_USER> -d <PG_DATABASE> -Fc > "$backup"
     docker exec ehub-postgres createdb -U <PG_USER> "$scratch"
     docker exec -i ehub-postgres pg_restore -U <PG_USER> -d "$scratch" --no-owner --exit-on-error < "$backup"
     docker exec ehub-postgres dropdb -U <PG_USER> "$scratch"
     echo "Verified backup: $backup"
   )
   ```

   Continue to step 4 only after the command succeeds and prints the verified backup path. On failure, leave the backend stopped and investigate before retrying this step. The candidate image is already selected, so continue only once the verified backup exists and the schema state is known.
4. **Migrate with the candidate, on its own.**

   ```bash
   ./scripts/setup-commons.sh standard migrate-schema
   ```

   It prints the migrations it applied (`Batch N run: …`), or `Already up to date`, and must exit with `0`. If it doesn't, go to "If a step fails". The backend is still stopped, so nothing has run against the partly changed schema.
5. **Start the backend and check it.** Run `docker compose up -d --wait ehub-backend` and verify the database, migration exit code, backend health, and proxied `/api/ready` response in section 7.
6. **Record** the new image reference, the backup file and the result with the release.

**If a step fails**

- **Step 4 exits non-zero.** Review the setup command output. Knex runs a batch in one transaction, so a failed batch normally changes nothing, but a migration that opts out of transactions (`exports.config = { transaction: false }`) can leave part of its change behind. Don't start the old backend until you've restored. Restore the step 3 backup into an empty database (Operations, "Restore a backup"), set `EHUB_BACKEND_IMAGE` back to the recorded previous reference, and run steps 4 and 5 with it. Step 4 should then print `Already up to date`.
- **Step 5's checks fail.** `docker compose stop ehub-backend`, then do the same: restore the step 3 backup into an empty database, set the previous image, and run steps 4 and 5. Restoring discards anything written since step 5 started, so decide quickly.
- **Can't restore** (no verified backup): leave the backend stopped and escalate. Don't start either image against a schema whose state isn't known.

### One-time MongoDB data copy

Prepare the PostgreSQL schema first. Keep the target API and other writers stopped before applying the copy. Keep the MongoDB source stable throughout the operation. For a target with data you need to keep, back it up and verify the restore before applying the copy.

```bash
# Dep-test uses its existing legacy volume.
docker compose --env-file .dep-test.env -f docker-compose.dep-test.yml up -d mongodb-dep-test
./scripts/migrate-mongodb-to-postgres.sh dep-test plan
./scripts/migrate-mongodb-to-postgres.sh dep-test apply

# Standard Commons uses its own legacy and PostgreSQL volumes.
docker compose up -d mongodb
./scripts/migrate-mongodb-to-postgres.sh standard plan
./scripts/migrate-mongodb-to-postgres.sh standard apply
```

Run only the block for your chosen stack. The copy command checks the running database mounts and network. It downloads the pinned backend revision and builds a temporary runner on first use, so that run needs access to GitHub, the image registry, and npm. The runner uses the Commons network and does not require a database port on the host.

Review baseline counts and the accounts-and-devices dry-run skips before applying. The later steps depend on rows copied by earlier steps. An apply failure tells you which step last completed. Review the copy output before retrying against the same source. If recovery requires a restore, keep the target backend stopped and restore the verified backup into an empty database using the database operations above.

After the copy, reconcile skips and counts, check preserved legacy IDs and relationships, and verify that Commons serves a copied event. Keep the original MongoDB volume through verification. Production cutover is a separate operation and still needs review of the open data issues in the [backend migration findings](https://github.com/UPRI-earthquake/earthquake-hub-backend/blob/dev/docs/e2e/E2E_RESULTS.md#findings).
