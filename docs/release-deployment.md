# Deploy approved Earthquake Hub images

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
includes the release helper. The commands below assume `/opt/ehub/commons`.
If Commons is installed elsewhere, adjust both paths in the service unit and run
the setup commands from the actual checkout. Keep the existing Compose project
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

Keep `/etc/ehub` administrator-owned with mode `0700` and its config and
credential files at `0600`. The service uses the local Docker socket and runs
with Docker administrative access. Run the manual release commands below with
the same account as the service so they share the Commons operation lock.

If the VM cannot reach its own staging hostname through the public IP, but
HTTPS works through local Nginx, use the local edge check:

```sh
./scripts/setup-commons.sh standard verify \
  --origin https://staging-earthquake.up.edu.ph --local-edge
```

Set `"verify_local_edge": true` in `/etc/ehub/deploy.json` to use the same
check during deployment and recovery. This mode requires curl 7.84 or newer.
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
sudo -H ./scripts/setup-commons.sh standard release plan
```

The next command replaces any changed app container and may interrupt the
staging site briefly. Use the exact fingerprint printed by `plan`. A frontend
update pulls and replaces only `ehub-frontend`, then checks the running digests,
runtime configuration, API readiness, and GeoServe.

```sh
sudo -H ./scripts/setup-commons.sh standard release apply --approve <fingerprint>
sudo -H ./scripts/setup-commons.sh standard release plan
```

The second plan should show an empty `services_to_update` list. Test events
and SSE, station status and waveforms, and login after a representative update.
Exercise rollback on staging with a controlled candidate that fails verification
and check that the previous pinned frontend becomes healthy again.

The timer authorizes future approved staging records to replace the staging
frontend. Install and enable it only after the manual deployment and rollback
exercise pass.

```sh
sudo install -m 0644 deploy/systemd/ehub-release.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/ehub-release.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start ehub-release.service
sudo journalctl -u ehub-release.service -n 50 --no-pager
sudo systemctl enable --now ehub-release.timer
systemctl list-timers ehub-release.timer
```

Publish another approved frontend-only record to exercise the timed path.
Check the journal and verify that the deployed digest matches the record.

The helper appends a managed image-pin block to the end of `.env`, so later
Compose commands use the applied digests. If you change pins manually, pause
the timer and update the assignments in that block. Keep it at the end of
the file. The helper stores the previous pins and attempt status in
`/etc/ehub/release-state.json`. A failed deployment restores and verifies the
previous pair and suppresses repeat attempts for the same approved record.
If recovery needs an operator, inspect the journal, resolve the failure, and
run `sudo -H ./scripts/setup-commons.sh standard release recover`.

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
