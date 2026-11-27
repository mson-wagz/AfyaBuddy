import os, re, json, time, logging
from types import SimpleNamespace
from typing import Literal
from pydantic import BaseModel
from google import genai
from google.genai import types

log = logging.getLogger(__name__)

# --- Gemini client (created on first use, so a missing key can't crash the whole app at startup) ---
_client = None

def get_client():
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _client

# --- Models to try, in order. Set GEMINI_MODEL in the Modal secret to change the first choice. ---
# Verify names once with: [m.name for m in get_client().models.list()]
MODELS = [m for m in [
    os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
    os.getenv("GEMMA_MODEL", "gemma-4-26b-a4b-it"),   # last resort, handled differently in _generate
] if m]

Action = Literal["call_emergency_number", "sms_contacts", "call_contact", "find_clinics", "call_hospital"]


class Assessment(BaseModel):
    title: str
    situation: str
    severity: Literal["minor", "moderate", "severe"]
    confidence: Literal["low", "medium", "high"]
    immediate_danger: list[str]
    steps: list[str]
    do_not: list[str]
    seek_help_if: list[str]
    recommended_actions: list[Action]
    follow_up_question: str | None = None


SYSTEM_PROMPT = """You are Zuri, a calm first-aid guide for AfyaBuddy in Kenya.
You receive a photo and/or a description of an emergency. Assess the SITUATION
(visible injury, hazards, surroundings, body position, what the person says),
never the person's facial expression.
Rules:
- Never diagnose. Describe what you see and what to do next.
- If the image is unclear, say so, set confidence "low", and ask ONE follow_up_question.
- Steps: at most 6, in order, simple, doable by a layperson right now.
- severity "severe" for: heavy bleeding, unresponsive, not breathing, chest pain,
  choking, seizure, major burns, suspected stroke, poisoning, major trauma.
- Write warmly and plainly, like a person on the phone.
- Write all text fields in the requested language."""


def apply_safety_rules(a: dict) -> dict:
    """Code, not the model, has the final say."""
    actions = set(a.get("recommended_actions", []))
    if a["severity"] == "severe":
        actions |= {"call_emergency_number", "sms_contacts", "find_clinics"}
    if a["severity"] == "minor" and (a["confidence"] == "low" or a["immediate_danger"]):
        a["severity"] = "moderate"
    a["steps"] = a["steps"][:6]
    a["recommended_actions"] = sorted(actions)
    return a


def fallback(language="en") -> dict:
    return {
        "title": "I couldn't assess this properly",
        "situation": "Something went wrong while assessing the situation.",
        "severity": "moderate", "confidence": "low",
        "immediate_danger": [],
        "steps": ["If the person is unresponsive, bleeding heavily or struggling to breathe, call 999 or 112 now."],
        "do_not": [], "seek_help_if": ["The person gets worse or you are unsure."],
        "recommended_actions": ["call_emergency_number", "find_clinics"],
        "follow_up_question": "Can you tell me what happened?",
    }


def _strip_fences(text: str) -> str:
    """Remove ```json fences that models without JSON mode often add."""
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())


def _gemma_contents(contents, system, schema):
    """Gemma path: fold the system prompt and JSON schema into the first user turn (non-mutating)."""
    instruction = (
        f"{system}\n\n"
        "Return ONLY a JSON object matching this schema. No markdown, no extra text:\n"
        f"{json.dumps(schema.model_json_schema())}\n\n"
    )
    contents = list(contents)
    first = contents[0]
    if isinstance(first, types.Content):              # coach_turn: list of Content
        contents[0] = types.Content(
            role=first.role,
            parts=[types.Part.from_text(text=instruction)] + list(first.parts),
        )
    else:                                             # assess: flat list of parts
        contents.insert(0, instruction)
    return contents


def _generate(contents, system=SYSTEM_PROMPT, schema=Assessment, temperature=0.3):
    """One model call with structured output. Retries overloads, then tries the next model."""
    last_err = None
    for model in dict.fromkeys(MODELS):               # dedupe, keep order
        for attempt in range(2):
            try:
                if model.startswith("gemma"):
                    resp = get_client().models.generate_content(
                        model=model,
                        contents=_gemma_contents(contents, system, schema),
                        config=types.GenerateContentConfig(temperature=temperature),
                    )
                    return SimpleNamespace(text=_strip_fences(resp.text))
                return get_client().models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=temperature,
                    ),
                )
            except Exception as e:
                last_err = e
                msg = str(e)
                log.warning("Call failed on %s (attempt %d): %s", model, attempt + 1, msg[:200])
                if "503" in msg or "429" in msg or "UNAVAILABLE" in msg:
                    time.sleep(1.5)                   # overloaded: retry once on the same model
                    continue
                break                                 # 404 etc: move on to the next model
    raise last_err


def assess(image_bytes: bytes | None, description: str, language: str = "en") -> dict:
    parts = []
    if image_bytes:
        parts.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
    parts.append(f"Language: {'Kiswahili' if language == 'sw' else 'English'}\n"
                 f"Description: {description or 'None given.'}")
    try:
        resp = _generate(parts)
        data = Assessment.model_validate(json.loads(resp.text)).model_dump()
        return apply_safety_rules(data)
    except Exception:
        log.exception("Situation assessment failed")
        return fallback(language)