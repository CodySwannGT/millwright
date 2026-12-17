"""Enrollment ciphertext can only be used at the gateway. Shell commands contain no plaintext."""
import base64
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import unittest

from helper import ROOT
sys.path.insert(0, str(ROOT / "scripts"))
import gateway_service as service


class Enrollment(unittest.TestCase):
    def test_only_ciphertext_crosses_command_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "private"
            subprocess.run(["age-keygen", "-o", key], capture_output=True, check=True)
            recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
            value = secrets.token_urlsafe(140).encode()
            calls = []

            def send(script):
                self.assertNotIn(value, script.encode())
                subprocess.run(["sh", "-n"], input=script.encode(), check=True)
                calls.append(script)
                if "age-keygen" in script:
                    return dict(recipient=recipient)
                if "age -d" in script:
                    raw = base64.b64decode(re.search("'%s' '([A-Za-z0-9+/=]+)'", script)[1])
                    decrypted = subprocess.check_output(["age", "-d", "-i", key], input=raw)
                    self.assertEqual(value, decrypted)
                    return dict(stored=True)
                return {}

            self.assertTrue(service.enroll(send, value, "a"*64)["stored"])
            self.assertEqual(len(calls), 3)
            self.assertIn("rm -f", calls[-1])
            self.assertIn("DIGEST=" + "a"*64, calls[1])

    def test_policy_approval_bound_to_server(self):
        from test_gateway_oidc import POLICY
        from unittest.mock import patch
        scope = dict(project="garden", purpose="millwright-capability-v1", instance="a"*32,
                     binding="b"*32, environment="dev", operation="check", subject="job")
        policy = dict(schema=2, expires=2147483647, provider=dict(kind="public"),
                      remote=dict(port=8443, address="10.6.7.8", clients={"job": POLICY}),
                      operations=[dict(scope=scope, auth="none", fields={}, url="https://example.org")])
        from factory_common import Invalid
        with patch.object(service.gateway_remote, "certificate", side_effect=lambda s: s.encode()):
            state = dict(public="signer", certificate="first", privateIp="10.6.7.8")
            plan = service.proposal(policy, state)
            self.assertNotEqual(plan["plan_sha256"], service.proposal(policy, dict(state, certificate="next"))["plan_sha256"])
            script = service.activate(plan)
            self.assertIn(plan["plan_sha256"], script)
            subprocess.run(["sh", "-n"], input=script.encode(), check=True)
            with self.assertRaises(Invalid):
                service.proposal(policy, dict(state, privateIp="10.6.7.9"))
