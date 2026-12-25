output "sql_server_id" {
  value = azurerm_mssql_server.workflow.id
}

output "sql_server_name" {
  value = azurerm_mssql_server.workflow.name
}

output "sql_server_fqdn" {
  value = azurerm_mssql_server.workflow.fully_qualified_domain_name
}

output "sql_database_name" {
  value = azurerm_mssql_database.workflow.name
}

output "sql_database_id" {
  value = azurerm_mssql_database.workflow.id
}

output "workflow_db_uri" {
  description = "Keyless Entra-only Azure SQL URI consumed by firmaware.agents.store.store_from_uri()."
  value       = "azuresql://${azurerm_mssql_server.workflow.fully_qualified_domain_name}/${azurerm_mssql_database.workflow.name}"
}

output "acs_id" {
  value = azurerm_communication_service.this.id
}

output "acs_endpoint" {
  description = "Keyless Azure Communication Services endpoint reached with DefaultAzureCredential."
  value       = "https://${azurerm_communication_service.this.hostname}"
}

output "acs_sender_address" {
  description = "Verified Azure-managed sender address for transactional approval briefings."
  value       = "DoNotReply@${azurerm_email_communication_service_domain.this.mail_from_sender_domain}"
}
