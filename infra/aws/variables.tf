variable "region" {
  description = "AWS region to deploy the EKS cluster into"
  type        = string
  default     = "ap-southeast-2"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes minor version (kept aligned with the AKS build in infra/azure). Must be on Kasten's support matrix for the chart version in orchestrator/cluster.py (https://docs.kasten.io/latest/operating/support.html) AND in EKS standard support - check `aws eks describe-cluster-versions`. 1.36 leaves EKS standard support 2 Aug 2027."
  type        = string
  default     = "1.36"
}

variable "node_instance_type" {
  description = "Burstable t3: matches infra/azure's B-series choice - cheaper than m5.large for a short-lived demo cluster"
  type        = list(string)
  default     = ["t3.large"]
}

variable "node_desired_size" {
  description = "Kept small - this cluster is meant to be created, demoed, and destroyed the same session"
  type        = number
  default     = 2
}

variable "admin_cidrs" {
  description = "Addresses allowed to reach the cluster API, in CIDR form. orchestrator/*.py set this from ADMIN_CIDRS in .env, or the public IP of the machine running them."
  type        = list(string)

  validation {
    condition     = length(var.admin_cidrs) > 0 && alltrue([for cidr in var.admin_cidrs : can(cidrhost(cidr, 0))])
    error_message = "admin_cidrs needs at least one valid CIDR, e.g. 203.0.113.7/32."
  }
}
