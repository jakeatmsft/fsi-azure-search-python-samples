locals {
  suffix               = substr(sha256("${var.subscription_id}/${var.name_prefix}/${var.location}"), 0, 8)
  primary_service_name = reverse(split("/", var.primary_search_service_id))[0]
  dr_service_name      = reverse(split("/", var.dr_search_service_id))[0]
  report_container     = "index-synchronization"
  tags                 = merge({ sample = "index-synchronization" }, var.tags)

  # Explicitly package runtime files; local settings, Terraform state, and docs stay out.
  package_files = toset([
    "artifacts.py",
    "configuration.py",
    "function_app.py",
    "host.json",
    "requirements.txt",
    "search_access.py",
    "synchronization.py",
  ])
  package_hash = sha256(join("", [
    for name in sort(tolist(local.package_files)) : "${name}:${filesha256("${path.module}/../${name}")}"
  ]))

  # Using a map keyed by scope and role also handles two indexes on the same service.
  search_roles = {
    for assignment in [
      { scope = var.primary_search_service_id, role = "Search Index Data Reader" },
      { scope = var.dr_search_service_id, role = "Search Index Data Contributor" },
      { scope = var.primary_search_service_id, role = "Search Service Contributor" },
      { scope = var.dr_search_service_id, role = "Search Service Contributor" },
    ] : "${lower(assignment.scope)}|${assignment.role}" => assignment...
  }

  host_storage_roles = toset([
    "Storage Blob Data Owner",
    "Storage Queue Data Contributor",
    "Storage Table Data Contributor",
    "Storage Account Contributor",
  ])
}

resource "azurerm_resource_group" "function" {
  name     = "${var.name_prefix}-rg"
  location = var.location
  tags     = local.tags
}

resource "azurerm_user_assigned_identity" "function" {
  name                = "${var.name_prefix}-identity"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  tags                = local.tags
}

resource "azurerm_storage_account" "function" {
  name                            = "st${substr(replace(var.name_prefix, "-", ""), 0, 12)}${local.suffix}"
  resource_group_name             = azurerm_resource_group.function.name
  location                        = azurerm_resource_group.function.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  account_kind                    = "StorageV2"
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = false
  public_network_access_enabled   = !var.private_storage
  tags                            = local.tags
}

# The same dedicated account holds host blobs/queues/tables and the private report
# container, which the Function creates on its first run using its managed identity.
resource "azurerm_role_assignment" "host_storage" {
  for_each = local.host_storage_roles

  scope                            = azurerm_storage_account.function.id
  role_definition_name             = each.value
  principal_id                     = azurerm_user_assigned_identity.function.principal_id
  principal_type                   = "ServicePrincipal"
  skip_service_principal_aad_check = true
}

resource "azurerm_role_assignment" "search" {
  for_each = local.search_roles

  scope                            = each.value[0].scope
  role_definition_name             = each.value[0].role
  principal_id                     = azurerm_user_assigned_identity.function.principal_id
  principal_type                   = "ServicePrincipal"
  skip_service_principal_aad_check = true
}

resource "azurerm_service_plan" "function" {
  name                = "${var.name_prefix}-plan"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  os_type             = "Linux"
  sku_name            = var.service_plan_sku
  tags                = local.tags
}

resource "azurerm_log_analytics_workspace" "function" {
  name                = "${var.name_prefix}-logs"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = local.tags
}

resource "azurerm_application_insights" "function" {
  name                = "${var.name_prefix}-insights"
  resource_group_name = azurerm_resource_group.function.name
  location            = azurerm_resource_group.function.location
  workspace_id        = azurerm_log_analytics_workspace.function.id
  application_type    = "web"
  tags                = local.tags
}

data "archive_file" "function" {
  type        = "zip"
  output_path = "${path.module}/.build/function-${local.package_hash}.zip"

  dynamic "source" {
    for_each = local.package_files
    content {
      filename = source.value
      content  = file("${path.module}/../${source.value}")
    }
  }
}

resource "azurerm_linux_function_app" "function" {
  name                                           = "${var.name_prefix}-${local.suffix}-func"
  resource_group_name                            = azurerm_resource_group.function.name
  location                                       = azurerm_resource_group.function.location
  service_plan_id                                = azurerm_service_plan.function.id
  storage_account_name                           = azurerm_storage_account.function.name
  storage_uses_managed_identity                  = true
  functions_extension_version                    = "~4"
  https_only                                     = true
  builtin_logging_enabled                        = false
  ftp_publish_basic_authentication_enabled       = false
  webdeploy_publish_basic_authentication_enabled = var.deploy_with_terraform
  virtual_network_subnet_id                      = var.private_storage ? azurerm_subnet.function[0].id : null

  # The provider uses the SCM publishing endpoint for ZIP deployment. A source hash
  # in the filename makes subsequent applies deploy changes to code or requirements.
  zip_deploy_file = var.deploy_with_terraform ? data.archive_file.function.output_path : null

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.function.id]
  }

  site_config {
    always_on                              = true
    ftps_state                             = "Disabled"
    minimum_tls_version                    = "1.2"
    scm_minimum_tls_version                = "1.2"
    vnet_route_all_enabled                 = var.private_storage
    application_insights_connection_string = azurerm_application_insights.function.connection_string

    application_stack {
      python_version = "3.12"
    }
  }

  app_settings = {
    FUNCTIONS_WORKER_RUNTIME               = "python"
    AZURE_CLIENT_ID                        = azurerm_user_assigned_identity.function.client_id
    AzureWebJobsStorage__credential        = "managedidentity"
    AzureWebJobsStorage__clientId          = azurerm_user_assigned_identity.function.client_id
    SCM_DO_BUILD_DURING_DEPLOYMENT         = "true"
    ENABLE_ORYX_BUILD                      = "true"
    "AzureWebJobs.scheduled_sync.Disabled" = tostring(!var.schedule_enabled)
    SYNC_SCHEDULE                          = var.sync.schedule
    SYNC_MODE                              = var.sync.mode
    PRIMARY_SEARCH_ENDPOINT                = "https://${local.primary_service_name}.search.windows.net"
    PRIMARY_INDEX_NAME                     = var.primary_index_name
    DR_SEARCH_ENDPOINT                     = "https://${local.dr_service_name}.search.windows.net"
    DR_INDEX_NAME                          = var.dr_index_name
    REPORT_STORAGE_ACCOUNT_URL             = azurerm_storage_account.function.primary_blob_endpoint
    REPORT_CONTAINER                       = local.report_container
    VERSION_FIELD                          = var.sync.version_field
    DELETE_EXTRAS                          = tostring(var.sync.delete_extras)
    SOURCE_STABLE                          = tostring(var.sync.source_stable)
    SINGLE_PAGE_SCAN                       = tostring(var.sync.single_page_scan)
    SCAN_PAGE_SIZE                         = tostring(var.sync.scan_page_size)
    COMPARE_PAGE_SIZE                      = tostring(var.sync.compare_page_size)
    WRITE_BATCH_SIZE                       = tostring(var.sync.write_batch_size)
    MAX_WRITE_ATTEMPTS                     = tostring(var.sync.max_write_attempts)
    VERIFY_ATTEMPTS                        = tostring(var.sync.verify_attempts)
    VERIFY_DELAY_SECONDS                   = tostring(var.sync.verify_delay_seconds)
  }

  tags = local.tags

  lifecycle {
    # Oryx can set this after a remote build; do not remove its generated value.
    ignore_changes = [app_settings["WEBSITE_RUN_FROM_PACKAGE"]]
  }

  # A user-assigned identity lets RBAC exist before the app is created and published.
  depends_on = [
    azurerm_role_assignment.host_storage,
    azurerm_role_assignment.search,
    azurerm_private_endpoint.storage,
    azurerm_private_dns_zone_virtual_network_link.storage,
  ]
}
