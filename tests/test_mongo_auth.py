"""scripts/mongo-lib.sh and backup-lab.sh against a real MongoDB in containers without network."""
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def container_runtime():
    for runtime in ("podman", "docker"):
        if shutil.which(runtime) and subprocess.run([runtime, "image", "inspect", "docker.io/library/mongo:8.0"],
                                                    capture_output=True).returncode == 0:
            return runtime
    return None


@unittest.skipUnless(container_runtime(), "the image docker.io/library/mongo:8.0 is not present")
class MongoAuthenticationTests(unittest.TestCase):
    def test_migration_backup_and_lost_secret(self):
        """Both scenarios start from a database without authentication; they run side by side."""
        runs = {name: subprocess.Popen(["bash", "tests/fake_lab/mongo.sh", container_runtime(), name], cwd=ROOT,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for name in ("backup", "lost-secret")}
        for name, run in runs.items():
            output, _ = run.communicate(timeout=170)
            with self.subTest(name):
                self.assertEqual(0, run.returncode, output)
                self.assertIn("ALL OK", output)


if __name__ == "__main__":
    unittest.main()
