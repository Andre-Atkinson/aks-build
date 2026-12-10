"""Cross-platform, SDK-first helpers for Terraform, Azure and AWS.

Deliberately avoids the PowerShell `Az` module the old create.ps1 depended
on. Azure auth goes through azure-identity's DefaultAzureCredential (works
with `az login`, env vars, or managed identity - no SP secrets committed to
disk). AWS auth goes through the standard boto3 credential chain
(`aws configure` / SSO / env vars).

One exception: EKS's IAM authentication scheme vends short-lived tokens via
a presigned STS request, which kubeconfig exec plugins normally generate by
shelling out to `aws eks get-token`. There's no pure-boto3 way around that
without re-implementing the AWS CLI's token command, so the EKS kubeconfig
written here still references the `aws` CLI as its exec plugin - everything
else (cluster lookup, kubeconfig generation) is direct SDK calls.

Anything that runs inside a cluster (Helm, kubectl, K8s API) is in cluster.py.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import os
import subprocess
import time
from pathlib import Path

import boto3
import requests
import yaml
from azure.identity import DefaultAzureCredential
from azure.mgmt.containerservice import ContainerServiceClient
from azure.mgmt.storage import StorageManagementClient


def parse_cidrs(value: str) -> list[str]:
    """A comma-separated list of IPs/CIDRs, normalised: a bare IP becomes /32
    (or /128) and anything that isn't an address is rejected here, not by a
    cloud API halfway through an apply."""
    return [str(ipaddress.ip_network(part.strip(), strict=False)) for part in value.split(",") if part.strip()]


@functools.cache
def admin_cidrs() -> list[str]:
    """Who may reach the cluster APIs (and the K10 dashboards, if exposed):
    ADMIN_CIDRS from .env if set, otherwise just this machine's public IP.

    Detected via checkip.amazonaws.com - AWS's own endpoint, which this build
    already depends on. Set ADMIN_CIDRS instead if you'll run the scripts from
    more than one network (home and a venue, say) or your traffic leaves
    through different addresses for different sites.
    """
    if os.environ.get("ADMIN_CIDRS"):
        return parse_cidrs(os.environ["ADMIN_CIDRS"])
    resp = requests.get("https://checkip.amazonaws.com", timeout=10)
    resp.raise_for_status()
    return parse_cidrs(resp.text)


def private_dir(path: Path) -> Path:
    """Create `path` (if needed) so only this user can list or enter it."""
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


def write_private(path: Path | str, data: str | bytes) -> str:
    """Write a file only this user can read: kubeconfigs and dashboard tokens
    are credentials. Created 0600 from the start - not written and then
    chmod-ed - and re-chmod-ed in case an older, looser copy exists."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data.encode() if isinstance(data, str) else data)
    os.chmod(path, 0o600)
    return str(path)


def terraform_output(directory: str) -> dict:
    result = subprocess.run(
        ["terraform", "output", "-json"],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
    )
    return {k: v["value"] for k, v in json.loads(result.stdout).items()}


def _tf_env(variables: dict | None) -> dict:
    # TF_VAR_* env vars rather than `-var` flags, so secrets (e.g. storage
    # account keys) don't end up visible in `ps` output.
    env = {**os.environ}
    for key, value in (variables or {}).items():
        # Terraform's HCL bool parser only accepts lowercase "true"/"false" -
        # Python's str(True) gives "True", which fails with "a bool is
        # required; to convert from string, use lowercase true".
        if isinstance(value, bool):
            value = "true" if value else "false"
        # Lists need HCL/JSON syntax - str(["a"]) gives "['a']", which
        # Terraform can't parse.
        elif isinstance(value, list):
            value = json.dumps(value)
        env[f"TF_VAR_{key}"] = str(value)
    return env


def _terraform_init(directory: str, env: dict) -> None:
    # Plain init, never -upgrade: provider versions come from the committed
    # .terraform.lock.hcl, whose checksums were verified against pre-breach
    # records (see the comment at the top of infra/*/main.tf). init only adds
    # the local platform's h1: hash after checking the download against them.
    subprocess.run(["terraform", "init", "-input=false"], cwd=directory, check=True, env=env)


def terraform_apply(directory: str, variables: dict | None = None, auto_approve: bool = True) -> None:
    env = _tf_env(variables)
    _terraform_init(directory, env)
    args = ["terraform", "apply", "-input=false"]
    if auto_approve:
        args.append("-auto-approve")
    subprocess.run(args, cwd=directory, check=True, env=env)


def terraform_destroy(directory: str, variables: dict | None = None, auto_approve: bool = True) -> None:
    env = _tf_env(variables)
    _terraform_init(directory, env)
    args = ["terraform", "destroy", "-input=false"]
    if auto_approve:
        args.append("-auto-approve")
    subprocess.run(args, cwd=directory, check=True, env=env)


def write_aks_kubeconfig(subscription_id: str, resource_group: str, cluster_name: str, out_path: str) -> str:
    credential = DefaultAzureCredential()
    client = ContainerServiceClient(credential, subscription_id)
    creds = client.managed_clusters.list_cluster_user_credentials(resource_group, cluster_name)
    # The SDK already returns the raw kubeconfig YAML as a bytearray, not
    # base64 text - no decoding needed. Without Entra ID on the cluster these
    # "user" credentials are effectively cluster-admin, hence write_private.
    return write_private(out_path, bytes(creds.kubeconfigs[0].value))


def get_storage_account_key(subscription_id: str, resource_group: str, account_name: str) -> str:
    credential = DefaultAzureCredential()
    client = StorageManagementClient(credential, subscription_id)
    keys = client.storage_accounts.list_keys(resource_group, account_name)
    return keys.keys[0].value


def write_eks_kubeconfig(region: str, cluster_name: str, out_path: str) -> str:
    eks = boto3.client("eks", region_name=region)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]

    kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": cluster_name,
                "cluster": {
                    "server": cluster["endpoint"],
                    "certificate-authority-data": cluster["certificateAuthority"]["data"],
                },
            }
        ],
        "contexts": [
            {"name": cluster_name, "context": {"cluster": cluster_name, "user": cluster_name}}
        ],
        "current-context": cluster_name,
        "users": [
            {
                "name": cluster_name,
                "user": {
                    "exec": {
                        "apiVersion": "client.authentication.k8s.io/v1beta1",
                        "command": "aws",
                        "args": ["eks", "get-token", "--cluster-name", cluster_name, "--region", region],
                    }
                },
            }
        ],
    }
    return write_private(out_path, yaml.safe_dump(kubeconfig))


def allow_eks_api_access(region: str, cluster_name: str, cidrs: list[str]) -> bool:
    """Make sure the EKS API's public endpoint admits `cidrs` - destroy.py
    needs the API to release load balancers, and your IP may have changed
    since create.py set the list. Returns False if the cluster doesn't exist.

    Changed with the EKS API directly rather than a Terraform apply: destroy.py
    may be re-running after a half-finished teardown, and an apply would
    recreate whatever was already deleted.
    """
    eks = boto3.client("eks", region_name=region)
    try:
        vpc_config = eks.describe_cluster(name=cluster_name)["cluster"]["resourcesVpcConfig"]
    except eks.exceptions.ResourceNotFoundException:
        return False
    if set(cidrs) <= set(vpc_config.get("publicAccessCidrs", [])):
        return True
    print(f"    allowing {', '.join(cidrs)} on the EKS API endpoint (takes a few minutes)")
    update_id = eks.update_cluster_config(
        name=cluster_name, resourcesVpcConfig={"publicAccessCidrs": cidrs}
    )["update"]["id"]
    while (status := eks.describe_update(name=cluster_name, updateId=update_id)["update"]["status"]) == "InProgress":
        time.sleep(15)
    if status != "Successful":
        raise RuntimeError(f"EKS endpoint access update {update_id} ended {status}")
    return True
