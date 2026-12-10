#!/usr/bin/env python3
"""Tear down everything create.py built.

Order: demo DNS record (if configured) -> everything on EKS that owns an AWS
resource Terraform doesn't track -> EKS + VPC -> AKS + storage. Run with the
same --subscription-id/--aws-region you used for create.py.
"""

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

import cloud
import cluster
import demo_dns

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

INFRA = REPO_ROOT / "infra"
EKS_KUBECONFIG = REPO_ROOT / ".kubeconfigs" / "eks.yaml"
APP_NAMESPACE = "veeamon-tour"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--subscription-id",
        default=os.environ.get("AZURE_SUBSCRIPTION_ID"),
        required=not os.environ.get("AZURE_SUBSCRIPTION_ID"),
    )
    parser.add_argument("--aws-region", default=os.environ.get("AWS_REGION", "ap-southeast-2"))
    parser.add_argument(
        "--skip-eks-cleanup",
        action="store_true",
        help="Skip releasing EKS load balancers/volumes first (only if the EKS cluster is already gone)",
    )
    args = parser.parse_args()
    # Terraform needs the variable for destroy too; it's also what lets this
    # machine back into the EKS API below if your IP changed since create.py.
    admin_cidrs = cloud.admin_cidrs()

    if demo_dns.configured():
        print(f"==> Removing DNS record {demo_dns.hostname()}")
        demo_dns.delete()

    # The restore puts the app - with its own LoadBalancer Service - onto EKS,
    # and K10 itself owns PVCs (and gateway-ext, if exposed). Deleting the
    # cluster doesn't remove the ELB or EBS volumes behind those; an orphaned
    # ELB then blocks the VPC delete. See cluster.release_cloud_resources.
    if not args.skip_eks_cleanup and EKS_KUBECONFIG.exists():
        print("==> Releasing load balancers and volumes on EKS")
        try:
            cluster_name = cloud.terraform_output(str(INFRA / "aws")).get("cluster_name")
            if cluster_name and cloud.allow_eks_api_access(args.aws_region, cluster_name, admin_cidrs):
                cluster.release_cloud_resources(str(EKS_KUBECONFIG), [APP_NAMESPACE])
            else:
                print("    EKS cluster is already gone - nothing to release.")
        except cluster.LeftoverLoadBalancers as exc:
            print(f"    {exc}\n    Not destroying the VPC - it would fail on these. Delete them, then re-run.")
            return 1
        except Exception as exc:  # cluster unreachable/already gone: nothing left to release
            print(f"    Couldn't reach EKS ({type(exc).__name__}: {exc}) - assuming it's already gone.")

    print("==> Destroying EKS + VPC")
    cloud.terraform_destroy(str(INFRA / "aws"), variables={"region": args.aws_region, "admin_cidrs": admin_cidrs})

    # No in-cluster cleanup needed on AKS: its load balancers, public IPs and
    # disks all live in the cluster's MC_ resource group, which Azure deletes
    # along with the cluster.
    print("==> Destroying AKS + storage account")
    cloud.terraform_destroy(
        str(INFRA / "azure"), variables={"subscription_id": args.subscription_id, "admin_cidrs": admin_cidrs}
    )

    print("\nDone. Double check the Azure and AWS consoles for anything left behind.")


if __name__ == "__main__":
    sys.exit(main())
