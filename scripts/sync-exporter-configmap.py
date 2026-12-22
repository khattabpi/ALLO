#!/usr/bin/env python3
"""Embed scripts/telecom-exporter.py into k8s/monitoring/telecom-exporter.yaml.

The exporter Deployment runs the copy stored in the `telecom-exporter-script`
ConfigMap, so that copy must match the source file. Run after editing the
exporter, then re-apply the manifest and restart the deployment:

    python3 scripts/sync-exporter-configmap.py
    kubectl apply -f k8s/monitoring/telecom-exporter.yaml
    kubectl -n monitoring rollout restart deploy/telecom-exporter

    python3 scripts/sync-exporter-configmap.py --check   # exit 1 if out of sync
"""
import os
import re
import sys

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "telecom-exporter.py")
MANIFEST = os.path.join(REPO_ROOT, "k8s", "monitoring", "telecom-exporter.yaml")
KEY_LINE = "  telecom-exporter.py: |"


def embedded_copy(text):
    for doc in yaml.safe_load_all(text):
        if doc and doc.get("kind") == "ConfigMap":
            return doc["data"]["telecom-exporter.py"]
    raise SystemExit("telecom-exporter ConfigMap not found in " + MANIFEST)


def main():
    with open(SCRIPT) as f:
        script = f.read()
    with open(MANIFEST) as f:
        manifest = f.read()

    if re.search(r"(?m)^[ \t]+$", script):
        raise SystemExit("scripts/telecom-exporter.py has whitespace-only lines; a YAML block "
                         "scalar cannot preserve them. Strip trailing whitespace first.")

    if "--check" in sys.argv[1:]:
        if embedded_copy(manifest) != script:
            print("OUT OF SYNC: run python3 scripts/sync-exporter-configmap.py")
            return 1
        print("in sync")
        return 0

    lines = manifest.split("\n")
    start = lines.index(KEY_LINE)
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "---")
    body = [("    " + line) if line.strip() else "" for line in script.rstrip("\n").split("\n")]
    updated = "\n".join(lines[:start + 1] + body + lines[end:])
    if embedded_copy(updated) != script:
        raise SystemExit("re-embedded script does not round-trip through YAML; manifest not written")
    with open(MANIFEST, "w") as f:
        f.write(updated)
    print("updated " + os.path.relpath(MANIFEST, REPO_ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
