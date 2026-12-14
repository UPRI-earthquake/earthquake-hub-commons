# SeisComP Scripts

This directory contains host-side SeisComP helper scripts used by the
Earthquake Hub deployment.

## Host proxy setup

Use the existing SeisComP installation and the dedicated runtime user.
Set the path, user, and the private Commons backend origin explicitly. The
public Nginx route blocks pick/event submissions. When staging consumes a
deployed SeedLink upstream, its proxy destination must still be the staging
backend. The selected Python executable must match the installed SeisComP SDK.

```sh
export SEISCOMP_ROOT=/opt/seiscomp
export SEISCOMP_SERVICE_USER=sysop
export SEISCOMP_HUB_API_ORIGIN=http://<private-hub-api>:5000
# Optional for installations that use a specific SDK-compatible interpreter.
# export SEISCOMP_PYTHON=/usr/bin/python3
./seiscomp-scripts/install-services.sh --check
./seiscomp-scripts/install-services.sh --apply
```

The apply step installs dependencies, saves the old unit files, and enables
and restarts both proxy services. Run it from a persistent checkout during
the host maintenance window. Record the backup directory printed by the
installer. Verify both unit states, a known SeedLink stream, pick and event
delivery to the intended backend, and an FDSNWS read for a known NSLC and UTC
window. Use the backend and proxy logs without sharing payloads or credentials.

## Archive host check

Identify the current archive writer, exported filesystem, mountpoint, and
access mode with the storage operator. The documented archive writer and its
unit must be confirmed on the host before replacing them. On the SeisComP
host, check the exact mount identity before enabling a writer or using an
archive as an FDSNWS source:

```sh
./scripts/check-archive-mount.sh /mnt/<archive> '<storage-host>:<export>' ro
```

Use `rw` for the authorized archive writer. Keep staging read-only or
non-archiving unless a separate staging write target is approved. When
installing a new writer unit, couple it to the verified mount and separately
test a known historical FDSNWS window, recent archive freshness, and storage
capacity. The mount check reads the kernel mount table and can run before
any service changes.

## Auto Inventory Import

`inventory_import.py` imports Raspberry Shake StationXML metadata into a
SeisComP inventory pool and creates the matching station binding key file.
It uses supported SeisComP CLI tools rather than editing SeisComP internals.

Supported first milestone:

- one station per command or conservative CSV batch mode
- Raspberry Shake `AM.*` stations
- default UPRI bindings
- local StationXML files or direct download from the Raspberry Shake FDSN
  station service
- dry-run validation
- compare/diff reporting for metadata refresh checks
- backups before replacement

The importer does not upgrade SeisComP and does not restart running SeisComP
modules.

### Configuration

Copy the example config and edit it for the host:

```sh
cp inventory_import.env.example inventory_import.env
```

At minimum, set:

```sh
SEISCOMP_ROOT=/home/sysop/seiscomp
```

CLI arguments override values from `inventory_import.env`.

### Binding Template

The default AM/Raspberry Shake binding template is:

```txt
inventory-bindings/rshake-am-ehz.key
```

It generates station keys such as:

```txt
$SEISCOMP_ROOT/etc/key/station_AM_R1382
```

with these binding references:

```txt
# Binding references
global:AM_EHZ
scautopick:default
seedlink:UPRI
slarchive:two-week
slmon:default
```

### Usage

Import from a StationXML file already available on the host:

```sh
./inventory_import.py \
  --network AM \
  --station R1382 \
  --source-file /path/to/AM.R1382.stationxml
```

Download StationXML from the configured FDSN station service:

```sh
./inventory_import.py --network AM --station R1382
```

Run without changing active SeisComP files:

```sh
./inventory_import.py --network AM --station R1382 --source-file /path/to/AM.R1382.stationxml --dry-run
```

Production-safe validation on the deployment server:

```sh
./inventory_import.py --network AM --station R1382 --production-dry-run --seiscomp-root /home/seismin/seiscomp
```

Compare generated metadata against the current imported inventory:

```sh
./inventory_import.py --network AM --station R1382 --compare-only --show-diff
```

Diff output is capped by default. Use `--max-diff-lines 0 --max-diff-chars 0`
only when you need the full generated XML diff.

Refresh an existing station after reviewing the diff:

```sh
./inventory_import.py --network AM --station R1382 --refresh --force
```

Make full inventory pool validation fatal:

```sh
./inventory_import.py --network AM --station R1382 --source-file /path/to/AM.R1382.stationxml --strict-pool-check
```

Skip the full inventory pool check for quieter routine dry runs:

```sh
./inventory_import.py --network AM --station R1382 --production-dry-run --skip-pool-check
```

Replace existing inventory/key files after review:

```sh
./inventory_import.py --network AM --station R1382 --source-file /path/to/AM.R1382.stationxml --force
```

Batch dry run from CSV:

```sh
./inventory_import.py --batch-file stations.csv --dry-run
```

Batch apply requires explicit confirmation:

```sh
./inventory_import.py --batch-file stations.csv --batch-apply
```

CSV format:

```csv
network,station,location,source_file,binding_template
AM,R1382,00,,
AM,R40BD,00,/home/seismin/metadata/AM.R40BD.stationxml,
```

Skip the final `seiscomp update-config` commands:

```sh
./inventory_import.py --network AM --station R1382 --source-file /path/to/AM.R1382.stationxml --skip-apply
```

### What The Importer Does

1. Resolves the SeisComP installation root.
2. Checks for `import_inv`, `scinv`, and `seiscomp`.
3. Reads or downloads StationXML metadata.
4. Validates that the XML contains the requested network/station.
5. Converts StationXML using:

```sh
import_inv fdsnxml input.stationxml output.xml
```

6. Runs `scinv check` on the converted XML.
7. Builds a temporary staged inventory pool and runs `scinv check` against it.
8. Runs `scinv sync --test` against the staged inventory pool if the staged
   pool check passes, unless `--skip-sync-test` is set.
9. Writes the converted inventory XML to:

```txt
$SEISCOMP_ROOT/etc/inventory/AM.R1382.00.MULTI.xml
```

10. Writes the station key to:

```txt
$SEISCOMP_ROOT/etc/key/station_AM_R1382
```

11. Runs:

```sh
seiscomp --wait 30 update-config inventory
seiscomp --wait 30 update-config
```

The second command is skipped when `RUN_FULL_UPDATE_CONFIG=false` or
`--no-full-update-config` is set.

### Safety Behavior

- Existing files are not replaced unless `--force` is set.
- Existing matching files are left unchanged.
- Replaced files are backed up with a `.bak-YYYYMMDD-HHMMSS` suffix.
- Active SeisComP files are not touched until conversion and validation pass.
- `--dry-run` performs validation and reports planned file changes.
- `--production-dry-run` is an alias for a server-safe dry run.
- `--compare-only` generates and compares output without writing or applying.
- The converted station file must pass `scinv check`.
- Full inventory pool validation is advisory by default because existing
  deployments can have unrelated legacy inventory warnings or conflicts. Use
  `--strict-pool-check` to make full-pool issues fatal.
- Full validation output is suppressed by default for readability. Use
  `--verbose` to print SeisComP command output.
- Batch mode requires `--dry-run`, `--compare-only`, or explicit
  `--batch-apply`.

### Operational Notes

Run imports from a maintenance shell on the SeisComP host. The command must be
able to write to `$SEISCOMP_ROOT/etc/inventory` and `$SEISCOMP_ROOT/etc/key`.

The script updates SeisComP configuration, but it does not restart running
modules. If the new station is not picked up by running services after
`update-config`, restart the affected modules during a maintenance window, for
example:

```sh
seiscomp restart seedlink slarchive slmon scautopick
```

The importer has been designed for the current SeisComP 6.x command set. Major
SeisComP upgrades should re-validate this workflow before production use.

See `RUNBOOK-seiscomp-inventory-import.md` for the recommended production
workflow.
