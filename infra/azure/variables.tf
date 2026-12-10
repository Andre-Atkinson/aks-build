variable "subscription_id" {
  description = "Azure subscription ID to deploy into"
  type        = string
}

variable "location" {
  description = "Azure region for the resource group, storage account, and AKS cluster"
  type        = string
  default     = "Australia East"
}

variable "kubernetes_version" {
  description = "AKS Kubernetes minor version (kept aligned with the EKS build in infra/aws). Must be on Kasten's support matrix for the chart version in orchestrator/cluster.py (https://docs.kasten.io/latest/operating/support.html) AND in AKS standard support - check `az aks get-versions --location <region> --output table` for 'KubernetesOfficial', not just 'AKSLongTermSupport'. 1.36 reaches AKS end of life Jun 2027."
  type        = string
  default     = "1.36"
}

variable "node_count" {
  description = "Kept small - this cluster is meant to be created, demoed, and destroyed the same session"
  type        = number
  default     = 2
}

variable "node_vm_size" {
  description = "2 vCPU / 8 GiB, about the same hourly price as the B2ms this replaced. Not B-series: AKS doesn't support B-series for system node pools, and B-series v1 is retiring (Nov 2028; new subscriptions already can't deploy it). Needs an x86-64-v3 CPU for Kasten 9.0.8+ - AMD EPYC Dasv5 qualifies."
  type        = string
  default     = "Standard_D2as_v5"
}

variable "admin_cidrs" {
  description = "Addresses allowed to reach the cluster API, in CIDR form. orchestrator/*.py set this from ADMIN_CIDRS in .env, or the public IP of the machine running them."
  type        = list(string)

  validation {
    condition     = length(var.admin_cidrs) > 0 && alltrue([for cidr in var.admin_cidrs : can(cidrhost(cidr, 0))])
    error_message = "admin_cidrs needs at least one valid CIDR, e.g. 203.0.113.7/32."
  }
}
