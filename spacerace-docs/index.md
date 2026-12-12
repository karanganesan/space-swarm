# Space Race `v18.4` — Interface Control Documentation Index

- **Attendee Event, Cookbooks & Interactive Docs Portal:** `https://mntnview-hack.durableintel.com`
- **Live Simulation API Base URL:** `https://space-race.durableintel.com`
- **WebSocket Stream:** `wss://space-race.durableintel.com/ws/company/stream`
- **Dev & Inspection MCP:** `https://space-race.durableintel.com/mcp` *(development, inspection, and ICD access via `resources/read` or `read_docs` tool — not a live autopilot runtime)*
- **Ephemeral Server Retention:** `COMPANY_HISTORY_WINDOW_TICKS = 16`

## Modular Interface Control Documents (ICDs)

| Document | Endpoint | MCP Resource URI | Scope |
| :--- | :--- | :--- | :--- |
| **Ground-Segment Architecture Skill** | `GET https://space-race.durableintel.com/SKILL.md` | `spacerace://docs/skill` | Anti-autopilot contract, 5 required Ground-Segment subsystems, and workflow |
| **Wire Protocol, Streaming & Error ICD** | `GET https://space-race.durableintel.com/docs/protocol` | `spacerace://docs/protocol` | Auth, site gate, two-plane isolation, WS reconnect/epoch state machine, all 9 `CompanyStreamPacket` JSON schemas, cold-recovery DSN metering, HTTP error codes |
| **Complete 48-Action & Market Reference** | `GET https://space-race.durableintel.com/docs/actions` | `spacerace://docs/actions` | All 48 `POST /v1/company/actions` payloads, explicit `launch_azimuth_deg` / `tof_hours`, `StageSpec`, `P2pTerms`, tariffs, consortiums, and per-company caps |
| **White-Box First-Principles Physics Spec** | `GET https://space-race.durableintel.com/docs/physics` | `spacerace://docs/physics` | J2000 Keplerian propagation, 3D patched-conic Lambert, 50 spaceports & weather, 0.5 s polar RK4 flight equations, thermodynamics, Carnot ZBO, 3-tier Friis comms, macro demand, NEV |
| **Onboard VM & HITL Stand Spec** | `GET https://space-race.durableintel.com/docs/flight-vm` | `spacerace://docs/flight-vm` | Deterministic Python-subset grammar, budgets, latching rules, raw `step`/`step_site` keys, HITL stand request schemas, and refund policy |
| **REST API Spec (OpenAPI 3.1)** | `GET https://space-race.durableintel.com/v1/openapi.json` | `spacerace://schema/openapi` | Machine-readable OpenAPI 3.1.0 REST specification for typed client generation |
| **Consolidated Action & Physics Schema** | `GET https://space-race.durableintel.com/v1/schema` | `spacerace://schema/actions` | Full JSON schema for all 48 actions, enums, types, and VM I/O keys |

## Downloadable Transport Helpers & Offline Bundle

| Resource | Endpoint | Purpose |
| :--- | :--- | :--- |
| **Offline ICD & Config Sync Script** | `GET https://space-race.durableintel.com/sdk/quickstart.sh` | Downloads all 5 ICD markdown files, `openapi.json`, `schema.json`, and `.mcp.json` into `./spacerace-docs/` |
| **Python Keep-Alive Client** | `GET https://space-race.durableintel.com/sdk/spacerace_client.py` | Zero-dependency HTTP/1.1 Keep-Alive transport helper with gzip & idempotency-safe retry logic |
| **16-Tick Stream Cursor Demo** | `GET https://space-race.durableintel.com/sdk/spacerace_stream_demo.py` | Minimal JSONL stream cursor consumer & `$0` handshake CLI |
| **Optional Local `stdio` MCP Bridge** | `GET https://space-race.durableintel.com/sdk/mcp_server.py` | Local `stdio` MCP bridge mirroring `/mcp` inspection tools & 7 ICD resources |
| **SDK README** | `GET https://space-race.durableintel.com/sdk/README.md` | Transport helper & Claude Code `.mcp.json` setup notes |

## Sync Complete Offline Docs Bundle

```bash
curl -fsSL "https://space-race.durableintel.com/sdk/quickstart.sh?token=sr-YOUR-TEAM-TOKEN" \
  | SPACERACE_API_TOKEN="sr-YOUR-TEAM-TOKEN" sh
```
