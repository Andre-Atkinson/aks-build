#!/usr/bin/env python3
"""Provision the AKS + EKS Kasten K10 DR demo end to end.

Terraform (infra/) builds the cloud resources; everything inside the clusters
goes on with helm, kubectl and the Kubernetes API (see cluster.py for why).
Requires terraform, helm, kubectl, the aws CLI, an authenticated `az` session
(`az login`), AWS credentials (`aws configure` / SSO / env vars), and the
Python deps from requirements.txt.

This provisions real, billed cloud resources. Nothing here runs
automatically - you invoke it yourself, and destroy.py is the teardown path.
"""

import argparse
import os
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

import cloud
import cluster
import dashboard_tokens
import demo_dns
from k10_client import K10Client

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

INFRA = REPO_ROOT / "infra"
KUBECONFIG_DIR = REPO_ROOT / ".kubeconfigs"

APP_NAMESPACE = "veeamon-tour"
APP_SERVICE = "veeamon-tour-veeamon-tour"
PROFILE = "azureblob"
BACKUP_POLICY = "veeamon-tour-backup"
IMPORT_POLICY = "veeamon-tour-import"
TRANSFORM_SET = "azure-to-ebs-storage-class"


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")


def required_env(parser: argparse.ArgumentParser, flag: str, env: str, help_text: str) -> None:
    parser.add_argument(flag, default=os.environ.get(env), required=not os.environ.get(env), help=help_text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    required_env(parser, "--subscription-id", "AZURE_SUBSCRIPTION_ID", "Azure subscription ID (or AZURE_SUBSCRIPTION_ID in .env)")
    parser.add_argument("--aws-region", default=os.environ.get("AWS_REGION", "ap-southeast-2"))
    required_env(parser, "--image", "VEEAMON_IMAGE", "Registry path for the veeamon-tour frontend image (or VEEAMON_IMAGE in .env)")
    required_env(parser, "--eula-company", "K10_EULA_COMPANY", "Company name for accepting the Kasten EULA (or K10_EULA_COMPANY in .env)")
    required_env(parser, "--eula-email", "K10_EULA_EMAIL", "Email for accepting the Kasten EULA (or K10_EULA_EMAIL in .env)")
    parser.add_argument(
        "--expose-dashboard",
        action="store_true",
        default=env_flag("EXPOSE_K10_DASHBOARD"),
        help="Put a LoadBalancer Service (gateway-ext) in front of each K10 dashboard "
        "instead of requiring kubectl port-forward - or set EXPOSE_K10_DASHBOARD=true in .env.",
    )
    args = parser.parse_args()

    # Both cluster APIs - and the K10 dashboards, if exposed - only admit these.
    admin_cidrs = cloud.admin_cidrs()
    # Blank (the default) leaves the demo app open to everyone, e.g. an audience.
    app_cidrs = cloud.parse_cidrs(os.environ.get("APP_ALLOWED_CIDRS", ""))
    print(f"==> Cluster APIs will only accept connections from {', '.join(admin_cidrs)}")

    cloud.private_dir(KUBECONFIG_DIR)

    # --- Phase 1: cloud infrastructure (Terraform) --------------------------
    print("==> Provisioning AKS + Azure Blob storage")
    cloud.terraform_apply(
        str(INFRA / "azure"), variables={"subscription_id": args.subscription_id, "admin_cidrs": admin_cidrs}
    )
    azure_out = cloud.terraform_output(str(INFRA / "azure"))

    print("==> Provisioning EKS + VPC")
    cloud.terraform_apply(str(INFRA / "aws"), variables={"region": args.aws_region, "admin_cidrs": admin_cidrs})
    aws_out = cloud.terraform_output(str(INFRA / "aws"))

    aks_kubeconfig = cloud.write_aks_kubeconfig(
        args.subscription_id,
        azure_out["resource_group_name"],
        azure_out["kubernetes_cluster_name"],
        str(KUBECONFIG_DIR / "aks.yaml"),
    )
    eks_kubeconfig = cloud.write_eks_kubeconfig(
        args.aws_region, aws_out["cluster_name"], str(KUBECONFIG_DIR / "eks.yaml")
    )
    storage_key = cloud.get_storage_account_key(
        args.subscription_id, azure_out["resource_group_name"], azure_out["storage_account_name"]
    )

    # --- Phase 2: cluster prerequisites + Kasten K10 on both clusters -------
    # k8s/<cluster>/ first: on EKS, K10's own PVCs need the default ebs-gp3
    # StorageClass to exist or the install never becomes ready.
    for name, kubeconfig in (("aks", aks_kubeconfig), ("eks", eks_kubeconfig)):
        print(f"==> {name.upper()}: applying k8s/{name}/ and installing Kasten K10 {cluster.K10_CHART_VERSION}")
        cluster.apply_manifests(kubeconfig, name)
        cluster.install_k10(
            kubeconfig,
            expose_dashboard=args.expose_dashboard,
            allowed_cidrs=admin_cidrs,
            eula_company=args.eula_company,
            eula_email=args.eula_email,
        )

    aks_k10 = K10Client(aks_kubeconfig)
    eks_k10 = K10Client(eks_kubeconfig)

    print("==> Creating the shared Azure Blob location profile on both clusters")
    for k10 in (aks_k10, eks_k10):
        k10.create_profile_azure_blob(
            PROFILE, azure_out["storage_account_name"], storage_key, azure_out["storage_container_name"]
        )

    print("==> Creating the dashboard login ServiceAccount and minting tokens")
    dashboard_urls = dashboard_tokens.mint()

    # --- Phase 3: deploy the VeeamON Tour app onto AKS ----------------------
    print("==> Deploying VeeamON Tour app to AKS")
    image_repo, _, image_tag = args.image.partition(":")
    helm_args = [
        "upgrade", "--install", "veeamon-tour", str(REPO_ROOT / "app" / "veeamon-tour" / "chart"),
        "--namespace", APP_NAMESPACE, "--create-namespace",
        "--set", f"image.repository={image_repo}",
        "--set", f"image.tag={image_tag or 'latest'}",
        "--values", "-",
    ]
    # Left unset, templates/mariadb-secret.yaml auto-generates the passwords
    # and stores them only in the in-cluster Secret - these overrides are
    # optional. They go to helm on stdin, not as --set arguments, which any
    # process on this machine could read with `ps`.
    auth = {
        key: os.environ[env]
        for key, env in (("rootPassword", "MARIADB_ROOT_PASSWORD"), ("password", "MARIADB_APP_PASSWORD"))
        if os.environ.get(env)
    }
    values = {"mariadb": {"auth": auth}, "service": {"loadBalancerSourceRanges": app_cidrs}}
    cluster.helm(*helm_args, kubeconfig=aks_kubeconfig, stdin=yaml.safe_dump(values))

    print("==> Waiting for the VeeamON Tour app's LoadBalancer IP")
    aks_app_address = cluster.wait_for_loadbalancer(aks_kubeconfig, APP_NAMESPACE, APP_SERVICE)
    webapp_url = f"http://{aks_app_address}"

    demo_url = None
    if demo_dns.configured():
        print(f"==> Pointing {demo_dns.hostname()} at AKS ({aks_app_address})")
        demo_dns.point_at(aks_app_address)
        demo_url = f"http://{demo_dns.hostname()}"

    # --- Phase 4: backup + export on AKS ------------------------------------
    print("==> Creating backup/export policy on AKS and running it once")
    aks_k10.create_backup_export_policy(BACKUP_POLICY, APP_NAMESPACE, PROFILE, PROFILE)
    state, _ = aks_k10.run_policy(BACKUP_POLICY)
    print(f"    backup+export policy run: {state}")
    if state != "Complete":
        print("    backup/export did not complete - check the K10 dashboard on AKS before continuing")
        return 1
    receive_string = aks_k10.get_receive_string(BACKUP_POLICY, APP_NAMESPACE)

    # --- Phase 5: import on EKS ---------------------------------------------
    print("==> Creating the storage-class transform and import policy on EKS, then importing")
    # "managed-csi" (AKS's default StorageClass) only appears in the
    # TransformSet's comment - the JSON Patch is an unconditional replace on
    # /spec/storageClassName.
    eks_k10.create_transform_set(TRANSFORM_SET, "managed-csi", "ebs-gp3")
    eks_k10.create_import_policy(IMPORT_POLICY, PROFILE, receive_string)
    state, restore_point = eks_k10.run_policy(IMPORT_POLICY)
    print(f"    import policy run: {state}")
    if state != "Complete":
        print("    import did not complete - check the K10 dashboard on EKS before continuing")
        return 1

    print(
        f"\n{'=' * 72}\n"
        f"Demo is ready - everything you need is below.\n"
        f"{'=' * 72}\n"
        f"\nK10 dashboard URLs:\n"
        f"  AKS: {dashboard_urls['AKS']}\n"
        f"  EKS: {dashboard_urls['EKS']}\n"
        f"Login tokens ({dashboard_tokens.DEFAULT_HOURS}h) are in {dashboard_tokens.TOKENS_FILE.relative_to(REPO_ROOT)}"
        f" - open it off camera.\n"
        f"orchestrator/dashboard_tokens.py mints fresh ones.\n"
        f"\nVeeamON Tour app: {webapp_url}\n"
        + (f"Demo hostname:    {demo_url} (-> AKS until failover_demo.py flips it)\n" if demo_url else "")
        + f"\nThe backup has been exported from AKS and imported into EKS"
        f"{' (restore point ' + restore_point['name'] + ')' if restore_point else ''}.\n"
        f"Next, to record the failover: python orchestrator/failover_demo.py\n"
        f"\nKubeconfigs:\n"
        f"  AKS: {aks_kubeconfig}\n"
        f"  EKS: {eks_kubeconfig}\n"
        f"{'=' * 72}"
    )


if __name__ == "__main__":
    sys.exit(main())
