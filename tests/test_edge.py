import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import commons_edge


class EdgeVerificationTests(unittest.TestCase):
    def verify(self, cache_headers):
        def curl(command, **kwargs):
            url = command[-1]
            body = {"deploymentEnvironment": "staging"} if url.endswith("/config.js") else {"ready": True}
            headers = b"HTTP/1.1 200 OK\r\n" + cache_headers + b"\r\n"
            Path(command[command.index("--dump-header") + 1]).write_bytes(headers)
            return subprocess.CompletedProcess(command, 0, json.dumps(body) + "\n200", "")

        stack = Mock(deployment_env="staging", backend_name="test")
        with patch.object(commons_edge.subprocess, "run", side_effect=curl):
            commons_edge.verify(stack, "https://staging.example.test", local_edge=True)

    def test_local_edge_accepts_no_store_in_second_cache_control_header(self):
        self.verify(b"Cache-Control: no-cache\r\nCache-Control: no-cache, no-store, must-revalidate\r\n")

    def test_local_edge_rejects_missing_no_store(self):
        with self.assertRaisesRegex(ValueError, "did not mark /config.js as no-store"):
            self.verify(b"Cache-Control: no-cache\r\n")
