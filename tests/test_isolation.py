"""Tests for the isolation of the core: UPF subscriber firewall, NetworkPolicies, MongoDB
authentication, SIP passwords, CDRs of repeated BYEs, and restarts on config changes."""
import glob
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNSHARE = ["unshare", "-rnmpf", "--mount-proc", "--kill-child"]


def documents(*parts):
    with open(os.path.join(ROOT, "k8s", *parts)) as f:
        return [d for d in yaml.safe_load_all(f) if d]


def configmap(*parts):
    return next(d for d in documents(*parts) if d["kind"] == "ConfigMap")["data"]


def workloads():
    for path in sorted(glob.glob(os.path.join(ROOT, "k8s", "**", "*.yaml"), recursive=True)):
        for d in documents(path):
            if d["kind"] in ("Deployment", "StatefulSet"):
                yield d["metadata"]["name"], d["spec"]["template"]


class SubscriberFirewallTests(unittest.TestCase):
    def test_ue_reaches_ims_and_internet_only(self):
        with tempfile.NamedTemporaryFile("w", suffix=".sh", dir=ROOT) as script:  # /tmp is replaced inside
            script.write(configmap("configmap.yaml")["ue-firewall.sh"])
            script.flush()
            try:
                run = subprocess.run([*UNSHARE, "bash", "tests/fake_lab/firewall.sh", script.name],
                                     cwd=ROOT, capture_output=True, text=True, timeout=60)
            except FileNotFoundError:
                self.skipTest("unshare is not installed")
        state = {tuple(line.split()[:2]): line.split()[2] for line in run.stdout.splitlines() if len(line.split()) == 3}
        if ("before", "pod") not in state:
            self.skipTest(f"cannot build test networks here: {run.stderr[-300:]}")
        before = {name: s for (when, name), s in state.items() if when == "before"}
        after = {name: s for (when, name), s in state.items() if when == "after"}
        self.assertEqual({"open"}, set(before.values()), f"every path must work without the firewall: {before}")
        allowed = {"sip", "rtp", "internet", "ping", "gnb-side-to-pod", "invite-to-ue"}
        self.assertEqual({n: "open" if n in allowed else "blocked" for n in before}, after, run.stderr)
        self.assertIn("rules 12", run.stdout, "running it twice must not duplicate rules")

    def test_upf_does_not_start_without_it(self):
        args = documents("upf.yaml")[1]["spec"]["template"]["spec"]["containers"][0]["args"][0]
        self.assertRegex(args, r"ue-firewall\.sh \|\| \{[^}]*exit 1")
        self.assertLess(args.index("ue-firewall.sh"), args.index("exec open5gs-upfd"))


class ManifestTests(unittest.TestCase):
    def test_every_namespace_with_pods_denies_by_default(self):
        policies = documents("network-policies.yaml")
        for ns in ("open5gs", "ims", "monitoring"):
            self.assertTrue([p for p in policies if p["metadata"]["namespace"] == ns
                             and p["spec"]["podSelector"] == {} and p["spec"]["policyTypes"] == ["Ingress"]], ns)

    def test_policies_select_existing_pods(self):
        apps = {t["metadata"]["labels"]["app"] for _, t in workloads()}
        text = open(os.path.join(ROOT, "k8s", "network-policies.yaml")).read()
        named = set(re.findall(r"open5gs-[\w-]+", text)) | set(re.findall(r"app: (\w+)", text))
        self.assertEqual(set(), named - apps)

    def test_mongodb_requires_a_login_and_every_client_has_one(self):
        users = {}
        for name, template in workloads():
            for c in template["spec"]["containers"]:
                for env in c.get("env", []):
                    ref = env.get("valueFrom", {}).get("secretKeyRef", {})
                    if ref.get("name") == "mongodb-auth":
                        users.setdefault(name, set()).add(ref["key"])
        self.assertEqual({"mongodb": {"root-password", "open5gs-password"}, "open5gs-udr": {"db-uri"},
                          "open5gs-pcf": {"db-uri"}, "open5gs-bsf": {"db-uri"}}, users)
        mongo = next(t for n, t in workloads() if n == "mongodb")
        self.assertIn("--auth", mongo["spec"]["containers"][0]["args"])
        # A db_uri without a login, or a login in git, must not come back
        for path in glob.glob(os.path.join(ROOT, "k8s", "**", "*.yaml"), recursive=True):
            self.assertNotIn("mongodb://", open(path).read(), path)

    def test_rtpengine_control_is_loopback_only(self):
        command = documents("ims", "rtpengine.yaml")[0]["spec"]["template"]["spec"]["containers"][0]["command"][2]
        self.assertIn("-n 127.0.0.1:22222", command)
        self.assertEqual(1, len(documents("ims", "rtpengine.yaml")), "no Service for the control port")

    def test_pods_with_a_configmap_restart_when_it_changes(self):
        for name, template in workloads():
            if any("configMap" in v for v in template["spec"].get("volumes", [])):
                self.assertEqual("CONFIG_HASH", template["metadata"]["annotations"]["allo/config-hash"], name)

    def test_config_hash_follows_the_configuration(self):
        script = open(os.path.join(ROOT, "scripts", "start-lab.sh")).read()
        function = re.search(r"(?ms)^apply_workload\(\) \{.*?^\}", script).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.join(tmp, "config")

            def rendered(content):
                with open(config, "w") as f:
                    f.write(content)
                run = subprocess.run(["bash", "-c", f'kubectl() {{ cat; }}\n{function}\napply_workload "$1" "$2"', "-",
                                      os.path.join(ROOT, "k8s", "upf.yaml"), config], capture_output=True, text=True, check=True)
                return [d for d in yaml.safe_load_all(run.stdout)][1]["spec"]["template"]["metadata"]["annotations"]

            self.assertEqual(rendered("a"), rendered("a"))
            self.assertNotEqual(rendered("a"), rendered("b"))
            self.assertNotIn("CONFIG_HASH", str(rendered("a")))


class SubscriberDatabaseTests(unittest.TestCase):
    """init-db.py and the CDR statement of the S-CSCF, on a real SQLite database."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "kamailio.sqlite")
        self.config = configmap("ims", "configmap.yaml")
        self.init()

    def init(self):
        code = self.config["init-db.py"].replace("/etc/kamailio/db", self.tmp.name)
        subprocess.run(["python3", "-c", code], check=True, capture_output=True)

    def query(self, sql):
        con = sqlite3.connect(self.db)
        try:
            with con:
                return con.execute(sql).fetchall()
        finally:
            con.close()

    def test_changed_password_survives_a_restart(self):
        self.query("UPDATE subscriber SET password = 'changed' WHERE username = 'ue1' AND domain = 'ims.lab'")
        before = self.query("SELECT * FROM subscriber ORDER BY id")
        self.init()
        self.assertEqual(before, self.query("SELECT * FROM subscriber ORDER BY id"))
        self.assertEqual(9, len(before))

    def record(self, start, callid="c'1"):
        """Fills the pseudo-variables of the sql_query line as Kamailio would, and runs it."""
        sql = re.search(r'sql_query\("cb", "(INSERT INTO cdrs .*?)", "ra"\)', self.config["scscf.cfg"]).group(1)
        values = {"dlg_var(callid)": callid, "dlg_var(caller)": "sip:ue1@ims.lab", "dlg_var(callee)": "sip:ue2@ims.lab",
                  "dlg_var(from_tag)": "a", "tt": "b"}
        sql = re.sub(r"\$\(([\w()]+)\{re\.subst,/'/''/g\}\)", lambda m: values[m.group(1)].replace("'", "''"), sql)
        sql = sql.replace("$dlg_var(start_ts)", str(start)).replace("$var(duration)", "7").replace("$si", "10.46.0.1")
        self.assertNotIn("$", sql)
        self.query(sql)

    def test_repeated_bye_gives_one_cdr(self):
        self.record(1000)
        self.record(1000)
        self.assertEqual([("c'1", 7)], self.query("SELECT callid, duration FROM cdrs"))
        self.record(90000)  # another call that happens to reuse the Call-ID
        self.record(1000, callid="c2")
        self.assertEqual(3, len(self.query("SELECT id FROM cdrs")))

    def test_retransmission_check_comes_before_the_cdr(self):
        cfg = self.config["scscf.cfg"]
        self.assertLess(cfg.index('is_method("BYE") && t_check_trans()'), cfg.index("INSERT INTO cdrs"))
        self.assertIn('is_method("BYE") && is_known_dlg() && $dlg_var(start_ts) != $null', cfg)


def container_runtime():
    for runtime in ("podman", "docker"):
        if shutil.which(runtime) and subprocess.run([runtime, "image", "inspect", "docker.io/library/mongo:8.0"],
                                                    capture_output=True).returncode == 0:
            return runtime
    return None


@unittest.skipUnless(container_runtime(), "the image docker.io/library/mongo:8.0 is not present")
class MongoAuthenticationTests(unittest.TestCase):
    """scripts/mongo-lib.sh and backup-lab.sh against a real MongoDB in a container without network."""

    def test_migration_of_existing_data(self):
        run = subprocess.run(["bash", "tests/fake_lab/mongo.sh", container_runtime()], cwd=ROOT,
                             capture_output=True, text=True, timeout=170)
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        self.assertIn("ALL OK", run.stdout)


if __name__ == "__main__":
    unittest.main()
