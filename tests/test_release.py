import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import commons_release as release


def manifest(frontend="a", backend="b", release_id="candidate-1"):
    return {
        "release_id": release_id,
        "commons_revision": "c" * 40,
        "frontend_image": "ghcr.io/upri-earthquake/earthquake-hub-frontend@sha256:" + frontend * 64,
        "backend_image": "ghcr.io/upri-earthquake/earthquake-hub-backend@sha256:" + backend * 64,
    }


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = self.root / ".env"
        self.env.write_text("COMPOSE_PROJECT_NAME=ehub-staging\n")
        self.config = {"channel": "staging", "environment": "staging",
                       "origin": "https://staging.example.test", "project": "ehub-staging"}
        self.args = argparse.Namespace(config=self.root / "deploy.json", release_action="poll",
                                       approve=None, allow_backend=False)
        self.state = self.root / "release-state.json"
        _, self.current, _ = release.read_manifest(json.dumps(manifest(frontend="d")))
        self.stack = Mock()
        self.stack.services = {name: {"image": image} for name, image in self.current.items()}
        self.get_stack = Mock(return_value=self.stack)
        for target, kwargs in (
            ("commons_edge.ROOT", {"new": self.root}),
            ("subprocess.check_output", {"side_effect": lambda argv, **kw:
                                        "c" * 40 if argv[1] == "rev-parse" else ""}),
            ("check_running", {}),
            ("verify", {}),
        ):
            patcher = patch.object(release, target, **kwargs) if "." not in target else patch(
                "commons_release." + target, **kwargs
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, record):
        with patch.object(release, "fetch_manifest", return_value=release.read_manifest(json.dumps(record))):
            with redirect_stdout(io.StringIO()):
                release.execute(self.args, self.config, self.get_stack)

    def test_accepts_only_known_repositories_and_pinned_digests(self):
        record = manifest()
        record["backend_image"] = record["backend_image"].replace("earthquake-hub-backend", "custom")
        with self.assertRaisesRegex(ValueError, "requires a digest"):
            release.read_manifest(json.dumps(record))
        record = manifest()
        record["frontend_image"] = record["frontend_image"].split("@")[0] + ":staging"
        with self.assertRaisesRegex(ValueError, "requires a digest"):
            release.read_manifest(json.dumps(record))

    def test_apply_updates_only_changed_frontend_and_repeat_skips(self):
        record = manifest()
        _, candidate, _ = release.read_manifest(json.dumps(record))
        updated = Mock()
        updated.services = {name: {"image": image} for name, image in candidate.items()}
        self.get_stack.side_effect = [self.stack, updated, updated, updated]
        self.execute(record)
        self.execute(record)
        self.assertEqual(json.loads(self.state.read_text())["status"], "applied")
        self.assertIn(candidate["ehub-frontend"], self.env.read_text())
        self.assertEqual(updated.compose_run.call_args_list[0].args, ("pull", "ehub-frontend"))
        self.assertEqual(updated.compose_run.call_args_list[1].args[-1], "ehub-frontend")
        self.assertEqual(updated.compose_run.call_count, 2)

    def test_failure_restores_previous_pins_and_suppresses_repeat(self):
        record = manifest()
        updated = Mock()
        self.get_stack.side_effect = [self.stack, updated, updated, self.stack, self.stack]
        _, candidate, _ = release.read_manifest(json.dumps(record))
        updated.services = {name: {"image": image} for name, image in candidate.items()}
        release.verify.side_effect = [None, ValueError("bad"), ValueError("bad"), ValueError("bad"), None]
        with patch.object(release.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "rolled back"):
                self.execute(record)
        self.assertEqual(json.loads(self.state.read_text())["status"], "failed")
        self.assertIn(self.current["ehub-frontend"], self.env.read_text())
        self.assertNotIn(candidate["ehub-frontend"], self.env.read_text())
        with self.assertRaisesRegex(ValueError, "already failed"):
            self.execute(record)

    def test_local_edge_selection_is_used_during_apply_and_rollback(self):
        self.config["verify_local_edge"] = True
        record = manifest()
        updated = Mock()
        self.get_stack.side_effect = [self.stack, updated, updated, self.stack]
        _, candidate, _ = release.read_manifest(json.dumps(record))
        updated.services = {name: {"image": image} for name, image in candidate.items()}
        release.verify.side_effect = [None, ValueError("bad"), ValueError("bad"), ValueError("bad"), None]
        with patch.object(release.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "rolled back"):
                self.execute(record)
        self.assertEqual(release.verify.call_count, 5)
        self.assertTrue(all(call.kwargs["local_edge"] for call in release.verify.call_args_list))

    def test_interrupted_deploy_recovers_before_fetching_a_release(self):
        self.state.write_text(json.dumps({
            "status": "pending",
            "scope": ["staging", "ehub-staging", self.config["origin"], str(self.root)],
            "previous": self.current,
            "services": ["ehub-frontend"],
        }))
        with patch.object(release, "fetch_manifest") as fetch, redirect_stdout(io.StringIO()):
            release.execute(self.args, self.config, self.get_stack)
        fetch.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text())["status"], "failed")
        self.assertIn(self.current["ehub-frontend"], self.env.read_text())

    def test_production_requires_exact_approval_and_disallows_poll(self):
        self.config.update(channel="stable", environment="production")
        with self.assertRaisesRegex(ValueError, "limited to staging"):
            self.execute(manifest())
        self.args.release_action = "apply"
        self.args.approve = "old fingerprint"
        with self.assertRaisesRegex(ValueError, "did not match"):
            self.execute(manifest())
        self.stack.compose_run.assert_not_called()

    def test_poll_requires_operator_for_backend_changes(self):
        with self.assertRaisesRegex(ValueError, "require an operator"):
            self.execute(manifest(backend="e"))
        self.stack.compose_run.assert_not_called()

    def test_rewrites_only_managed_block_and_preserves_other_settings(self):
        original = "COMPOSE_PROJECT_NAME=ehub-staging\nEXAMPLE='first\nsecond'\n"
        self.env.write_text(original)
        release.write_pins(self.env, self.current)
        release.write_pins(self.env, self.current)
        text = self.env.read_text()
        self.assertTrue(text.startswith(original))
        self.assertEqual(text.count(release.BEGIN), 1)
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
