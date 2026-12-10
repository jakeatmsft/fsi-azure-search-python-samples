resource "azurerm_virtual_network" "function" {
  count               = var.private_storage ? 1 : 0
  name                = "${var.name_prefix}-vnet"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  address_space       = ["10.110.0.0/16"]
  tags                = local.tags
}

resource "azurerm_subnet" "function" {
  count                = var.private_storage ? 1 : 0
  name                 = "function-integration"
  resource_group_name  = azurerm_resource_group.function.name
  virtual_network_name = azurerm_virtual_network.function[0].name
  address_prefixes     = ["10.110.1.0/24"]

  delegation {
    name = "app-service"
    service_delegation {
      name    = "Microsoft.Web/serverFarms"
      actions = ["Microsoft.Network/virtualNetworks/subnets/action"]
    }
  }
}

resource "azurerm_subnet" "endpoints" {
  count                = var.private_storage ? 1 : 0
  name                 = "private-endpoints"
  resource_group_name  = azurerm_resource_group.function.name
  virtual_network_name = azurerm_virtual_network.function[0].name
  address_prefixes     = ["10.110.2.0/24"]
}

resource "azurerm_private_dns_zone" "storage" {
  for_each            = var.private_storage ? toset(["blob", "queue", "table"]) : toset([])
  name                = "privatelink.${each.key}.core.windows.net"
  resource_group_name = azurerm_resource_group.function.name
  tags                = local.tags
}

resource "azurerm_private_dns_zone_virtual_network_link" "storage" {
  for_each              = azurerm_private_dns_zone.storage
  name                  = "function-vnet"
  resource_group_name   = azurerm_resource_group.function.name
  private_dns_zone_name = each.value.name
  virtual_network_id    = azurerm_virtual_network.function[0].id
  registration_enabled  = false
  tags                  = local.tags
}

resource "azurerm_private_endpoint" "storage" {
  for_each            = azurerm_private_dns_zone.storage
  name                = "${var.name_prefix}-${each.key}-pe"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  subnet_id           = azurerm_subnet.endpoints[0].id
  tags                = local.tags

  private_service_connection {
    name                           = "storage-${each.key}"
    private_connection_resource_id = azurerm_storage_account.function.id
    subresource_names              = [each.key]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "storage"
    private_dns_zone_ids = [each.value.id]
  }
}
