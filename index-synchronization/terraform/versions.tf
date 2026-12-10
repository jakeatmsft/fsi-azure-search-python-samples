terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.81"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
  }
}

provider "azurerm" {
  features {
    storage {
      data_plane_available = !var.private_storage
    }
  }

  subscription_id     = var.subscription_id
  storage_use_azuread = true
}
