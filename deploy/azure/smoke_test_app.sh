#!/usr/bin/env bash
# Prove a revision of the page is safe to promote, before it takes any traffic.
#
# Everything here runs against the revision's OWN hostname, so the live revision
# keeps serving throughout and a failure costs nothing but a deploy.
#
# What this checks, and one thing it deliberately does not.
#
# It checks that the revision is up, that it is the image that was built, that it
# is configured with the ADLS paths this deployment created, that it holds no
# secrets, and that the identity behind it can read those paths and can write
# nothing at all.
#
# It does NOT assert on the rendered sidebar caption, which the hosting spec
# asks for. Streamlit serves a bootstrap page over HTTP and then renders the
# script over a websocket, so the caption naming the backing store is never in
# the HTML any HTTP client receives. A grep for it would not be a weak check --
# it would be a check that can only ever fail, or, if written the usual way
# round, one that silently never matches. The configuration and the RBAC
# assertions below are what stand in for it: together they say the page is
# pointed at the lake and is able to read it.
set -euo pipefail

env_name="${1:?usage: smoke_test_app.sh <dev|prod> <revision>}"
revision="${2:?revision is required: smoke test the revision, not the endpoint}"

resource_group="${AZURE_RESOURCE_GROUP:?AZURE_RESOURCE_GROUP is required}"
expected_digest="${FIRMAWARE_IMAGE_DIGEST:?FIRMAWARE_IMAGE_DIGEST is required}"
expected_scores_uri="${FIRMAWARE_SCORES_URI:?FIRMAWARE_SCORES_URI is required}"
expected_client_id="${FIRMAWARE_APP_CLIENT_ID:?FIRMAWARE_APP_CLIENT_ID is required}"
app_principal_id="${FIRMAWARE_APP_PRINCIPAL_ID:?FIRMAWARE_APP_PRINCIPAL_ID is required}"
scores_scope="${FIRMAWARE_SCORES_CONTAINER_ID:-}"
workflow_enabled="${FIRMAWARE_WORKFLOW_ENABLED:-false}"
entra_auth_enabled="${FIRMAWARE_APP_ENTRA_AUTH:-false}"

container_app="ca-firmaware-${env_name}"

if [[ ! "${env_name}" =~ ^(dev|prod)$ ]]; then
  echo "Environment must be dev or prod" >&2
  exit 2
fi

az_app() { az containerapp "$@" --name "${container_app}" --resource-group "${resource_group}"; }

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "  pass: $*"; }

fqdn="$(az_app revision show --revision "${revision}" --query "properties.fqdn" -o tsv)"
[[ -n "${fqdn}" && "${fqdn}" != "None" ]] || fail "revision ${revision} has no FQDN; is ingress external?"

echo "[smoke-app] ${revision}"
echo "[smoke-app] https://${fqdn}"

# --- [1] the revision serves --------------------------------------------------
# Generous, because this is a cold start by construction: the revision holds no
# traffic and dev runs at min_replicas 0, so the first request has to pull the
# image and import pandas, plotly and the ADLS client before Streamlit answers.
# Requesting the revision's own hostname is what activates it.

echo "[1] the revision answers on its own hostname"

status=""
for attempt in $(seq 1 40); do
  status="$(curl --silent --show-error --location --max-time 30 \
    --output /dev/null --write-out '%{http_code}' \
    "https://${fqdn}/_stcore/health" || echo "000")"
  [[ "${status}" == "200" ]] && break
  echo "  waiting for the revision to answer (${attempt}/40, last status ${status})"
  sleep 15
done
[[ "${status}" == "200" ]] || fail "/_stcore/health returned ${status} after ~10 minutes"
pass "/_stcore/health returns 200"

# --- [2] the access posture matches the deployment decision -------------------
# When FIRMAWARE_APP_ENTRA_AUTH=true (dev operator workflow mode), Container
# Apps Easy Auth must intercept every unauthenticated GET / (302 to Entra for
# browsers, 401 for non-browser clients) -- returning 200 anonymously would
# expose operator write controls and must fail the deploy.
#
# When FIRMAWARE_APP_ENTRA_AUTH=false (public read-only mode, recorded in
# infra/azure/README.md), GET / must answer 200 anonymously and fail on
# 302/401/403 so an accidental auth toggle never goes unnoticed.

if [[ "${entra_auth_enabled}" == "true" ]]; then
  echo "[2] the page enforces Entra ID Easy Auth (no anonymous access)"
  browser_headers="$(curl --silent --show-error --max-time 60 --dump-header - \
    --output /dev/null \
    -A "Mozilla/5.0 (X11; Linux x86_64)" \
    -H "Accept: text/html,application/xhtml+xml" \
    "https://${fqdn}/")" || fail "could not probe GET / on https://${fqdn}/"
  browser_status="$(awk 'NR==1 {print $2}' <<<"${browser_headers}" | tr -d '\r')"
  location_hdr="$(awk 'tolower($0) ~ /^location:/ {print; exit}' <<<"${browser_headers}" | tr -d '\r')"
  case "${browser_status}" in
    302)
      if grep -Eqi 'login\.(microsoftonline|windows)\.net' <<<"${location_hdr}"; then
        pass "browser GET / redirects (302) to Entra ID login"
      else
        fail "browser GET / returned 302 but Location is not Entra ID: ${location_hdr}"
      fi
      ;;
    401|403)
      pass "unauthenticated GET / refused (${browser_status}) by Entra ID Easy Auth"
      ;;
    200)
      fail "GET / returned 200 anonymously while FIRMAWARE_APP_ENTRA_AUTH=true -- refusing to expose operator workflow without Entra login (see infra/azure/README.md)"
      ;;
    *)
      fail "GET / returned unexpected status ${browser_status:-empty} under Entra Easy Auth"
      ;;
  esac
else
  echo "[2] the page is reachable without credentials"
  root_status="$(curl --silent --show-error --location --max-time 60 \
    --output /dev/null --write-out '%{http_code}' "https://${fqdn}/" || echo "000")"
  case "${root_status}" in
    200) pass "GET / returns 200 to an unauthenticated caller, as intended" ;;
    302|401|403)
      fail "GET / returned ${root_status}: something is requiring authentication. \
That may well be an improvement, but it contradicts the recorded decision -- \
update infra/azure/README.md and this check together." ;;
    *) fail "GET / returned ${root_status}" ;;
  esac
fi

# --- [3] HTTPS only -----------------------------------------------------------

echo "[3] there is no plaintext listener"

http_status="$(curl --silent --show-error --max-time 30 \
  --output /dev/null --write-out '%{http_code}' "http://${fqdn}/" || echo "000")"
case "${http_status}" in
  301|302|307|308) pass "plain HTTP is redirected (${http_status}), not served" ;;
  000) pass "plain HTTP is refused outright" ;;
  *) fail "http:// returned ${http_status}: allow_insecure_connections should make this impossible" ;;
esac

# --- [4] it is the image that was built --------------------------------------

echo "[4] the revision is pinned to the image that was scanned"

actual_image="$(az_app revision show --revision "${revision}" \
  --query "properties.template.containers[0].image" -o tsv)"
[[ "${actual_image}" == "${expected_digest}" ]] \
  || fail "revision runs ${actual_image}, expected ${expected_digest}"
[[ "${actual_image}" =~ @sha256:[0-9a-f]{64}$ ]] \
  || fail "revision is running a tag, not a digest: ${actual_image}"
pass "image is ${actual_image}"

# --- [5] no secrets -----------------------------------------------------------
# The rule from the security gate still holds: a control that cannot be read
# must fail, never be laundered into a passing zero. What that rule does NOT
# license is confusing "absent" with "unreadable".
#
# `length(properties.configuration.secrets)` did exactly that. An app with no
# secrets reports `"secrets": null`, and JMESPath `length(null)` raises -- so the
# query failed on precisely the apps that pass this check. Observed on the first
# real deploy, which is the only place it could show up.
#
# So: read the object, and separate the two failures. A non-zero az exit or
# empty output is unreadable and fails. A null or missing `secrets` key is a
# genuine, readable zero.

echo "[5] the app holds no secrets"

config_json="$(az_app show --query "properties.configuration" -o json)" \
  || fail "could not read the app's configuration; treating an unreadable control as unverified, not as a pass"
[[ -n "${config_json}" ]] \
  || fail "the app's configuration came back empty; treating an unreadable control as unverified, not as a pass"

python3 -c '
import json, sys

config = json.loads(sys.argv[1])
secrets = config.get("secrets") or []
if secrets:
    names = ", ".join(item.get("name", "?") for item in secrets)
    raise SystemExit(
        f"the app declares {len(secrets)} secret(s) ({names}); storage and the "
        "registry are both reached with the managed identity, so there is "
        "nothing a secret should be holding"
    )

# The registry pull is the one place a secret would otherwise be required, so
# assert the positive form too: it must name an identity and reference no
# password. An empty secret list with a password reference would be a
# misconfiguration this check would otherwise wave through.
for registry in config.get("registries") or []:
    server = registry.get("server") or "?"
    if not registry.get("identity"):
        raise SystemExit(f"registry {server} does not pull with a managed identity")
    if registry.get("passwordSecretRef"):
        raise SystemExit(f"registry {server} references a password secret")
' "${config_json}" \
  || fail "the app's secret and registry configuration is not keyless (reason above)"

pass "no secrets, and the registry pulls with the managed identity"

# --- [6] configured against this deployment's own paths -----------------------

echo "[6] the page is pointed at the lake, not at the bundled sample"

env_json="$(az_app revision show --revision "${revision}" \
  --query "properties.template.containers[0].env" -o json)"

python3 -c '
import json, sys

env = {item["name"]: item.get("value", "") for item in json.loads(sys.argv[1] or "[]")}
expected_scores, expected_client = sys.argv[2], sys.argv[3]

problems = []

scores = env.get("FIRMAWARE_SCORES_URI", "")
if scores != expected_scores:
    problems.append(f"FIRMAWARE_SCORES_URI is {scores!r}, expected {expected_scores!r}")
if not scores.startswith("abfss://"):
    problems.append(
        f"FIRMAWARE_SCORES_URI is {scores!r}: not an ADLS path, so the page would "
        "fall back to the demo fixtures committed in the repo"
    )

# app.py resolves DEMO_DIR relative to itself and falls back to it whenever a
# path does not resolve. That fallback is right for a fresh clone and wrong for a
# deployment, where it would render sample data with no visible sign it is not
# real. Every source is therefore named explicitly.
for name in ("FIRMAWARE_ARTIFACTS_URI", "FIRMAWARE_DATA_URI", "FIRMAWARE_UPCOMING_URI"):
    value = env.get(name, "")
    if not value.startswith("abfss://"):
        problems.append(f"{name} is {value!r}, expected an abfss:// path")

# Without this, DefaultAzureCredential cannot tell which user-assigned identity
# it is meant to be and fails on the first read -- with an error that reads like
# the identity is missing rather than ambiguous.
# No single quotes anywhere in this program: it is one shell single-quoted
# argument, and a quote inside would end it and splice in a bare shell word.
client = env.get("AZURE_CLIENT_ID")
if client != expected_client:
    problems.append(f"AZURE_CLIENT_ID is {client!r}, expected {expected_client!r}")

# The evidence section renders only when all three endpoints are set; with one
# missing the page quietly drops the section, which reads like a deploy that
# never included it. Endpoints only: a key-shaped setting would mean a secret
# had been put where an identity belongs.
for name in ("FIRMAWARE_SEARCH_ENDPOINT", "FIRMAWARE_FOUNDRY_ENDPOINT"):
    value = env.get(name, "")
    if not value.startswith("https://"):
        problems.append(f"{name} is {value!r}, expected an https endpoint")
for name in ("FIRMAWARE_FOUNDRY_DEPLOYMENT", "FIRMAWARE_FOUNDRY_EMBEDDING_DEPLOYMENT",
             "FIRMAWARE_SEARCH_INDEX"):
    if not env.get(name):
        problems.append(f"{name} is unset, so the evidence section would not render")
for name in env:
    if "KEY" in name.upper() or "SECRET" in name.upper():
        problems.append(f"{name} is set: the evidence layer is keyless, nothing should carry a key")

if problems:
    raise SystemExit("\n".join(f"FAIL: {problem}" for problem in problems))
' "${env_json}" "${expected_scores_uri}" "${expected_client_id}" || exit 1
pass "every source is an abfss:// path from this deployment"
pass "AZURE_CLIENT_ID names the app identity"

# --- [7] the identity can read, and can write nothing -------------------------
# The compensating control for a page anyone can open. If this drifts, the
# public-access decision stops being defensible, so it is asserted on every
# deploy rather than reviewed occasionally.
#
# --assignee-object-id, not --assignee: the deploy identity cannot read Microsoft
# Graph, and the name-resolving form would fail rather than return nothing.

echo "[7] the app identity is read-only"

assignments="$(az role assignment list \
  --assignee-object-id "${app_principal_id}" \
  --all --query "[].{role:roleDefinitionName, scope:scope}" -o json 2>/dev/null)" \
  || fail "could not list role assignments for the app identity; an unreadable control is unverified, not passed"

python3 -c '
import json, sys

assignments = json.loads(sys.argv[1] or "[]")
workflow_enabled = sys.argv[2].lower() == "true"
env_name = sys.argv[3]
roles = sorted(item["role"] for item in assignments)

# Exactly what modules/identity/main.tf and modules/evidence/main.tf grant this
# principal. Any addition is a change to the blast radius of an internet-facing
# container, so the check is an equality rather than a subset test. The two
# evidence roles are data-plane only: read the corpus index, run the models.
expected = sorted(
    ["Storage Blob Data Reader"] * 3
    + ["AcrPull", "Search Index Data Reader", "Cognitive Services User"]
    + ([f"Communication Email Sender (firmaware-{env_name})"] if workflow_enabled else [])
)

# Named individually so the failure says which one appeared, rather than just
# that the set differs.
forbidden = {
    "Storage Blob Data Contributor": "would let the page overwrite what it displays",
    "Contributor": "is control-plane write over the whole scope",
    "Owner": "needs no explanation",
    "User Access Administrator": "could re-grant anything to anyone",
    "Key Vault Administrator": "the page has no business in the vault",
    "Key Vault Secrets User": "the page has no business in the vault",
    "Search Index Data Contributor": "would let the page rewrite the evidence it cites",
    "Search Service Contributor": "would let the page replace or delete the index",
    "Cognitive Services Contributor": "is control-plane write over the model account",
}
for item in assignments:
    role = item["role"]
    if role in forbidden:
        raise SystemExit(f"FAIL: app identity holds {role!r}, which {forbidden[role]}")
    if role.startswith("Storage Blob Data Appender"):
        raise SystemExit(
            "FAIL: app identity holds the append-only scores role. That role is how "
            "the batch pipeline adds evidence; a page that displays evidence must "
            "not be able to add to it."
        )

if roles != expected:
    raise SystemExit(
        f"FAIL: app identity holds {roles}, expected exactly {expected}"
    )
' "${assignments}" "${workflow_enabled}" "${env_name}" || exit 1
if [[ "${workflow_enabled}" == "true" ]]; then
  pass "exact seven assignments: base six read-only roles plus scoped Communication Email Sender (listKeys denied)"
else
  pass "exactly six assignments: three Storage Blob Data Reader, AcrPull, Search Index Data Reader, Cognitive Services User"
fi
pass "no write role, no append role, no vault role, no Contributor"

# One more, and it is the assertion the others only imply: read access to the
# scores container specifically. The three readers above could in principle be on
# any three containers.
if [[ -n "${scores_scope}" ]]; then
  scores_role="$(python3 -c '
import json, sys
assignments = json.loads(sys.argv[1] or "[]")
scope = sys.argv[2].lower()
print(next((item["role"] for item in assignments if item["scope"].lower() == scope), ""))
' "${assignments}" "${scores_scope}")"
  [[ "${scores_role}" == "Storage Blob Data Reader" ]] \
    || fail "app identity holds ${scores_role:-nothing} on the scores container, expected Storage Blob Data Reader"
  pass "read, and only read, on the scores container itself"
fi

echo
echo "[smoke-app] revision : ${revision}"
echo "[smoke-app] image    : ${actual_image}"
echo "[smoke-app] scores   : ${expected_scores_uri}"
echo "[smoke-app] url      : https://${fqdn}"
echo "[smoke-app] all checks passed; safe to promote"
