#!/usr/bin/env sh
set -eu

BASE_URL="${SPACERACE_API_URL:-https://space-race.durableintel.com}"
TOKEN="${SPACERACE_API_TOKEN:-sr-YOUR-TEAM-TOKEN}"
DOCS_DIR="${SPACERACE_DOCS_DIR:-./spacerace-docs}"

echo "[Space Race v18.4] Syncing offline ICD & OpenAPI bundle into ${DOCS_DIR} (server: ${BASE_URL})"
mkdir -p "${DOCS_DIR}"
cd "${DOCS_DIR}"

fetch_doc() {
  path="$1"
  out="$2"
  if [ -n "${TOKEN}" ]; then
    curl -fsSL -H "Authorization: Bearer ${TOKEN}" "${BASE_URL}${path}" -o "${out}"
  else
    curl -fsSL "${BASE_URL}${path}" -o "${out}"
  fi
}

if [ -n "${TOKEN}" ]; then
  fetch_doc "/SKILL.md?token=${TOKEN}" "SKILL.md"
else
  fetch_doc "/SKILL.md" "SKILL.md"
fi
fetch_doc "/docs/protocol" "PROTOCOL_ICD.md"
fetch_doc "/docs/actions" "ACTIONS_REF.md"
fetch_doc "/docs/physics" "PHYSICS_SPEC.md"
fetch_doc "/docs/flight-vm" "FLIGHT_VM_SPEC.md"
fetch_doc "/v1/openapi.json" "openapi.json"
fetch_doc "/v1/schema" "schema.json"

MCP_TOKEN_VAL="${TOKEN:-<YOUR_TEAM_TOKEN>}"
cat > .mcp.json <<EOF
{
  "mcpServers": {
    "spacerace": {
      "type": "http",
      "url": "${BASE_URL}/mcp",
      "headers": {
        "Authorization": "Bearer ${MCP_TOKEN_VAL}"
      }
    }
  }
}
EOF

echo "[Space Race v18.4] Wrote SKILL.md, PROTOCOL_ICD.md, ACTIONS_REF.md, PHYSICS_SPEC.md, FLIGHT_VM_SPEC.md, openapi.json, schema.json, and .mcp.json"
echo "  Dev/Inspection MCP (Claude Code): claude mcp add --transport http spacerace ${BASE_URL}/mcp --header \"Authorization: Bearer ${MCP_TOKEN_VAL}\""
echo "  Next: build your Ground Segment (WS /ws/company/stream ingestor + DB, J2000/Lambert/azimuth solvers, local RK4 twin, GNC/FDIR software, 1s control daemon)."

if [ -n "${TOKEN}" ]; then
  echo "[Space Race v18.4] Running \$0 handshake check (GET /v1/company/whoami):"
  curl -fsS -H "Authorization: Bearer ${TOKEN}" "${BASE_URL}/v1/company/whoami"
  echo ""
else
  echo "[Space Race v18.4] Export SPACERACE_API_TOKEN=sr-... and test: curl -fsS -H \"Authorization: Bearer \$SPACERACE_API_TOKEN\" \"${BASE_URL}/v1/company/whoami\""
fi
