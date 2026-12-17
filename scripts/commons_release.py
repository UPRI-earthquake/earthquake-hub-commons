"""Update an initialized Commons stack from release records or configured image tags."""
import fcntl
from functools import partial
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import commons_edge

CHANNELS = {"staging": ("staging", "staging"), "latest": ("production", "main"),
            "stable": ("production", "main")}
IMAGE_VARS = {"ehub-frontend": "EHUB_FRONTEND_IMAGE", "ehub-backend": "EHUB_BACKEND_IMAGE"}
BEGIN = "# BEGIN COMMONS RELEASE IMAGE PINS"
END = "# END COMMONS RELEASE IMAGE PINS"
BLOCK = re.compile(rf"(?m)^{BEGIN}\n[^\n]*\n[^\n]*\n{END}\n\Z")
ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError, HTTPException)


def image_repository(service):
    return f"ghcr.io/upri-earthquake/earthquake-hub-{service[5:]}"


def pinned(service, image):
    repo = image_repository(service)
    if not isinstance(image, str) or not re.fullmatch(
        re.escape(repo) + r"(?::[A-Za-z0-9._-]+)?@sha256:[a-f0-9]{64}", image
    ):
        raise ValueError(f"{service} requires a digest from {repo}.")
    return repo + "@" + image.split("@")[1]


def read_manifest(raw):
    release = json.loads(raw)
    if not isinstance(release, dict) or set(release) != {
        "release_id", "commons_revision", "frontend_image", "backend_image"
    }:
        raise ValueError("Invalid release record fields.")
    if not isinstance(release["release_id"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", release["release_id"]
    ):
        raise ValueError("Invalid release ID.")
    revision = release["commons_revision"]
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Commons revision must be a full Git commit SHA.")
    pins = {service: pinned(service, release[service[5:] + "_image"]) for service in IMAGE_VARS}
    normalized = {**release, "frontend_image": pins["ehub-frontend"],
                  "backend_image": pins["ehub-backend"]}
    approval = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()
    return normalized, pins, approval


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_manifest(channel, branch, token_file):
    url = (
        "https://api.github.com/repos/UPRI-earthquake/earthquake-hub-commons"
        f"/contents/deploy/channels/{channel}.json?ref={branch}"
    )
    headers = {"Accept": "application/vnd.github.raw+json"}
    if token_file:
        headers["Authorization"] = "Bearer " + Path(token_file).read_text().strip()
    try:
        with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=15) as response:
            raw = response.read(8193)
    except URLError as error:
        raise ValueError(f"Could not read the {channel} release record from GitHub.") from error
    if len(raw) > 8192:
        raise ValueError("Release record exceeds 8 KiB.")
    return read_manifest(raw)


def tag_settings(config):
    tag = config["tag"]
    if not isinstance(tag, str) or not re.fullmatch(r":?[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ValueError("Use a valid Docker image tag such as staging, dev, latest, or stable.")
    services = config.get("services", list(IMAGE_VARS))
    if not isinstance(services, list) or not services or any(
        not isinstance(service, str) or service not in IMAGE_VARS for service in services
    ) or len(services) != len(set(services)):
        raise ValueError("services must list ehub-frontend, ehub-backend, or both without duplicates.")
    prune_hours = config.get("prune_dangling_after_hours")
    if prune_hours is not None and (type(prune_hours) is not int or prune_hours < 1):
        raise ValueError("prune_dangling_after_hours must be a positive integer.")
    return tag.lstrip(":"), services, prune_hours


def resolve_tag(stack, service, tag):
    repository = image_repository(service)
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}",
         f"{repository}:{tag}"],
        env=stack.compose_env, capture_output=True, text=True, timeout=45,
    )
    if result.returncode:
        raise ValueError(f"Could not resolve {repository}:{tag}: {result.stderr.strip()}")
    digest = json.loads(result.stdout)["digest"]
    return pinned(service, f"{repository}@{digest}")


def tag_release(stack, tag, selected, current, revision):
    pins = dict(current)
    for service in selected:
        pins[service] = resolve_tag(stack, service, tag)
    if pins["ehub-backend"] != current["ehub-backend"]:
        subprocess.run(
            ["bash", ".github/scripts/check-backend-image.sh"],
            cwd=commons_edge.ROOT, env={**stack.compose_env, "EHUB_BACKEND_IMAGE": pins["ehub-backend"]},
            check=True, timeout=15,
        )
    key = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
    return read_manifest(json.dumps({
        "release_id": f"tag-{key[:16]}",
        "commons_revision": revision,
        "frontend_image": pins["ehub-frontend"],
        "backend_image": pins["ehub-backend"],
    }))


def keep_rollback_images(stack, current, services):
    for service in services:
        subprocess.run(
            ["docker", "image", "tag", current[service], f"ehub-release-rollback/{service}:previous"],
            env=stack.compose_env, check=True, timeout=15,
        )


def prune_dangling(stack, hours):
    # The preceding deployment is already healthy. A cleanup failure needs no rollback.
    try:
        subprocess.run(
            ["docker", "image", "prune", "--force", "--filter", f"until={hours}h"],
            env=stack.compose_env, check=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        print("Image cleanup failed after the verified deployment.", flush=True)


def atomic_write(path, content):
    if path.is_symlink():
        raise ValueError(f"Use a regular file for {path.name}.")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def write_pins(path, pins):
    with path.open(newline="") as handle:
        current = handle.read()
    base = BLOCK.sub("", current)
    if BEGIN in base or END in base:
        raise ValueError("The managed image block must appear once at the end of .env.")
    lines = [BEGIN, *(f"{key}={pins[service]}" for service, key in IMAGE_VARS.items()), END]
    separator = "\n" if current and not base.endswith("\n") else ""
    atomic_write(path, base + separator + "\n".join(lines) + "\n")


def check_running(stack, pins):
    for name, image in pins.items():
        container = stack.container(name)
        if not container or not container["State"]["Running"]:
            raise ValueError(f"Start the established {name} baseline before applying a release.")
        settings = container["Config"]
        labels = settings["Labels"] or {}
        if (labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service"),
            labels.get("com.docker.compose.project.working_dir")) != (
                stack.project, name, str(commons_edge.ROOT)
        ):
            raise ValueError(f"{name} belongs to a different Compose stack.")
        if pinned(name, settings["Image"]) != image:
            raise ValueError(f"{name} is running a different image from the configured digest.")


def verify(stack, pins, local_edge=False):
    check_running(stack, pins)
    env, _ = commons_edge.edge_settings(stack)
    commons_edge.verify(stack, env["PUBLIC_SITE_ORIGIN"], local_edge=local_edge)


def update(get_stack, env_file, pins, services, verify_edge):
    write_pins(env_file, pins)
    updated = get_stack()
    for name, image in pins.items():
        if pinned(name, updated.services[name]["image"]) != image:
            raise ValueError(f"Compose did not select the configured digest for {name}.")
    updated.compose_run("up", "-d", "--no-deps", "--pull", "never", "--wait",
                        "--wait-timeout", "90", *services, timeout=150)
    for attempt in range(3):
        try:
            verify_edge(updated, pins)
            return
        except ERRORS:
            if attempt == 2:
                raise
            time.sleep(2)


def save_state(path, state):
    atomic_write(path, json.dumps(state, indent=2) + "\n")


def recover(state, path, get_stack, env_file, verify_edge):
    previous = {name: pinned(name, state["previous"][name]) for name in IMAGE_VARS}
    services = state["services"]
    if not services or services != [name for name in IMAGE_VARS if name in services]:
        raise ValueError("Invalid services in pending release state.")
    state["status"] = "recovery_required"
    save_state(path, state)
    print("Restoring the previous image pins.", flush=True)
    update(get_stack, env_file, previous, services, verify_edge)
    state["status"] = "failed"
    save_state(path, state)
    print("Verified the previous image pair after rollback.", flush=True)


def run_release(args, stack_type):
    config = json.loads(args.config.read_text())
    if not isinstance(config, dict) or not {"environment", "project", "origin"} <= config.keys():
        raise ValueError("Host config requires environment, project, and origin.")
    if ("tag" in config) == ("channel" in config):
        raise ValueError("Set either tag or channel in the host config.")
    # Resolve the local .env without ambient image, Compose, or Docker context overrides.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG") if key in os.environ}
    env["DOCKER_HOST"] = "unix:///var/run/docker.sock"

    def get_stack(pins=None):
        overrides = {IMAGE_VARS[name]: value for name, value in (pins or {}).items()}
        stack = stack_type("standard", env={**env, **overrides})
        edge_env, _ = commons_edge.edge_settings(stack)
        if (stack.deployment_env, stack.project, edge_env["PUBLIC_SITE_ORIGIN"].rstrip("/")) != (
            config["environment"], config["project"], config["origin"]
        ):
            raise ValueError("Host environment, Compose project, or HTTPS origin did not match the deploy config.")
        return stack

    stack = get_stack()
    lock_path = Path(tempfile.gettempdir()) / f"commons-{os.getuid()}-{stack.network}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            execute(args, config, get_stack)
        except subprocess.TimeoutExpired as error:
            raise ValueError("A deployment command timed out. Review the release journal.") from error
        except HTTPException as error:
            raise ValueError("Release verification failed. Check the Commons HTTPS origin.") from error


def execute(args, config, get_stack):
    environment = config["environment"]
    tag_mode = "tag" in config
    prune_hours = None
    if tag_mode:
        tag, selected, prune_hours = tag_settings(config)
        if environment not in ("development", "staging", "production"):
            raise ValueError("Environment must be development, staging, or production.")
    else:
        channel = config["channel"]
        if not isinstance(channel, str) or channel not in CHANNELS:
            raise ValueError("Channel must be staging, latest, or stable.")
        channel_environment, branch = CHANNELS[channel]
        if environment != channel_environment:
            raise ValueError("The configured channel does not match the host environment.")
    if args.release_action == "poll" and environment == "production":
        raise ValueError("Scheduled deploys are limited to staging and development. Use plan and apply in production.")
    local_edge = config.get("verify_local_edge", False)
    if not isinstance(local_edge, bool):
        raise ValueError("verify_local_edge must be true or false.")
    verify_edge = partial(verify, local_edge=local_edge)
    stack = get_stack()
    env_file = commons_edge.ROOT / ".env"
    state_path = args.config.with_name("release-state.json")
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    scope = [environment, config["project"], config["origin"], str(commons_edge.ROOT)]
    if state and state["scope"] != scope:
        raise ValueError("Release state belongs to a different Commons stack.")
    if state.get("status") in {"pending", "recovery_required"}:
        if args.release_action == "recover" or (
            args.release_action == "poll" and state["status"] == "pending"
        ):
            return recover(state, state_path, get_stack, env_file, verify_edge)
        raise ValueError("An interrupted deploy needs recovery. Run standard release recover.")
    if args.release_action == "recover":
        print("No pending deployment to recover.")
        return
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=commons_edge.ROOT, text=True
    ).strip()
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=commons_edge.ROOT, text=True
    ).strip():
        raise ValueError("Use a clean, reviewed Commons checkout before deploying.")
    current = {name: pinned(name, stack.services[name]["image"]) for name in IMAGE_VARS}
    if tag_mode:
        release, candidate, approval = tag_release(stack, tag, selected, current, revision)
        source = {"tag": tag}
        # Keep approvals and failed attempts specific to the configured tag.
        approval = hashlib.sha256(f"{tag}:{approval}".encode()).hexdigest()
    else:
        release, candidate, approval = fetch_manifest(channel, branch, config.get("github_token_file"))
        source = {"channel": channel}
        if release["commons_revision"] != revision:
            raise ValueError(f"Release {release['release_id']} requires a different Commons revision.")
    services = [name for name in IMAGE_VARS if current[name] != candidate[name]]
    check_running(stack, current)
    print(json.dumps({**source, **release, "services_to_update": services,
                      "approval": approval}, indent=2), flush=True)
    if args.release_action == "plan" or not services:
        return
    if args.release_action == "apply" and args.approve != approval:
        raise ValueError("Approval fingerprint did not match. Run plan and approve the exact release.")
    if state.get("status") == "failed" and state.get("approval") == approval:
        raise ValueError("This release already failed. Address the failure before selecting a new candidate.")
    backend_poll = tag_mode and args.release_action == "poll"
    if "ehub-backend" in services and not (backend_poll or (args.release_action == "apply" and args.allow_backend)):
        raise ValueError("Backend changes require an operator and --allow-backend after compatibility review.")

    verify_edge(stack, current)

    # Pre-pull with candidate pins without changing the live .env.
    get_stack(candidate).compose_run("pull", *services, timeout=300)
    if prune_hours is not None:
        keep_rollback_images(stack, current, services)
    state = {"status": "pending", "scope": scope, "approval": approval, "previous": current,
             "release_id": release["release_id"], "services": services}
    save_state(state_path, state)
    try:
        update(get_stack, env_file, candidate, services, verify_edge)
    except ERRORS:
        try:
            recover(state, state_path, get_stack, env_file, verify_edge)
        except ERRORS:
            raise ValueError("Deployment and rollback failed. Release remains pending. Inspect the stack and run recover.") from None
        raise ValueError(f"Release {release['release_id']} failed verification or activation and was rolled back.") from None
    state["status"] = "applied"
    save_state(state_path, state)
    print(f"Applied and verified release {release['release_id']}.", flush=True)
    if prune_hours is not None:
        prune_dangling(stack, prune_hours)


if __name__ == "__main__":
    for channel in CHANNELS:
        record = commons_edge.ROOT / "deploy/channels" / f"{channel}.json"
        if record.is_file():
            read_manifest(record.read_bytes())
            print(f"Validated {record.name}.")
