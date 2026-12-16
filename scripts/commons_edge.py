"""Render and verify the standard Commons edge using the resolved Compose model."""

from http.client import parse_headers
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
GENERATED = ROOT / "https_data/nginx.generated"
CANONICAL = ROOT / "https_data/nginx.d/nginx.conf"
HOST = r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?"
PINNED = r"[a-z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}"
RELEASE_SERVICES = (
    "ehub-frontend", "ehub-backend", "ehub-postgres", "nginx-proxy",
    "ringserver", "wstunnel-server", "geoserve-db", "geoserve-ws", "certbot",
)


def edge_settings(stack):
    edge = stack.services["nginx-proxy"]
    mounts = {mount["target"]: Path(mount["source"]) for mount in edge["volumes"]}
    env = edge["environment"]
    if mounts["/etc/nginx/conf.d"].resolve() != GENERATED:
        raise ValueError("Set EHUB_NGINX_CONFIG_DIR=./https_data/nginx.generated for managed Nginx.")
    return env, mounts["/etc/nginx/ssl"]


def render_config(env, tunnel_prefix, bootstrap=False):
    host = env["PUBLIC_SITE_HOST"]
    cert = env["EHUB_TLS_CERT_NAME"]
    upstream = env["EHUB_FDSNWS_UPSTREAM"]
    if not re.fullmatch(HOST, host) or not re.fullmatch(HOST, cert):
        raise ValueError("PUBLIC_SITE_HOST and EHUB_TLS_CERT_NAME must be host or certificate directory names.")
    if not re.fullmatch(HOST + r":[0-9]{1,5}", upstream) or not 1 <= int(upstream.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("EHUB_FDSNWS_UPSTREAM must be a hostname or IPv4 address followed by a valid port.")

    if bootstrap:
        return f"""server {{
  listen 80;
  server_name {host};
  location /.well-known/acme-challenge/ {{ root /var/www/certbot; }}
  location / {{ return 404; }}
}}
"""

    text = CANONICAL.read_text().replace("earthquake.up.edu.ph", host)
    text = text.replace(f"/etc/nginx/ssl/live/{host}/", f"/etc/nginx/ssl/live/{cert}/")
    text = text.replace("host.docker.internal:8080/fdsnws/", f"{upstream}/fdsnws/")
    prefix = (tunnel_prefix or "").strip("/")
    if prefix in {"", "api/ws-tunnel/change-me"}:
        text = re.sub(r"  location \^~ /api/ws-tunnel/<SECRET>/ \{\n.*?^  \}\n", "",
                      text, count=1, flags=re.MULTILINE | re.DOTALL)
    elif re.fullmatch(r"api/ws-tunnel/[a-zA-Z0-9_-]+", prefix):
        text = text.replace("api/ws-tunnel/<SECRET>", prefix)
    else:
        raise ValueError("TUNNEL_WSS_PATH_PREFIX must use the api/ws-tunnel/<suffix> format.")
    if "<SECRET>" in text:
        raise ValueError("The canonical Nginx tunnel placeholder could not be rendered.")
    return text


def valid_pair(stack):
    # Certbot normally owns private files as root. Check them inside the
    # pinned edge image, on a read-only mount, without exporting key material.
    env, root = edge_settings(stack)
    check = """
cd "/etc/nginx/ssl/live/$1"
openssl verify -partial_chain -trusted fullchain.pem -verify_hostname "$2" fullchain.pem
cert=$(openssl x509 -in fullchain.pem -noout -pubkey)
key=$(openssl pkey -in privkey.pem -pubout -passin pass:)
test -n "$cert" && test "$cert" = "$key"
"""
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
         "--mount", f"type=bind,source={root},target=/etc/nginx/ssl,readonly",
         stack.services["nginx-proxy"]["image"], "-ec", check, "sh",
         env["EHUB_TLS_CERT_NAME"], env["PUBLIC_SITE_HOST"]],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if result.returncode in (125, 126, 127):
        raise ValueError("Check Docker access and OpenSSL in the Nginx image.")
    return result.returncode == 0


def expected_config(stack, bootstrap=False, pair_validated=False):
    env, cert_root = edge_settings(stack)
    if not bootstrap:
        cert_dir = cert_root / "live" / env["EHUB_TLS_CERT_NAME"]
        # Validate the name before inspecting the host filesystem.
        config = render_config(env, stack.backend["environment"].get("TUNNEL_WSS_PATH_PREFIX"))
        if pair_validated:
            return config
        for name in ("fullchain.pem", "privkey.pem"):
            if not (cert_dir / name).is_file():
                raise ValueError(f"Missing Nginx TLS file {name}. See the certificate bootstrap runbook.")
        return config
    return render_config(env, "", bootstrap=True)


def write_edge(stack, bootstrap=False, pair_validated=False):
    content = expected_config(stack, bootstrap, pair_validated)
    GENERATED.mkdir(mode=0o750, exist_ok=True)
    current = GENERATED / "nginx.conf"
    if bootstrap and (
        any(path != current for path in GENERATED.glob("*.conf"))
        or (current.exists() and current.read_text() != content)
    ):
        raise ValueError("The generated directory already has a different configuration. Refusing bootstrap.")
    install_config(current, content)
    print("Rendered standard Nginx configuration.")


def install_config(current, content):
    # The rendered tunnel route may contain a private path suffix.
    with tempfile.NamedTemporaryFile(dir=GENERATED, mode="w", encoding="utf-8", delete=False) as fh:
        temp = Path(fh.name)
        try:
            fh.write(content)
            fh.flush()
            os.replace(temp, current)
        finally:
            temp.unlink(missing_ok=True)


def validate_release(stack):
    env, _ = edge_settings(stack)
    try:
        site = urlsplit(env["PUBLIC_SITE_ORIGIN"])
        if site.port == 0:
            raise ValueError
    except ValueError:
        raise ValueError("Check PUBLIC_SITE_ORIGIN and its port.")
    if site.scheme != "https" or site.hostname != env["PUBLIC_SITE_HOST"].lower() or (
        site.username or site.password or site.path not in {"", "/"} or site.query or site.fragment
    ):
        raise ValueError("PUBLIC_SITE_ORIGIN must be an HTTPS origin for PUBLIC_SITE_HOST.")
    invalid = [name for name in RELEASE_SERVICES
               if "@" in stack.services[name]["image"] and not re.fullmatch(
                   PINNED, stack.services[name]["image"])]
    if invalid:
        raise ValueError("Invalid image digest for: " + ", ".join(invalid))


def preflight(stack, pair_validated=False):
    if stack.deployment_env in {"staging", "production"}:
        if stack.backend_name != "ehub-backend":
            raise ValueError("Use standard Commons for a staging or production release preflight.")
        env, cert_root = edge_settings(stack)
        validate_release(stack)
        if not (GENERATED / "nginx.conf").is_file() or (
            (GENERATED / "nginx.conf").read_text() != expected_config(stack, pair_validated=pair_validated)
        ):
            raise ValueError("Render the current TLS configuration with setup-commons.sh standard render-edge.")
        if not pair_validated:
            name = env["EHUB_TLS_CERT_NAME"]
            subprocess.run(("openssl", "x509", "-checkend", "0", "-noout",
                            "-in", str(cert_root / "live" / name / "fullchain.pem")), check=True)
    print(f"Deployment preflight passed for {stack.deployment_env}.")


def read_health_endpoint(url, resolve=None):
    if resolve is None:
        with urlopen(url, timeout=10) as response:
            if response.geturl() != url or response.status != 200:
                raise ValueError("The health endpoint did not return HTTP 200 at the expected URL.")
            return json.load(response), ",".join(response.headers.get_all("Cache-Control", []))
    with tempfile.NamedTemporaryFile() as headers_file:
        result = subprocess.run(
            ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*", "--max-time", "10",
             "--resolve", resolve, "--dump-header", headers_file.name, "--write-out", "\n%{http_code}", url],
            capture_output=True, text=True,
        )
        if result.returncode:
            raise ValueError(f"The local HTTPS check failed: {result.stderr.strip()}")
        body, status = result.stdout.rsplit("\n", 1)
        if status != "200":
            raise ValueError(f"The local health endpoint returned HTTP {status}; expected HTTP 200.")
        # Ignore any informational response and parse all headers from the final response.
        final_headers = headers_file.read().rstrip(b"\r\n").rsplit(b"\r\n\r\n", 1)[-1]
    headers = parse_headers(BytesIO(final_headers.partition(b"\r\n")[2]))
    return json.loads(body), ",".join(headers.get_all("Cache-Control", []))


def verify(stack, origin, local_edge=False):
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or (
        parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        raise ValueError("Provide a trusted HTTPS origin, such as https://ehub.local.")
    origin = origin.rstrip("/")
    resolve = None
    if local_edge:
        if not re.fullmatch(HOST, parsed.hostname):
            raise ValueError("The local edge check requires an HTTPS hostname.")
        resolve = f"{parsed.hostname}:{parsed.port or 443}:127.0.0.1"

    config, cache_control = read_health_endpoint(origin + "/config.js", resolve)
    if "no-store" not in cache_control:
        raise ValueError("The edge did not mark /config.js as no-store.")
    if config.get("deploymentEnvironment") != stack.deployment_env:
        raise ValueError("The running frontend deployment identity does not match Compose.")
    readiness, _ = read_health_endpoint(origin + "/api/ready", resolve)
    if readiness.get("ready") is not True:
        raise ValueError("The API readiness response is not ready.")
    print("Edge and PostgreSQL readiness passed.")
    if stack.backend_name == "ehub-backend":
        script = """
const url = new URL('/ws/geoserve/places.json', 'http://' + process.env.GEOSERVE_HOST + ':' + process.env.GEOSERVE_PORT);
url.search = new URLSearchParams({ type: 'geonames', latitude: '14.65', longitude: '121.07', maxradiuskm: '250', limit: '1' });
fetch(url, { signal: AbortSignal.timeout(10000) }).then(async (response) => {
  if (!response.ok) throw new Error('HTTP ' + response.status);
  const data = await response.json();
  if (!Array.isArray(data.geonames?.features) || !data.geonames.features.length) throw new Error('No geographic result');
  console.log('GeoServe returned a place for the test coordinates.');
}).catch(error => { console.error('GeoServe verification failed:', error.message); process.exitCode = 1; });
"""
        stack.compose_run("exec", "-T", stack.backend_name, "node", "-e", script)
