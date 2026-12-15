"""Run with python3 -m unittest discover -s tests. No Docker daemon or CA required."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import commons_deploy as deploy
import commons_edge as edge


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.current = directory / "nginx.conf"
        for module, name, value in (
            (edge, "GENERATED", directory),
            (deploy, "CURRENT", self.current),
            (deploy, "WWW", directory / "www"),
        ):
            change = patch.object(module, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.stack = Mock(project="example")
        self.stack.backend = {"environment": {}}
        self.stack.services = {"nginx-proxy": {
            "container_name": "nginx-proxy",
            "ports": [{"target": 80, "published": "80"}],
            "environment": {
                "PUBLIC_SITE_HOST": "hub.test", "EHUB_TLS_CERT_NAME": "hub.test",
                "EHUB_FDSNWS_UPSTREAM": "host.docker.internal:8080",
            },
            "volumes": [
                {"target": "/etc/nginx/conf.d", "source": str(directory)},
                {"target": "/etc/nginx/ssl", "source": str(directory / "ssl")},
            ],
        }}
        self.public = {"EHUB_TLS_MODE": "http-01", "EHUB_ACME_EMAIL": "test@hub.test"}

    @patch.object(deploy.shutil, "which", return_value="/usr/bin/docker")
    @patch.object(deploy.subprocess, "run")
    def test_reports_multiple_inputs_without_values(self, run, which):
        env = dict.fromkeys(deploy.REQUIRED.split(), "")
        env.update(EHUB_TLS_MODE="provided", EHUB_GEOSERVE_DATA_DIR="geo",
                   EHUB_BACKEND_IMAGE="private-invalid-value@invalid", PG_PASSWORD="secret-value")
        model = {"services": {"inputs": {"environment": env}}}
        run.side_effect = [Mock(returncode=1), Mock(returncode=0, stdout=json.dumps(model))]
        (self.current.parent / ".env").touch()
        with patch.object(deploy, "ROOT", self.current.parent), self.assertRaises(ValueError) as error:
            deploy.inputs("deploy")
        message = str(error.exception)
        for label in ("Docker daemon", "PG_USER", "DB_PASS", "EHUB_BACKEND_IMAGE"):
            self.assertIn(label, message)
        for value in ("private-invalid-value@invalid", "secret-value"):
            self.assertNotIn(value, message)

    def test_bootstrap_never_replaces_another_config(self):
        content = "server { listen    443 ssl http2; }"
        self.current.write_text(content)
        with self.assertRaisesRegex(ValueError, "Refusing bootstrap"):
            edge.write_edge(self.stack, bootstrap=True)
        self.assertEqual(self.current.read_text(), content)

    @patch.object(edge, "valid_pair", return_value=True)
    def test_existing_pair_skips_issuance(self, valid):
        deploy.certificates(self.stack, self.public, set(), False)
        self.stack.compose_run.assert_not_called()
        self.assertFalse(self.current.exists())

    @patch.object(edge, "valid_pair", return_value=False)
    def test_private_mode_never_requests_certificate(self, valid):
        with self.assertRaisesRegex(ValueError, "fullchain"):
            deploy.certificates(self.stack, {}, set(), False)
        self.stack.compose_run.assert_not_called()

    @patch.object(edge, "valid_pair", return_value=False)
    @patch.object(deploy, "probe", side_effect=ValueError("probe failed"))
    def test_failed_probe_prevents_issuance(self, probe, valid):
        with self.assertRaisesRegex(ValueError, "probe failed"):
            deploy.certificates(self.stack, self.public, set(), False)
        self.assertTrue(self.current.exists())
        self.assertFalse(any("certbot" in c.args for c in self.stack.compose_run.call_args_list))

    @patch.object(edge, "valid_pair", side_effect=[False, False, True])
    @patch.object(deploy, "probe")
    def test_retry_after_failed_issuance(self, probe, valid):
        running = set()
        self.stack.compose_run.side_effect = [None, None, subprocess.CalledProcessError(1, "certbot")]
        with self.assertRaises(subprocess.CalledProcessError):
            deploy.certificates(self.stack, self.public, running, False)
        self.assertEqual(running, {"nginx-proxy"})
        self.assertNotIn("443", self.current.read_text())
        self.stack.compose_run.side_effect = None
        deploy.certificates(self.stack, self.public, running, False)
        self.assertEqual(probe.call_count, 2)
        self.assertIn("certonly", self.stack.compose_run.call_args.args)

    def test_failed_test_prevents_reload(self):
        self.stack.compose_run.side_effect = subprocess.CalledProcessError(1, "nginx")
        with self.assertRaises(subprocess.CalledProcessError):
            deploy.activate(self.stack, {"nginx-proxy"})
        self.stack.compose_run.assert_called_once_with("exec", "-T", "nginx-proxy", "nginx", "-t")

    def test_foreign_proxy_rejected(self):
        self.stack.container.return_value = {"Config": {"Labels": {}}}
        with self.assertRaisesRegex(ValueError, "another deployment"):
            deploy.check_services(self.stack, True)

    def test_busy_port_rejected(self):
        self.stack.container.return_value = None
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.stack.services["nginx-proxy"]["ports"][0]["published"] = str(port)
            with self.assertRaisesRegex(ValueError, str(port)):
                deploy.check_services(self.stack, True)
