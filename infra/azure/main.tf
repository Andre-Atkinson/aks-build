terraform {
  required_version = ">= 1.8"

  # Exact pins, not ~> ranges: HashiCorp's CI was breached on 5 Dec 2026
  # (HCSEC-2026-64) and it asks users to avoid upgrades until it finishes
  # rotating signing credentials. Every version here was released before
  # 5 Dec, and .terraform.lock.hcl holds checksums cross-checked against
  # lock files other projects committed before that date. Bump deliberately,
  # one provider at a time, once HashiCorp closes the incident.
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "5.16.0" # released 3 Dec 2026
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
  }
}

# Auth comes from `az login` (Azure CLI credential chain) - no service principal
# secrets are created or stored by this build.
provider "azurerm" {
  features {}
  subscription_id = var.subscription_id

  # azurerm 5.x registers no Resource Providers by default (4.x registered a
  # large "legacy" set). Register only what this build actually creates - a
  # no-op on subscriptions that already have them.
  resource_providers_to_register = [
    "Microsoft.Compute",
    "Microsoft.ContainerService",
    "Microsoft.Network",
    "Microsoft.Storage",
  ]
}

resource "random_id" "suffix" {
  byte_length = 3
}

locals {
  name = "k10dr${random_id.suffix.hex}"
}

resource "azurerm_resource_group" "default" {
  name     = local.name
  location = var.location

  tags = {
    environment = "k10-dr-demo"
  }
}

resource "azurerm_storage_account" "default" {
  name                     = local.name
  resource_group_name      = azurerm_resource_group.default.name
  location                 = azurerm_resource_group.default.location
  account_tier             = "Standard"
  account_replication_type = "LRS"

  # The container below is private already; this stops anything in the
  # account from ever being switched to anonymous read.
  allow_nested_items_to_be_public = false
}

# Shared export/import location for Kasten K10 on both AKS and EKS.
resource "azurerm_storage_container" "default" {
  name                  = local.name
  storage_account_id    = azurerm_storage_account.default.id
  container_access_type = "private"
}

resource "azurerm_kubernetes_cluster" "default" {
  name                = local.name
  location            = azurerm_resource_group.default.location
  resource_group_name = azurerm_resource_group.default.name

  dns_prefix         = local.name
  kubernetes_version = var.kubernetes_version

  default_node_pool {
    name            = "default"
    node_count      = var.node_count
    vm_size         = var.node_vm_size
    os_disk_size_gb = 30
  }

  # Required block as of azurerm 5.x. "Manual" = the fixed-size node pool
  # above, not AKS node auto-provisioning (Karpenter).
  node_provisioning_profile {
    mode = "Manual"
  }

  # Set explicitly rather than relying on the provider/API default - kubenet
  # is being retired (31 Mar 2028), and Azure CNI Overlay is Microsoft's
  # recommended plugin for new clusters.
  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
  }

  identity {
    type = "SystemAssigned"
  }

  role_based_access_control_enabled = true

  # Only these addresses can reach the cluster API. AKS also allows the
  # cluster's own outbound IP (its Standard load balancer's) automatically,
  # so nodes keep working.
  api_server_access_profile {
    authorized_ip_ranges = var.admin_cidrs
  }

  tags = {
    environment = "k10-dr-demo"
  }
}
