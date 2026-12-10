"""Everything that happens *inside* the clusters: Helm, kubectl, the K8s API.

Terraform (infra/) owns only cloud resources - the clusters, the storage
account, the VPC. Objects inside a cluster are applied from here, in order,
with the tools built for them, rather than through Terraform's helm/kubernetes
providers. That split is what the Kubernetes provider's own docs recommend
(cluster and in-cluster resources in separate applies), and it's what makes
the old workaround unnecessary: `kubernetes_manifest` validates custom
resources against the live CRD schema at *plan* time, so a VolumeSnapshotClass
or K10 Profile can't be planned in the same apply that installs its CRD. Here
there's no plan phase - `kubectl apply` and `helm upgrade --install` just run
in sequence, and both are idempotent.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from kubernetes import client as k8s_client, config as k8s_config

REPO_ROOT = Path(__file__).resolve().parent.parent
K8S_DIR = REPO_ROOT / "k8s"

# Kasten moves roughly monthly. Before bumping, check the new version's
# Kubernetes support matrix (https://docs.kasten.io/latest/operating/support.html)
# against kubernetes_version in infra/azure and infra/aws. 9.0.12 supports
# 1.34-1.37; 9.0.2 (the previous pin) stopped at 1.34.
K10_CHART_VERSION = "9.0.12"
K10_CHART_REPO = "https://charts.kasten.io/"
K10_NAMESPACE = "kasten-io"


def _env(kubeconfig: str) -> dict:
    return {**os.environ, "KUBECONFIG": kubeconfig}


def _core(kubeconfig: str) -> k8s_client.CoreV1Api:
    return k8s_client.CoreV1Api(k8s_config.new_client_from_config(config_file=kubeconfig))


def helm(*args: str, kubeconfig: str, stdin: str | None = None) -> None:
    """Run helm. Pass secrets as a values document on `stdin` (with
    "--values", "-") rather than --set: command-line arguments are visible
    to every process on the machine via `ps`."""
    subprocess.run(["helm", *args], check=True, env=_env(kubeconfig), input=stdin, text=True)


def apply_manifests(kubeconfig: str, cluster: str) -> None:
    """`kubectl apply` everything in k8s/<cluster>/ (StorageClass,
    VolumeSnapshotClass). Server-side with --force-conflicts so it can take
    over objects the cloud already created - e.g. AKS's own csi-azuredisk-vsc,
    which only needs K10's annotation added.
    """
    subprocess.run(
        [
            "kubectl", "apply", "--server-side", "--force-conflicts",
            "--field-manager=aks-build", "-f", str(K8S_DIR / cluster),
        ],
        check=True,
        env=_env(kubeconfig),
    )


# The standard Service annotation for source ranges. Superseded by
# spec.loadBalancerSourceRanges, but it's the only way to get the range onto
# gateway-ext from K10's chart (externalGateway.annotations), so the load
# balancer is never created open to the internet. restrict_dashboard() then
# sets the spec field too.
SOURCE_RANGES_ANNOTATION = "service.beta.kubernetes.io/load-balancer-source-ranges"


def install_k10(
    kubeconfig: str, *, expose_dashboard: bool, allowed_cidrs: list[str], eula_company: str, eula_email: str
) -> None:
    """Install or upgrade Kasten K10 with the shared k8s/kasten-values.yaml.

    eula.company/eula.email go on the command line (from .env), not in the
    values file, so nobody's details end up in git - the chart refuses to
    render without them once eula.accept is true. --set-json, not --set, so a
    comma in a company name can't split the value.

    With expose_dashboard, the gateway-ext LoadBalancer only admits
    allowed_cidrs: it serves the dashboard over plain HTTP.
    """
    helm(
        "upgrade", "--install", "k10", "k10",
        "--repo", K10_CHART_REPO, "--version", K10_CHART_VERSION,
        "--namespace", K10_NAMESPACE, "--create-namespace",
        "--values", str(K8S_DIR / "kasten-values.yaml"),
        "--set-json", f"externalGateway.create={json.dumps(expose_dashboard)}",
        "--set-json", f"externalGateway.annotations={json.dumps({SOURCE_RANGES_ANNOTATION: ','.join(allowed_cidrs)})}",
        "--set-json", f"eula.company={json.dumps(eula_company)}",
        "--set-json", f"eula.email={json.dumps(eula_email)}",
        "--wait", "--timeout", "20m",
        kubeconfig=kubeconfig,
    )
    if expose_dashboard:
        restrict_dashboard(kubeconfig, allowed_cidrs)


def restrict_dashboard(kubeconfig: str, allowed_cidrs: list[str]) -> None:
    """Set spec.loadBalancerSourceRanges on gateway-ext - the field every
    cloud's load balancer controller is documented to honour. K10's chart
    doesn't expose it, so it's patched in after each install; helm upgrades
    leave fields the chart doesn't set alone."""
    _core(kubeconfig).patch_namespaced_service(
        "gateway-ext", K10_NAMESPACE, {"spec": {"loadBalancerSourceRanges": allowed_cidrs}}
    )


def loadbalancer_address(kubeconfig: str, namespace: str, service_name: str) -> str | None:
    """A Service's external address right now - an IP on Azure, a DNS name on
    AWS (its load balancers vend hostnames, not IPs) - or None if the Service
    doesn't exist yet or hasn't been assigned one."""
    try:
        svc = _core(kubeconfig).read_namespaced_service(service_name, namespace)
    except k8s_client.exceptions.ApiException as exc:
        if exc.status == 404:
            return None
        raise
    ingress = (svc.status.load_balancer.ingress or [None])[0] if svc.status.load_balancer else None
    return (ingress.ip or ingress.hostname) if ingress else None


def wait_for_loadbalancer(kubeconfig: str, namespace: str, service_name: str, timeout_seconds: int = 300) -> str:
    """Poll until the cloud assigns a Service an external address."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        address = loadbalancer_address(kubeconfig, namespace, service_name)
        if address:
            return address
        time.sleep(10)
    raise TimeoutError(f"{namespace}/{service_name} had no LoadBalancer address after {timeout_seconds}s")


def dashboard_exposed(kubeconfig: str) -> bool:
    """Whether K10 was installed with externalGateway.create=true."""
    try:
        _core(kubeconfig).read_namespaced_service("gateway-ext", K10_NAMESPACE)
        return True
    except k8s_client.exceptions.ApiException as exc:
        if exc.status == 404:
            return False
        raise


def dashboard_url(kubeconfig: str, kubeconfig_label: str, local_port: int) -> str:
    """The K10 dashboard URL: the gateway-ext LoadBalancer if there is one,
    otherwise the port-forward command to run first."""
    if dashboard_exposed(kubeconfig):
        return f"http://{wait_for_loadbalancer(kubeconfig, K10_NAMESPACE, 'gateway-ext')}/k10/"
    return (
        f"http://localhost:{local_port}/k10/ (first run: kubectl --kubeconfig {kubeconfig_label} "
        f"port-forward -n {K10_NAMESPACE} svc/gateway {local_port}:80)"
    )


class LeftoverLoadBalancers(RuntimeError):
    pass


def release_cloud_resources(kubeconfig: str, app_namespaces: list[str], timeout_seconds: int = 900) -> None:
    """Delete everything in a cluster that owns a cloud resource Terraform
    doesn't track, and wait until the cloud has actually removed it.

    Needed on EKS before `terraform destroy`: a LoadBalancer Service owns an
    ELB (and security group/ENIs) in the VPC, and a PVC owns an EBS volume.
    Deleting the cluster doesn't clean either up - the controllers that would
    have done it are gone - so the ELB is orphaned and blocks the VPC delete
    (DependencyViolation), and the EBS volumes keep billing. On AKS this isn't
    needed: both live in the cluster's own MC_ resource group, which Azure
    deletes with the cluster.

    Raises LeftoverLoadBalancers if any LoadBalancer Service survives the
    timeout, since destroying the VPC would then fail anyway. Leftover
    volumes only produce a warning.
    """
    core = _core(kubeconfig)
    for namespace in app_namespaces:
        try:
            core.delete_namespace(namespace)
            print(f"    deleting namespace {namespace}")
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise
    # Removes K10's gateway-ext LoadBalancer (if exposed) and its PVCs - none
    # of the chart's PVCs carry helm.sh/resource-policy: keep.
    helm("uninstall", "k10", "--namespace", K10_NAMESPACE, "--ignore-not-found",
         "--wait", "--timeout", "10m", kubeconfig=kubeconfig)
    # Anything else anyone added by hand.
    for svc in core.list_service_for_all_namespaces().items:
        if svc.spec.type == "LoadBalancer":
            core.delete_namespaced_service(svc.metadata.name, svc.metadata.namespace)

    deadline = time.time() + timeout_seconds
    while True:
        lbs = [
            f"{s.metadata.namespace}/{s.metadata.name}"
            for s in core.list_service_for_all_namespaces().items
            if s.spec.type == "LoadBalancer"
        ]
        volumes = [
            f"{pv.metadata.name} ({pv.spec.csi.volume_handle if pv.spec.csi else 'non-CSI'})"
            for pv in core.list_persistent_volume().items
            if pv.spec.persistent_volume_reclaim_policy == "Delete"
        ]
        if not lbs and not volumes:
            return
        if time.time() > deadline:
            if volumes:
                print(f"    WARNING: volumes still present - delete them in the cloud console: {volumes}")
            if lbs:
                raise LeftoverLoadBalancers(f"LoadBalancer Services still present after {timeout_seconds}s: {lbs}")
            return
        print(f"    waiting for {len(lbs)} load balancer(s) and {len(volumes)} volume(s) to be released...")
        time.sleep(15)
