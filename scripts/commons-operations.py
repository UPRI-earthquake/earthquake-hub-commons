"""Explicit setup and legacy data copy for the two Commons stacks."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.error import URLError

import commons_edge
import commons_deploy
import commons_install
import commons_checks
import commons_release

ROOT = Path(__file__).resolve().parent.parent
BACKEND_REPO = "https://github.com/UPRI-earthquake/earthquake-hub-backend.git"
COPY_REVISION = "f4e7db99b7755184dc469f0d51460f24f7bd658c"
PG_KEYS = ("PG_HOST", "PG_PORT", "PG_DATABASE", "PG_USER", "PG_PASSWORD")
STACKS = {
    "dep-test": (
        "docker-compose.dep-test.yml", ".dep-test.env",
        "earthquake-hub-backend-dep-test", "mongodb-dep-test",
    ),
    "standard": ("docker-compose.yml", ".env", "ehub-backend", "mongodb"),
}


def run(*args, capture=False, env=None, **options):
    if capture:
        options["stdout"] = subprocess.PIPE
    return subprocess.run(args, cwd=ROOT, check=True, text=True, env=env, **options)


def inspect(kind, name, env=None):
    result = subprocess.run(
        ["docker", kind, "inspect", name], capture_output=True, text=True, env=env,
    )
    if result.returncode:
        if "no such" in result.stderr.lower():
            return None
        raise ValueError(f"Docker {kind} inspection failed.")
    return json.loads(result.stdout)[0]


def database_volume(service):
    (mount,) = (mount for mount in service["volumes"] if mount["type"] == "volume")
    return mount["source"]


class Stack:
    def __init__(self, name, managed=False, renewal=False, env=None):
        self.compose_input = None
        self.output = commons_deploy.QUIET if managed else {}
        file, env_file, self.backend_name, self.mongo_name = STACKS[name]
        # Keep the operation tied to the named stack rather than shell file/profile overrides.
        self.compose_env = dict(os.environ if env is None else env)
        for key in ("COMPOSE_FILE", "COMPOSE_ENV_FILES", "COMPOSE_PROFILES"):
            self.compose_env.pop(key, None)
        self.compose = ("docker", "compose", "--env-file", env_file, "-f", file)
        if renewal:
            # Filter before interpolation so unrelated required app/DB variables
            # cannot prevent the scheduler from renewing a certificate.
            raw = json.loads(self.compose_run(
                "--profile", "certificates", "config", "--no-interpolate", "--no-consistency",
                "--format", "json", capture=True,
            ).stdout)
            self.network = raw["networks"]["app-network"]["name"]
            services = raw["services"]
            proxy = services["nginx-proxy"]
            proxy.pop("depends_on", None)
            proxy.pop("networks", None)
            # Unresolved variable-based bind sources are typed as named volumes
            # by Compose. Re-parse the short syntax after interpolation.
            proxy["volumes"] = [m["source"] + ":" + m["target"] + ":ro" for m in proxy["volumes"]]
            self.compose_input = json.dumps({"name": raw["name"], "services": {
                "nginx-proxy": proxy, "certbot": services["certbot"],
            }})
            self.compose = (*self.compose[:-1], "-")
        model = json.loads(self.compose_run(
            "--profile", "legacy-mongodb", "--profile", "certificates",
            "config", "--format", "json", capture=True,
        ).stdout)
        self.project = model["name"]
        self.services = model["services"]
        if renewal:
            return
        self.backend = self.services[self.backend_name]
        self.deployment_env = self.backend["environment"]["EHUB_DEPLOYMENT_ENV"]
        if self.deployment_env not in ("development", "staging", "production"):
            raise ValueError("EHUB_DEPLOYMENT_ENV must be development, staging, or production.")
        self.pg_env = {key: self.backend["environment"][key] for key in PG_KEYS}
        self.pg_name = self.pg_env["PG_HOST"]
        self.volumes = model["volumes"]
        self.pg_volume = self.volume_name(self.pg_name)
        self.network = model["networks"]["app-network"]["name"]
        self.image = self.backend["image"]

    def compose_run(self, *args, **options):
        if self.compose_input:
            options["input"] = self.compose_input
        return run(*self.compose, *args, env=self.compose_env, **{**self.output, **options})

    def volume_name(self, service_name):
        return self.volumes[database_volume(self.services[service_name])]["name"]

    def container(self, service_name):
        return inspect("container", self.services[service_name]["container_name"], env=self.compose_env)

    def require_stopped_backend(self):
        # Check the fixed container name even if it belongs to a different Compose project.
        backend = self.container(self.backend_name)
        if backend and backend["State"]["Running"]:
            raise ValueError(f"Stop {self.backend_name} before changing the database.")

    def require_database(self, service_name):
        container = self.container(service_name)
        if not container or not container["State"]["Running"]:
            raise ValueError(f"Start {service_name} in the selected Commons stack first.")
        health = container["State"].get("Health")
        if health and health["Status"] != "healthy":
            raise ValueError(f"{service_name} is not healthy.")
        expected_volume = self.volume_name(service_name)
        if not any(m.get("Name") == expected_volume for m in container["Mounts"]):
            raise ValueError(f"{service_name} is not using the expected volume {expected_volume}.")
        network = container["NetworkSettings"]["Networks"].get(self.network)
        if not network or service_name not in (network.get("Aliases") or []):
            raise ValueError(f"{service_name} is not reachable by service name on {self.network}.")

    def tool(self, image, settings, *command, flags=()):
        env = dict(os.environ, **settings)
        env_flags = [arg for key in settings for arg in ("--env", key)]
        run("docker", "run", "--rm", *flags, "--network", self.network,
            *env_flags, image, *command, env=env, **self.output)

    def prepare_uploads(self):
        (mount,) = (
            mount for mount in self.backend["volumes"]
            if mount["target"] == self.backend["environment"]["UPLOAD_DIR"]
            and mount["type"] == "bind"
        )
        source = Path(mount["source"]).resolve()
        if source == Path(source.anchor):
            raise ValueError("The upload bind mount must point to a dedicated directory.")
        source.mkdir(parents=True, exist_ok=True)
        args = ("docker", "run", "--rm", "--network", "none", "--entrypoint", "sh")
        bind = f"type=bind,source={source},target=/uploads"
        uid_gid = run(*args, self.image, "-ec", 'printf "%s:%s" "$(id -u)" "$(id -g)"',
                      capture=True).stdout
        # Repair only the mount root. Existing nested uploads retain their ownership and modes.
        writable = subprocess.run(
            [*args, "--mount", bind, self.image, "-ec", "test -w /uploads && test -x /uploads"],
            cwd=ROOT,
        )
        if writable.returncode:
            run(*args, "--user", "0:0", "--mount", bind, self.image, "-ec",
                'chown "$1" /uploads && chmod u+rwx /uploads', "sh", uid_gid)
            run(*args, "--mount", bind, self.image, "-ec", "test -w /uploads && test -x /uploads")
        print(f"Upload directory is writable by the backend: {source}", flush=True)

    def ensure_volume(self):
        if not inspect("volume", self.pg_volume):
            run("docker", "volume", "create", self.pg_volume)
        print(f"Using PostgreSQL volume {self.pg_volume}.", flush=True)

    def setup(self, action, uploads_ready=False):
        self.require_stopped_backend()
        if action == "init":
            ensure_image(self.image)
            if not uploads_ready:
                self.prepare_uploads()
            self.ensure_volume()
            # Start a stopped existing database without recreating it (and losing local mappings).
            db = self.container(self.pg_name)
            if db and not db["State"]["Running"]:
                self.compose_run("start", self.pg_name)
            self.compose_run("up", "-d", "--no-recreate", "--wait", "--wait-timeout", "90",
                             self.pg_name)
        elif not inspect("volume", self.pg_volume):
            raise ValueError(f"Volume {self.pg_volume} is missing. Use init for first setup.")
        self.require_database(self.pg_name)
        ensure_image(self.image)
        self.require_stopped_backend()
        self.tool(self.image, dict(self.pg_env, NODE_ENV="production"),
                  "dumb-init", "npm", "run", "db:pg:migrate")

    def copy(self, action):
        if action == "apply":
            self.require_stopped_backend()
        self.require_database(self.pg_name)
        self.require_database(self.mongo_name)
        image = build_copy_image()
        if action == "apply":
            self.require_stopped_backend()
        settings = dict(self.pg_env, MONGO_CONNX_TYPE="docker", MONGO_HOST=self.mongo_name,
                        MONGO_PORT="27017", MONGO_NAME="latestEQs")
        flags = ("--name", f"{self.network}-mongo-copy") if action == "apply" else ()
        self.tool(image, settings, action, flags=flags)


def ensure_image(image):
    if not inspect("image", image):
        run("docker", "pull", image)


def build_copy_image():
    dockerfile = ROOT / "scripts/Dockerfile.mongo-copy"
    script = (ROOT / "scripts/mongo-copy.js").read_bytes()
    inputs = hashlib.sha256(dockerfile.read_bytes() + script).hexdigest()[:12]
    image = f"ehub-mongo-copy:{COPY_REVISION}-{inputs}"
    if inspect("image", image):
        return image
    with tempfile.TemporaryDirectory(prefix="ehub-copy-") as directory:
        context = Path(directory)
        run("git", "init", "--quiet", directory)
        run("git", "-C", directory, "fetch", "--quiet", "--depth", "1", BACKEND_REPO, COPY_REVISION)
        run("git", "-C", directory, "checkout", "--quiet", "--detach", COPY_REVISION)
        (context / ".dockerignore").write_text(".git\n", encoding="utf8")
        (context / "mongo-copy.js").write_bytes(script)
        run("docker", "buildx", "build", "--load", "--file", str(dockerfile), "--tag", image, directory)
    return image


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("setup", "copy"))
    parser.add_argument("stack", choices=STACKS)
    parser.add_argument("action")
    parser.add_argument("--origin", help="HTTPS origin to use for verify")
    parser.add_argument("--local-edge", action="store_true",
                        help="Connect verify to loopback while retaining the HTTPS hostname")
    setup = parser.add_argument_group("standard init-env")
    setup.add_argument("--host", help="Public Hub hostname without scheme or path")
    setup.add_argument("--client-host", help="Override the sender UI origin host (default rs.local:3000)")
    setup.add_argument("--event-source", help="Override the recorded SeisComP source (defaults to --host)")
    setup.add_argument("--environment", choices=("development", "staging", "production"), default="development")
    setup.add_argument("--release")
    setup.add_argument("--acme-email", help="Opt into public HTTP-01 and accept the ACME terms")
    release = parser.add_argument_group("standard release")
    release.add_argument("release_action", nargs="?", choices=("plan", "apply", "poll", "recover"))
    release.add_argument("--config", type=Path, default=Path("/etc/ehub/deploy.json"))
    release.add_argument("--service-user", help="Account for install-release-timer (default: checkout owner)")
    release.add_argument("--approve", help="Approval fingerprint from release plan")
    release.add_argument("--allow-backend", action="store_true",
                         help="Confirm an operator reviewed backend data and schema compatibility")
    args = parser.parse_args()
    actions = (
        "init-env", "check-integrations", "deploy", "renew", "init", "migrate-schema",
        "preflight", "bootstrap-edge", "render-edge", "verify", "release", "install-release-timer",
    ) if args.operation == "setup" else ("plan", "apply")
    if args.action not in actions:
        parser.error(f"{args.operation} requires one of: {', '.join(actions)}")
    if (args.action == "release") != bool(args.release_action):
        parser.error("Use standard release with plan, apply, poll, or recover.")
    if args.local_edge and args.action != "verify":
        parser.error("--local-edge is available with verify")
    if args.service_user and args.action != "install-release-timer":
        parser.error("--service-user is available with install-release-timer")
    try:
        if args.action == "install-release-timer":
            if args.stack != "standard":
                parser.error("This action requires standard Commons")
            return commons_install.install_release_timer(args)
        if args.action == "release":
            if args.stack != "standard":
                parser.error("This action requires standard Commons")
            return commons_release.run_release(args, Stack)
        managed = args.action in {"deploy", "renew"}
        if (managed or args.action in ("init-env", "check-integrations")) and args.stack != "standard":
            parser.error("This action requires standard Commons")
        if args.action == "init-env":
            return commons_install.init_env(args)
        if managed:
            settings = commons_deploy.inputs(args.action)
        stack = Stack(args.stack, managed=managed, renewal=args.action == "renew")
        if args.action == "check-integrations":
            return commons_checks.report(stack)
        if args.action == "preflight":
            return commons_edge.preflight(stack)
        if args.action == "verify":
            if not args.origin:
                parser.error("verify requires --origin")
            return commons_edge.verify(stack, args.origin, local_edge=args.local_edge)
        lock_path = Path(tempfile.gettempdir()) / f"commons-{os.getuid()}-{stack.network}.lock"
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action in {"bootstrap-edge", "render-edge"}:
                if args.stack != "standard":
                    parser.error("edge rendering is available for standard Commons")
                return commons_edge.write_edge(stack, bootstrap=args.action == "bootstrap-edge")
            if managed:
                return commons_deploy.execute(stack, settings, args.action, ensure_image, inspect)
            if args.operation == "setup":
                stack.setup(args.action)
            else:
                stack.copy(args.action)
    except BlockingIOError:
        parser.exit(1, "Another Commons operation is running for this stack.\n")
    except subprocess.CalledProcessError as error:
        # Avoid echoing arbitrary subprocess arguments or rendered configuration.
        if managed:
            parser.exit(1, f"Deployment failed (exit {error.returncode}). {commons_deploy.diagnostic(error.cmd)}\n")
        parser.exit(1, f"Command failed (exit {error.returncode}). See the output above.\n")
    except (OSError, KeyError, ValueError, URLError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
