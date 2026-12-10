#!/usr/bin/env python3
"""Mint fresh K10 dashboard login tokens for already-provisioned AKS + EKS
clusters, without re-running create.py.

This ensures the k10-dashboard-admin ServiceAccount exists (its permissions
come from the K10 chart - see k8s/kasten-values.yaml), mints a new bearer
token on each cluster and saves both to .kubeconfigs/dashboard-tokens.txt,
readable only by you. They aren't printed: the terminal is usually on screen
while you record. Requires .kubeconfigs/aks.yaml and .kubeconfigs/eks.yaml
from create.py.
"""

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cloud
import cluster
from k10_client import K10Client

REPO_ROOT = Path(__file__).resolve().parent.parent
KUBECONFIG_DIR = REPO_ROOT / ".kubeconfigs"
TOKENS_FILE = KUBECONFIG_DIR / "dashboard-tokens.txt"
CLUSTERS = (("AKS", "aks.yaml", 8080), ("EKS", "eks.yaml", 8081))

# Long enough to record in, short enough that a token caught on camera or
# left in a file is soon useless. Each one is K10 admin on its cluster.
DEFAULT_HOURS = 4


def mint(duration_hours: int = DEFAULT_HOURS) -> dict[str, str]:
    """Mint a token on each cluster, save them all to TOKENS_FILE, and return
    each cluster's dashboard URL by label ("AKS", "EKS")."""
    expires = datetime.now(timezone.utc) + timedelta(hours=duration_hours)
    urls = {}
    lines = [
        f"# K10 dashboard login tokens - expire {expires:%Y-%m-%d %H:%M} UTC.",
        "# Paste a token into the dashboard's login field, not the URL bar.",
        "# Mint fresh ones with: python orchestrator/dashboard_tokens.py",
        "",
    ]
    for label, filename, port in CLUSTERS:
        kubeconfig = str(KUBECONFIG_DIR / filename)
        k10 = K10Client(kubeconfig)
        k10.ensure_dashboard_service_account()
        token = k10.create_dashboard_token(duration_seconds=duration_hours * 3600)
        urls[label] = cluster.dashboard_url(kubeconfig, f".kubeconfigs/{filename}", port)
        lines += [f"{label}: {urls[label]}", token, ""]
    cloud.write_private(TOKENS_FILE, "\n".join(lines))
    return urls


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--duration-hours", type=int, default=DEFAULT_HOURS)
    args = parser.parse_args()

    for _, filename, _ in CLUSTERS:
        if not (KUBECONFIG_DIR / filename).exists():
            print(f"Missing .kubeconfigs/{filename} - run create.py first.", file=sys.stderr)
            return 1

    urls = mint(args.duration_hours)
    print(f"==> Dashboard login tokens ({args.duration_hours}h) saved to {TOKENS_FILE.relative_to(REPO_ROOT)}")
    print("    Open it off camera - each token is K10 admin on its cluster.")
    for label, url in urls.items():
        print(f"    {label}: {url}")


if __name__ == "__main__":
    sys.exit(main())
