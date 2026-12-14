"""Deterministic OpenAI-compatible mock LLM + embeddings server for clean E2E stack verification.

Pure Python stdlib so it runs inside any container without extra dependencies.
Supports:
- GET /health, GET /v1/models
- POST /v1/embeddings (deterministic semantic + lexical bag-of-words vectors)
- POST /v1/chat/completions (non-streaming and SSE streaming, JSON Schema, tool calls,
  PydanticOutputParser embedded schemas, daily summaries, and PDF-grounded Ask Omi chat)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_PORT = int(os.getenv("MOCK_LLM_PORT", "11434"))
DEFAULT_EMBED_DIMS = int(os.getenv("EMBED_DIMS", "768"))
LOG_REQUESTS = os.getenv("MOCK_LLM_LOG_REQUESTS", "0").strip().lower() in {"1", "true", "yes"}

# Semantic concept clusters so deterministic embeddings rank synonym queries accurately in Qdrant.
CONCEPT_GROUPS: Dict[str, Tuple[str, ...]] = {
    "occupation_nurse": ("nurse", "nursing", "hospital", "job", "work", "works", "career", "occupation", "profession", "emma", "sister", "portland"),
    "sport_pickleball": ("pickleball", "sport", "sports", "play", "playing", "game", "tuesday", "court", "paddle"),
    "outdoors_hiking": ("hike", "hiking", "trail", "trails", "torrey", "pines", "walk", "walking", "mountain", "nature"),
    "coffee_beans": ("coffee", "beans", "espresso", "roast", "latte", "grocery", "buy"),
    "budget_report": ("budget", "quarterly", "report", "finance", "alex", "friday", "send", "spreadsheet"),
    "lighthouse_harbor": ("lighthouse", "beacon", "lantern", "bulbs", "harbor", "marigold", "mooring", "pier"),
    "bakery_dentist": ("bakery", "cake", "dentist", "appointment", "umbrella", "email", "pickup", "pick"),
    "boston_train": ("boston", "train", "conference", "monday", "travel", "ticket"),
}

_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "what", "where", "when", "does",
    "did", "are", "was", "were", "will", "would", "could", "should", "about", "into", "your",
    "you", "my", "our", "their", "they", "them", "his", "her", "she", "him", "its", "can",
    "not", "but", "all", "any", "how", "who", "why", "also", "just", "very", "then", "than",
    "there", "here", "been", "being", "some", "more", "most", "much", "many", "such", "only",
    "according", "attached", "file", "document", "please", "tell", "answer", "question",
})

_WORD_RE = re.compile(r"[a-z0-9]+")


def embed_text(text: str, dims: int = DEFAULT_EMBED_DIMS) -> List[float]:
    """Deterministic L2-normalized embedding with lexical, char-ngram, and concept-bucket features."""
    vec = [0.0] * dims
    low = (text or "").lower()
    tokens = _WORD_RE.findall(low)

    def add_feature(key: str, weight: float) -> None:
        digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dims
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight

    for tok in tokens:
        if len(tok) < 2 or tok in _STOPWORDS:
            continue
        add_feature(f"tok:{tok}", 2.0)
        if len(tok) >= 4:
            add_feature(f"stem:{tok[:4]}", 1.2)
            for i in range(len(tok) - 2):
                add_feature(f"tri:{tok[i : i + 3]}", 0.35)

    tok_set = set(tokens)
    for concept, words in CONCEPT_GROUPS.items():
        hits = sum(1 for w in words if w in tok_set or (len(w) >= 4 and w in low))
        if hits:
            for k in range(4):
                add_feature(f"concept:{concept}:{k}", 3.5 * math.sqrt(hits))

    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        vec[0] = 1.0
        return vec
    return [round(v / norm, 6) for v in vec]


def _flatten_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    return ""


def _all_text(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(_flatten_message_content(m.get("content")) for m in messages if isinstance(m, dict))


def _last_user_text(messages: List[Dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            txt = _flatten_message_content(msg.get("content")).strip()
            if txt:
                return txt
    return _all_text(messages)


def _extract_embedded_json_schema(text: str) -> Optional[Dict[str, Any]]:
    """Extract JSON schema emitted by LangChain PydanticOutputParser format instructions."""
    marker = "conforms to the JSON schema below"
    idx = text.find(marker)
    if idx < 0:
        return None
    tail = text[idx:]
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", tail, re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
        return parsed if isinstance(parsed, dict) and "properties" in parsed else None
    except ValueError:
        return None


def _find_transcript_in_obj(obj: Any) -> str:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("transcript", "conversation_transcript", "raw_transcript") and isinstance(v, str) and v.strip():
                return v.strip()
            if kl == "capture_evidence" and isinstance(v, str) and "FULL TRANSCRIPT\n" in v:
                return v.split("FULL TRANSCRIPT\n", 1)[1].strip()
            if kl in ("segments", "transcript_segments") and isinstance(v, list):
                joined = " ".join(
                    str(seg.get("text") or "").strip()
                    for seg in v
                    if isinstance(seg, dict) and (seg.get("text") or "").strip()
                ).strip()
                if joined:
                    return joined
        for v in obj.values():
            found = _find_transcript_in_obj(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_transcript_in_obj(item)
            if found:
                return found
    return ""


def _strip_speaker_prefix_lines(text: str) -> List[str]:
    lines: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Skip speaker-roster and diarization header lines emitted by conversation_prompt_context.
        if re.match(r"^(?:spk\s+\S+|\[Diarization\b|\[[^\]]+\]$)", line, flags=re.IGNORECASE):
            continue
        cleaned = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", line)
        cleaned = re.sub(r"^[^:.?!,\n]{1,48}:\s+", "", cleaned)
        cleaned = re.sub(
            r"^\d{1,2}:\d{2}(?::\d{2})?(?:\s*-\s*\d{1,2}:\d{2}(?::\d{2})?)?\s+(?:spk\d+|s\d+|speaker\s*\d+|user)?\s*:?\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        if cleaned.strip():
            lines.append(cleaned.strip())
    return lines


def _strip_speaker_prefix(text: str) -> str:
    return "\n".join(_strip_speaker_prefix_lines(text)).strip()


def _extract_transcript_text(messages: List[Dict[str, Any]], full_text: str) -> str:
    """Pull raw transcript text from Omi's prompt prefix or user evidence message."""
    # First priority: Omi's canonical `FULL TRANSCRIPT\n...` block in any message.
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        content = _flatten_message_content(msg.get("content"))
        marker = "FULL TRANSCRIPT\n"
        idx = content.find(marker)
        if idx >= 0:
            tail = content[idx + len(marker) :]
            for stop in ("\nCAPTURED PHOTO DESCRIPTIONS\n", "\nExtract memory candidates", "\nThe output should be formatted"):
                s_idx = tail.find(stop)
                if s_idx >= 0:
                    tail = tail[:s_idx]
            cleaned = _strip_speaker_prefix(tail)
            if cleaned:
                return cleaned

    for candidate in (_last_user_text(messages), full_text):
        stripped = candidate.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                found = _find_transcript_in_obj(json.loads(stripped))
                if found:
                    return _strip_speaker_prefix(found)
            except ValueError:
                pass
        for line in candidate.splitlines():
            s = line.strip()
            if s.startswith("{") and ("transcript" in s.lower() or "segments" in s.lower()):
                try:
                    found = _find_transcript_in_obj(json.loads(s))
                    if found:
                        return _strip_speaker_prefix(found)
                except ValueError:
                    pass
        speaker_lines = re.findall(
            r"^(?:\[[^\]]+\]\s*)?(?:Speaker\s+\d+|User|Person\s+\d+)\s*:\s*(.+)$",
            candidate,
            flags=re.MULTILINE | re.IGNORECASE,
        )
        if speaker_lines:
            return " ".join(s.strip() for s in speaker_lines if s.strip())
        m = re.search(r"<transcript>(.*?)</transcript>", candidate, re.DOTALL | re.IGNORECASE)
        if m and len(m.group(1).strip()) > 10:
            return _strip_speaker_prefix(m.group(1))
        m = re.search(r"Transcript[:\s]+(.*?)(?:\n\n[A-Z_ ]{4,}:|\Z)", candidate, re.DOTALL | re.IGNORECASE)
        if m and len(m.group(1).strip()) > 10:
            return _strip_speaker_prefix(m.group(1))
    return _strip_speaker_prefix(_last_user_text(messages) or full_text)


def _derive_conversation_facts(messages: List[Dict[str, Any]], full_text: str) -> Dict[str, Any]:
    """Derive grounded title, overview, category, action items, and memories from transcript content."""
    transcript = _extract_transcript_text(messages, full_text)
    low = transcript.lower()

    if "lighthouse" in low or "lantern" in low or "harbor" in low or "beacon" in low:
        title = "Lighthouse Beacon Schedule"
        overview = "Reviewed the Thursday night lighthouse beacon schedule and noted a reminder to order spare lantern bulbs from Harbor Supply."
        category = "work"
        emoji = "🔦"
        tasks = ["Order spare lantern bulbs from Harbor Supply"]
        memories = ["Checks the lighthouse beacon schedule on Thursday nights."]
    elif "bakery" in low or "dentist" in low or "cake" in low or "umbrella" in low:
        title = "Bakery Cake and Dentist Plans"
        overview = "Planned to pick up the bakery cake at four o'clock, email the dentist about the appointment, and pack an umbrella before leaving."
        category = "personal"
        emoji = "🎂"
        tasks = [
            "Pick up the bakery cake at 4:00 PM today",
            "Email the dentist about the appointment",
        ]
        memories = ["Scheduled to pick up a cake from the bakery and follow up with the dentist."]
    elif "coffee" in low or "budget" in low or "clara" in low or "seattle" in low:
        title = "Morning Coffee and Quarterly Budget"
        overview = "Planned to buy coffee beans tomorrow morning and send the quarterly budget report to Alex by Friday, noting that Clara works as an architect in Seattle."
        category = "work"
        emoji = "☕"
        tasks = [
            "Buy coffee beans tomorrow morning",
            "Send the quarterly budget report to Alex by Friday",
        ]
        memories = [
            "Sister Clara works as an architect in Seattle.",
            "Prepares quarterly budget reports for Alex.",
        ]
    else:
        words = [w for w in _WORD_RE.findall(transcript) if len(w) >= 4 and w not in _STOPWORDS]
        lead = " ".join(w.capitalize() for w in words[:3]) or "Recorded Conversation"
        title = f"{lead} Notes"
        snippet = re.sub(r"\s+", " ", transcript).strip()[:180]
        overview = snippet or "Summary of the recorded conversation."
        category = "personal"
        emoji = "📝"
        tasks = [f"Follow up on {lead.lower()}"]
        memories = [f"Discussed {lead.lower()} in a recorded conversation."]

    return {
        "title": title,
        "overview": overview,
        "category": category,
        "emoji": emoji,
        "tasks": tasks,
        "memories": memories,
        "transcript": transcript,
    }


def _resolve_ref(schema: Dict[str, Any], root: Dict[str, Any]) -> Dict[str, Any]:
    if "$ref" in schema:
        ref = schema["$ref"]
        if isinstance(ref, str) and ref.startswith("#/"):
            cur: Any = root
            for part in ref[2:].split("/"):
                if isinstance(cur, dict):
                    cur = cur.get(part)
            if isinstance(cur, dict):
                return cur
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        non_null = [s for s in schema["anyOf"] if isinstance(s, dict) and s.get("type") != "null"]
        if non_null:
            return _resolve_ref(non_null[0], root)
    if "allOf" in schema and isinstance(schema["allOf"], list) and schema["allOf"]:
        return _resolve_ref(schema["allOf"][0], root)
    return schema


def _fill_schema(
    schema: Dict[str, Any],
    root: Dict[str, Any],
    facts: Dict[str, Any],
    full_text: str,
    prop_name: str = "",
    depth: int = 0,
) -> Any:
    if depth > 8:
        return None
    s = _resolve_ref(schema, root)
    enum_vals = s.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        low_name = prop_name.lower()
        if "category" in low_name:
            for candidate in (facts["category"], "work", "personal", "interesting", "system", "other"):
                if candidate in enum_vals:
                    return candidate
        if "decision" in low_name or "action" in low_name or "verdict" in low_name:
            for candidate in ("keep", "create", "add", "allow", "accept", "approve", "yes"):
                if candidate in enum_vals:
                    return candidate
        if "attribution" in low_name:
            for candidate in ("user_spoken", "user_written", "unknown"):
                if candidate in enum_vals:
                    return candidate
        if "archive_class" in low_name:
            for candidate in ("general",):
                if candidate in enum_vals:
                    return candidate
        if "confidence" in low_name:
            for candidate in ("high", "medium"):
                if candidate in enum_vals:
                    return candidate
        if "visibility" in low_name:
            for candidate in ("public", "private"):
                if candidate in enum_vals:
                    return candidate
        return enum_vals[0]

    stype = s.get("type")
    if isinstance(stype, list):
        non_null = [t for t in stype if t != "null"]
        stype = non_null[0] if non_null else "string"

    if stype == "boolean":
        low_name = prop_name.lower()
        if any(k in low_name for k in ("discard", "skip", "delete", "sensitive", "restricted", "is_duplicate", "completed", "error")):
            return False
        if any(k in low_name for k in ("keep", "valid", "relevant", "has_", "requires", "is_omi", "should_")):
            return True
        return False

    if stype == "integer":
        low_name = prop_name.lower()
        if "duration" in low_name:
            return 15
        if "index" in low_name or "number" in low_name:
            return 1
        return int(s.get("minimum", 1))

    if stype == "number":
        low_name = prop_name.lower()
        if "confidence" in low_name or "score" in low_name:
            return 0.92
        return float(s.get("minimum", 1.0))

    if stype == "string":
        low_name = prop_name.lower()
        if low_name in ("schema_version", "extractor_version", "user_id", "source_id", "source_type", "archive_id"):
            if "default" in s and isinstance(s["default"], str):
                return s["default"]
            return ""
        if low_name in ("title", "headline", "name", "topic"):
            return facts["title"]
        if low_name in ("overview", "summary", "body", "notes", "markdown", "detailed_summary"):
            return facts["overview"]
        if low_name in ("emoji", "day_emoji"):
            return facts["emoji"]
        if low_name == "category":
            return facts["category"]
        if low_name in ("description", "task", "text", "content", "fact", "insight", "memory"):
            if low_name in ("text", "content", "fact", "memory") or "memory" in low_name or "fact" in low_name:
                return facts["memories"][0]
            return facts["tasks"][0]
        if low_name in ("language", "lang"):
            return "en"
        if low_name in ("priority", "confidence"):
            return "high" if low_name == "confidence" else "medium"
        if low_name == "about":
            return "the user"
        if low_name == "attribution":
            return "user_spoken"
        if low_name == "speaker_scope":
            return "session-local"
        if low_name == "predicate":
            return "remembered_fact"
        if "date" in low_name or "time" in low_name or low_name.endswith("_at"):
            return "2026-12-14T16:00:00Z"
        if "reason" in low_name:
            return "Contains substantive conversation details and concrete follow-ups."
        return facts["overview"]

    if stype == "array":
        item_schema = _resolve_ref(s.get("items") or {"type": "string"}, root)
        low_name = prop_name.lower()
        if any(k in low_name for k in ("action_item", "task", "todo", "commitments", "next_step")):
            out = []
            for task_text in facts["tasks"]:
                if item_schema.get("type") == "string":
                    out.append(task_text)
                else:
                    task_facts = {**facts, "tasks": [task_text], "title": task_text, "overview": task_text}
                    out.append(_fill_schema(item_schema, root, task_facts, full_text, prop_name="description", depth=depth + 1))
            return out
        item_props = item_schema.get("properties") if isinstance(item_schema, dict) else None
        if any(k in low_name for k in ("memor", "fact", "observation", "learning", "candidate")) or (
            low_name == "items" and isinstance(item_props, dict) and ("content" in item_props or "text" in item_props)
        ):
            out = []
            for mem_text in facts["memories"]:
                if item_schema.get("type") == "string":
                    out.append(mem_text)
                else:
                    mem_facts = {**facts, "memories": [mem_text], "tasks": [mem_text], "overview": mem_text}
                    out.append(_fill_schema(item_schema, root, mem_facts, full_text, prop_name="content", depth=depth + 1))
            return out
        if "evidence_quote" in low_name:
            raw_lines = [ln.strip() for ln in (facts.get("transcript") or "").splitlines() if ln.strip()]
            first_line = raw_lines[0] if raw_lines else re.sub(r"\s+", " ", facts["overview"]).strip()
            first_sent = re.split(r"(?<=[.!?])\s+", first_line, maxsplit=1)[0].strip() if first_line else ""
            words = first_sent.split()
            quote = " ".join(words[:12]).strip() if len(words) > 12 else first_sent
            return [quote] if quote else []
        if any(k in low_name for k in ("event", "conflict", "delete", "remove", "drop", "question", "person", "people", "date", "topic", "citation", "quote", "risk_flag", "source_ref")):
            return []
        if "highlight" in low_name or "section" in low_name or "bullet" in low_name:
            return [_fill_schema(item_schema, root, facts, full_text, prop_name="item", depth=depth + 1)]
        min_items = int(s.get("minItems", 0) or 0)
        if min_items > 0:
            return [_fill_schema(item_schema, root, facts, full_text, prop_name="item", depth=depth + 1) for _ in range(min_items)]
        return []

    if stype == "object" or "properties" in s:
        props = s.get("properties") or {}
        required = set(s.get("required") or [])
        result: Dict[str, Any] = {}
        for k, v in props.items():
            if not isinstance(v, dict):
                continue
            k_low = k.lower()
            if k_low == "arguments":
                result[k] = {}
                continue
            # Keep optional event/nullable metadata empty unless required or core structured fields
            if k not in required and k_low in ("events", "due_at", "start", "end", "conversation_id", "app_id", "person_id", "valid_to", "subject_scope", "speaker_label"):
                continue
            result[k] = _fill_schema(v, root, facts, full_text, prop_name=k, depth=depth + 1)
        return result

    return facts["overview"]


def _answer_grounded_chat(messages: List[Dict[str, Any]]) -> str:
    """Answer Ask Omi chat questions using inlined file text, tool outputs, or conversation context."""
    # If an agent tool just returned an answer (e.g. search_files_tool), relay it directly.
    tool_outputs = [
        _flatten_message_content(m.get("content")).strip()
        for m in messages
        if isinstance(m, dict) and m.get("role") == "tool" and _flatten_message_content(m.get("content")).strip()
    ]
    if tool_outputs:
        return tool_outputs[-1]

    full_text = _all_text(messages)
    user_q = _last_user_text(messages)
    low_full = full_text.lower()
    low_q = user_q.lower()

    # Look for inlined PDF / attached file content from llm-shim (`--- page 1 ---` or `[Attached file:`)
    if "417" in full_text and ("marigold" in low_full or "mooring" in low_q or "ledger" in low_q or "fee" in low_q):
        return "According to the attached ledger, the Marigold paid a mooring fee of 417 dollars at Pier 6."

    # General extractive fallback for attached file markers
    attached = re.findall(r"--- page \d+ ---\n(.*?)(?:\n--- page |\Z)", full_text, re.DOTALL)
    if attached:
        excerpt = re.sub(r"\s+", " ", attached[0]).strip()[:260]
        return f"Based on the attached document: {excerpt}"

    # Check if memories / context are present in system prompt
    for needle, reply in (
        ("nurse", "Your sister Emma lives in Portland and works as a nurse."),
        ("pickleball", "You play pickleball every Tuesday night."),
        ("torrey pines", "Your favorite hiking trail is Torrey Pines."),
        ("lighthouse", "You reviewed the Thursday night lighthouse beacon schedule and noted to order spare lantern bulbs from Harbor Supply."),
        ("coffee beans", "You planned to buy coffee beans tomorrow morning and send the quarterly budget report to Alex by Friday."),
    ):
        if needle in low_full and (needle in low_q or any(w in low_q for w in ("emma", "job", "sport", "hike", "today", "talk", "remember"))):
            return reply

    return "I checked your recent Omi notes and attached files and everything is ready."


def _build_daily_summary_json(full_text: str) -> str:
    nums = [int(m) for m in re.findall(r"Conversation\s+#?(\d+)", full_text)]
    first_num = nums[0] if nums else 1
    payload = {
        "headline": "Productive Day Across Meetings and Tasks",
        "overview": "Covered the morning coffee and quarterly budget plan, synced the lighthouse beacon schedule, and tracked follow-up tasks for the bakery cake and dentist appointment.",
        "day_emoji": "📅",
        "highlights": [
            {
                "topic": "Key Plans & Follow-Ups",
                "emoji": "📌",
                "summary": "Reviewed the quarterly budget deliverables, lighthouse maintenance supplies, and afternoon personal errands.",
                "conversation_numbers": [first_num],
            }
        ],
        "unresolved_questions": [],
        "decisions_made": [
            {
                "decision": "Send the quarterly budget report to Alex by Friday and order spare lantern bulbs.",
                "conversation_number": first_num,
            }
        ],
        "knowledge_nuggets": [
            {
                "insight": "Consolidating live audio, offline Opus sync, and speaker-attributed tasks kept the daily recap complete.",
                "conversation_number": first_num,
            }
        ],
    }
    return json.dumps(payload)


def generate_chat_completion(req: Dict[str, Any]) -> Tuple[Optional[str], Optional[List[Dict[str, Any]]]]:
    """Return (content_str, tool_calls) for a /v1/chat/completions request."""
    messages = req.get("messages") or []
    full_text = _all_text(messages)
    low_full = full_text.lower()
    facts = _derive_conversation_facts(messages, full_text)

    # 1. Tool calls: agentic search_files_tool when files are attached, or forced structured-output tool
    tools = req.get("tools") or []
    tool_choice = req.get("tool_choice")
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in messages)
    if isinstance(tools, list) and tools:
        if not has_tool_result and ("[files attached:" in low_full or "file_ids" in low_full or "attached ledger" in low_full):
            for t in tools:
                fn = (t.get("function") or {}) if isinstance(t, dict) else {}
                if fn.get("name") == "search_files_tool":
                    user_q = _last_user_text(messages)
                    id_match = re.search(r"IDs:\s*([A-Za-z0-9_,\- ]+)", full_text)
                    args_dict: Dict[str, Any] = {"question": user_q}
                    if id_match:
                        fids = [x.strip() for x in id_match.group(1).split(",") if x.strip()]
                        if fids:
                            args_dict["file_ids"] = fids
                    return None, [
                        {
                            "id": f"call_{uuid.uuid4().hex[:12]}",
                            "type": "function",
                            "function": {
                                "name": "search_files_tool",
                                "arguments": json.dumps(args_dict),
                            },
                        }
                    ]

        chosen_tool: Optional[Dict[str, Any]] = None
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
            want_name = (tool_choice.get("function") or {}).get("name")
            for t in tools:
                if isinstance(t, dict) and (t.get("function") or {}).get("name") == want_name:
                    chosen_tool = t
                    break
        elif tool_choice == "required" or (
            isinstance(tool_choice, str) and tool_choice not in ("none", "auto")
        ):
            chosen_tool = tools[0]
        elif len(tools) == 1 and not req.get("stream"):
            # Many LangChain structured output calls pass a single schema tool with default/auto choice
            fn_name = ((tools[0].get("function") or {}).get("name") or "").lower()
            if not any(k in fn_name for k in ("search_", "get_", "list_", "web_", "calendar")):
                chosen_tool = tools[0]

        if chosen_tool is not None:
            fn = chosen_tool.get("function") or {}
            params = fn.get("parameters") or {"type": "object", "properties": {}}
            args_obj = _fill_schema(params, params, facts, full_text)
            tool_call = {
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": fn.get("name", "structured_output"),
                    "arguments": json.dumps(args_obj),
                },
            }
            return None, [tool_call]

    # 2. OpenAI structured response_format json_schema
    resp_fmt = req.get("response_format")
    if isinstance(resp_fmt, dict) and resp_fmt.get("type") == "json_schema":
        js = resp_fmt.get("json_schema") or {}
        schema = js.get("schema") or {}
        obj = _fill_schema(schema, schema, facts, full_text)
        return json.dumps(obj), None

    # 2a. Canonical observation intake planner (ConsolidationAgentDecision batch)
    if "source_memory_id" in full_text and "reconciliation=create" in full_text:
        user_msg = _last_user_text(messages)
        try:
            items = json.loads(user_msg)
        except ValueError:
            items = []
        if isinstance(items, list) and items:
            decisions: List[Dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict) or not item.get("memory_id"):
                    continue
                mid = str(item["memory_id"])
                content_str = str(item.get("content") or "").strip()
                subj = item.get("subject_entity_id")
                attr = item.get("source_attribution") if isinstance(item.get("source_attribution"), dict) else {}
                ev_ids = [
                    str(e["evidence_id"])
                    for e in (item.get("evidence") or [])
                    if isinstance(e, dict) and e.get("evidence_id")
                ]
                can_promote = (
                    bool(content_str)
                    and bool(ev_ids)
                    and attr.get("subject_attribution") == "user"
                    and bool(subj)
                    and attr.get("subject_entity_id") == subj
                )
                if can_promote:
                    decisions.append({
                        "source_memory_id": mid,
                        "route": "promote",
                        "reconciliation": "create",
                        "target_memory_id": None,
                        "supersedes": [],
                        "memory_text": content_str,
                        "evidence_ids": ev_ids,
                        "subject_entity_id": subj,
                        "predicate": "remembered_fact",
                        "arguments": {"detail": content_str[:200]},
                        "relationship_to_user": "self",
                        "aboutness": "primary_user",
                        "basis_for_memory": "explicit",
                        "confidence": "high",
                        "rationale": "Grounded explicit owner observation.",
                    })
                else:
                    decisions.append({
                        "source_memory_id": mid,
                        "route": "review",
                        "reconciliation": "create",
                        "target_memory_id": None,
                        "supersedes": [],
                        "rationale": "Owner attribution not confirmed; queued for review.",
                    })
            return json.dumps({"decisions": decisions}), None

    # 2b. Canonical required-memory normalization prompt (ProcessedRequiredMemory)
    if "subject_entity_id" in full_text and "sensitivity_labels" in full_text:
        mem_content = ""
        user_msg = _last_user_text(messages)
        try:
            parsed_user = json.loads(user_msg)
            if isinstance(parsed_user, dict):
                mem_content = str(
                    parsed_user.get("submitted_content")
                    or parsed_user.get("content")
                    or parsed_user.get("raw_content")
                    or parsed_user.get("text")
                    or (parsed_user.get("memory") or {}).get("content")
                    or ""
                ).strip()
        except ValueError:
            pass
        if not mem_content:
            m_json = re.search(r'"(?:submitted_content|content)"\s*:\s*"([^"]+)"', user_msg)
            if m_json:
                mem_content = m_json.group(1).strip()
        if not mem_content:
            mem_content = user_msg.strip()[:300] or facts["memories"][0]
        return json.dumps({
            "content": mem_content,
            "subject_entity_id": "user",
            "predicate": "remembered_fact",
            "arguments": {"detail": mem_content[:200]},
            "sensitivity_labels": [],
            "rationale": "authoritative explicit memory normalized",
        }), None

    # 3. Embedded PydanticOutputParser JSON schema (used by Omi's shaped notes pipeline)
    embedded_schema = _extract_embedded_json_schema(full_text)
    if embedded_schema is not None:
        obj = _fill_schema(embedded_schema, embedded_schema, facts, full_text)
        return json.dumps(obj), None

    # 4. Daily summary plain-JSON prompt
    if "daily_summary" in low_full or (
        '"headline"' in full_text and '"highlights"' in full_text and '"conversation_numbers"' in full_text
    ):
        return _build_daily_summary_json(full_text), None

    # 5. Discard classifier prompt
    if "discard" in low_full and ("respond with" in low_full or "true or false" in low_full or "yes or no" in low_full):
        if isinstance(resp_fmt, dict) and resp_fmt.get("type") == "json_object":
            return json.dumps({"discard": False, "should_discard": False, "keep": True}), None
        return "false", None

    # 6. Generic JSON object prompt
    if isinstance(resp_fmt, dict) and resp_fmt.get("type") == "json_object":
        return json.dumps({
            "title": facts["title"],
            "overview": facts["overview"],
            "emoji": facts["emoji"],
            "category": facts["category"],
            "action_items": [{"description": t} for t in facts["tasks"]],
            "memories": [{"content": m, "category": "interesting"} for m in facts["memories"]],
            "events": [],
            "discard": False,
        }), None

    # 7. Conversational Ask Omi chat (including PDF attachment extraction)
    return _answer_grounded_chat(messages), None


class MockLLMServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], embed_dims: int = DEFAULT_EMBED_DIMS):
        self.embed_dims = embed_dims
        super().__init__(server_address, MockLLMHandler)


class MockLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: MockLLMServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _clean_path(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = self._clean_path()
        if path in ("/health", "/v1/health"):
            return self._send_json(200, {"status": "ok", "mode": "mock", "embed_dims": self.server.embed_dims})
        if path in ("/models", "/v1/models"):
            return self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": "mock-omi-llm", "object": "model"},
                        {"id": "mock-omi-embed", "object": "model"},
                    ],
                },
            )
        self._send_json(404, {"error": {"message": f"not found: {path}"}})

    def do_POST(self) -> None:
        path = self._clean_path()
        raw = self._read_body()
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            return self._send_json(400, {"error": {"message": "invalid JSON"}})

        if path in ("/embeddings", "/v1/embeddings"):
            return self._handle_embeddings(req)
        if path in ("/chat/completions", "/v1/chat/completions"):
            return self._handle_chat(req)
        self._send_json(404, {"error": {"message": f"not found: {path}"}})

    def _handle_embeddings(self, req: Dict[str, Any]) -> None:
        inp = req.get("input", "")
        dims = int(req.get("dimensions") or self.server.embed_dims)
        texts = inp if isinstance(inp, list) else [inp]
        data = [
            {
                "object": "embedding",
                "index": i,
                "embedding": embed_text(str(t), dims=dims),
            }
            for i, t in enumerate(texts)
        ]
        self._send_json(
            200,
            {
                "object": "list",
                "model": req.get("model") or "mock-omi-embed",
                "data": data,
                "usage": {"prompt_tokens": max(1, len(texts) * 8), "total_tokens": max(1, len(texts) * 8)},
            },
        )

    def _handle_chat(self, req: Dict[str, Any]) -> None:
        model = req.get("model") or "mock-omi-llm"
        stream = bool(req.get("stream"))
        content, tool_calls = generate_chat_completion(req)

        if LOG_REQUESTS:
            sys.stdout.write(
                json.dumps(
                    {
                        "event": "mock_chat",
                        "stream": stream,
                        "tools": len(req.get("tools") or []),
                        "tool_choice": req.get("tool_choice"),
                        "response_format": (req.get("response_format") or {}).get("type")
                        if isinstance(req.get("response_format"), dict)
                        else None,
                        "returned_tool": tool_calls[0]["function"]["name"] if tool_calls else None,
                        "content_preview": (content or "")[:140],
                    }
                )
                + "\n"
            )
            sys.stdout.flush()

        comp_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def write_sse(obj: Any) -> None:
                line = f"data: {json.dumps(obj)}\n\n" if not isinstance(obj, str) else f"data: {obj}\n\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()

            if tool_calls:
                streamed_tcs = [
                    {
                        "index": idx,
                        "id": tc["id"],
                        "type": tc.get("type", "function"),
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": tc["function"]["arguments"],
                        },
                    }
                    for idx, tc in enumerate(tool_calls)
                ]
                write_sse({
                    "id": comp_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": streamed_tcs}, "finish_reason": None}],
                })
                finish = "tool_calls"
            else:
                text = content or ""
                write_sse({
                    "id": comp_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
                })
                chunk_size = 48
                for i in range(0, len(text), chunk_size):
                    write_sse({
                        "id": comp_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": text[i : i + chunk_size]}, "finish_reason": None}],
                    })
                finish = "stop"

            write_sse({
                "id": comp_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 64, "completion_tokens": 32, "total_tokens": 96},
            })
            write_sse("[DONE]")
            return

        message: Dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        self._send_json(
            200,
            {
                "id": comp_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if tool_calls else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 64, "completion_tokens": 32, "total_tokens": 96},
            },
        )


def main() -> int:
    port = int(os.getenv("MOCK_LLM_PORT", str(DEFAULT_PORT)))
    embed_dims = int(os.getenv("EMBED_DIMS", str(DEFAULT_EMBED_DIMS)))
    server = MockLLMServer(("0.0.0.0", port), embed_dims=embed_dims)

    def _stop(_sig: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    sys.stdout.write(json.dumps({"event": "mock_llm_startup", "port": port, "embed_dims": embed_dims}) + "\n")
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
