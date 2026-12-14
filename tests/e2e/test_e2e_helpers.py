"""Unit tests for E2E verification helpers (mock LLM, packed Opus ring records, PDF builder)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent
if str(E2E_DIR) not in sys.path:
    sys.path.insert(0, str(E2E_DIR))

import audio_synth  # noqa: E402
import mock_llm  # noqa: E402


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def test_mock_embeddings_rank_semantic_queries():
    docs = {
        "nurse": "My sister Emma lives in Portland and works as a nurse.",
        "pickleball": "I play pickleball every Tuesday night.",
        "Torrey": "My favorite hiking trail is Torrey Pines.",
    }
    doc_vecs = {k: mock_llm.embed_text(v, dims=768) for k, v in docs.items()}
    for v in doc_vecs.values():
        assert len(v) == 768

    for query, expected in [
        ("What is Emma's job?", "nurse"),
        ("what sport do I play", "pickleball"),
        ("where do I like to hike", "Torrey"),
    ]:
        qv = mock_llm.embed_text(query, dims=768)
        ranked = sorted(doc_vecs.items(), key=lambda kv: _cosine(qv, kv[1]), reverse=True)
        assert ranked[0][0] == expected, f"query={query!r} ranked {ranked[0][0]!r} instead of {expected!r}"


def test_mock_llm_handles_schema_tool_daily_and_pdf_chat():
    # 1. Forced tool call structured output
    content, tool_calls = mock_llm.generate_chat_completion({
        "messages": [{"role": "user", "content": "Transcript: Buy coffee beans tomorrow and email Alex."}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "Structured",
                    "parameters": {
                        "type": "object",
                        "required": ["title", "overview", "category", "action_items"],
                        "properties": {
                            "title": {"type": "string"},
                            "overview": {"type": "string"},
                            "category": {"type": "string", "enum": ["personal", "work"]},
                            "action_items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["description"],
                                    "properties": {"description": {"type": "string"}},
                                },
                            },
                        },
                    },
                },
            }
        ],
        "tool_choice": {"type": "function", "function": {"name": "Structured"}},
    })
    assert content is None and tool_calls and len(tool_calls) == 1
    parsed = json.loads(tool_calls[0]["function"]["arguments"])
    assert parsed["title"] and parsed["overview"] and parsed["action_items"]

    # 2. Embedded PydanticOutputParser schema with capture_evidence JSON
    packet = json.dumps({
        "open_tasks": ["Buy coffee beans tomorrow morning"],
        "capture_evidence": (
            "{}\nFULL TRANSCRIPT\n[Diarization marked 1 speaker]\nspk 0 ?\n"
            "[0:00:00 - 0:00:08] Other speaker (0): Checking the lighthouse beacon schedule for Thursday night."
        ),
    })
    schema_prompt = (
        "The output should be formatted as a JSON instance that conforms to the JSON schema below.\n"
        "```json\n"
        '{"type":"object","required":["title","overview"],"properties":{"title":{"type":"string"},"overview":{"type":"string"}}}\n'
        "```"
    )
    content, tool_calls = mock_llm.generate_chat_completion({
        "messages": [
            {"role": "system", "content": schema_prompt},
            {"role": "user", "content": packet},
        ]
    })
    assert tool_calls is None and content is not None
    parsed = json.loads(content)
    assert "Lighthouse" in parsed["title"]

    # 3. WorkingObservationBatch verbatim single-segment quote grounding
    obs_schema = (
        "The output should be formatted as a JSON instance that conforms to the JSON schema below.\n"
        "```json\n"
        '{"type":"object","properties":{"items":{"type":"array","items":{"type":"object","properties":'
        '{"text":{"type":"string"},"evidence_quotes":{"type":"array","items":{"type":"string"}},"about":{"type":"string"}}}}}}\n'
        "```"
    )
    content, _ = mock_llm.generate_chat_completion({
        "messages": [
            {"role": "system", "content": obs_schema},
            {
                "role": "user",
                "content": (
                    "CONVERSATION METADATA\nFULL TRANSCRIPT\n[Diarization marked 1 speaker]\nspk 0 ?\n"
                    "[0:00:00 - 0:00:10] Other speaker (0): Hi, I need to buy coffee beans tomorrow morning. Clara works in Seattle."
                ),
            },
            {"role": "user", "content": "Extract memory candidates from the FULL TRANSCRIPT in the shared context above."},
        ]
    })
    obs = json.loads(content or "{}")
    assert obs["items"]
    quote = obs["items"][0]["evidence_quotes"][0]
    assert quote == "Hi, I need to buy coffee beans tomorrow morning."

    # 3b. Compact cluster-key turn format ([<segment-id> c0] text) used when speaker roles are bound
    content_bound, _ = mock_llm.generate_chat_completion({
        "messages": [
            {"role": "system", "content": obs_schema},
            {
                "role": "user",
                "content": (
                    "CONVERSATION METADATA\nspk c0 E2E Verifier\nFULL TRANSCRIPT\n"
                    "[seg-9039 c0] Hi, I need to buy coffee beans tomorrow morning. Clara works in Seattle."
                ),
            },
            {"role": "user", "content": "Extract memory candidates from the FULL TRANSCRIPT in the shared context above."},
        ]
    })
    obs_bound = json.loads(content_bound or "{}")
    assert obs_bound["items"]
    assert obs_bound["items"][0]["evidence_quotes"][0] == "Hi, I need to buy coffee beans tomorrow morning."

    # 4. ProcessedRequiredMemory prompt
    req_mem_content, _ = mock_llm.generate_chat_completion({
        "messages": [
            {"role": "system", "content": "Use subject_entity_id and sensitivity_labels. Return JSON."},
            {"role": "user", "content": json.dumps({"submitted_content": "My sister Emma works as a nurse."})},
        ]
    })
    req_mem = json.loads(req_mem_content or "{}")
    assert req_mem["content"] == "My sister Emma works as a nurse."
    assert req_mem["arguments"]

    # 5. Daily summary JSON
    ds_prompt = 'Produce JSON with "headline", "overview", "highlights", "conversation_numbers" for Conversation 1.'
    content, _ = mock_llm.generate_chat_completion({"messages": [{"role": "user", "content": ds_prompt}]})
    ds = json.loads(content or "{}")
    assert ds["headline"] and ds["highlights"][0]["conversation_numbers"] == [1]

    # 6. Agentic search_files_tool invocation + PDF-grounded Ask Omi chat
    _, tcs = mock_llm.generate_chat_completion({
        "messages": [{"role": "user", "content": "[Files attached: 1 file(s), IDs: f-1]\nWhat mooring fee did the Marigold pay?"}],
        "tools": [{"type": "function", "function": {"name": "search_files_tool", "parameters": {"type": "object"}}}],
        "stream": True,
    })
    assert tcs and tcs[0]["function"]["name"] == "search_files_tool"
    pdf_msg = "--- page 1 ---\nVessel Marigold paid a mooring fee of 417 dollars at Pier 6.\nWhat mooring fee did the Marigold pay?"
    content, _ = mock_llm.generate_chat_completion({"messages": [{"role": "user", "content": pdf_msg}]})
    assert content and "417" in content


def test_packed_opus_ring_records_roundtrip_with_overflow_and_exact_440_boundary():
    # Craft deterministic variable-length packets including sizes hitting offset + 1 + len == 440 exactly.
    packets = [bytes([(i * 13 + j) & 0xFF for j in range(28 + (i % 19))]) for i in range(80)]
    # Explicit exact-440 boundary test: 10 packets of 43 bytes -> 10 * 44 = 440 (10th hits offset=396, 396+44=440!)
    boundary_packets = [bytes([i + 1] * 43) for i in range(12)]
    for batch in (packets, boundary_packets):
        records, stats = audio_synth.pack_opus_ring_records(batch, flush_tail=True)
        assert len(records) % audio_synth.RING_RECORD_TOTAL_BYTES == 0
        assert stats["overflow_records"] >= 1
        unpacked = audio_synth.unpack_opus_ring_records(records)
        assert unpacked == batch


def test_make_text_pdf_structure():
    pdf = audio_synth.make_text_pdf(["Harbor Mooring Ledger", "Marigold paid 417 dollars at Pier 6."])
    assert pdf.startswith(b"%PDF-1.4\n")
    assert b"417 dollars" in pdf
    assert pdf.rstrip().endswith(b"%%EOF")
