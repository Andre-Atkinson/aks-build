#!/usr/bin/env python3
"""Mint fresh K10 dashboard login tokens for already-provisioned AKS + EKS
clusters, without re-running create.py.

Tokens from create.py last 24h. This ensures the k10-dashboard-admin
ServiceAccount exists (its permissions come from the K10 chart - see
k8s/kasten-values.yaml) and mints a new bearer token on each cluster.
Requires .kubeconfigs/aks.yaml and .kubeconfigs/eks.yaml from create.py.
"""

import argparse
import sys
from pathlib import Path

import cluster
from k10_client import K10Client

REPO_ROOT = Path(__file__).resolve().parent.parent
KUBECONFIG_DIR = REPO_ROOT / ".kubeconfigs"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-hours", type=int, default=24)
    args = parser.parse_args()

    clusters = (("AKS", "aks.yaml", 8080), ("EKS", "eks.yaml", 8081))
    for _, filename, _ in clusters:
        if not (KUBECONFIG_DIR / filename).exists():
            print(f"Missing .kubeconfigs/{filename} - run create.py first.", file=sys.stderr)
            return 1

    print(f"==> Dashboard login tokens (ServiceAccount k10-dashboard-admin, {args.duration_hours}h)")
    for label, filename, port in clusters:
        kubeconfig = str(KUBECONFIG_DIR / filename)
        k10 = K10Client(kubeconfig)
        k10.ensure_dashboard_service_account()
        token = k10.create_dashboard_token(duration_seconds=args.duration_hours * 3600)
        url = cluster.dashboard_url(kubeconfig, f".kubeconfigs/{filename}", port)
        print(f"\n    {label}: {url}\n    {token}")
    print("\nPaste the token into the dashboard's login field - not the URL bar.")


if __name__ == "__main__":
    sys.exit(main())
