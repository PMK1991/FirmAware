output "resource_group_name" {
  value = module.foundation.resource_group_name
}

output "container_registry_login_server" {
  value = module.foundation.container_registry_login_server
}

output "container_registry_name" {
  value = module.foundation.container_registry_name
}

output "storage_account_name" {
  value = module.storage.storage_account_name
}

output "machine_learning_workspace_name" {
  value = module.workspace.workspace_name
}

output "compute_cluster_name" {
  value = module.workspace.compute_cluster_name
}

output "online_endpoint_name" {
  value = module.endpoints.online_endpoint_name
}

output "key_vault_name" {
  value = module.foundation.key_vault_name
}

# The deploy workflows branch on this. Dev keeps the online endpoint off because
# managed endpoints cannot scale to zero, so the deploy/smoke/promote steps must
# be skipped rather than fail against an endpoint that was never created.
output "online_endpoint_enabled" {
  value = tostring(var.online_endpoint_enabled)
}

output "online_instance_type" {
  description = "Read by deploy_endpoint.sh so deployment sizing is env-scoped, not hardcoded in YAML."
  value       = var.online_instance_type
}

output "online_min_instances" {
  description = "Read by deploy_endpoint.sh. Exported so prod cannot silently inherit the shell default of 0."
  value       = tostring(var.online_min_instances)
}

output "batch_endpoint_name" {
  value = module.endpoints.batch_endpoint_name
}

output "endpoint_identity_resource_id" {
  value = module.identity.endpoint_identity_id
}

output "workspace_identity_client_id" {
  value = module.identity.workspace_identity_client_id
}

output "cicd_identity_client_id" {
  description = "Set as AZURE_CLIENT_ID in GitHub; there is no secret to pair it with."
  value       = module.identity.cicd_identity_client_id
}

output "cicd_identity_principal_id" {
  description = <<-EOT
    Read by security_check.sh control 4. The CI identity lives in the shared
    state resource group, so an `az identity list -g <env-rg>` would not find it
    and the most privileged principal would go unchecked. Sourced from Terraform
    rather than Microsoft Graph because the deploy identity cannot read Graph.
  EOT
  value       = module.identity.cicd_identity_principal_id
}

# The URIs the application is configured with. Emitting them here means the
# deploy workflow never hand-assembles a path that could drift from the storage
# module's naming.
output "data_uri" {
  value = module.storage.data_uri
}

output "artifacts_uri" {
  value = module.storage.artifacts_uri
}

output "scores_uri" {
  value = module.storage.scores_uri
}

output "scores_container_id" {
  description = "Read by smoke_test_app.sh, which asserts the page's identity holds read and only read on this exact container."
  value       = module.storage.container_ids["scores"]
}

# --- the hosted page ----------------------------------------------------------

output "app_name" {
  value = module.app.app_name
}

output "foundry_endpoint" {
  description = "OpenAI-compatible base URL for the evidence layer's models; Entra ID only."
  value       = module.evidence.foundry_endpoint
}

output "search_endpoint" {
  description = "Azure AI Search holding the corpus index behind the firmaware-corpus alias; Entra ID only."
  value       = module.evidence.search_endpoint
}

output "app_url" {
  description = "Where the page is served. Printed by every deploy so a run log states what is live and where."
  value       = module.app.url
}

output "app_fqdn" {
  value = module.app.fqdn
}

output "app_identity_client_id" {
  value = module.identity.app_identity_client_id
}

output "app_identity_name" {
  value = module.identity.app_identity_name
}

output "app_entra_auth_enabled" {
  value = tostring(var.app_entra_auth_enabled)
}

output "app_identity_principal_id" {
  description = "Read by smoke_test_app.sh, which asserts this principal holds four read-only assignments and nothing that can write."
  value       = module.identity.app_identity_principal_id
}

# --- agentic workflow layer ---------------------------------------------------

output "workflow_enabled" {
  value = tostring(var.workflow_enabled)
}

output "workflow_sql_server_name" {
  value = var.workflow_enabled ? module.workflow[0].sql_server_name : null
}

output "workflow_sql_server_fqdn" {
  value = var.workflow_enabled ? module.workflow[0].sql_server_fqdn : null
}

output "workflow_sql_database_name" {
  value = var.workflow_enabled ? module.workflow[0].sql_database_name : null
}

output "workflow_db_uri" {
  description = "Entra-only Azure SQL URI (no credentials)."
  value       = var.workflow_enabled ? module.workflow[0].workflow_db_uri : null
}

output "workflow_acs_endpoint" {
  description = "Keyless Azure Communication Services endpoint."
  value       = var.workflow_enabled ? module.workflow[0].acs_endpoint : null
}

output "workflow_acs_sender_address" {
  value = var.workflow_enabled ? module.workflow[0].acs_sender_address : null
}