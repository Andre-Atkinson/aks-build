terraform {
  required_version = ">= 1.8"

  # Exact pins, not ~> ranges: HashiCorp's CI was breached on 5 Dec 2026
  # (HCSEC-2026-64) and it asks users to avoid upgrades until it finishes
  # rotating signing credentials. Every version here was released before
  # 5 Dec, and .terraform.lock.hcl holds checksums cross-checked against
  # lock files other projects committed before that date. Bump deliberately,
  # one provider at a time, once HashiCorp closes the incident.
  #
  # tls/time/cloudinit/null aren't used directly here - the EKS module and its
  # submodules require them with open-ended ">=" constraints, so they're
  # pinned at the root to stop them floating to a post-breach release.
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0" # released 3 Dec 2026
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "4.4.2"
    }
    time = {
      source  = "hashicorp/time"
      version = "0.14.2"
    }
    cloudinit = {
      source  = "hashicorp/cloudinit"
      version = "2.4.1"
    }
    null = {
      source  = "hashicorp/null"
      version = "3.3.2"
    }
  }
}

# Auth comes from the standard AWS credential chain (`aws configure` / SSO /
# env vars) - no long-lived keys are created or stored by this build.
provider "aws" {
  region = var.region
}

resource "random_id" "suffix" {
  byte_length = 3
}

locals {
  name = "k10dr${random_id.suffix.hex}"
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "6.9.0" # exact: module code isn't covered by .terraform.lock.hcl

  name = local.name
  cidr = "10.90.0.0/16"

  azs             = ["${var.region}a", "${var.region}b"]
  private_subnets = ["10.90.1.0/24", "10.90.2.0/24"]
  public_subnets  = ["10.90.101.0/24", "10.90.102.0/24"]

  enable_nat_gateway   = true
  single_nat_gateway   = true
  enable_dns_hostnames = true

  # Required by the EKS load balancer controller / ingress to auto-discover subnets.
  public_subnet_tags = {
    "kubernetes.io/role/elb" = "1"
  }
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = "1"
  }

  tags = {
    environment = "k10-dr-demo"
  }
}

# EKS Pod Identity role for the EBS CSI driver addon - avoids static AWS keys
# and avoids standing up an OIDC/IRSA provider just for this one addon.
resource "aws_iam_role" "ebs_csi" {
  name = "${local.name}-ebs-csi"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "pods.eks.amazonaws.com"
      }
      Action = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}

module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "21.30.2" # exact: module code isn't covered by .terraform.lock.hcl

  name               = local.name
  kubernetes_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  # Public, but only to admin_cidrs. Nodes reach the API through the private
  # endpoint (on by default in this module), so they aren't in this list.
  endpoint_public_access       = true
  endpoint_public_access_cidrs = var.admin_cidrs

  enable_cluster_creator_admin_permissions = true

  eks_managed_node_groups = {
    default = {
      ami_type       = "AL2023_x86_64_STANDARD"
      instance_types = var.node_instance_type
      min_size       = 1
      max_size       = var.node_desired_size + 1
      desired_size   = var.node_desired_size
    }
  }

  # K10 needs: (1) the EBS CSI driver to snapshot/provision volumes, and
  # (2) the CSI snapshot controller + VolumeSnapshot CRDs, which EKS doesn't
  # ship by default. The managed snapshot-controller add-on (AWS's
  # recommended route, includes the CRDs) replaces the community piraeus.io
  # Helm chart this repo used to install - and because the CRDs now exist as
  # soon as this apply finishes, k8s/eks/volumesnapshotclass.yaml can be
  # applied like any other manifest.
  #
  # vpc-cni and eks-pod-identity-agent need before_compute=true - without it,
  # the module creates the node group before the CNI addon exists, so nodes
  # come up with no pod networking and never go Ready ("cni plugin not
  # initialized"), which is exactly what happened on the first real run.
  addons = {
    aws-ebs-csi-driver = {
      pod_identity_association = [{
        role_arn        = aws_iam_role.ebs_csi.arn
        service_account = "ebs-csi-controller-sa"
      }]
    }
    eks-pod-identity-agent = {
      before_compute = true
    }
    coredns             = {}
    kube-proxy          = {}
    snapshot-controller = {}
    vpc-cni = {
      before_compute = true
    }
  }

  tags = {
    environment = "k10-dr-demo"
  }
}
