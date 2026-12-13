from __future__ import annotations

from typing import Any

# Omi exposes Gemini's 30 assistant voices; Kokoro v1.0 ships 28 English voices,
# so three entries use a two-voice blend ("a,b").
VOICES: dict[str, str] = {
    "Zephyr": "af_heart",
    "Puck": "am_puck",
    "Charon": "am_michael",
    "Kore": "af_kore",
    "Fenrir": "am_fenrir",
    "Leda": "af_bella",
    "Orus": "am_onyx",
    "Aoede": "af_aoede",
    "Callirrhoe": "af_nicole",
    "Autonoe": "af_sarah",
    "Enceladus": "am_echo",
    "Iapetus": "am_eric",
    "Umbriel": "am_liam",
    "Algieba": "am_adam",
    "Despina": "af_sky",
    "Erinome": "af_nova",
    "Algenib": "bm_george",
    "Rasalgethi": "bm_lewis",
    "Laomedeia": "af_jessica",
    "Achernar": "af_river",
    "Alnilam": "bm_daniel",
    "Schedar": "bm_fable",
    "Gacrux": "bf_emma",
    "Pulcherrima": "bf_isabella",
    "Achird": "af_alloy",
    "Zubenelgenubi": "am_adam,bm_lewis",
    "Vindemiatrix": "bf_alice",
    "Sadachbia": "am_michael,bm_george",
    "Sadaltager": "am_onyx,am_echo",
    "Sulafat": "bf_lily",
}

DEFAULT_GEMINI_VOICE = "Charon"
DEFAULT_VOICE = VOICES[DEFAULT_GEMINI_VOICE]

_VOICES_LOWER: dict[str, tuple[str, str]] = {
    name.lower(): (name, kokoro_id) for name, kokoro_id in VOICES.items()
}

KNOWN_KOKORO_VOICES: frozenset[str] = frozenset(
    part.strip()
    for spec in VOICES.values()
    for part in spec.split(",")
    if part.strip()
)


def resolve_voice(voice_name: str | None) -> tuple[str, str]:
    raw = (voice_name or "").strip()
    if not raw:
        return DEFAULT_GEMINI_VOICE, DEFAULT_VOICE
    if raw in VOICES:
        return raw, VOICES[raw]
    lowered = _VOICES_LOWER.get(raw.lower())
    if lowered is not None:
        return lowered
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if parts and all(p in KNOWN_KOKORO_VOICES for p in parts):
        normalized = ",".join(parts)
        return normalized, normalized
    return raw, DEFAULT_VOICE


def format_external_voice(kokoro_voice: str, mix_sep: str = ",") -> str:
    if "," not in kokoro_voice:
        return kokoro_voice
    parts = [p.strip() for p in kokoro_voice.split(",") if p.strip()]
    if not parts:
        return DEFAULT_VOICE
    if mix_sep == "first":
        return parts[0]
    return mix_sep.join(parts)


def infer_lang(kokoro_voice: str) -> str:
    first = kokoro_voice.split(",", 1)[0].strip().lower()
    if first.startswith(("bf_", "bm_")):
        return "en-gb"
    return "en-us"


def parse_gemini_request(body: Any) -> tuple[str, str]:
    """Extract text and Gemini voice name from a GenerateContent request payload."""
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    texts: list[str] = []
    contents = body.get("contents")
    if contents is not None and not isinstance(contents, list):
        raise ValueError("contents must be a list")
    for content in contents or []:
        if not isinstance(content, dict):
            continue
        parts = content.get("parts") or []
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    gen_cfg = body.get("generationConfig") or {}
    if not isinstance(gen_cfg, dict):
        raise ValueError("generationConfig must be an object")
    speech_cfg = gen_cfg.get("speechConfig") or {}
    if not isinstance(speech_cfg, dict):
        raise ValueError("speechConfig must be an object")
    voice_cfg = speech_cfg.get("voiceConfig") or {}
    if not isinstance(voice_cfg, dict):
        raise ValueError("voiceConfig must be an object")
    prebuilt = voice_cfg.get("prebuiltVoiceConfig") or {}
    if not isinstance(prebuilt, dict):
        raise ValueError("prebuiltVoiceConfig must be an object")
    voice = voice_cfg.get("voice") or prebuilt.get("voiceName") or DEFAULT_GEMINI_VOICE
    return " ".join(t.strip() for t in texts if t.strip()), str(voice)
