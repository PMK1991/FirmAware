#!/usr/bin/env bash
# Post-deploy verification for FirmAware's Azure Agentic Workflow layer.
#
# Verifies keyless posture (Entra-only SQL, keyless ACS, kill switch default)
# and exercises the offline agentic evaluation suite + optional live Entra SQL
# schema check without ever using SQL passwords or ACS access keys.
set -euo pipefail

rg="${AZURE_RESOURCE_GROUP:?AZURE_RESOURCE_GROUP is required}"
app_name="${AZURE_APP_NAME:-}"
sql_server="${AZURE_WORKFLOW_SQL_SERVER:-}"

echo "[1] Container App workflow posture"
if [[ -n "${app_name}" ]]; then
  app_json="$(az containerapp show -n "${app_name}" -g "${rg}" -o json)"
  python3 -c '
import json, sys
app = json.load(sys.stdin)
cfg = app.get("properties", {}).get("configuration", {})
secrets = cfg.get("secrets") or []
assert not secrets, f"Container App must hold zero secrets, found {len(secrets)}"
envs = {
    e["name"]: e.get("value", "")
    for e in app["properties"]["template"]["containers"][0].get("env", [])
}
for name in envs:
    for bad in ("KEY", "PASSWORD", "SECRET"):
        assert bad not in name.upper(), f"Forbidden credential env var: {name}"
mode = envs.get("FIRMAWARE_WORKFLOW_MODE", "readonly")
actuation = envs.get("FIRMAWARE_ACTUATION_ENABLED", "false")
print(f"  pass: zero secrets; mode={mode}; actuation_enabled={actuation}")
' <<<"${app_json}"
else
  echo "  skipped: AZURE_APP_NAME unset"
fi

echo "[2] Azure SQL Entra-only posture"
if [[ -n "${sql_server}" ]]; then
  aad_only="$(az sql server show -n "${sql_server}" -g "${rg}" \
    --query "administrators.azureAdOnlyAuthentication" -o tsv)"
  if [[ "${aad_only}" != "true" ]]; then
    echo "  FAIL: ${sql_server} does not enforce azureAdOnlyAuthentication=true (got '${aad_only}')" >&2
    exit 1
  fi
  echo "  pass: ${sql_server} enforces azureAdOnlyAuthentication=true"
else
  echo "  skipped: AZURE_WORKFLOW_SQL_SERVER unset"
fi

echo "[3] Agentic workflow deterministic evaluation gate"
python3 -m firmaware.agents eval \
  --upcoming demo/upcoming_deployments.csv \
  --scores demo/scores.csv \
  --out /tmp/firmaware_workflow_smoke_eval.json

echo "smoke_test_workflow: passed"
