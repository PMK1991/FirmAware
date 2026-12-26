#!/usr/bin/env bash
# Keyless CI bootstrap for FirmAware's Entra-only Azure SQL workflow database.
#
# Runs as the CI identity (the Azure SQL Entra administrator), opens a short-
# lived firewall rule for the runner's egress IP when public access is enabled
# (dev), runs deploy/azure/init_workflow_db.py, and always removes the rule on
# exit. Zero SQL passwords exist anywhere in this path.
set -euo pipefail

rg="${AZURE_RESOURCE_GROUP:?AZURE_RESOURCE_GROUP is required}"
sql_server="${AZURE_WORKFLOW_SQL_SERVER:?AZURE_WORKFLOW_SQL_SERVER is required}"
sql_fqdn="${AZURE_WORKFLOW_SQL_SERVER_FQDN:?AZURE_WORKFLOW_SQL_SERVER_FQDN is required}"
sql_db="${AZURE_WORKFLOW_SQL_DB:-firmaware-workflow}"
app_identity_name="${FIRMAWARE_APP_IDENTITY_NAME:?FIRMAWARE_APP_IDENTITY_NAME is required}"
app_client_id="${FIRMAWARE_APP_CLIENT_ID:?FIRMAWARE_APP_CLIENT_ID is required}"

rule_name="ci-bootstrap-${GITHUB_RUN_ID:-local}"
rule_created="false"

cleanup() {
  if [[ "${rule_created}" == "true" ]]; then
    az sql server firewall-rule delete \
      --resource-group "${rg}" \
      --server "${sql_server}" \
      --name "${rule_name}" \
      --output none 2>/dev/null || true
  fi
}
trap cleanup EXIT

runner_ip="$(curl -fsSL https://api.ipify.org)"
if [[ -n "${runner_ip}" ]]; then
  echo "[init-workflow-db] adding temporary SQL firewall rule for runner IP"
  az sql server firewall-rule create \
    --resource-group "${rg}" \
    --server "${sql_server}" \
    --name "${rule_name}" \
    --start-ip-address "${runner_ip}" \
    --end-ip-address "${runner_ip}" \
    --output none
  rule_created="true"
fi

if ! odbcinst -q -d -n "ODBC Driver 18 for SQL Server" >/dev/null 2>&1; then
  echo "[init-workflow-db] installing Microsoft ODBC Driver 18 on runner"
  # shellcheck disable=SC1091
  . /etc/os-release
  curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
    | sudo gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg
  curl -fsSL "https://packages.microsoft.com/config/ubuntu/${VERSION_ID}/prod.list" \
    | sudo tee /etc/apt/sources.list.d/microsoft-prod.list >/dev/null
  sudo apt-get update -qq
  sudo ACCEPT_EULA=Y apt-get install -y -qq msodbcsql18 unixodbc
fi

python3 -m pip install --quiet --no-cache-dir -e ".[azure-workflow]" azure-identity
python3 deploy/azure/init_workflow_db.py \
  --server "${sql_fqdn}" \
  --database "${sql_db}" \
  --app-identity-name "${app_identity_name}" \
  --app-client-id "${app_client_id}"
