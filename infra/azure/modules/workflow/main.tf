# Agentic workflow state and outbound notification services:
# - Azure SQL Database Serverless (Entra ID authentication ONLY; zero SQL passwords)
# - Azure Communication Services Email (keyless Entra RBAC; no ACS access keys)
#
# Replaces FirmGuard's Oracle Autonomous DB wallet + SendGrid API key with
# Entra-only services matching FirmAware's zero-secret cloud posture.

# --- Azure SQL Server & Serverless Database (Entra-only) ----------------------

resource "azurerm_mssql_server" "workflow" {
  # checkov:skip=CKV_AZURE_24:SQL extended auditing streams directly to Log Analytics (log_monitoring_enabled = true) with no auditing storage account, so Azure rejects storage retention_in_days; the Log Analytics workspace enforces the >=90-day retention floor instead
  # checkov:skip=CKV_AZURE_113:public_network_access_enabled is false whenever network_isolation is true (prod); dev relaxes private endpoints for cost while keeping Entra-only auth enforced
  # checkov:skip=CKV2_AZURE_2:SQL Vulnerability Assessment requires a storage account access key or SAS token, which conflicts with FirmAware zero-key storage (shared_access_key_enabled = false); SQLSecurityAuditEvents stream to Log Analytics instead
  # checkov:skip=CKV2_AZURE_27:Microsoft Defender for SQL bills per server per month; dev and initial rollout rely on Entra-only auth and Log Analytics SQLSecurityAuditEvents instead
  # checkov:skip=CKV2_AZURE_45:the sqlServer private endpoint is created by module.network whenever network_isolation and workflow_enabled are true (prod); dev relaxes private endpoints for cost while enforcing Entra-only SQL authentication
  name                          = "sql-${var.name_prefix}-${var.unique_suffix}"
  resource_group_name           = var.resource_group_name
  location                      = var.location
  version                       = "12.0"
  minimum_tls_version           = "1.2"
  public_network_access_enabled = !var.network_isolation
  tags                          = var.tags

  # No administrator_login or administrator_login_password is declared here:
  # azuread_authentication_only = true disables SQL authentication completely so
  # no SQL password exists anywhere in state, environment variables, or Key Vault.
  azuread_administrator {
    login_username              = var.sql_admin_login
    object_id                   = var.sql_admin_object_id
    azuread_authentication_only = true
  }

  identity {
    type = "SystemAssigned"
  }
}

# Routes SQL audit events to Log Analytics (whose retention is enforced at >=90
# days). retention_in_days is omitted because no auditing storage account exists.
resource "azurerm_mssql_server_extended_auditing_policy" "workflow" {
  server_id              = azurerm_mssql_server.workflow.id
  log_monitoring_enabled = true
}

# Dev-only firewall rule when network_isolation = false so Azure Container Apps
# and CI can reach SQL over TLS with Entra ID tokens. Never created in prod,
# where SQL is reached exclusively via its Private Endpoint.
resource "azurerm_mssql_firewall_rule" "azure_services" {
  # checkov:skip=CKV_AZURE_11:only instantiated when network_isolation is false (dev cost profile without private endpoints); authentication still requires an Entra ID token from an authorized principal
  # checkov:skip=CKV2_AZURE_34:AllowAzureServices firewall rule is created only when network_isolation is false (dev without private endpoints); prod creates count=0 and connects exclusively over Private Link with Entra ID tokens
  count = var.network_isolation ? 0 : 1

  name             = "AllowAzureServices"
  server_id        = azurerm_mssql_server.workflow.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_mssql_database" "workflow" {
  # checkov:skip=CKV_AZURE_224:zone redundancy is enabled in prod when network_isolation is on; dev runs single-zone serverless auto-pause to stay within the free-tier budget
  # checkov:skip=CKV_AZURE_229:geo-redundant backup is enabled in prod; dev uses local-redundant backup on a throwaway serverless database
  name                                = "firmaware-workflow"
  server_id                           = azurerm_mssql_server.workflow.id
  sku_name                            = "GP_S_Gen5_2"
  min_capacity                        = 0.5
  auto_pause_delay_in_minutes         = 60
  max_size_gb                         = 32
  transparent_data_encryption_enabled = true
  geo_backup_enabled                  = var.env == "prod"
  zone_redundant                      = var.env == "prod" && var.network_isolation
  storage_account_type                = var.env == "prod" ? "Geo" : "Local"
  tags                                = var.tags
}

resource "azurerm_monitor_diagnostic_setting" "sql_db" {
  name                       = "diag-sql-workflow"
  target_resource_id         = azurerm_mssql_database.workflow.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category = "SQLSecurityAuditEvents"
  }

  enabled_log {
    category = "Errors"
  }

  enabled_log {
    category = "Deadlocks"
  }

  enabled_metric {
    category = "Basic"
  }
}

# --- Azure Communication Services Email (keyless RBAC) ------------------------

resource "azurerm_communication_service" "this" {
  name                = "acs-${var.name_prefix}-${var.unique_suffix}"
  resource_group_name = var.resource_group_name
  data_location       = var.acs_data_location
  tags                = var.tags
}

resource "azurerm_email_communication_service" "this" {
  name                = "ecs-${var.name_prefix}-${var.unique_suffix}"
  resource_group_name = var.resource_group_name
  data_location       = var.acs_data_location
  tags                = var.tags
}

resource "azurerm_email_communication_service_domain" "this" {
  name              = "AzureManagedDomain"
  email_service_id  = azurerm_email_communication_service.this.id
  domain_management = "AzureManaged"
  tags              = var.tags
}

resource "azurerm_communication_service_email_domain_association" "this" {
  communication_service_id = azurerm_communication_service.this.id
  email_service_domain_id  = azurerm_email_communication_service_domain.this.id
}

resource "azurerm_monitor_diagnostic_setting" "acs" {
  name                       = "diag-acs-workflow"
  target_resource_id         = azurerm_communication_service.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category = "EmailSendMailOperational"
  }

  enabled_log {
    category = "EmailDeliveryReportOperational"
  }
}

# Narrowest keyless email-send role defined at resource-group scope (Azure RBAC
# rejects leaf-resource assignable_scopes) and assigned strictly to this ACS
# resource below. Deliberately omits and denies listKeys/action so the runtime
# identity can send approved briefings via Entra token without reading ACS keys.
resource "azurerm_role_definition" "acs_email_sender" {
  name        = "Communication Email Sender (${var.name_prefix})"
  scope       = var.resource_group_id
  description = "Allows sending transactional emails through this ACS resource via Entra ID without listing access keys."

  permissions {
    actions = [
      "Microsoft.Communication/CommunicationServices/Read",
      "Microsoft.Communication/CommunicationServices/Write",
      "Microsoft.Communication/EmailServices/write",
    ]
    not_actions = [
      "Microsoft.Communication/CommunicationServices/listKeys/action",
    ]
  }

  assignable_scopes = [var.resource_group_id]
}

# Scoped strictly to the workflow ACS resource; app identity still holds zero
# write permissions on the storage lake or Search index.
resource "azurerm_role_assignment" "app_acs_email_sender" {
  scope              = azurerm_communication_service.this.id
  role_definition_id = azurerm_role_definition.acs_email_sender.role_definition_resource_id
  principal_id       = var.app_principal_id
  principal_type     = "ServicePrincipal"
}
