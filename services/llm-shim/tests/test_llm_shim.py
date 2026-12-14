from __future__ import annotations

import base64
import io
import os
import zipfile

import docx
import httpx
import openpyxl
import pytest
import tiktoken
from openai import OpenAI
from PIL import Image, ImageDraw
from pptx import Presentation
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

SHIM_URL = os.environ.get("SHIM_URL", "http://llm-shim:8085").rstrip("/")
MOCK_URL = os.environ.get("MOCK_URL", "http://mock-openai:9000").rstrip("/")
EXPECTED_LLM_MODEL = os.environ.get("EXPECTED_LLM_MODEL", "byo-chat-model")
EXPECTED_EMBED_MODEL = os.environ.get("EXPECTED_EMBED_MODEL", "byo-embed-model")
EXPECTED_LLM_KEY = os.environ.get("EXPECTED_LLM_KEY", "test-llm-key")
EXPECTED_EMBED_KEY = os.environ.get("EXPECTED_EMBED_KEY", "test-embed-key")


@pytest.fixture(autouse=True)
def reset_mock():
    r = httpx.post(f"{MOCK_URL}/_reset", timeout=10)
    r.raise_for_status()
    yield


@pytest.fixture
def client() -> OpenAI:
    return OpenAI(base_url=f"{SHIM_URL}/v1", api_key="caller-placeholder-key")


def _recorded() -> list[dict]:
    r = httpx.get(f"{MOCK_URL}/_recorded", timeout=10)
    r.raise_for_status()
    return r.json()


def _make_text_pdf(pages: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    for text in pages:
        c.drawString(72, 720, text)
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_scanned_pdf(label: str) -> bytes:
    img = Image.new("RGB", (1200, 300), "white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 120), label, fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=150)
    return buf.getvalue()


def _make_docx(paragraph: str, table_rows: list[tuple[str, str]]) -> bytes:
    doc = docx.Document()
    doc.add_heading("Project Notes", level=1)
    doc.add_paragraph(paragraph)
    tbl = doc.add_table(rows=len(table_rows), cols=2)
    for r_idx, (k, v) in enumerate(table_rows):
        tbl.cell(r_idx, 0).text = k
        tbl.cell(r_idx, 1).text = v
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_xlsx(rows: list[tuple[str, int]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventory"
    ws.append(["item", "count"])
    for row in rows:
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_pptx(title: str, body: str) -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = title
    slide.placeholders[1].text = body
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_odt(text: str) -> bytes:
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:text>"
        f"<text:p>{text}</text:p>"
        "</office:text></office:body></office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("content.xml", content_xml)
    return buf.getvalue()


def test_health_models_and_not_implemented():
    for path in ("/health", "/v1/health"):
        r = httpx.get(f"{SHIM_URL}{path}", timeout=10)
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["llm_model"] == EXPECTED_LLM_MODEL
        assert data["embed_model"] == EXPECTED_EMBED_MODEL

    r = httpx.get(f"{SHIM_URL}/v1/models", timeout=10)
    assert r.status_code == 200
    model_ids = [m["id"] for m in r.json()["data"]]
    assert EXPECTED_LLM_MODEL in model_ids
    assert EXPECTED_EMBED_MODEL in model_ids

    r = httpx.post(f"{SHIM_URL}/v1/images/generations", json={"prompt": "cat"}, timeout=10)
    assert r.status_code == 501
    assert r.json()["error"]["type"] == "not_implemented"


def test_chat_completions_rewrite_and_auth(client: OpenAI):
    resp = client.chat.completions.create(
        model="gpt-5-nano",
        messages=[{"role": "system", "content": "Only a system prompt here."}],
        max_tokens=128,
        extra_body={"max_completion_tokens": 64, "stream_options": {"include_usage": True}},
    )
    assert resp.model == EXPECTED_LLM_MODEL
    assert "Only a system prompt here." in (resp.choices[0].message.content or "")

    rec = _recorded()
    assert len(rec) == 1
    up = rec[0]
    assert up["path"] == "/v1/chat/completions"
    assert up["authorization"] == f"Bearer {EXPECTED_LLM_KEY}"
    assert up["body"]["model"] == EXPECTED_LLM_MODEL
    assert up["body"]["messages"] == [{"role": "user", "content": "Only a system prompt here."}]
    assert "max_tokens" not in up["body"]
    assert "max_completion_tokens" not in up["body"]
    assert "stream_options" not in up["body"]


def test_chat_completions_streaming(client: OpenAI):
    stream = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": "stream hello world"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks = []
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            chunks.append(chunk.choices[0].delta.content)
    full = "".join(chunks)
    assert "stream hello world" in full

    rec = _recorded()
    assert len(rec) == 1
    assert rec[0]["body"]["stream"] is True
    assert rec[0]["body"]["stream_options"] == {"include_usage": True}


def test_chat_upstream_error_and_invalid_json():
    r_bad = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
        timeout=10,
    )
    assert r_bad.status_code == 400

    r_429 = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "TRIGGER_ERROR_429"}]},
        timeout=10,
    )
    assert r_429.status_code == 429
    assert r_429.json()["error"]["type"] == "rate_limit_error"


def test_embeddings_text_and_token_ids(client: OpenAI):
    resp = client.embeddings.create(
        model="text-embedding-3-large",
        input=["alpha memory", "beta memory"],
    )
    assert resp.model == EXPECTED_EMBED_MODEL
    assert len(resp.data) == 2
    assert len(resp.data[0].embedding) == 8

    enc = tiktoken.get_encoding("cl100k_base")
    token_ids = enc.encode("tokenized query from langchain")
    r_tok = httpx.post(
        f"{SHIM_URL}/v1/embeddings",
        json={"model": "text-embedding-3-large", "input": [token_ids]},
        timeout=10,
    )
    assert r_tok.status_code == 200
    assert len(r_tok.json()["data"][0]["embedding"]) == 8

    rec = _recorded()
    assert len(rec) == 2
    assert rec[0]["authorization"] == f"Bearer {EXPECTED_EMBED_KEY}"
    assert rec[0]["body"]["model"] == EXPECTED_EMBED_MODEL
    assert rec[0]["body"]["input"] == ["alpha memory", "beta memory"]
    assert rec[1]["body"]["input"] == ["tokenized query from langchain"]


def test_txt_and_md_files_lifecycle_and_qa(client: OpenAI):
    txt_bytes = b"Lighthouse log: the keeper's dog is named Biscuit.\n"
    uploaded = client.files.create(
        file=("lighthouse.txt", txt_bytes, "text/plain"),
        purpose="user_data",
    )
    assert uploaded.id.startswith("file-")
    assert uploaded.filename == "lighthouse.txt"
    assert uploaded.bytes == len(txt_bytes)

    try:
        fetched = client.files.retrieve(uploaded.id)
        assert fetched.id == uploaded.id
        listed = client.files.list()
        assert any(f.id == uploaded.id for f in listed.data)
        raw_back = client.files.content(uploaded.id).read()
        assert raw_back == txt_bytes

        r = httpx.post(
            f"{SHIM_URL}/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": uploaded.id}},
                            {"type": "text", "text": "What is the dog's name?"},
                        ],
                    }
                ],
            },
            timeout=15,
        )
        assert r.status_code == 200
        answer = r.json()["choices"][0]["message"]["content"]
        assert "Biscuit" in answer
        assert 'name="lighthouse.txt"' in answer

        rec = _recorded()
        sent_parts = rec[-1]["body"]["messages"][0]["content"]
        assert all(p.get("type") != "file" for p in sent_parts)
    finally:
        deleted = client.files.delete(uploaded.id)
        assert deleted.deleted is True

    r_missing = httpx.get(f"{SHIM_URL}/v1/files/{uploaded.id}", timeout=10)
    assert r_missing.status_code == 404

    md_bytes = b"# Release Plan\n\nTarget codename is **Aurora-9**.\n"
    md_up = client.files.create(file=("plan.md", md_bytes, "text/markdown"), purpose="user_data")
    try:
        r = httpx.post(
            f"{SHIM_URL}/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": md_up.id}},
                            {"type": "text", "text": "What is the target codename?"},
                        ],
                    }
                ],
            },
            timeout=15,
        )
        assert r.status_code == 200
        assert "Aurora-9" in r.json()["choices"][0]["message"]["content"]
    finally:
        client.files.delete(md_up.id)


def test_pdf_text_and_scanned_pdf_qa(client: OpenAI):
    pdf_bytes = _make_text_pdf(
        [
            "Harbor ledger page one: routine maintenance notes for the north dock.",
            "Harbor ledger page two: the schooner Marigold paid a mooring fee of 417 dollars.",
        ]
    )
    uploaded = client.files.create(
        file=("ledger.pdf", pdf_bytes, "application/pdf"),
        purpose="user_data",
    )
    try:
        assert client.files.content(uploaded.id).read() == pdf_bytes
        r = httpx.post(
            f"{SHIM_URL}/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": uploaded.id}},
                            {"type": "text", "text": "What fee did Marigold pay?"},
                        ],
                    }
                ],
            },
            timeout=15,
        )
        assert r.status_code == 200
        answer = r.json()["choices"][0]["message"]["content"]
        assert "417 dollars" in answer
        assert "--- page 2 ---" in answer
    finally:
        client.files.delete(uploaded.id)

    scanned_bytes = _make_scanned_pdf("PERMIT 7731 ZONE PURPLE")
    scanned = client.files.create(
        file=("scan.pdf", scanned_bytes, "application/pdf"),
        purpose="user_data",
    )
    try:
        r = httpx.post(
            f"{SHIM_URL}/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": scanned.id}},
                            {"type": "text", "text": "Read the scanned permit."},
                        ],
                    }
                ],
            },
            timeout=15,
        )
        assert r.status_code == 200
        answer = r.json()["choices"][0]["message"]["content"]
        assert "IMAGE_COUNT=1" in answer
        sent_parts = _recorded()[-1]["body"]["messages"][0]["content"]
        img_parts = [p for p in sent_parts if p.get("type") == "image_url"]
        assert len(img_parts) == 1
        assert img_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    finally:
        client.files.delete(scanned.id)


def test_docx_xlsx_pptx_odt_rtf_and_inline_file_data(client: OpenAI):
    fixtures = [
        (
            "recipe.docx",
            _make_docx("Plum cake bakes for 52 minutes.", [("Flour", "340g")]),
            ["52 minutes", "340g"],
        ),
        ("stock.xlsx", _make_xlsx([("quinces", 29), ("pears", 7)]), ["quinces", "29"]),
        ("garden.pptx", _make_pptx("Garden", "Plant 18 fig trees along east fence."), ["18 fig trees"]),
        ("ferry.odt", _make_odt("Night ferry departs pier 6 at 11:40."), ["pier 6", "11:40"]),
        ("note.rtf", rb"{\rtf1\ansi Ferry departs from dock 9.\par}", ["dock 9"]),
    ]
    for filename, data, expected_tokens in fixtures:
        up = client.files.create(file=(filename, data), purpose="user_data")
        try:
            r = httpx.post(
                f"{SHIM_URL}/v1/chat/completions",
                json={
                    "model": "gpt-4o",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "file", "file": {"file_id": up.id}},
                                {"type": "text", "text": "Summarize key facts."},
                            ],
                        }
                    ],
                },
                timeout=15,
            )
            assert r.status_code == 200, f"{filename} failed: {r.text}"
            answer = r.json()["choices"][0]["message"]["content"]
            for tok in expected_tokens:
                assert tok in answer, f"{tok!r} missing from {filename} answer"
        finally:
            client.files.delete(up.id)

    b64_txt = base64.b64encode(b"Inline snippet: code word is Cobalt-42.").decode("ascii")
    r_inline = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": "inline.txt",
                                "file_data": f"data:text/plain;base64,{b64_txt}",
                            },
                        },
                        {"type": "text", "text": "What is the code word?"},
                    ],
                }
            ],
        },
        timeout=15,
    )
    assert r_inline.status_code == 200
    assert "Cobalt-42" in r_inline.json()["choices"][0]["message"]["content"]


def test_vision_upload_rejection_and_path_traversal(client: OpenAI):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "blue").save(buf, format="PNG")
    png_bytes = buf.getvalue()

    vis = client.files.create(file=("photo.png", png_bytes, "image/png"), purpose="vision")
    try:
        assert client.files.content(vis.id).read() == png_bytes
    finally:
        client.files.delete(vis.id)

    r_legacy = httpx.post(
        f"{SHIM_URL}/v1/files",
        files={"file": ("slides.ppt", b"legacy binary ppt")},
        data={"purpose": "user_data"},
        timeout=10,
    )
    assert r_legacy.status_code == 400

    r_bin = httpx.post(
        f"{SHIM_URL}/v1/files",
        files={"file": ("blob.dat", b"\x00\x01\x02\x03binary")},
        data={"purpose": "user_data"},
        timeout=10,
    )
    assert r_bin.status_code == 400

    for bad_id in ("../etc/passwd", "file-notvalid", "file-000000000000000000000000"):
        r_bad = httpx.get(f"{SHIM_URL}/v1/files/{bad_id}", timeout=10)
        assert r_bad.status_code in (404, 501)


def test_provider_compat_developer_role_proprietary_params_and_reasoning_effort():
    r = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-5-nano",
            "messages": [
                {
                    "role": "developer",
                    "content": [
                        {
                            "type": "text",
                            "text": "You are a concise assistant.",
                            "prompt_cache_breakpoint": {"type": "ephemeral"},
                        }
                    ],
                },
                {"role": "user", "content": "Say hello"},
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "content": [{"type": "text", "text": "tool output line"}],
                },
            ],
            "reasoning_effort": "minimal",
            "prompt_cache_options": {"type": "ephemeral"},
            "prompt_cache_key": "k-123",
            "service_tier": "default",
            "store": False,
            "google": {"thinking_config": {"thinking_budget": 1024}},
            "metadata": {"lane": "test"},
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
        },
        timeout=10,
    )
    assert r.status_code == 200
    body = _recorded()[-1]["body"]
    assert body["reasoning_effort"] == "low"
    assert body["messages"][0] == {"role": "system", "content": "You are a concise assistant."}
    assert body["messages"][2]["content"] == "tool output line"
    for stripped in (
        "prompt_cache_options",
        "prompt_cache_key",
        "service_tier",
        "store",
        "google",
        "metadata",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
    ):
        assert stripped not in body


def test_provider_compat_retry_reasoning_effort_and_stream_options(client: OpenAI):
    r_re = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "REJECT_REASONING_EFFORT ping"}],
            "reasoning_effort": "xhigh",
        },
        timeout=10,
    )
    assert r_re.status_code == 200
    rec = _recorded()
    assert len(rec) == 2
    assert rec[0]["body"]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in rec[1]["body"]

    stream = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": "REJECT_STREAM_OPTIONS stream hello"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    text = "".join(c.choices[0].delta.content for c in stream if c.choices and c.choices[0].delta.content)
    assert "REJECT_STREAM_OPTIONS stream hello" in text
    rec2 = _recorded()
    assert len(rec2) == 4
    assert "stream_options" in rec2[2]["body"]
    assert "stream_options" not in rec2[3]["body"]


def test_provider_compat_response_format_strict_downgrade_and_json_unwrap():
    schema_rf = {
        "type": "json_schema",
        "json_schema": {
            "name": "summary",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"status": {"type": "string"}, "count": {"type": "integer"}},
                "required": ["status", "count"],
            },
        },
    }

    r_strict = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "REJECT_STRICT_ONLY"}],
            "response_format": schema_rf,
        },
        timeout=10,
    )
    assert r_strict.status_code == 200
    rec = _recorded()
    assert len(rec) == 2
    assert rec[0]["body"]["response_format"]["json_schema"]["strict"] is True
    assert "strict" not in rec[1]["body"]["response_format"]["json_schema"]

    r_js = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "REJECT_JSON_SCHEMA"}],
            "response_format": schema_rf,
        },
        timeout=10,
    )
    assert r_js.status_code == 200
    rec = _recorded()
    assert rec[-1]["body"]["response_format"] == {"type": "json_object"}
    assert "JSON Schema" in rec[-1]["body"]["messages"][-1]["content"]

    r_all = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "REJECT_ALL_RESPONSE_FORMAT RETURN_FENCED_THINK_JSON"}],
            "response_format": schema_rf,
        },
        timeout=10,
    )
    assert r_all.status_code == 200
    data = r_all.json()
    assert data["object"] == "chat.completion"
    assert data["id"].startswith("chatcmpl-")
    assert data["model"] == EXPECTED_LLM_MODEL
    assert data["choices"][0]["message"]["role"] == "assistant"
    assert data["choices"][0]["message"]["content"] == '{"status":"ok","count":3}'


def test_provider_compat_tool_calls_retry_and_normalization(client: OpenAI):
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_weather",
                "strict": True,
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    r = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "REJECT_TOOL_COMPAT RETURN_OLLAMA_TOOL_CALL"}],
            "tools": tools,
            "tool_choice": {"type": "function", "function": {"name": "lookup_weather"}},
            "parallel_tool_calls": False,
        },
        timeout=10,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["id"].startswith("chatcmpl-")
    assert body["choices"][0]["message"]["role"] == "assistant"
    tcs = body["choices"][0]["message"]["tool_calls"]
    assert len(tcs) == 1
    assert tcs[0]["id"].startswith("call_")
    assert tcs[0]["type"] == "function"
    assert tcs[0]["function"]["name"] == "lookup_weather"
    assert tcs[0]["function"]["arguments"] == '{"city":"Seattle"}'

    stream = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": "RETURN_OLLAMA_TOOL_CALL"}],
        tools=tools,
        stream=True,
    )
    seen_tcs = []
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.tool_calls:
            seen_tcs.extend(chunk.choices[0].delta.tool_calls)
    assert len(seen_tcs) == 1
    assert seen_tcs[0].index == 0
    assert seen_tcs[0].id and seen_tcs[0].id.startswith("call_")
    assert seen_tcs[0].type == "function"
    assert seen_tcs[0].function.arguments == '{"city":"Seattle"}'


def test_non_compat_400_not_retried_and_embeddings_compat_retry():
    r_ctx = httpx.post(
        f"{SHIM_URL}/v1/chat/completions",
        json={
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "TRIGGER_CONTEXT_LENGTH_400"}],
            "reasoning_effort": "low",
        },
        timeout=10,
    )
    assert r_ctx.status_code == 400
    assert len(_recorded()) == 1

    r_emb = httpx.post(
        f"{SHIM_URL}/v1/embeddings",
        json={
            "model": "text-embedding-3-large",
            "input": ["REJECT_EMBED_DIMS REJECT_EMBED_ENCODING hello"],
            "dimensions": 3072,
            "encoding_format": "base64",
            "task_type": "RETRIEVAL_DOCUMENT",
            "title": "doc",
        },
        timeout=10,
    )
    assert r_emb.status_code == 200
    assert len(r_emb.json()["data"][0]["embedding"]) == 8
    emb_recs = [x for x in _recorded() if x["path"] == "/v1/embeddings"]
    assert len(emb_recs) == 3
    for er in emb_recs:
        assert "task_type" not in er["body"]
        assert "title" not in er["body"]
    assert "dimensions" not in emb_recs[-1]["body"]
    assert "encoding_format" not in emb_recs[-1]["body"]
