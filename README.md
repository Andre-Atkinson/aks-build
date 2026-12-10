# aks-build

Cross-cloud Kasten K10 disaster-recovery demo. Provisions an AKS cluster and
an EKS cluster, installs Kasten K10 on both, deploys a small two-tier demo
app ("VeeamON Tour") to AKS, backs it up to Azure Blob, and imports that
backup into EKS - all in one command. A second script then simulates an AKS
failure while you restore onto EKS on camera. An optional Cloudflare DNS
record gives you one hostname that follows the app across.

> **This provisions real, billed Azure and AWS resources.** Nothing runs on
> a schedule — you invoke each script yourself, and `destroy.py` tears
> everything down again. Destroy promptly after a demo (see [Cost](#cost)
> and [Lifecycle](#lifecycle)).

Runs on macOS/Linux/Windows via Python + Terraform + Helm — no PowerShell,
no `Az` module. Cloud auth comes from your `az login` session and the
standard AWS credential chain (`aws configure` / SSO / env vars); no
credentials are stored in this repo.

## Contents

- [Prerequisites](#prerequisites)
- [Setup](#setup)
- [Quick start](#quick-start)
- [Repository layout](#repository-layout)
- [Configuration reference](#configuration-reference)
- [Accessing the K10 dashboards](#accessing-the-k10-dashboards)
- [Cross-cluster import](#cross-cluster-import)
- [Optional: one demo hostname](#optional-one-demo-hostname)
- [Who can reach what](#who-can-reach-what)
- [Cost](#cost)
- [Lifecycle](#lifecycle)
- [CI and the app image](#ci-and-the-app-image)
- [Version pins and the HashiCorp incident](#version-pins-and-the-hashicorp-incident)
- [Design notes](#design-notes)

## Prerequisites

- `terraform` >= 1.8 — see [Version pins](#version-pins-and-the-hashicorp-incident)
  before upgrading it
- `helm` 4.x (tested with 4.3) and `kubectl` (within one minor version of the
  clusters' Kubernetes 1.36)
- `az` CLI, logged in (`az login`)
- `aws` CLI v2, configured (`aws configure` or SSO) — also required at
  runtime by the EKS kubeconfig's exec plugin
- Python 3.11+
- Optional: Docker with `buildx`, only to build the demo app's image yourself
  instead of using the one [CI publishes](#ci-and-the-app-image)
- Optional: a Cloudflare account with a zone, for the
  [demo hostname](#optional-one-demo-hostname)

On macOS: `brew install helm awscli kubernetes-cli`.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r orchestrator/requirements.txt

cp .env.example .env   # fill in the required fields
```

`.env` is the only place config lives for this demo — gitignored, loaded
automatically by every `orchestrator/*.py` script. See
[Configuration reference](#configuration-reference) for every field.

## Quick start

First set `VEEAMON_IMAGE` in `.env` to the demo app's image. CI publishes
one for every change to the app on `main` (see
[CI and the app image](#ci-and-the-app-image)):
`ghcr.io/andre-atkinson/veeamon-tour:sha-<commit>`. Then:

```bash
# 1. Provision both clusters, install K10, deploy the app, back it up on AKS
#    and import it into EKS. Every step is idempotent - safe to re-run.
python orchestrator/create.py

# 2. Record the demo: this captures the baseline count, breaks AKS, tells you
#    which restore point to use, then polls EKS until the app is back - you
#    click Restore in the EKS K10 dashboard yourself, on camera.
python orchestrator/failover_demo.py            # or --mode corrupt

# 3. Tear everything down right after recording.
python orchestrator/destroy.py
```

`create.py` finishes by printing everything you need: K10 dashboard URLs
for both clusters, the demo app's URL, the demo hostname (if configured) and
the two kubeconfig paths. The dashboard login tokens go to
`.kubeconfigs/dashboard-tokens.txt` rather than the screen; see
[Accessing the K10 dashboards](#accessing-the-k10-dashboards). `failover_demo.py` looks both
app addresses up from the clusters itself; pass `--aks-url` / `--eks-url`
only to override them.

## Repository layout

```
.github/workflows/   CI: checks.yml (Terraform/Helm/Python checks), image.yml (builds + publishes the app image)
infra/azure/         Terraform: AKS cluster + Azure Storage account/container
infra/aws/           Terraform: VPC + EKS cluster + EBS CSI and snapshot-controller add-ons
k8s/                 Applied inside the clusters (not Terraform):
  kasten-values.yaml   Shared Helm values for K10 on both clusters
  aks/, eks/           StorageClass / VolumeSnapshotClass manifests per cluster
app/veeamon-tour/    Flask frontend + self-authored MariaDB StatefulSet (the demo app)
orchestrator/        Python scripts that sequence all of the above
  cloud.py             Terraform wrappers, Azure/AWS SDK helpers (kubeconfigs, storage key)
  cluster.py           In-cluster steps: kubectl apply, K10 Helm install, LB lookups, teardown cleanup
  k10_client.py        K10 CRD helpers (Profile/Policy/TransformSet/RunAction, receive string)
  demo_dns.py          Optional Cloudflare DNS record for the demo hostname
  create.py            Provisions everything through to the import on EKS
  dashboard_tokens.py  Mints fresh dashboard login tokens without a full re-run
  failover_demo.py     Simulates an AKS failure, waits for your manual EKS restore
  destroy.py           Tears down everything create.py built
```

## Configuration reference

Everything in `.env` (copy from `.env.example`):

| Variable | Required | Purpose |
|---|---|---|
| `AZURE_SUBSCRIPTION_ID` | Yes | Default for `create.py`/`destroy.py --subscription-id` |
| `AWS_REGION` | Yes | Default for `--aws-region` (default `ap-southeast-2`) |
| `VEEAMON_IMAGE` | Yes | The demo app's image, e.g. `ghcr.io/andre-atkinson/veeamon-tour:sha-<commit>` from [CI](#ci-and-the-app-image) |
| `K10_EULA_COMPANY` / `K10_EULA_EMAIL` | Yes | Accepting Kasten's EULA — the K10 chart won't install without them. Kept out of git on purpose. |
| `ADMIN_CIDRS` | No | Who may reach both cluster APIs (and the K10 dashboards, if exposed): comma-separated IPs/CIDRs. Blank means just this machine's public IP, looked up at run time. See [Who can reach what](#who-can-reach-what). |
| `EXPOSE_K10_DASHBOARD` | No | `true` puts a real LoadBalancer in front of each K10 dashboard instead of `kubectl port-forward`, open only to `ADMIN_CIDRS`. Defaults `false` — see [Design notes](#design-notes). |
| `APP_ALLOWED_CIDRS` | No | Limits the demo app itself to these IPs/CIDRs. Blank (the default) leaves it open to everyone, e.g. an audience. |
| `MARIADB_ROOT_PASSWORD` / `MARIADB_APP_PASSWORD` | No | Leave blank to auto-generate (stored only in the in-cluster `veeamon-tour-mariadb` Secret, never written to disk). Set, they reach helm on stdin, never its command line. |
| `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ZONE_ID`, `DEMO_HOSTNAME` | No | The [demo hostname](#optional-one-demo-hostname); skipped if any is blank |
| `CLOUDFLARE_PROXIED` | No | `false` for a DNS-only record (default proxied) |

Not in `.env`:
- Azure/AWS credentials — come from `az login` and your AWS credential
  chain, never from a file in this repo.
- Node size/count, Kubernetes version, Azure region — each has a default in
  `infra/azure` or `infra/aws`'s `variables.tf`. Override with Terraform's
  `-var` / a gitignored `terraform.tfvars`.
- The K10 chart version — `K10_CHART_VERSION` in `orchestrator/cluster.py`,
  the one place it's set.

## Accessing the K10 dashboards

K10's token auth (`auth.tokenAuth.enabled` in `k8s/kasten-values.yaml`)
means the dashboard accepts a Kubernetes ServiceAccount bearer token and
delegates to normal RBAC — no separate K10 credential exists. `create.py`
creates that ServiceAccount (`k10-dashboard-admin`) and mints a 4-hour token
on both clusters. It saves them to `.kubeconfigs/dashboard-tokens.txt`,
readable only by you, instead of printing them: the terminal is usually on
screen while you record, and each token is K10 admin on its cluster. Open
the file off camera.

The ServiceAccount's permissions come from the K10 chart itself: it's listed
under `auth.k10AdminUsers`, so the chart binds it to K10's own `k10-admin`
and `k10-mc-admin` ClusterRoles and the `k10-ns-admin` Role — Kasten's
documented admin permissions, not `cluster-admin`.

Tokens expire after 4 hours. To get fresh ones (they replace the file)
without re-running everything:

```bash
python orchestrator/dashboard_tokens.py   # --duration-hours N for longer
```

Paste the token into the dashboard's login field — not the URL bar. With
port-forward (the default), start the forward first:
`kubectl --kubeconfig .kubeconfigs/aks.yaml port-forward -n kasten-io svc/gateway 8080:80`
(and `8081` for EKS).

## Cross-cluster import

Pairing an import on EKS with the export on AKS needs the export's
`receiveString` — a cryptographic envelope K10 generates on the export side.
You can't invent one: an arbitrary value fails on import with `cipher:
message authentication failed`. `create.py` reads the real one back after the
AKS policy has run (`K10Client.get_receive_string`): first from the Policy's
export action, where the policy controller writes it, then from the newest
`ExportAction` in the app namespace, which is where
[Kasten's API docs](https://docs.kasten.io/latest/api/actions.html) document
it. It then creates the import policy on EKS and runs it once, so a restore
point is waiting there before you start recording.

This path is new in this version and hasn't been exercised on a live cluster
yet. If `get_receive_string` times out, the manual fallback still works:
open the `veeamon-tour-backup` policy's export action in the AKS dashboard,
click **Show import details**, and create the import policy on EKS from
that.

## Optional: one demo hostname

Fill in the three Cloudflare fields in `.env` and the scripts manage a single
DNS record for you: `create.py` points it at the AKS app, `failover_demo.py`
points it at EKS once the restored app there matches the pre-failure count,
and `destroy.py` removes it. Plain DNS records are free on every Cloudflare
plan — this replaced an earlier Cloudflare Load Balancer setup that cost
$5/month whether or not the demo was running.

The record is proxied (orange cloud) by default, so the switch takes effect
at Cloudflare's edge immediately rather than waiting on DNS caches. The app
only serves plain HTTP, so if your zone forces HTTPS to origins, set
`CLOUDFLARE_PROXIED=false` (a DNS-only record with a 60s TTL) or browse to
`http://` explicitly.

The scripts only ever touch a record they created themselves (they mark it
with a comment). If `DEMO_HOSTNAME` already has an A, AAAA or CNAME record
from somewhere else, `create.py` stops instead of replacing it, and
`destroy.py` leaves it alone, so a typo can't take over a real site.

## Who can reach what

The clusters only live for a demo, but they're on the internet while they
do, so the defaults are as closed as the demo allows:

- **Cluster APIs.** Both the AKS and EKS API servers only accept
  connections from `ADMIN_CIDRS`. Leave it blank and the scripts use this
  machine's public IP (looked up from `checkip.amazonaws.com`) as a `/32`.
  Set it if you'll run the scripts from more than one network, say creating
  the clusters at home and recording at a venue: list every network up
  front. AKS adds the cluster's own outbound IP automatically, and EKS nodes
  use the private endpoint, so the clusters themselves are unaffected.
- **If your IP changes anyway,** re-run `create.py` before you record (it's
  idempotent, and Terraform updates both lists). `destroy.py` handles it on
  its own: it re-opens the EKS API to your current IP before releasing load
  balancers, since it needs that API to clean up.
- **K10 dashboards** are reached by `kubectl port-forward` by default, which
  goes through the restricted API. With `EXPOSE_K10_DASHBOARD=true`, their
  load balancers also only admit `ADMIN_CIDRS`. They're plain HTTP, so
  don't expose them on a network you don't trust.
- **The demo app** is open to everyone by default, so an audience can use
  it. `APP_ALLOWED_CIDRS` limits it; K10 restores the limit with the app, so
  the EKS copy gets it too. Cloudflare's proxy connects from Cloudflare's own
  IPs, so with a limit set, use `CLOUDFLARE_PROXIED=false`.
- **Credentials on disk.** The kubeconfigs and the dashboard token file live
  in `.kubeconfigs/` (gitignored), which the scripts create readable only by
  you. The AKS kubeconfig is effectively cluster-admin.
- **Containers.** The app runs as a non-root user with a read-only root
  filesystem and no Linux capabilities. MariaDB's official image has to
  start as root to set up its data directory, then drops to the `mysql`
  user itself; it runs with privilege escalation turned off. EBS volumes on
  EKS are encrypted.

## Cost

USD, `ap-southeast-2` / `Australia East` list pricing as of December 2026 —
**not** pulled from a live pricing API, so treat these as rough. Check the
[Azure](https://azure.microsoft.com/en-us/pricing/calculator/) /
[AWS](https://calculator.aws/) calculators for anything precise.

**Azure** (`infra/azure`)

| Resource | Approx. cost while running |
|---|---|
| AKS control plane | $0/hr (Free tier) |
| 2x `Standard_D2as_v5` nodes | ~$0.22/hr ($0.108 each) |
| Storage account + blob container | ~$0.01/hr or less |
| App LoadBalancer + public IP | ~$0.03/hr |
| `gateway-ext` LoadBalancer (only if `EXPOSE_K10_DASHBOARD=true`) | ~$0.025/hr |

**AWS** (`infra/aws`)

| Resource | Approx. cost while running |
|---|---|
| EKS control plane | $0.10/hr flat |
| 2x `t3.large` nodes | ~$0.21/hr |
| 1x NAT Gateway + its public IP | ~$0.064/hr + $0.059/GB processed |
| EBS: node root volumes + K10's PVCs (~70Gi) | ~$0.015/hr |
| App LoadBalancer (after the restore) | ~$0.03/hr |
| `gateway-ext` LoadBalancer (only if `EXPOSE_K10_DASHBOARD=true`) | ~$0.025/hr |

**Rough total while both clusters are up: ~$0.65/hr** (~$0.70/hr with both
dashboard LoadBalancers). The demo hostname costs nothing.

## Lifecycle

This is sized for "spin up, record a demo, spin down," not a long-running
environment — nothing here auto-expires.

- Node pools are small (2 nodes each) — enough for K10 + the app + MariaDB,
  not tuned beyond that.
- Destroy right after recording: `python orchestrator/destroy.py`. Before
  touching Terraform it deletes the app and uninstalls K10 on EKS and waits
  for AWS to release their load balancers and EBS volumes — deleting the
  cluster alone would orphan them, and an orphaned load balancer blocks the
  VPC delete. (AKS needs no equivalent step: those live in the cluster's own
  `MC_` resource group, which Azure deletes with it.)
- To preview a teardown without applying it, run `terraform plan -destroy`
  in `infra/azure` or `infra/aws`.
- After destroying, everything in `.kubeconfigs/` and every
  `infra/*/terraform.tfstate*` is stale/empty — safe to delete; `create.py`
  regenerates them.

Not sure whether an environment from an earlier run is still up? Check for
live Terraform state before running anything:

```bash
cd infra/azure && terraform output    # cluster/storage details, if state exists
cd ../aws && terraform output          # same for EKS
```

If both return real output, the clusters already exist — `create.py` is
safe to run again regardless, since every step is idempotent (Terraform
no-ops on unchanged infra, Helm upgrades in place, K10 policies are patched
in place with K10's generated pairing values preserved).

## CI and the app image

Two GitHub Actions workflows. Neither needs cloud credentials or creates
anything billable. `main` is protected: changes go through a pull request,
and the Checks jobs (`terraform`, `helm`, `python`) must pass before it
merges.

- **Checks** (`.github/workflows/checks.yml`) runs on every pull request and
  push to `main`:
  - `terraform fmt` and `terraform validate` for both roots, plus a check
    that `terraform init` changed nothing in the committed lock files apart
    from adding Linux hashes.
  - `helm lint` on the app chart, and a render of K10 at the version pinned
    in `orchestrator/cluster.py` with `k8s/kasten-values.yaml`, so a chart
    bump that rejects these values fails in CI rather than mid-demo.
  - The orchestrator's requirements installing on Python 3.14, every script
    compiling and parsing its arguments, and the `k8s/` manifests parsing.
- **App image** (`.github/workflows/image.yml`) runs when
  `app/veeamon-tour/frontend/` changes. It builds the image for x86_64, the
  architecture AKS and EKS nodes run. On `main` it also publishes it to
  GitHub's container registry as
  `ghcr.io/andre-atkinson/veeamon-tour:sha-<commit>` and `:latest`; the run's
  summary page shows the exact `VEEAMON_IMAGE` line to use. Pull requests
  only build it. Use a `sha-` tag rather than `:latest`, so a rebuild between
  backup and restore can't change what's running.

**One manual step:** new GitHub packages start private. After the first
publish, open the package from the repo's **Packages** section and use
**Package settings → Change visibility → Public**, so the clusters can pull
it without a registry login. A fork publishes under its own owner
(`ghcr.io/<owner>/veeamon-tour`).

**Building it yourself** (a fork without Actions, or testing a change before
pushing): `--platform` matters even on Apple Silicon, where a plain
`docker build` produces an arm64 image that fails on the cluster with
`exec format error`.

```bash
docker buildx build --platform linux/amd64 -t <registry>/veeamon-tour:<tag> \
  --push app/veeamon-tour/frontend
```

**Supply chain.** The workflows follow the same caution as the
[version pins](#version-pins-and-the-hashicorp-incident):
- Terraform is downloaded at the pinned 1.15.5 and checked against a SHA256
  from HashiCorp's signed, pre-breach checksum file, rather than installed by
  an action.
- The two actions used, `actions/checkout` and `actions/setup-python`, are
  pinned to commits, not tags that can be moved.
- The image is built and pushed with plain `docker` commands, so no
  third-party action runs alongside the token that can publish packages, and
  only the push step gets that token.

## Version pins and the HashiCorp incident

On 5 December 2026 HashiCorp's CI systems were breached
([HCSEC-2026-64](https://discuss.hashicorp.com/t/hcsec-2026-64-security-update-regarding-hashicorp-ci-systems/78844)).
HashiCorp has found no tampered releases, but until it finishes rotating
credentials it asks users to pin providers with lock files and avoid
automated upgrades. This repo does that:

- Every Terraform provider is pinned to an exact version released before
  5 December, including the `tls`/`time`/`cloudinit`/`null` providers the EKS
  module would otherwise float to the newest release (`>=` constraints).
  Modules are pinned to exact versions too.
- `infra/*/.terraform.lock.hcl` are committed. Their checksums were checked
  against the signed `SHA256SUMS` on releases.hashicorp.com **and** against
  lock files that unrelated public projects committed before 5 December — so
  they describe the pre-breach releases, independently of HashiCorp's own
  assurances. `terraform init` refuses any package that doesn't match.
- The orchestrator only ever runs plain `terraform init`, never `-upgrade`.

Don't run `terraform init -upgrade` or upgrade the Terraform CLI itself until
HashiCorp closes the incident. When it does, bump one provider at a time and
review the lock file diff.

## Design notes

Decisions and bugs worth knowing about if you're modifying this repo:

- **Terraform stops at the cluster boundary.** Terraform builds the cloud
  resources; everything inside the clusters goes on with `kubectl apply` and
  `helm upgrade --install` from `orchestrator/cluster.py`. An earlier version
  installed K10 through Terraform's helm/kubernetes providers, which forced a
  workaround: `kubernetes_manifest` validates custom resources against the
  live CRD schema at *plan* time, so K10's Profile and the snapshot classes
  couldn't be planned in the same apply that installed their CRDs, and were
  created from Python instead. The Kubernetes provider's own docs recommend
  keeping cluster and in-cluster resources in separate applies; with no plan
  phase for in-cluster objects, the problem doesn't arise.
- **EKS gets snapshot support from the managed `snapshot-controller` add-on**
  (AWS's recommended route, includes the CRDs), replacing the community
  piraeus.io Helm chart. EKS also ships no StorageClass for the EBS CSI
  driver, so `k8s/eks/storageclass.yaml` adds a default `ebs-gp3` — applied
  before K10, whose own PVCs need it. AKS has both out of the box; it only
  needs K10's annotation on its existing `csi-azuredisk-vsc`.
- **K10 dashboard login over plain HTTP needs `auth.secureCookies: false`.**
  K10 defaults it to `true`, marking the session cookie `Secure`; nothing
  here terminates TLS in front of K10, so browsers dropped the cookie and a
  valid token bounced straight back to the login screen.
- **Why `EXPOSE_K10_DASHBOARD` defaults to `false`.** A `LoadBalancer`
  Service serves K10's login page over plain HTTP; port-forward tunnels
  through the Kubernetes API server, gated by your kubeconfig and
  `ADMIN_CIDRS`. Set it `true` if you want both dashboards reachable without
  a foreground `kubectl port-forward` mid-recording. K10's chart has no
  source-range setting, so `cluster.install_k10` sets the standard
  `load-balancer-source-ranges` annotation through
  `externalGateway.annotations` (so the load balancer is never created
  open), then patches `spec.loadBalancerSourceRanges` onto `gateway-ext`.
- **AKS nodes are `Standard_D2as_v5`, not B-series.** AKS doesn't support
  B-series VMs for system node pools, and B-series v1 is retiring (November
  2028; new subscriptions already can't deploy it). D2as_v5 is the same
  2 vCPU / 8 GiB shape at about the same price, and meets the x86-64-v3 CPU
  requirement Kasten added in 9.0.8.
- **The demo app's MariaDB is a self-authored StatefulSet**, not a Bitnami
  chart dependency — Bitnami prunes old image tags on a schedule outside
  this repo's control, which broke an earlier build. It's pinned to the
  `11.8` LTS series so backup and restore sides can't pull different minors.
- **Image pull policy is `Always`**, not `IfNotPresent` — this project used
  to rebuild and push the same `:latest` tag repeatedly, and a node that
  already cached an older `:latest` never re-pulled after a newer image was
  pushed (in one case, the wrong architecture). CI's `sha-` tags avoid that,
  but `Always` stays as a guard for anyone still using `:latest`.
- **Version pins age out.** Kasten moves roughly monthly; before bumping
  `K10_CHART_VERSION`, check its
  [Kubernetes support matrix](https://docs.kasten.io/latest/operating/support.html)
  against `kubernetes_version` in `infra/azure` and `infra/aws` — 9.0.2
  only supported up to 1.34 while this repo ran 1.36. Both clouds retire
  Kubernetes minors on their own schedule too (1.36: AKS June 2027, EKS
  August 2027).
- The demo app's data model is a live check-in counter + guestbook
  (`app/veeamon-tour/frontend/app.py`), seeded with placeholder city stops
  — not a real tour schedule. It runs under gunicorn in the container.
