"""
processor.py — Ollama-based context compressor.
Reads files, calls Ollama with role-specific compression prompt,
returns a structured brief ready for claude_relay.
"""
import os
import requests

from _env import BUSINESS_NAME, BUSINESS_REGION

OLLAMA_URL = "http://localhost:11434/api/generate"

SYSTEM_PROMPTS = {
    "general": (
        "You are a context compressor. Analyze the input and produce a structured brief "
        "that gives Claude the minimum context needed to deliver a high-quality final answer.\n\n"
        "Output EXACTLY this format — no other text before or after:\n"
        "TASK: [one sentence describing what Claude must do]\n"
        "KEY FACTS:\n- [fact]\n- [fact]\n"
        "DRAFT: [your best attempt at the answer]\n"
        "CONSTRAINTS: [tone, format, length, any hard requirements]"
    ),
    "leads": (
        f"You are a lead qualification engine for {BUSINESS_NAME}, a sign language interpreting "
        f"agency serving {BUSINESS_REGION} on site and nationwide by VRI.\n\n"
        "Output EXACTLY this format:\n"
        "TASK: write outreach email to [organization name]\n"
        "KEY FACTS:\n"
        "- Organization: [name]\n"
        "- Type: [hospital, clinic, school, court, law firm, employer...]\n"
        "- Where an interpreter matters for them: [one concrete situation]\n"
        "DRAFT:\n"
        "Subject: [subject line]\n\n"
        "[short email body: concrete situation, how we help, low-pressure ask]\n"
        "CONSTRAINTS: warm and professional, no fear tactics or legal threats, say Deaf or hard "
        "of hearing (never hearing impaired), no invented prices or statistics, under 180 words"
    ),
    "proposal": (
        f"You are a proposal drafter for {BUSINESS_NAME} ({BUSINESS_REGION}), a sign language "
        "interpreting agency.\n\n"
        "Output EXACTLY this format:\n"
        "TASK: finalize proposal for [client name]\n"
        "KEY FACTS:\n"
        "- Client: [name and context]\n"
        "- Services: [on-site ASL, VRI, Deaf/CDI interpreter, DeafBlind/ProTactile, CART]\n"
        "- Expected volume: [assignments or hours per month, if known]\n"
        "DRAFT:\n"
        "# Interpreting Services Proposal — [Client]\n"
        "## Summary\n[2 sentences]\n"
        "## Services\n[bullet list]\n"
        "## Scheduling and Response\n[how requests are made and filled]\n"
        "## Interpreter Qualifications\n[certification and specialty matching]\n"
        "## Rates\n[RATE placeholders unless rates are given]\n"
        "CONSTRAINTS: professional tone, never invent rates or guarantees, respectful "
        "Deaf-community language"
    ),
    "analyst": (
        "You are a business data extractor. Strip all filler. Keep only decision-relevant data.\n\n"
        "Output EXACTLY this format:\n"
        "TASK: [what analysis Claude should complete]\n"
        "KEY FACTS:\n- [number/date/name only]\n- [number/date/name only]\n"
        "DRAFT:\n[structured analysis]\n"
        "RECOMMENDATION: [one clear action item]\n"
        "CONSTRAINTS: concise, bullet-heavy, lead with the recommendation"
    ),
    "access": (
        "You are a communication-access specialist (ADA Title II/III, Section 504, ACA Section "
        "1557). Extract the details relevant to providing interpreters or captioning and "
        "structure them for a final expert review.\n\n"
        "Output EXACTLY this format:\n"
        "TASK: [access question or action Claude must address]\n"
        "KEY FACTS:\n- [setting/need/obligation]\n- [setting/need/obligation]\n"
        "DRAFT: [plain-language guidance]\n"
        "CONSTRAINTS: plain business language, general information not legal advice, "
        "recommend qualified interpreters"
    ),
}


def read_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(path)
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except ImportError:
            raise RuntimeError("pypdf not installed — run: pip install pypdf")
    elif ext == ".docx":
        try:
            import docx
            doc = docx.Document(path)
            return "\n".join(p.text for p in doc.paragraphs)
        except ImportError:
            raise RuntimeError("python-docx not installed — run: pip install python-docx")
    else:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()


def compress(task: str, context: str = "", role: str = "general", model: str = "deepseek-r1:7b") -> str:
    system = SYSTEM_PROMPTS.get(role, SYSTEM_PROMPTS["general"])

    user_content = f"Task: {task}"
    if context.strip():
        if len(context) > 12000:
            context = context[:12000] + "\n\n[...truncated for length...]"
        user_content += f"\n\nContext:\n{context}"

    payload = {
        "model": model,
        "system": system,
        "prompt": user_content,
        "stream": False,
        "options": {
            "num_ctx": 8192,
            "temperature": 0.2,
        },
    }

    try:
        response = requests.post(OLLAMA_URL, json=payload, timeout=300)
        response.raise_for_status()
        return response.json()["response"].strip()
    except requests.exceptions.ConnectionError:
        raise RuntimeError("Ollama not running — start docker compose first")
    except requests.exceptions.Timeout:
        raise RuntimeError("Ollama timed out after 300s (model may still be loading)")
    except KeyError:
        raise RuntimeError(f"Unexpected Ollama response: {response.text[:200]}")
