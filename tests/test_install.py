"""Standalone bootstrap checks without Docker, remote repositories or host data."""
import io
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import commons_install as install
import commons_deploy as deploy
import commons_checks as checks


class NewHostTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shutil.copy(install.ROOT / ".env.example", self.root)
        change = patch.object(install, "ROOT", self.root)
        change.start()
        self.addCleanup(change.stop)
        self.args = SimpleNamespace(host="hub.test", client_host="client.test:3000",
                                    event_source="sc.test", environment="staging",
                                    release=None, acme_email=None)

    def test_create_once(self):
        with redirect_stdout(io.StringIO()) as output:
            install.init_env(self.args)
        file = self.root / ".env"
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        text = file.read_text()
        env = dict(line.split("=", 1) for line in text.splitlines() if line and line[0] != "#")
        self.assertEqual(env["W3_CLIENT_PROD_HOST"], "client.test:3000")
        self.assertEqual(env["EVENT_SOURCE_SERVER"], "sc.test")
        self.assertEqual(env["EHUB_RELEASE"], "staging")
        self.assertEqual(env["EHUB_TLS_MODE"], "provided")
        self.assertEqual(env["POSTGRES_PASSWORD"], "${DB_ADMIN_PASSWORD}")
        values = {env[key] for key in install.SECRETS}
        self.assertEqual(len(values), len(install.SECRETS))
        for value in values:
            self.assertNotIn(value, output.getvalue())
        with self.assertRaisesRegex(ValueError, "preserved"):
            install.init_env(self.args)
        self.assertEqual(file.read_text(), text)

    def test_two_argument_staging_init(self):
        shutil.copytree(deploy.ROOT / "scripts", self.root / "scripts")
        subprocess.run(["./scripts/setup-commons.sh", "standard", "init-env",
                        "--environment", "staging", "--host", "staging-earthquake.up.edu.ph"],
                       cwd=self.root, check=True, capture_output=True)
        lines = (self.root / ".env").read_text().splitlines()
        self.assertIn("PUBLIC_SITE_HOST=staging-earthquake.up.edu.ph", lines)
        self.assertIn("EHUB_RELEASE=staging", lines)
        self.assertIn("W3_CLIENT_PROD_HOST=rs.local:3000", lines)
        self.assertIn("EVENT_SOURCE_SERVER=${PUBLIC_SITE_HOST}", lines)

    def test_public_opt_in(self):
        self.args.environment = "development"
        self.args.acme_email = "ops@hub.test"
        install.init_env(self.args)
        text = (self.root / ".env").read_text()
        self.assertIn("EHUB_RELEASE=dev\n", text)
        self.assertIn("EHUB_TLS_MODE=http-01\n", text)

    def test_no_implicit_production_release(self):
        self.args.environment = "production"
        with self.assertRaisesRegex(ValueError, "release"):
            install.init_env(self.args)
        self.assertFalse((self.root / ".env").exists())

    def test_release_timer_install_renders_owner_and_paths_without_starting(self):
        shutil.copytree(deploy.ROOT / "deploy/systemd", self.root / "deploy/systemd")
        config = self.root / "operator-config.json"
        commands = []
        rendered = {}

        def run(command, **kwargs):
            commands.append(tuple(map(str, command)))
            if command[:2] == ["systemd-analyze", "verify"]:
                rendered.update({path.name: path.read_text() for path in command[2:]})
            return subprocess.CompletedProcess(command, 0, "inactive\ninactive\n", "")

        with patch.object(install.os, "geteuid", return_value=0), \
             patch.object(install.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="siteops")), \
             patch.object(subprocess, "run", side_effect=run), redirect_stdout(io.StringIO()):
            install.install_release_timer(SimpleNamespace(config=config, service_user=None))

        service = rendered["ehub-release.service"]
        self.assertIn("User=siteops\n", service)
        self.assertIn(f"WorkingDirectory={self.root}\n", service)
        self.assertIn(f"release poll --config {config}\n", service)
        self.assertEqual([command[:2] for command in commands],
                         [("systemctl", "show"), ("systemd-analyze", "verify"),
                          ("install", "-m"), ("systemctl", "daemon-reload")])

    def test_release_timer_installer_preserves_active_units(self):
        with patch.object(install.os, "geteuid", return_value=0), \
             patch.object(install.pwd, "getpwnam", return_value=SimpleNamespace(pw_name="siteops")), \
             patch.object(subprocess, "run", return_value=SimpleNamespace(
                 returncode=0, stdout="inactive\nactive\n"
             )) as run:
            with self.assertRaisesRegex(ValueError, "Stop ehub-release.timer"):
                install.install_release_timer(SimpleNamespace(
                    config=self.root / "operator-config.json", service_user="siteops"
                ))
        run.assert_called_once()

    def test_geoserve_reuse_and_existing_data_guard(self):
        services = {k: dict(image=v) for k, v in install.GEO_IMAGES.items()}
        stack = SimpleNamespace(services=services)
        services["geoserve-db"].update(environment={"PGDATA": "/data"},
                                      volumes=[{"source": str(self.root), "target": "/data"}])
        with patch.object(subprocess, "run") as run:
            install.geoserve_images(stack, lambda *args: True)
            with self.assertRaisesRegex(ValueError, "matching image"):
                install.geoserve_images(stack, lambda *args: False)
            run.assert_not_called()

    def test_legacy_tag_uses_local_registry_digest(self):
        legacy = next(line.split()[0] for line in (
            deploy.ROOT / ".github/scripts/legacy-backend-images.txt"
        ).read_text().splitlines() if line.startswith("sha256:"))
        with patch.object(install, "ROOT", deploy.ROOT):
            with self.assertRaisesRegex(ValueError, "legacy"):
                install.check_backend("backend:dev", lambda *args: {"RepoDigests": ["backend@" + legacy]})

    def test_diagnostics_omit_arguments(self):
        message = deploy.diagnostic(["docker", "compose", "run", "certbot", "sensitive-value"])
        self.assertIn("port 80", message)
        self.assertNotIn("sensitive-value", message)

    def test_optional_services_unavailable(self):
        stack = Mock()
        stack.services = {
            "nginx-proxy": {"environment": {"PUBLIC_SITE_ORIGIN": "https://hub.test"}},
            "ringserver": {"ports": []}, "wstunnel-server": {},
        }
        stack.compose_run.side_effect = subprocess.CalledProcessError(1, "exec")
        with patch.object(checks, "urlopen", side_effect=OSError), \
                patch.object(subprocess, "run", side_effect=OSError), redirect_stdout(io.StringIO()) as out:
            checks.report(stack)
        self.assertEqual(out.getvalue().count("unconfirmed"), 7)
