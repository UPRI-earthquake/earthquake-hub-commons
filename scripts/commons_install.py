"""New-host settings and provisioning for standard Commons."""
import os
from pathlib import Path
import pwd
import re
import secrets
import subprocess
import tempfile

import commons_edge as edge

ROOT = edge.ROOT
GEO_REPO = "https://code.usgs.gov/ghsc/hazdev/hazdev-geoserve-ws.git"
GEO_REV = "029df631c89c525609f775aa4746ddb245865d7c"
GEO_IMAGES = {
    "geoserve-db": "usgs/hazdev-geoserve-db:latest",
    "geoserve-ws": "usgs/hazdev-geoserve-ws:latest",
}
SECRETS = (
    "PG_PASSWORD", "DB_ADMIN_PASSWORD", "DB_PASS", "PASSWORD_RESET_TOKEN_KEY",
    "ACCESS_TOKEN_PRIVATE_KEY_WEB", "REFRESH_TOKEN_PRIVATE_KEY_WEB",
    "ACCESS_TOKEN_PRIVATE_KEY_DEVICE", "ACCESS_TOKEN_PRIVATE_KEY_BRGY",
    "REFRESH_TOKEN_PRIVATE_KEY", "REFRESH_TOKEN_PRIVATE_KEY_BRGY",
)


def init_env(args):
    target = ROOT / ".env"
    if target.exists():
        raise ValueError("Existing .env preserved. Edit it directly or restore its backup.")
    if not args.host or not re.fullmatch(edge.HOST, args.host):
        raise ValueError("Provide the site hostname with --host.")
    overrides = {}
    if args.client_host is not None:
        if not re.fullmatch(edge.HOST + r"(:[0-9]{1,5})?", args.client_host):
            raise ValueError("Provide a hostname and optional port with --client-host.")
        if ":" in args.client_host and not 1 <= int(args.client_host.split(":")[1]) <= 65535:
            raise ValueError("Invalid --client-host port.")
        overrides["W3_CLIENT_PROD_HOST"] = args.client_host
    if args.event_source is not None:
        if not re.fullmatch(edge.HOST, args.event_source):
            raise ValueError("Provide a hostname with --event-source.")
        overrides["EVENT_SOURCE_SERVER"] = args.event_source
    release = args.release or {"development": "dev", "staging": "staging"}.get(args.environment)
    if not release or not re.fullmatch(r"[\w][\w.-]{0,127}", release, re.ASCII):
        raise ValueError("Supply --release with an application tag. Production requires an explicit selection.")
    if args.acme_email and not re.fullmatch(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+", args.acme_email):
        raise ValueError("Check --acme-email.")
    values = {key: secrets.token_hex(32) for key in SECRETS}
    values.update(
        EHUB_DEPLOYMENT_ENV=args.environment, EHUB_RELEASE=release,
        PUBLIC_SITE_HOST=args.host, EHUB_NGINX_CONFIG_DIR="./https_data/nginx.generated",
        EHUB_TLS_MODE="http-01" if args.acme_email else "provided",
        EHUB_ACME_EMAIL=args.acme_email or "", POSTGRES_PASSWORD="${DB_ADMIN_PASSWORD}",
        TUNNEL_WSS_URL="wss://${PUBLIC_SITE_HOST}",
        PGDATA="/var/lib/postgresql/data/pgdata",
    )
    values.update(overrides)
    lines = []
    for line in (ROOT / ".env.example").read_text().splitlines():
        key = line.lstrip("# ").partition("=")[0]
        if key in values:
            line = key + "=" + values.pop(key)
        lines.append(line)
    if values:
        raise ValueError("Missing template entries: " + ", ".join(values))
    # A hard link publishes the complete 0600 file without overwriting a concurrent install.
    with tempfile.NamedTemporaryFile(dir=ROOT, mode="w", encoding="utf8") as tmp:
        tmp.write("\n".join(lines) + "\n")
        tmp.flush()
        os.link(tmp.name, target)
    print("Created private .env. Back it up and review mail, tunnel and storage settings before deploy.")


def install_release_timer(args):
    if os.geteuid() != 0:
        raise ValueError("Run standard install-release-timer with sudo to install systemd units.")
    try:
        account = pwd.getpwnam(args.service_user) if args.service_user else pwd.getpwuid(ROOT.stat().st_uid)
    except KeyError as error:
        raise ValueError("Specify an existing deployment account with --service-user.") from error
    config = args.config.resolve()
    if not all(re.fullmatch(r"/[a-zA-Z0-9/_.-]+", str(path)) for path in (ROOT, config)):
        raise ValueError("Use an absolute Commons and release config path with letters, numbers, /, _, ., or -.")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", account.pw_name):
        raise ValueError("Use a deployment account with a systemd-compatible user name.")

    service, timer = "ehub-release.service", "ehub-release.timer"
    status = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", service, timer],
        capture_output=True, text=True,
    )
    if status.returncode and not status.stdout.strip():
        raise ValueError("Could not contact the systemd system manager.")
    if {"active", "activating", "reloading", "deactivating"}.intersection(status.stdout.split()):
        raise ValueError("Stop ehub-release.timer and wait for the current release run before installing units.")

    source = ROOT / "deploy/systemd"
    with tempfile.TemporaryDirectory(prefix="commons-release-units-") as work:
        rendered_service = (source / service).read_text().replace(
            "Type=oneshot\n", f"Type=oneshot\nUser={account.pw_name}\n", 1
        ).replace("/opt/ehub/commons", str(ROOT)).replace("/etc/ehub/deploy.json", str(config))
        units = [Path(work) / name for name in (service, timer)]
        units[0].write_text(rendered_service)
        units[1].write_bytes((source / timer).read_bytes())
        subprocess.run(["systemd-analyze", "verify", *units], check=True)
        subprocess.run(["install", "-m", "0644", *units, "/etc/systemd/system/"], check=True)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print(f"Installed release units for {account.pw_name}.")
    print("To enable scheduled updates, run sudo systemctl enable --now ehub-release.timer.")


def geoserve_images(stack, inspect):
    # Build only missing defaults. Explicit registry references use normal pull policy.
    missing = [name for name, image in GEO_IMAGES.items()
               if stack.services[name]["image"] == image and not inspect("image", image)]
    if not missing:
        return
    if "geoserve-db" in missing:
        db = stack.services["geoserve-db"]
        mount = next(m for m in db["volumes"] if m["target"] == db["environment"]["PGDATA"])
        try:
            with os.scandir(mount["source"]) as entries:
                populated = any(entries)
        except PermissionError:
            populated = True
        if populated:
            raise ValueError("GeoServe pgdata already exists. Restore its matching image or specify "
                             "EHUB_GEOSERVE_DB_IMAGE before starting it.")
    print("Fetching USGS GeoServe source for missing images.", flush=True)
    # Keep the build context separate from host credentials and persistent database files.
    with tempfile.TemporaryDirectory(prefix="commons-geoserve-") as directory:
        def run(*args):
            subprocess.run(args, cwd=directory, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)

        try:
            run("git", "init", "-q")
            run("git", "fetch", "--depth=1", GEO_REPO, GEO_REV)
            run("git", "checkout", "-q", "--detach", GEO_REV)
        except (OSError, subprocess.CalledProcessError):
            raise ValueError("GeoServe checkout failed. Check Git and code.usgs.gov access, "
                             "or supply prebuilt EHUB_GEOSERVE_DB_IMAGE and EHUB_GEOSERVE_WS_IMAGE.")
        for name in missing:
            target = name.split("-")[-1]
            print(f"Building {name} from USGS {GEO_REV[:12]}.", flush=True)
            try:
                run("docker", "build", "--target", target, "-f", str(ROOT / "scripts/Dockerfile.geoserve"),
                    "-t", GEO_IMAGES[name], ".")
            except subprocess.CalledProcessError:
                raise ValueError(f"{name} build failed. Check upstream base image access and "
                                 "the GeoServe build instructions in the runbook.")


def check_backend(image, inspect):
    metadata = inspect("image", image)
    refs = (metadata or {}).get("RepoDigests") or []
    if "@" in image:
        refs = [image]
    if not refs:
        raise ValueError("Backend image lacks a registry digest. Pull the selected PostgreSQL image.")
    for ref in refs:
        result = subprocess.run(["bash", ".github/scripts/check-backend-image.sh"], cwd=ROOT,
                                env=dict(os.environ, EHUB_BACKEND_IMAGE=ref),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError("Backend failed the legacy image check. Select a PostgreSQL-compatible tag.")
