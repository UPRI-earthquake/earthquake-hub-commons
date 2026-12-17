# Deploy approved Earthquake Hub images

## Follow image tags on development or staging

For scheduled updates from GHCR, configure the app tag directly on the host.
This mode reads the selected image tags without a Commons release-record PR.
The Docker host needs Buildx and credentials that can read the selected GHCR
images. Start with the running app images pinned by digest in the local
`.env`, so the updater has an exact rollback target.

Install this as `/etc/ehub/deploy.json` on staging. Use the Compose project
and HTTPS origin already configured on the VM.

```json
{
  "environment": "staging",
  "tag": "staging",
  "services": ["ehub-frontend", "ehub-backend"],
  "project": "ehub-staging",
  "origin": "https://staging-earthquake.up.edu.ph",
  "verify_local_edge": true
}
```

The `tag` accepts `dev`, `staging`, `latest`, `stable`, or another valid
Docker tag. The `services` list defaults to both app services. Omit
`ehub-backend` from the list to follow only frontend updates. A host previously
configured with `channel` must replace that key with `tag`. The `plan` command
resolves the configured tags and shows the selected digests before any changes.

From the installed Commons checkout, run the following as the service account:

```sh
./scripts/setup-commons.sh standard release plan
./scripts/setup-commons.sh standard release poll
```

The poll command can briefly interrupt the changed app services. It resolves
the selected tags, pulls every changed app image by digest before recreating
any app container, and verifies the result. Failed activation or health
verification restores the previous image pins. If the tags move independently,
the next poll picks up the later change.

Install the [systemd service and timer](#install-the-systemd-timer) using Commons
setup. Test an update and a rollback before enabling the timer. Give the
deployment account access to the host config, private state directory, registry
credentials, and Docker socket. Use the same account for manual runs and the
service so they share the Commons operation lock.

For coordinated promotions or PostgreSQL migrations, stop
`ehub-release.timer` before changing the tags and wait for any running
`ehub-release.service` to finish. Promote both images before manually running
the service for a coordinated update. For a schema change, follow the
[backend upgrade procedure](deployment-runbook.md#upgrading-the-backend-image).
Verify the result before starting the timer again. Image rollback restores
containers and image pins. Database recovery uses the verified database backup.

Optional cleanup is available on a dedicated Docker host. Set
`"prune_dangling_after_hours": 168` to prune dangling images built more than
seven days ago after a verified update. Cleanup applies across the host. The
helper first tags the previous images locally so they remain available for
rollback. Leave this key unset to keep cleanup separate.

Production can use the same `tag` and `services` settings. Run `plan` and then
`apply --approve YOUR_FINGERPRINT` after confirming the approved digests. Add
`--allow-backend` for an operator-reviewed backend update compatible with the
current PostgreSQL schema. The updater restricts polling to staging and
development.

## Use an approved release record

One Commons command deploys image pairs from three release channels. `staging`
reads `deploy/channels/staging.json` from the protected `staging` branch.
Production reads `latest.json` or `stable.json` from protected `main`.
These records contain exact GHCR digests. The existing GHCR tag policy applies
independently.

## Publish the staging record

1. Pick a compatible pair from successful app CI. Run both existing staging
   promotion workflows in dry-run mode and then run the approved live promotions.
   Compare the two recorded `sha-COMMIT` digests with the promoted `:staging`
   digests before approving the release-record PR. Include both workflow links
   and both digests in the PR.
2. Review and merge `deploy/channels/staging.json` into protected `staging`.
   Use the [release record format](../deploy/channels/README.md). The record's
   `commons_revision` is the exact tested Commons commit installed on the VM.
   It can precede the record PR, since the script reads the record separately.
3. For the first automation exercise, publish a frontend update compatible with
   the backend already running on staging. A backend update has its own review
   and recovery requirements below.

## Configure the staging VM

Start from a working [standard staging installation](deployment-runbook.md#5-staging-isolation).
Confirm DilNet/VPN access, valid TLS, the correct Compose project, and both
running app images pinned by digest in the host's `.env`. Verify the stack
with `./scripts/setup-commons.sh standard verify --origin https://staging-earthquake.up.edu.ph`.
Use an administrator-controlled Commons checkout at the reviewed commit that
includes the release helper. Run the setup commands from the actual checkout.
The installer uses that path automatically. Keep the existing Compose project
and checkout directory for the running stack.

Install the following as `/etc/ehub/deploy.json`. Replace `ehub-staging` with
the actual Compose project name if it differs.

```json
{
  "environment": "staging",
  "channel": "staging",
  "project": "ehub-staging",
  "origin": "https://staging-earthquake.up.edu.ph"
}
```

Keep the deployment account's config directory private with mode `0700`
and its config and credential files at `0600`. The service uses the local Docker socket and runs
with Docker administrative access. Run the manual release commands below with
the same account as the service so they share the Commons operation lock.

If the VM cannot reach its own staging hostname through the public IP, but
HTTPS works through local Nginx, use the local edge check:

```sh
./scripts/setup-commons.sh standard verify \
  --origin https://staging-earthquake.up.edu.ph --local-edge
```

Set `"verify_local_edge": true` in `/etc/ehub/deploy.json` to use the same
check during deployment and recovery. This mode requires curl.
Only the health requests use loopback. The hostname and certificate are
still validated against the configured HTTPS origin. Check site access
separately from a DilNet/VPN client.

For a private Commons repository, add `"github_token_file": "/etc/ehub/github-token"`
to the config and provision a token with read access to Commons contents.
For private GHCR images, authenticate Docker as the service account with a
registry credential that can pull the two app images. The GitHub contents
credential and the GHCR pull credential can be provisioned and rotated
independently. The VM needs outbound HTTPS access to GitHub and GHCR.

## Verify and enable staging polling

From the Commons checkout, inspect the approved record, target services, and
approval fingerprint.

```sh
./scripts/setup-commons.sh standard release plan
```

The next command replaces any changed app container and may interrupt the
staging site briefly. Use the exact fingerprint printed by `plan`. A frontend
update pulls and replaces only `ehub-frontend`, then checks the running digests,
runtime configuration, API readiness, and GeoServe.

```sh
./scripts/setup-commons.sh standard release apply --approve YOUR_FINGERPRINT
./scripts/setup-commons.sh standard release plan
```

The second plan should show an empty `services_to_update` list. Test events
and SSE, station status and waveforms, and login after a representative update.
Exercise rollback on staging with a controlled candidate that fails verification
and check that the previous pinned frontend becomes healthy again.

## Install the systemd timer

Once standard Commons is running, install the updater units through the setup
command. This writes the host unit files and reloads systemd. Starting or enabling
the timer requires a separate systemctl command.

```sh
sudo ./scripts/setup-commons.sh standard install-release-timer
```

The service runs as the Commons checkout owner by default. Use
`--service-user ACCOUNT` to select a different deployment account and
`--config /path/to/deploy.json` for a different config location. That account
must be able to manage Docker and read the Compose and release config, and must
be able to write the rollback state and image pins. If `/etc/ehub` is private
and root-owned, grant the selected account access or point the service to its
private config directory. Stop the timer and let any active update finish
before reinstalling units.

Starting the service can replace app containers according to the host config.
Run it once, check its journal, and exercise rollback before enabling polling.

```sh
sudo systemctl start ehub-release.service
sudo journalctl -u ehub-release.service -n 50 --no-pager
sudo systemctl enable --now ehub-release.timer
systemctl list-timers ehub-release.timer
```

Exercise the timed path by promoting another image to the configured tag, or
publishing another approved frontend-only record in release-record mode. Check
the journal and verify the deployed digest.

The helper appends a managed image-pin block to the end of `.env`, so later
Compose commands use the applied digests. If you change pins manually, pause
the timer and update the assignments in that block. Keep it at the end of
the file. The helper stores the previous pins and attempt status in
`/etc/ehub/release-state.json`. A failed deployment restores and verifies the
previous pair and suppresses repeat attempts for the same approved record.
If recovery needs an operator, inspect the journal, resolve the failure, and
run `./scripts/setup-commons.sh standard release recover` as the service account.

## Use the same command in production after approval

Set the production host config to `environment: production`, its actual Compose
project and HTTPS origin, and `channel: latest` or `channel: stable`. Record both
digests that passed staging and complete the separate production approval and
versioned release steps. Protect the production records on `main`. Run `plan`
and then `apply --approve <fingerprint>` after verifying the approved record,
production baseline, and recovery procedure. Production polling is disabled
by the command itself.

Backend changes require explicit operator confirmation with `--allow-backend`
after checking that the target schema and data are compatible with both the
new backend and rollback image. The helper recreates app containers and can
cause an API interruption. Use the existing
[backend upgrade procedure](deployment-runbook.md#upgrading-the-backend-image)
for releases that require migrations. Record and verify the database and image
recovery points before applying those releases.
