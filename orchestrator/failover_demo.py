#!/usr/bin/env python3
"""Simulate an AKS failure, then wait for a manual EKS restore to catch up.

Captures the guestbook count on AKS, breaks AKS, and tells you which restore
point to use - the actual Restore is clicked by hand in the K10 dashboard on
EKS (so it's visible on camera), not by this script. It then polls EKS until
the app is back with the same count, and - if DEMO_HOSTNAME is configured -
points the demo hostname at EKS.

Usage:
    python orchestrator/failover_demo.py [--mode outage|corrupt]

The app URLs are looked up from the clusters; pass --aks-url / --eks-url only
to override them.
"""

import argparse
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from kubernetes import client, config as kube_config, stream

import cluster
import demo_dns
from k10_client import K10Client

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

APP_NAMESPACE = "veeamon-tour"
APP_SERVICE = "veeamon-tour-veeamon-tour"


def get_count(base_url: str) -> int:
    resp = requests.get(f"{base_url}/api/count", timeout=10)
    resp.raise_for_status()
    return resp.json()["count"]


def simulate_outage(kubeconfig_path: str):
    print(f"==> Deleting namespace {APP_NAMESPACE} on AKS (simulated cluster failure)")
    kube_config.load_kube_config(config_file=kubeconfig_path)
    client.CoreV1Api().delete_namespace(APP_NAMESPACE)


def simulate_corruption(kubeconfig_path: str, release_name: str = "veeamon-tour"):
    """Drop the app database instead of destroying the whole namespace.

    The root password never leaves the pod: the container already has it as
    MARIADB_ROOT_PASSWORD (from the chart's auto-generated Secret), and the
    shell inside the pod expands it. Putting it in the exec command itself
    would send it in the request URL, which the API server can log.
    MYSQL_PWD rather than -p keeps it out of the client's own arguments too.
    """
    print("==> Dropping the MariaDB database on AKS (simulated data corruption)")
    kube_config.load_kube_config(config_file=kubeconfig_path)
    api = client.CoreV1Api()
    pod_name = f"{release_name}-mariadb-0"
    exec_command = [
        "sh", "-c",
        'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb -uroot -e "DROP DATABASE veeamon_tour;"',
    ]
    stream.stream(
        api.connect_get_namespaced_pod_exec,
        pod_name,
        APP_NAMESPACE,
        command=exec_command,
        stderr=True,
        stdin=False,
        stdout=True,
        tty=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--aks-kubeconfig", default=str(REPO_ROOT / ".kubeconfigs" / "aks.yaml"))
    parser.add_argument("--eks-kubeconfig", default=str(REPO_ROOT / ".kubeconfigs" / "eks.yaml"))
    parser.add_argument("--aks-url", help="Override the AKS app URL (default: looked up from the cluster)")
    parser.add_argument("--eks-url", help="Override the EKS app URL (default: looked up once the restore creates it)")
    parser.add_argument("--mode", choices=["outage", "corrupt"], default="outage")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--transform-set-name", default="azure-to-ebs-storage-class")
    parser.add_argument("--skip-dns", action="store_true", help="Don't repoint DEMO_HOSTNAME at EKS afterwards")
    args = parser.parse_args()

    aks_url = args.aks_url or f"http://{cluster.wait_for_loadbalancer(args.aks_kubeconfig, APP_NAMESPACE, APP_SERVICE, 60)}"
    print(f"==> Capturing pre-failure guestbook count on AKS ({aks_url})")
    baseline = get_count(aks_url)
    print(f"    baseline count: {baseline}")

    if args.mode == "outage":
        simulate_outage(args.aks_kubeconfig)
    else:
        simulate_corruption(args.aks_kubeconfig)

    latest = K10Client(args.eks_kubeconfig).latest_restore_point(APP_NAMESPACE)
    restore_point_name = latest["metadata"]["name"] if latest else "(none found - check the import policy ran)"

    print(
        f"\n==> AKS side is down. Over to you:\n"
        f"    In the K10 dashboard on EKS, restore '{APP_NAMESPACE}' from restore point\n"
        f"    '{restore_point_name}' with the '{args.transform_set_name}' transform applied.\n"
        f"    This script keeps polling EKS until the app is back with the pre-failure\n"
        f"    count ({baseline}).\n"
    )

    deadline = time.time() + args.timeout
    eks_url = args.eks_url
    while time.time() < deadline:
        if not eks_url:
            address = cluster.loadbalancer_address(args.eks_kubeconfig, APP_NAMESPACE, APP_SERVICE)
            if address:
                eks_url = f"http://{address}"
                print(f"    EKS app address assigned: {eks_url}")
        if eks_url:
            try:
                count = get_count(eks_url)
                if count == baseline:
                    print(f"PASS: EKS serving veeamon-tour with matching count ({count}) at {eks_url}")
                    if demo_dns.configured() and not args.skip_dns:
                        demo_dns.point_at(urlparse(eks_url).hostname)
                        print(f"    {demo_dns.hostname()} now points at EKS")
                    return 0
                print(f"    EKS reachable but count={count} (want {baseline}), still waiting...")
            except requests.RequestException:
                print("    EKS app not answering yet (new AWS load balancers take a few minutes), still waiting...")
        else:
            print("    no app on EKS yet, still waiting...")
        time.sleep(15)

    print(f"FAIL: EKS did not reach matching count ({baseline}) within {args.timeout}s")
    return 1


if __name__ == "__main__":
    sys.exit(main())
