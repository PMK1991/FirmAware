variable "name_prefix" {
  type        = string
  description = "Environment prefix shared across resource names."
}

variable "env" {
  type        = string
  description = "Environment name (dev or prod)."
}

variable "location" {
  type        = string
  description = "Azure region for the workflow SQL Server (defaults to root var.location, or var.workflow_sql_location when overridden)."
}

variable "resource_group_name" {
  type        = string
  description = "Resource group holding all environment resources."
}

variable "resource_group_id" {
  type        = string
  description = "Resource group ID used as the custom role definition assignable scope (Azure RBAC forbids leaf-resource assignable_scopes)."
}

variable "unique_suffix" {
  type        = string
  description = "Deterministic globally-unique suffix for SQL and ACS names."
}

variable "tags" {
  type        = map(string)
  description = "Six mandatory tags applied to every workflow resource."
}

variable "network_isolation" {
  type        = bool
  description = "When true, SQL public network access is disabled and private endpoints carry traffic."
}

variable "log_analytics_workspace_id" {
  type        = string
  description = "Existing Log Analytics workspace receiving SQL and ACS audit logs."
}

variable "sql_admin_login" {
  type        = string
  description = "Entra ID login name (group or managed identity) acting as SQL Entra-only administrator."
}

variable "sql_admin_object_id" {
  type        = string
  description = "Entra ID object ID for the SQL Entra-only administrator."
}

variable "app_principal_id" {
  type        = string
  description = "Principal ID of the Container App user-assigned identity for scoped ACS email send RBAC."
}

variable "acs_data_location" {
  type        = string
  default     = "United States"
  description = "Azure Communication Services data residency region."
}
