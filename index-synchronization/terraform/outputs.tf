output "resource_group_name" {
  description = "Resource group containing the deployment."
  value       = azurerm_resource_group.function.name
}

output "function_package_file" {
  description = "Generated ZIP; publish with Azure CLI when deploy_with_terraform=false."
  value       = abspath(data.archive_file.function.output_path)
}

output "function_app_name" {
  description = "Function App running the periodic synchronization."
  value       = azurerm_linux_function_app.function.name
}

output "function_app_id" {
  description = "Azure resource ID of the Function App."
  value       = azurerm_linux_function_app.function.id
}

output "managed_identity_client_id" {
  description = "User-assigned identity selected by the Function and Durable storage."
  value       = azurerm_user_assigned_identity.function.client_id
}

output "managed_identity_principal_id" {
  description = "Principal with the Search and storage role assignments."
  value       = azurerm_user_assigned_identity.function.principal_id
}

output "report_container_url" {
  description = "Private report container, created by the Function on its first run."
  value       = "${azurerm_storage_account.function.primary_blob_endpoint}${local.report_container}"
}

output "function_outbound_ip_addresses" {
  description = "Possible outbound IPs to consider when configuring existing Search service firewalls."
  value       = azurerm_linux_function_app.function.possible_outbound_ip_address_list
}

output "schedule" {
  description = "Configured timer schedule in UTC and whether new scheduled runs are enabled."
  value = {
    enabled = var.schedule_enabled
    cron    = var.sync.schedule
  }
}
