"""First deployment and host-scheduled renewal for standard Commons."""
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.error import URLError

import commons_edge as edge

ROOT = edge.ROOT
CURRENT = edge.GENERATED / "nginx.conf"
WWW = ROOT / "https_data/certbot/www"
CERTS = ROOT / "https_data/certbot/conf"
QUIET = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
IMAGES = "BACKEND FRONTEND NGINX POSTGRES WSTUNNEL GEOSERVE_DB GEOSERVE_WS RINGSERVER CERTBOT"
REQUIRED = """
EHUB_DEPLOYMENT_ENV PUBLIC_SITE_HOST PUBLIC_SITE_ORIGIN EHUB_NGINX_CONFIG_DIR
PG_DATABASE PG_USER PG_PASSWORD UPLOAD_DIR CLIENT_PROD_HOST BACKEND_PROD_HOST
W3_CLIENT_PROD_HOST BACKEND_PROD_PORT EVENT_SOURCE_SERVER FDSNWS_DATASELECT_URL
GEOSERVE_HOST GEOSERVE_PORT RINGSERVER_HOST RINGSERVER_PORT
ACCESS_TOKEN_PRIVATE_KEY_WEB REFRESH_TOKEN_PRIVATE_KEY_WEB PASSWORD_RESET_TOKEN_KEY
ACCESS_TOKEN_PRIVATE_KEY_DEVICE ACCESS_TOKEN_PRIVATE_KEY_BRGY REFRESH_TOKEN_PRIVATE_KEY
REFRESH_TOKEN_PRIVATE_KEY_BRGY DB_ADMIN_USER DB_ADMIN_PASSWORD DB_NAME DB_USER DB_PASS
DB_SCHEMA DB_ADMIN_DSN DB_DSN POSTGRES_PASSWORD DATALOAD_DIR PGDATA DB_LOAD_TYPE
"""


def fail(errors):
    if errors:
        raise ValueError("Deployment inputs need attention:\n - " + "\n - ".join(errors))


def inputs(action):
    errors = []
    if not (ROOT / ".env").is_file():
        errors.append("Create .env from .env.example")
    if not shutil.which("docker"):
        errors.append("Install Docker with Compose v2")
    fail(errors)
    if subprocess.run(["docker", "info"], **QUIET).returncode:
        errors.append("Check Docker daemon access")
    # Ask Compose to interpolate .env without stopping at the first required
    # variable in the real model. Never echo diagnostics containing input lines.
    keys = REQUIRED.split() + ["EHUB_" + name + "_IMAGE" for name in IMAGES.split()]
    keys.extend(["EHUB_ACME_EMAIL", "EHUB_GEOSERVE_DATA_DIR", "EHUB_TLS_MODE"])
    for prefix in ("TUNNEL_SCRIPT", "TUNNEL_REMOTE_ACTION"):
        keys.extend(prefix + suffix for suffix in (
            "_EXEC_MODE", "_SSH_KEY_PATH", "_SSH_KNOWN_HOSTS_PATH"))
    # Limit output to the selected keys. JSON preserves quoting and multiline values.
    fields = {key: "${" + key + ":-}" for key in keys}
    model = {"services": {"inputs": {"image": "scratch", "environment": fields}}}
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env", "-f", "-", "config", "--format", "json"],
        cwd=ROOT, input=json.dumps(model), text=True, capture_output=True,
    )
    if result.returncode:
        fail(errors + ["Check Docker Compose v2 and .env syntax"])
    env = json.loads(result.stdout)["services"]["inputs"]["environment"]
    for key in REQUIRED.split():
        value = env.get(key, "").strip()
        if not value or re.search(r"<[^>]+>", value) or value.lower() in ("change-me", "changeme"):
            errors.append(key)
    if env["DB_ADMIN_USER"] == "postgres" and env["DB_ADMIN_PASSWORD"] != env["POSTGRES_PASSWORD"]:
        errors.append("Match DB_ADMIN_PASSWORD and POSTGRES_PASSWORD for the GeoServe postgres user")
    for service in IMAGES.split():
        key = f"EHUB_{service}_IMAGE"
        if not re.fullmatch(edge.PINNED, env.get(key, "")):
            errors.append(key + " (approved repository@sha256 digest)")
    mode = env["EHUB_TLS_MODE"] or "provided"
    if mode not in ("provided", "http-01"):
        errors.append("EHUB_TLS_MODE must be provided or http-01")
    if mode == "http-01" and action == "deploy" and not re.fullmatch(
        r"[^\s@]+@[^\s@]+", env.get("EHUB_ACME_EMAIL", "")
    ):
        errors.append("EHUB_ACME_EMAIL")
    for name in ("options-ssl-nginx.conf", "ssl-dhparams.pem"):
        if not (CERTS / name).is_file():
            errors.append(name)
    if action == "deploy":
        if mode == "provided" and not (CERTS / "live").is_dir():
            errors.append("Provide fullchain.pem and privkey.pem under https_data/certbot/conf/live")
        if not os.access(ROOT / "ringserver-configs/entrypoint.sh", os.X_OK | os.R_OK):
            errors.append("Check ringserver entrypoint execute permission")
        if not (ROOT / "wstunnel-restrictions.yaml").is_file():
            errors.append("wstunnel-restrictions.yaml")
        for prefix in ("TUNNEL_SCRIPT", "TUNNEL_REMOTE_ACTION"):
            if env.get(prefix + "_EXEC_MODE") != "ssh":
                continue
            for suffix in ("_SSH_KEY_PATH", "_SSH_KNOWN_HOSTS_PATH"):
                key = prefix + suffix
                path = Path(env.get(key, ""))
                try:
                    relative = path.relative_to("/opt/upri/bastion")
                    if ".." in relative.parts or not (ROOT / "bastion" / relative).is_file():
                        errors.append(key)
                except ValueError:
                    errors.append(key)
        geo = ROOT / (env["EHUB_GEOSERVE_DATA_DIR"] or "../hazdev-geoserve-ws/data")
        try:
            if not (geo / "pgdata/PG_VERSION").is_file() and not any(
                item.is_file() for item in (geo / "dataload").rglob("*")
            ):
                errors.append("EHUB_GEOSERVE_DATA_DIR needs a dataset or initialized pgdata")
        except PermissionError:
            # PostgreSQL commonly owns a mode-0700 pgdata. Check as its
            # service user after validating the resolved image and mounts.
            pass
    fail(errors)
    return env


def check_services(stack, renew):
    errors = []
    running = set()
    names = ["nginx-proxy"] if renew else edge.RELEASE_SERVICES
    for name in names:
        service = stack.services[name]
        if "container_name" not in service:
            continue
        container = stack.container(name)
        if container:
            labels = container["Config"]["Labels"] or {}
            if any(labels.get("com.docker.compose." + key) != value for key, value in (
                ("project", stack.project), ("service", name), ("project.working_dir", str(ROOT))
            )):
                errors.append(f"{name} belongs to another deployment")
                continue
            if name == "nginx-proxy" and not any(
                m["Destination"] == "/etc/nginx/conf.d" and m["Source"] == str(edge.GENERATED)
                for m in container["Mounts"]
            ):
                errors.append("Existing nginx-proxy does not mount the managed configuration")
            if container["State"]["Running"]:
                running.add(name)
        ports = service.get("ports", [])
        if name == "wstunnel-server" and service.get("network_mode") == "host":
            if name in running:
                continue
            ports = [{"published": 7001}]
        for port in ports:
            number = int(port["published"])
            if name in running:
                bindings = container["NetworkSettings"]["Ports"].get(str(port.get("target")) + "/tcp")
                if any(int(b["HostPort"]) == number for b in bindings or []):
                    continue
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind((port.get("host_ip", ""), number))
                    sock.listen()
                except OSError:
                    errors.append(f"Port {number} unavailable for {name}")
    fail(errors)
    return running


def check_directories(stack):
    errors = []
    geo = stack.services["geoserve-db"]
    paths = {m["target"]: Path(m["source"]) for m in geo["volumes"]}
    if geo["environment"]["PGDATA"] not in paths or geo["environment"]["DATALOAD_DIR"] not in paths:
        raise ValueError("Match PGDATA and DATALOAD_DIR to the GeoServe bind mounts.")
    pgdata = paths[geo["environment"]["PGDATA"]]
    if pgdata.resolve() == paths[geo["environment"]["DATALOAD_DIR"]].resolve():
        raise ValueError("Use separate GeoServe data directories.")
    for path in (edge.GENERATED, WWW, CERTS, ROOT / "ringserver-configs", pgdata):
        try:
            path.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=path):
                pass
        except OSError:
            if path == pgdata and path.is_dir():
                result = subprocess.run([
                    "docker", "run", "--rm", "--network", "none", "--user", "postgres",
                    "--mount", f"type=bind,source={path},target=/data", "--entrypoint", "sh",
                    geo["image"], "-ec", "test -f /data/PG_VERSION && test -w /data",
                ], **QUIET)
                if result.returncode == 0:
                    continue
            errors.append(f"Check directory write access for {path.name}")
    fail(errors)


def probe(stack, host):
    directory = WWW / ".well-known/acme-challenge"
    directory.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(24)
    path = directory / token
    port = next(p for p in stack.services["nginx-proxy"]["ports"] if int(p["target"]) == 80)
    conn = HTTPConnection("127.0.0.1", int(port["published"]), timeout=3)
    try:
        path.write_text(token)
        path.chmod(0o644)
        for _ in range(15):
            try:
                conn.request("GET", "/" + str(path.relative_to(WWW)), headers={"Host": host})
                response = conn.getresponse()
                if response.status == 200 and response.read(128) == token.encode():
                    return
            except (OSError, HTTPException):
                pass
            finally:
                conn.close()
            time.sleep(1)
        raise ValueError("HTTP-01 probe failed. Check Nginx and the challenge webroot.")
    finally:
        path.unlink(missing_ok=True)


def activate(stack, running):
    print("Testing Nginx configuration.", flush=True)
    if "nginx-proxy" in running:
        stack.compose_run("exec", "-T", "nginx-proxy", "nginx", "-t")
        stack.compose_run("exec", "-T", "nginx-proxy", "nginx", "-s", "reload")
    else:
        stack.compose_run("run", "--rm", "--no-deps", "nginx-proxy", "nginx", "-t")
        stack.compose_run("up", "-d", "--no-deps", "--wait", "nginx-proxy")
        running.add("nginx-proxy")


def certificates(stack, settings, running, renew):
    env, _ = edge.edge_settings(stack)
    host, name = env["PUBLIC_SITE_HOST"], env["EHUB_TLS_CERT_NAME"]
    public = settings.get("EHUB_TLS_MODE") == "http-01"
    certbot = ("run", "--rm", "--no-deps", "certbot")
    if renew:
        if "nginx-proxy" not in running or not CURRENT.is_file() or (
            CURRENT.read_text() != edge.expected_config(stack, pair_validated=True)
        ):
            raise ValueError("Renewal requires the running managed HTTPS edge and current render.")
        if public:
            probe(stack, host)
            print("Checking Certbot renewal.", flush=True)
            stack.compose_run(*certbot, "renew", "--non-interactive", "--cert-name", name)
    elif edge.valid_pair(stack):
        print("Reusing the existing TLS certificate.")
        return
    elif not public:
        raise ValueError("Check TLS fullchain.pem, hostname, validity dates and matching privkey.pem.")
    else:
        if "nginx-proxy" in running and not CURRENT.is_file():
            raise ValueError("Restore the running Nginx configuration before bootstrap.")
        edge.write_edge(stack, bootstrap=True)
        activate(stack, running)
        probe(stack, host)
        print("Requesting HTTP-01 certificate.", flush=True)
        stack.compose_run(*certbot, "certonly", "--non-interactive", "--agree-tos",
                          "--email", settings["EHUB_ACME_EMAIL"], "--cert-name", name,
                          "--webroot", "-w", "/var/www/certbot", "-d", host)
    if not edge.valid_pair(stack):
        raise ValueError("Check TLS fullchain.pem, hostname, validity dates and matching privkey.pem.")


def execute(stack, settings, action, ensure_image):
    renew = action == "renew"
    edge.validate_release(stack)
    env, _ = edge.edge_settings(stack)
    edge.render_config(env, stack.backend["environment"].get("TUNNEL_WSS_PATH_PREFIX"))
    if subprocess.run(["bash", ".github/scripts/check-backend-image.sh"], cwd=ROOT,
                      env=dict(os.environ, EHUB_BACKEND_IMAGE=stack.image), **QUIET).returncode:
        raise ValueError("The selected backend failed the PostgreSQL image check.")
    running = check_services(stack, renew)
    if renew:
        certificates(stack, settings, running, True)
        activate(stack, running)
        return
    check_directories(stack)
    for name in edge.RELEASE_SERVICES:
        if name == "certbot" and settings.get("EHUB_TLS_MODE") != "http-01":
            continue
        print(f"Checking {name} image.", flush=True)
        ensure_image(stack.services[name]["image"])
    live = stack.backend_name in running
    if live:
        stack.require_database(stack.pg_name)
        try:
            # The Knex status CLI exits successfully even with pending files.
            stack.tool(stack.image, dict(stack.pg_env, NODE_ENV="production",
                                         PGOPTIONS="-c default_transaction_read_only=on"),
                       "node", "-e", """
const db = require('knex')(require('./src/db/knexfile'));
db.migrate.list().then(([, pending]) => {
  if (pending.length) process.exitCode = 1;
}).catch(() => { process.exitCode = 2; }).finally(() => db.destroy());
""")
        except subprocess.CalledProcessError:
            raise ValueError("Pending or unconfirmed migrations. During maintenance stop ehub-backend, "
                             "run ./scripts/setup-commons.sh standard migrate-schema, then deploy again.")
    stack.prepare_uploads()
    if not live and settings.get("EHUB_TLS_MODE") == "http-01":
        # Compose checks external volumes even for a no-deps Nginx run.
        stack.ensure_volume()
    certificates(stack, settings, running, False)
    if not live:
        print("Initializing PostgreSQL and applying migrations.", flush=True)
        stack.setup("init", uploads_ready=True)
    print("Starting Commons services.", flush=True)
    stack.compose_run("up", "-d", "--no-recreate", "--wait", "--wait-timeout", "240",
                      "ringserver", "geoserve-ws", "wstunnel-server", "ehub-frontend")
    previous = CURRENT.read_text() if CURRENT.exists() else None
    edge.write_edge(stack, pair_validated=True)
    try:
        edge.preflight(stack, pair_validated=True)
        activate(stack, running)
    except Exception:
        if previous is None:
            CURRENT.unlink(missing_ok=True)
        else:
            edge.install_config(CURRENT, previous)
        raise
    print("Verifying HTTPS and readiness.", flush=True)
    for attempt in range(12):
        try:
            edge.verify(stack, env["PUBLIC_SITE_ORIGIN"])
            print("Standard deployment verified.")
            return
        except (URLError, OSError, ValueError, subprocess.CalledProcessError):
            if attempt == 11:
                raise
            time.sleep(2)
