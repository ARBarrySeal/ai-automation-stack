"""
pipeline_mcp_server.py — MCP server exposing desktop AI stack as tools.
Runs on port 7788 (streamable HTTP), bound to 127.0.0.1.

Tools available in Claude mobile app:
  ask_ollama        — chat directly with local Ollama (free, no API tokens)
  run_leads_pipeline — find organizations that may need interpreters and draft outreach
  service_status    — check if relay/n8n/ollama are up
  get_hubspot_leads — list recent CRM leads
  generate_followup — write a follow-up email for a specific company

Start:
  python pipeline_mcp_server.py

Connect Claude Code on the same machine (on demand - Claude Code starts it):
  claude mcp add -s user pipeline-desktop -- <repo>/.venv/Scripts/python.exe <repo>/scripts/pipeline_mcp_server.py --stdio
Or run it as an always-on HTTP server:
  claude mcp add --transport http pipeline-desktop http://localhost:7788/mcp

WARNING: this server has no authentication and can write to your CRM and run
scripts. Do not expose it with a public tunnel (cloudflared/ngrok) unless you
put an authenticating proxy in front of it.
"""
import os
import subprocess
import sys
import time

import httpx
import requests
from fastmcp import FastMCP

from _env import env, DEFAULT_CITY, DEFAULT_STATE  # also loads .env
from _relay import ensure_relay

RELAY_URL = "http://localhost:7777/v1/chat/completions"
OLLAMA_DEFAULT = "qwen2.5:14b"
HUBSPOT_BASE = "https://api.hubapi.com"
HUBSPOT_TOKEN = os.environ.get("HUBSPOT_TOKEN") or os.environ.get("HUBSPOT_ACCESS_TOKEN") or ""
if not HUBSPOT_TOKEN:
    raise SystemExit("[config] HUBSPOT_TOKEN not set — add it to .env")
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))

mcp = FastMCP("Desktop AI Stack")


@mcp.tool()
def ask_ollama(prompt: str, model: str = OLLAMA_DEFAULT) -> str:
    """
    Send a question or task to local Ollama on your desktop. Free — uses no Claude API tokens.
    Supports: qwen2.5:14b (default), qwen2.5-coder:7b, llama3.2:3b, phi4:latest, gemma3:12b, deepseek-r1:7b
    """
    try:
        ensure_relay()
        r = requests.post(
            RELAY_URL,
            json={"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 1024},
            timeout=120,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"Error calling Ollama: {e}"


@mcp.tool()
def run_leads_pipeline(
    segment: str = "clinics",
    count: int = 3,
    area: str = DEFAULT_CITY or env("BUSINESS_REGION", ""),
    state: str = DEFAULT_STATE,
    source: str = "osm",
) -> str:
    """
    Find local organizations that may need ASL interpreters and write an outreach email for each.
    segment options: hospitals, clinics, dental, mental-health, senior-living, schools, colleges,
    courts, law-firms, government, nonprofits, theaters
    area: city or county name. source: osm (OpenStreetMap, default) or google (Google Places).
    Returns a summary of organizations found and the emails written.
    """
    script = os.path.join(SCRIPTS_DIR, "leads_pipeline.py")
    cmd = [sys.executable, script, "--segment", segment, "--count", str(count),
           "--area", area, "--state", state, "--source", source]

    try:
        # Each email takes about a minute on the local model
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120 + 120 * count,
                                cwd=SCRIPTS_DIR, encoding="utf-8", errors="replace")
        output = result.stdout + result.stderr
        # Return last 2000 chars to keep response manageable
        return output[-2000:] if len(output) > 2000 else output
    except subprocess.TimeoutExpired:
        return "Pipeline timed out."
    except Exception as e:
        return f"Error running pipeline: {e}"


@mcp.tool()
def service_status() -> str:
    """Check whether the AI stack services (relay, n8n, Ollama, Open WebUI) are running on the desktop."""
    checks = [
        ("claude-relay", "http://localhost:7777/health"),
        ("n8n", "http://localhost:5678"),
        ("ollama", "http://localhost:11434/api/tags"),
        ("open-webui", "http://localhost:3000"),
    ]
    lines = []
    for name, url in checks:
        try:
            r = httpx.get(url, timeout=4)
            status = "UP" if r.status_code < 500 else f"ERROR {r.status_code}"
        except Exception:
            status = "DOWN"
        lines.append(f"  {name:<15} {status}")
    return "Desktop AI Stack Status:\n" + "\n".join(lines)


@mcp.tool()
def get_hubspot_leads(limit: int = 10, status: str = "NEW") -> str:
    """
    List recent leads from HubSpot CRM.
    status options: NEW, OPEN, IN_PROGRESS, CONNECTED
    Returns organization names, location and last activity date.
    """
    try:
        r = requests.post(
            f"{HUBSPOT_BASE}/crm/v3/objects/companies/search",
            headers={"Authorization": f"Bearer {HUBSPOT_TOKEN}", "Content-Type": "application/json"},
            json={
                "filterGroups": [{"filters": [
                    {"propertyName": "hs_lead_status", "operator": "EQ", "value": status}
                ]}],
                "properties": ["name", "city", "state", "description", "notes_last_updated", "hs_lead_status"],
                "limit": limit,
                "sorts": [{"propertyName": "createdate", "direction": "DESCENDING"}],
            },
            timeout=10,
        )
        r.raise_for_status()
        results = r.json().get("results", [])
        if not results:
            return f"No leads with status '{status}' in HubSpot."
        lines = [f"HubSpot leads (status={status}, {len(results)} found):\n"]
        for co in results:
            p = co["properties"]
            last = p.get("notes_last_updated", "")
            last_str = last[:10] if last else "never"
            lines.append(f"  {p.get('name','?'):<40} {p.get('city','?')}, {p.get('state','?')}  last activity: {last_str}")
        return "\n".join(lines)
    except Exception as e:
        return f"HubSpot error: {e}"


@mcp.tool()
def generate_followup(company_name: str, context: str = "") -> str:
    """
    Write a follow-up outreach email for an organization that hasn't responded.
    company_name: exact organization name as it appears in HubSpot
    context: optional extra context (e.g. 'pediatric clinic in Escondido')
    Returns a follow-up email draft to review before sending.
    """
    business = env("BUSINESS_NAME", "our interpreting agency")
    booking = env("CALENDLY_URL", "")
    prompt = (
        f"Write a brief, friendly follow-up email (under 120 words) to {company_name}. "
        f"We are {business}, a sign language interpreting agency, and emailed them 7+ days ago "
        f"offering ASL interpreters (on site and by VRI) with no response. "
        f"No pressure, guilt or legal threats; say Deaf or hard of hearing, never hearing impaired. "
        f"Do not invent prices or statistics. "
        + (f"Close by inviting them to request an interpreter at {booking}. " if booking else "")
        + f"Sign off as The {business} team. Output ONLY Subject line + email body. "
        + (f"Context: {context}" if context else "")
    )
    try:
        ensure_relay()
        r = requests.post(
            RELAY_URL,
            json={"model": OLLAMA_DEFAULT, "messages": [{"role": "user", "content": prompt}], "max_tokens": 400},
            timeout=120,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"Error generating follow-up: {e}"


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        # On-demand mode: Claude Code launches this process per session.
        mcp.run(transport="stdio")
    else:
        print("Starting Desktop AI Stack MCP server on http://127.0.0.1:7788/mcp ...", file=sys.stderr)
        mcp.run(transport="streamable-http", host="127.0.0.1", port=7788)
