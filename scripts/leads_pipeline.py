"""
leads_pipeline.py — Find local organizations that are likely to need ASL interpreters
(hospitals, clinics, schools, courts, law firms...) and write outreach emails for them.

Lead sources:
  osm     OpenStreetMap (free, no key) — default
  google  Google Places API (New) — needs GOOGLE_MAPS_API_KEY with "Places API (New)" enabled

Usage:
  python leads_pipeline.py                                  # clinics in DEFAULT_CITY / BUSINESS_REGION, 5 emails
  python leads_pipeline.py --segment hospitals --count 3
  python leads_pipeline.py --segment schools --area "Chula Vista"
  python leads_pipeline.py --source google --segment law-firms
  python leads_pipeline.py --output leads_dec01.md          # also save a Markdown copy
  python leads_pipeline.py --push-crm                       # create companies in HubSpot
  python leads_pipeline.py --draft-gmail                    # save emails to Gmail Drafts
  python leads_pipeline.py --push-crm --draft-gmail         # full automation
  python leads_pipeline.py --list-segments                  # show segments
"""
import argparse
import csv
import io
import os
import re
import sys
import time
from urllib.parse import urlparse

import requests

from _env import env as _env, VERIFY_SSL, DEFAULT_CITY, DEFAULT_STATE, OUTPUT_DIR

if not VERIFY_SSL:
    _orig_request = requests.Session.request
    def _no_ssl_verify(self, method, url, **kwargs):
        kwargs.setdefault("verify", False)
        return _orig_request(self, method, url, **kwargs)
    requests.Session.request = _no_ssl_verify

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
N8N_LEADS_URL = "http://localhost:5678/webhook/leads"
HUBSPOT_BASE = "https://api.hubapi.com"
HUBSPOT_TOKEN = _env("HUBSPOT_TOKEN", "")
GOOGLE_MAPS_API_KEY = _env("GOOGLE_MAPS_API_KEY", "")
WEBHOOK_SECRET = _env("N8N_WEBHOOK_SECRET", "")
DEFAULT_AREA = DEFAULT_CITY or _env("BUSINESS_REGION", "")
USER_AGENT = "lead-research-script/1.0"

# segment -> (label, situation where an interpreter matters, OSM tag filters, Google search text)
SEGMENTS = {
    "hospitals": ("hospital", "ER visits, admissions, surgery consults and discharge instructions",
                  ['["amenity"="hospital"]'], "hospitals"),
    "clinics": ("medical clinic", "primary care, specialist and follow-up appointments",
                ['["amenity"="clinic"]', '["amenity"="doctors"]'], "medical clinics"),
    "dental": ("dental practice", "exams, treatment plans and consent for procedures",
               ['["amenity"="dentist"]'], "dentists"),
    "mental-health": ("mental health provider", "therapy sessions, intake assessments and group programs",
                      ['["healthcare"="psychotherapist"]', '["healthcare"="counselling"]'],
                      "mental health counseling"),
    "senior-living": ("senior living / care facility", "care planning meetings, resident activities and family conferences",
                      ['["social_facility"="nursing_home"]', '["social_facility"="assisted_living"]'],
                      "assisted living and nursing homes"),
    "schools": ("school", "IEP meetings, parent-teacher conferences and school events",
                ['["amenity"="school"]'], "schools"),
    "colleges": ("college / university", "classes, office hours, advising and campus events",
                 ['["amenity"="college"]', '["amenity"="university"]'], "colleges and universities"),
    "courts": ("court", "hearings, mediations and jury service",
               ['["amenity"="courthouse"]'], "courthouses"),
    "law-firms": ("law firm", "client consultations, depositions and case preparation",
                  ['["office"="lawyer"]'], "law firms"),
    "government": ("government office", "public counters, hearings and community meetings",
                   ['["office"="government"]'], "government offices"),
    "nonprofits": ("nonprofit", "client services, trainings and community events",
                   ['["office"="ngo"]', '["office"="charity"]'], "nonprofit organizations"),
    "theaters": ("theater / performance venue", "interpreted performances, tours and public events",
                 ['["amenity"="theatre"]'], "theaters"),
}


# ── HubSpot ───────────────────────────────────────────────────────────────────

def _hs_headers() -> dict:
    return {"Authorization": f"Bearer {HUBSPOT_TOKEN}", "Content-Type": "application/json"}


def hubspot_company_exists(name: str) -> bool:
    if not HUBSPOT_TOKEN:
        return False
    try:
        r = requests.post(
            f"{HUBSPOT_BASE}/crm/v3/objects/companies/search",
            headers=_hs_headers(),
            json={
                "filterGroups": [{"filters": [{"propertyName": "name", "operator": "EQ", "value": name}]}],
                "properties": ["name"],
                "limit": 1,
            },
            timeout=10,
        )
        if r.ok:
            return r.json().get("total", 0) > 0
        print(f"  [HubSpot search error] {r.status_code}: {r.text[:150]}", file=sys.stderr)
    except Exception as e:
        print(f"  [HubSpot search error] {e}", file=sys.stderr)
    return False


def hubspot_create_company(org: dict, segment: str, email_text: str) -> str | None:
    label = SEGMENTS[segment][0]
    props = {
        "name": org["name"],
        "city": org.get("city", ""),
        "state": org.get("state", ""),
        "country": "United States",
        "description": f"Interpreting prospect | {label} | source: {org.get('source', '')}",
        "hs_lead_status": "NEW",
    }
    if org.get("phone"):
        props["phone"] = org["phone"]
    if org.get("website"):
        props["website"] = org["website"]
        domain = urlparse(org["website"]).netloc.removeprefix("www.")
        if domain:
            props["domain"] = domain
    try:
        r = requests.post(f"{HUBSPOT_BASE}/crm/v3/objects/companies",
                          headers=_hs_headers(), json={"properties": props}, timeout=10)
        if not r.ok:
            print(f"  [HubSpot create error] {r.status_code}: {r.text[:150]}", file=sys.stderr)
            return None
        company_id = r.json()["id"]

        note_body = f"Rose SLI Outreach Email — Generated {time.strftime('%Y-%m-%d')}\n\n{email_text}"
        requests.post(
            f"{HUBSPOT_BASE}/crm/v3/objects/notes",
            headers=_hs_headers(),
            json={
                "properties": {
                    "hs_note_body": note_body,
                    "hs_timestamp": str(int(time.time() * 1000)),
                },
                "associations": [{"to": {"id": company_id}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 190}]}],
            },
            timeout=10,
        )
        return company_id
    except Exception as e:
        print(f"  [HubSpot error] {e}", file=sys.stderr)
        return None


# ── Gmail ─────────────────────────────────────────────────────────────────────

def gmail_create_draft(company_name: str, email_text: str) -> str | None:
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from gmail_draft import create_draft

        # Parse subject from email text (first line starting with Subject:)
        subject = f"Rose SLI Outreach — {company_name}"
        for line in email_text.split("\n"):
            stripped = line.strip()
            if stripped.lower().startswith("subject:"):
                subject = stripped[8:].strip()
                break
            if stripped.startswith("**Subject:**"):
                subject = stripped[12:].strip()
                break

        return create_draft(subject=subject, body=email_text)
    except Exception as e:
        print(f"  [Gmail draft error] {e}", file=sys.stderr)
        return None


# ── Lead sources ──────────────────────────────────────────────────────────────

def _clean(value, max_len: int = 120) -> str:
    """Third-party map data is untrusted: drop control characters, collapse
    whitespace and cap the length before it reaches the email model or the CRM."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()[:max_len]


def _csv_safe(value) -> str:
    """Stop spreadsheet apps from running a cell as a formula (=, +, -, @, tab, CR).
    The leading apostrophe makes Excel/Sheets show the value as plain text."""
    text = str(value or "")
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _clean_url(value) -> str:
    url = _clean(value, 200)
    return url if re.match(r"^https?://[^\s\"'<>]+$", url, re.I) else ""


def fetch_osm(segment: str, area: str, state: str, limit: int) -> list[dict]:
    """Named organizations of this segment inside `area` (a city or county name) in `state`."""
    filters = SEGMENTS[segment][2]
    # These go into an Overpass query string, so only allow plain place names.
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'\-]{0,59}", area or ""):
        raise SystemExit(f"Invalid --area {area!r}: use a plain city or county name")
    if state and not re.fullmatch(r"[A-Za-z]{2}", state):
        raise SystemExit(f"Invalid --state {state!r}: use a 2-letter abbreviation")
    state_area = f'area["ISO3166-2"="US-{state.upper()}"]->.s;' if state else ""
    in_state = "(area.s)" if state else ""
    body = "".join(f'nwr{f}["name"](area.a){in_state};' for f in filters)
    query = (f'[out:json][timeout:90];{state_area}'
             f'area["name"="{area}"]["boundary"="administrative"]->.a;'
             f'({body});out center tags {limit};')
    try:
        r = requests.post(OVERPASS_URL, data={"data": query}, timeout=120,
                          headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
    except Exception as e:
        print(f"  [OpenStreetMap error] {e}", file=sys.stderr)
        return []
    orgs = []
    for el in r.json().get("elements", []):
        t = el.get("tags", {})
        orgs.append({
            "name": _clean(t["name"]),
            "website": _clean_url(t.get("website") or t.get("contact:website")),
            "phone": _clean(t.get("phone") or t.get("contact:phone"), 30),
            "city": _clean(t.get("addr:city"), 60) or area,
            "state": _clean(t.get("addr:state"), 20) or state,
            "source": "OpenStreetMap",
        })
    return orgs


def fetch_google(segment: str, area: str, state: str, limit: int) -> list[dict]:
    if not GOOGLE_MAPS_API_KEY:
        print("  [Google] GOOGLE_MAPS_API_KEY is not set in .env", file=sys.stderr)
        return []
    text = f"{SEGMENTS[segment][3]} in {area}, {state}".strip(", ")
    try:
        r = requests.post(PLACES_URL, timeout=20, json={"textQuery": text, "pageSize": min(limit, 20)}, headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
            "X-Goog-FieldMask": "places.displayName,places.websiteUri,places.nationalPhoneNumber,places.addressComponents",
        })
        if not r.ok:
            print(f"  [Google error] {r.status_code}: {r.text[:200]}", file=sys.stderr)
            return []
    except Exception as e:
        print(f"  [Google error] {e}", file=sys.stderr)
        return []
    orgs = []
    for p in r.json().get("places", []):
        comps = {t: c.get("shortText", "") for c in p.get("addressComponents", []) for t in c.get("types", [])}
        orgs.append({
            "name": _clean(p.get("displayName", {}).get("text")),
            "website": _clean_url(p.get("websiteUri")),
            "phone": _clean(p.get("nationalPhoneNumber"), 30),
            "city": _clean(comps.get("locality"), 60) or area,
            "state": _clean(comps.get("administrative_area_level_1"), 20) or state,
            "source": "Google Places",
        })
    return orgs


def fetch_orgs(source: str, segment: str, area: str, state: str, count: int) -> list[dict]:
    fetch = fetch_google if source == "google" else fetch_osm
    seen, out = set(), []
    for org in fetch(segment, area, state, count * 4):
        key = org["name"].lower()
        if org["name"] and key not in seen:
            seen.add(key)
            out.append(org)
    # Prefer organizations with a website (easier to find a contact)
    out.sort(key=lambda o: not o["website"])
    return out


# ── Email generation ──────────────────────────────────────────────────────────

def generate_email(org: dict, segment: str) -> str:
    label, situation, _, _ = SEGMENTS[segment]
    location = ", ".join(x for x in (org.get("city"), org.get("state")) if x)
    notes = (f"This is a {label} in {location}. Situations where they may need an interpreter: {situation}."
             + (f" Website: {org['website']}." if org.get("website") else ""))
    try:
        headers = {"X-Webhook-Token": WEBHOOK_SECRET} if WEBHOOK_SECRET else {}
        r = requests.post(N8N_LEADS_URL, json={"company": org["name"], "notes": notes},
                          headers=headers, timeout=180)
        r.raise_for_status()
        return r.text.strip()
    except Exception as e:
        return f"[Email generation failed: {e}]"


# ── Pipeline ──────────────────────────────────────────────────────────────────

def run_pipeline(source: str, segment: str, area: str, state: str, count: int,
                 output_file: str | None, push_crm: bool, draft_gmail: bool):
    label = SEGMENTS[segment][0]
    location_desc = ", ".join(x for x in (area, state) if x)

    print(f"\n{'='*60}")
    print("INTERPRETING LEAD PIPELINE")
    print(f"  Area:     {location_desc}")
    print(f"  Segment:  {segment} ({label})")
    print(f"  Source:   {source}")
    print(f"  Target:   {count} outreach emails")
    print(f"  HubSpot:  {'push new leads' if push_crm else ('dedup only' if HUBSPOT_TOKEN else 'off (no HUBSPOT_TOKEN)')}")
    print(f"  Gmail:    {'save to Drafts' if draft_gmail else 'off'}")
    print(f"{'='*60}\n")

    if push_crm and not HUBSPOT_TOKEN:
        print("--push-crm needs HUBSPOT_TOKEN in .env.")
        return

    print(f"Searching {source} for {label}s in {location_desc}...")
    candidates = fetch_orgs(source, segment, area, state, count)
    if not candidates:
        print("No organizations found. Try a different --area, --segment or --source.")
        return

    new_orgs, skipped = [], []
    for org in candidates:
        if len(new_orgs) >= count:
            break
        (skipped if hubspot_company_exists(org["name"]) else new_orgs).append(org)

    if skipped:
        print(f"  Skipped {len(skipped)} already in CRM: {', '.join(o['name'] for o in skipped[:3])}{'...' if len(skipped) > 3 else ''}")
    if not new_orgs:
        print("All candidates are already in HubSpot. Try another --segment or --area.")
        return

    print(f"\nNew prospects ({len(new_orgs)}):\n")
    for org in new_orgs:
        print(f"  {org['name']:<50} {org.get('city', '')}  {org.get('website', '')}")
    print()

    output_lines = [
        f"# Rose SLI Outreach Batch — {label} | {location_desc}",
        f"Source: {source} | Generated {time.strftime('%Y-%m-%d %H:%M')}",
        "",
    ]
    crm_ids, draft_ids = {}, {}

    for i, org in enumerate(new_orgs):
        print(f"[{i+1}/{len(new_orgs)}] {org['name']}...", end="", flush=True)
        email = generate_email(org, segment)
        failed = email.startswith("[Email generation failed")
        print(" email✗" if failed else " email✓", end="", flush=True)

        if push_crm and not failed:
            crm_ids[org["name"]] = hubspot_create_company(org, segment, email)
            print(f" crm✓({crm_ids[org['name']]})" if crm_ids[org["name"]] else " crm✗", end="", flush=True)

        if draft_gmail and not failed:
            draft_ids[org["name"]] = gmail_create_draft(org["name"], email)
            print(" draft✓" if draft_ids[org["name"]] else " draft✗", end="", flush=True)
        print()

        output_lines += [
            "---",
            f"## {i+1}. {org['name']}",
            f"**Type:** {label} | **Location:** {org.get('city', '')}, {org.get('state', '')}"
            f" | **Website:** {org.get('website') or 'n/a'} | **Phone:** {org.get('phone') or 'n/a'}",
            "",
            email,
            "",
        ]

    output_lines.append(f"\n*{len(new_orgs)} emails generated*")
    output_text = "\n".join(output_lines)
    print(f"\n{'='*60}\n{output_text}\n{'='*60}")

    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(output_text)
        print(f"\nSaved: {output_file}")

    csv_base = output_file.rsplit(".", 1)[0] if output_file else str(OUTPUT_DIR / f"leads_{time.strftime('%Y%m%d_%H%M')}")
    csv_path = csv_base + ".csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as csvf:
        writer = csv.writer(csvf)
        writer.writerow(["Organization", "Segment", "City", "State", "Website", "Phone", "Source", "HubSpot_ID", "Gmail_Draft_ID"])
        for org in new_orgs:
            writer.writerow([_csv_safe(v) for v in (
                org["name"], segment, org.get("city", ""), org.get("state", ""), org.get("website", ""),
                org.get("phone", ""), org.get("source", ""), crm_ids.get(org["name"]) or "",
                draft_ids.get(org["name"]) or "")])
    print(f"CSV:   {csv_path}")

    if draft_gmail:
        print(f"Gmail: {sum(1 for d in draft_ids.values() if d)}/{len(draft_ids)} drafts saved → check Gmail Drafts folder")


def main():
    parser = argparse.ArgumentParser(
        description="Find organizations likely to need ASL interpreters and write outreach emails",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--segment", default="clinics", choices=list(SEGMENTS), help="Kind of organization (default: clinics)")
    parser.add_argument("--area", default=DEFAULT_AREA, help="City or county name (default: DEFAULT_CITY or BUSINESS_REGION in .env)")
    parser.add_argument("--state", default=DEFAULT_STATE, help="State abbreviation (default: DEFAULT_STATE in .env)")
    parser.add_argument("--source", default="osm", choices=["osm", "google"], help="Lead source (default: osm)")
    parser.add_argument("--count", type=int, default=5, help="Number of emails (default: 5)")
    parser.add_argument("--output", default="", help="Also save output to a .md file")
    parser.add_argument("--push-crm", action="store_true", help="Create companies in HubSpot")
    parser.add_argument("--draft-gmail", action="store_true", help="Save emails to Gmail Drafts")
    parser.add_argument("--list-segments", action="store_true", help="List segments and exit")
    args = parser.parse_args()

    if args.list_segments:
        print("\nSegments:\n")
        for key, (label, situation, _, _) in SEGMENTS.items():
            print(f"  {key:<14} {label}\n                 {situation}\n")
        return
    if not args.area:
        parser.error("no --area given and DEFAULT_CITY / BUSINESS_REGION are empty in .env")

    run_pipeline(source=args.source, segment=args.segment, area=args.area, state=args.state,
                 count=args.count, output_file=args.output or None,
                 push_crm=args.push_crm, draft_gmail=args.draft_gmail)


if __name__ == "__main__":
    main()
