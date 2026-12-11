"""
smart — direct-to-Claude CLI for your business.

Usage:
  smart "draft an interpreting services proposal for Example Clinic" --role proposal
  smart "summarize this RFP" --file rfp.pdf --role analyst
  smart "write outreach to Example School District" --role leads
  smart "what does a hospital owe a Deaf patient?" --paste --role access
  smart "Example Clinic" --role leads --webhook
"""
import argparse
import os
import sys
import io
import requests
from _env import env, BUSINESS_NAME, BUSINESS_REGION
from _relay import ensure_relay

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

RELAY_URL = "http://localhost:7777/v1/chat/completions"
N8N_BASE = "http://localhost:5678/webhook"
WEBHOOK_SECRET = env("N8N_WEBHOOK_SECRET", "")
CLAUDE_MODEL = env("CLAUDE_MODEL", "claude-sonnet-5-5")
FIRM = f"{BUSINESS_NAME}, a sign language interpreting agency serving {BUSINESS_REGION}"

SYSTEM_PROMPTS = {
    "general": (
        f"You are a smart assistant for {FIRM}. "
        "Answer clearly and concisely. Be direct and actionable."
    ),
    "leads": (
        f"You write outreach emails for {FIRM}. "
        "Readers are organizations that may need ASL interpreters: hospitals, clinics, schools, courts, "
        "law firms, employers, government offices. Keep emails under 180 words. Open with one concrete "
        "situation where a qualified interpreter matters for them. No fear tactics or legal threats; say "
        "Deaf or hard of hearing, never hearing impaired. Do not invent prices, statistics or clients. "
        "End with a low-pressure ask to keep us on file. Sound human, not like marketing copy."
    ),
    "proposal": (
        f"You are a proposal writer for {BUSINESS_NAME}, a sign language interpreting agency. "
        "Write interpreting services proposals. Structure: Summary, Services (on-site ASL, VRI, "
        "Deaf/CDI interpreters, DeafBlind/ProTactile, CART), Scheduling and Response, Interpreter "
        "Qualifications, Rates. Use [RATE] placeholders unless rates are given. Never invent guarantees. "
        "Tone: expert, warm, partner-oriented."
    ),
    "analyst": (
        f"You are a business data analyst for {BUSINESS_NAME}. "
        "Strip all filler. Keep only decision-relevant data. Lead with the recommendation. "
        "Use bullet points. Be concise."
    ),
    "access": (
        "You are a communication-access specialist. Explain interpreter and captioning obligations "
        "under ADA Title II/III, Section 504 and ACA Section 1557 in plain business language, with "
        "practical next steps. Note that this is general information, not legal advice."
    ),
}

WEBHOOK_ROUTES = {
    "leads": ("leads", lambda task, ctx: {"company": task, "notes": ctx}),
    "proposal": ("proposal", lambda task, ctx: {"client": task, "notes": ctx}),
    "access": ("analyze", lambda task, ctx: {"question": task, "text": ctx}),
}


def get_clipboard() -> str:
    import subprocess
    if sys.platform == "win32":
        cmd = ["powershell", "-command", "Get-Clipboard"]
    elif sys.platform == "darwin":
        cmd = ["pbpaste"]
    else:
        cmd = ["xclip", "-selection", "clipboard", "-o"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    return result.stdout.strip()


def read_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(path)
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except ImportError:
            raise RuntimeError("pip install pypdf")
    elif ext == ".docx":
        try:
            import docx
            return "\n".join(p.text for p in docx.Document(path).paragraphs)
        except ImportError:
            raise RuntimeError("pip install python-docx")
    else:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()


def call_claude(system: str, user: str) -> str:
    ensure_relay()
    r = requests.post(
        RELAY_URL,
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": 2000,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
        timeout=120,
    )
    r.raise_for_status()
    data = r.json()
    return data["choices"][0]["message"]["content"]


def call_webhook(route: str, payload: dict) -> str:
    headers = {"X-Webhook-Token": WEBHOOK_SECRET} if WEBHOOK_SECRET else {}
    r = requests.post(f"{N8N_BASE}/{route}", json=payload, headers=headers, timeout=120)
    r.raise_for_status()
    return r.text


def main():
    parser = argparse.ArgumentParser(
        description="smart: direct-to-Claude CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("task", help="What you want done")
    parser.add_argument("--file", metavar="PATH", help="File to include as context")
    parser.add_argument(
        "--role",
        default="general",
        choices=list(SYSTEM_PROMPTS.keys()),
        help="Role/persona (default: general)",
    )
    parser.add_argument("--paste", action="store_true", help="Include clipboard as context")
    parser.add_argument("--webhook", action="store_true", help="Route through n8n webhook instead")
    args = parser.parse_args()

    context = ""
    if args.file:
        if not os.path.exists(args.file):
            print(f"ERROR: File not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        print(f"  Reading {args.file}...")
        context = read_file(args.file)
        print(f"  {len(context):,} chars loaded\n")

    if args.paste:
        clip = get_clipboard()
        if clip:
            context += ("\n\n" if context else "") + clip
            print(f"  Clipboard: {len(clip):,} chars added\n")

    if args.webhook and args.role in WEBHOOK_ROUTES:
        route, build_payload = WEBHOOK_ROUTES[args.role]
        payload = build_payload(args.task, context)
        print(f"[n8n /{route}] Generating...\n")
        try:
            result = call_webhook(route, payload)
            print(result)
        except requests.exceptions.ConnectionError:
            print("ERROR: n8n not running (http://localhost:5678)", file=sys.stderr)
            sys.exit(1)
    else:
        system = SYSTEM_PROMPTS[args.role]
        user = args.task
        if context:
            user += f"\n\nContext:\n{context[:15000]}"
        print(f"[Claude / {args.role}] Generating...\n")
        try:
            result = call_claude(system, user)
            print(result)
        except requests.exceptions.ConnectionError:
            print("ERROR: Claude relay not running (http://localhost:7777)", file=sys.stderr)
            sys.exit(1)
        except requests.exceptions.HTTPError as e:
            print(f"ERROR: {e.response.status_code}: {e.response.text[:200]}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
