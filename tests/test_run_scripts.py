"""Tests for run-ue.sh and run-gnb.sh that do not start UERANSIM."""
import os
import re
import subprocess
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


def read(name):
    with open(os.path.join(SCRIPTS, name)) as f:
        return f.read()


class RunScriptTests(unittest.TestCase):
    def test_dns_is_changed_only_for_the_labs_namespaces(self):
        function = re.search(r"(?ms)^setup_netns_dns\(\) \{.*?^\}", read("run-ue.sh")).group(0)
        with tempfile.TemporaryDirectory() as etc:
            function = function.replace("/etc/netns", etc)
            names = "vpn-work\\nueransim-999700000000001-internet-psi1 (id: 3)\\nmy-ueransim-copy"
            subprocess.run(["bash", "-ec", f"ip() {{ printf '{names}\\n'; }}\n{function}\nsetup_netns_dns"], check=True)
            created = sorted(os.listdir(etc))
        self.assertEqual(7, len(created))
        self.assertIn("ueransim-999700000000001-internet-psi1", created)
        self.assertEqual([], [n for n in created if not n.startswith("ueransim-")])

    def test_no_personal_paths(self):
        for name in ("run-ue.sh", "run-gnb.sh"):
            self.assertNotIn("/home/", read(name))


if __name__ == "__main__":
    unittest.main()
