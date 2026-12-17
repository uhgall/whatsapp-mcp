"""Unit tests for attachment digests (OpenRouter / AllAlong-style, short + long)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock

from whatsapp_mcp.db import MediaAttachment
from whatsapp_mcp.digest import (
    DigestConfig,
    DigestStore,
    MediaDigester,
    audio_format_from_mime,
    build_messages,
    build_system_prompt,
    classify_attachment,
    extract_json_object,
    normalize_fields,
    render_digest,
    _parse_dual_fields,
)
from whatsapp_mcp.openrouter import ChatCompletionResult, OpenRouterClient


def test_classify_attachment_kinds() -> None:
    assert classify_attachment(mime="audio/ogg; codecs=opus", filename="PTT.ogg", message_type="audio") == "audio"
    assert classify_attachment(mime="image/jpeg", filename="x.jpg", message_type="image") == "image"
    assert classify_attachment(mime="video/mp4", filename="clip.mp4", message_type="video") == "video"
    assert classify_attachment(mime="application/pdf", filename="a.pdf", message_type="document") == "pdf"
    assert (
        classify_attachment(
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename="doc.docx",
            message_type="document",
        )
        == "document"
    )
    assert classify_attachment(mime="text/plain", filename="note.txt", message_type="document") == "text"


def test_audio_format_from_mime() -> None:
    assert audio_format_from_mime("audio/ogg; codecs=opus", "PTT.ogg") == "ogg"
    assert audio_format_from_mime("audio/mpeg", "voice.mp3") == "mp3"
    assert audio_format_from_mime("audio/mp4", "note.m4a") == "m4a"


def test_extract_and_normalize_json() -> None:
    raw = extract_json_object(
        '```json\n{"kind":"image","title":"Receipt","what_it_is":"A photo of a receipt","key_points":["Total $12"],"entities":["Cafe"],"numbers":["$12"]}\n```'
    )
    fields = normalize_fields(raw, fallback_kind="image")
    assert fields["title"] == "Receipt"
    assert "Cafe" in fields["entities"]
    assert "Receipt (image)" in render_digest(fields)


def test_parse_dual_and_legacy() -> None:
    dual = _parse_dual_fields(
        {
            "short": {
                "kind": "image",
                "title": "S",
                "what_it_is": "short desc",
                "key_points": ["a"],
                "entities": [],
                "numbers": [],
            },
            "long": {
                "kind": "image",
                "title": "L",
                "what_it_is": "long detailed desc",
                "key_points": ["a", "b", "c"],
                "entities": ["X"],
                "numbers": [],
            },
        },
        fallback_kind="image",
    )
    assert dual[0]["title"] == "S"
    assert dual[1]["title"] == "L"

    legacy = _parse_dual_fields(
        {
            "kind": "pdf",
            "title": "Doc",
            "what_it_is": "A PDF",
            "key_points": [],
            "entities": [],
            "numbers": [],
        },
        fallback_kind="pdf",
    )
    assert legacy[0]["title"] == legacy[1]["title"] == "Doc"


def test_build_messages_asks_for_short_and_long() -> None:
    prompt = build_system_prompt(kind="image", short_words=100)
    assert "about 100 words" in prompt
    assert "detailed" in prompt.lower()
    assert '"short"' in prompt and '"long"' in prompt

    img = build_messages(
        kind="image",
        name="x.jpg",
        mime="image/jpeg",
        size_bytes=10,
        short_words=100,
        data_url="data:image/jpeg;base64,abc",
    )
    assert any(p.get("type") == "image_url" for p in img[1]["content"])


def test_digest_store_roundtrip(tmp_path: Path) -> None:
    store = DigestStore(tmp_path / "digests.sqlite")
    store.put(
        {
            "content_hash": "abc",
            "model": "test/model",
            "message_id": 42,
            "kind": "image",
            "short_words": 100,
            "short_fields": {
                "kind": "image",
                "title": "Short",
                "what_it_is": "W",
                "key_points": [],
                "entities": [],
                "numbers": [],
            },
            "long_fields": {
                "kind": "image",
                "title": "Long",
                "what_it_is": "Detailed W",
                "key_points": ["a"],
                "entities": [],
                "numbers": [],
            },
            "short_rendered": "Short (image): W",
            "long_rendered": "Long (image): Detailed W — a",
            "tokens_in": 10,
            "tokens_out": 5,
            "cost_usd": 0.0,
            "latency_ms": 12.0,
            "created_at": 1.0,
        }
    )
    got = store.get(content_hash="abc", model="test/model")
    assert got is not None
    assert got["short"]["title"] == "Short"
    assert got["long"]["title"] == "Long"
    by_id = store.get_by_message_id(42, model="test/model")
    assert by_id is not None
    assert by_id["short"]["title"] == "Short"
    many = store.get_many_by_message_ids([42, 99], model="test/model")
    assert 42 in many and 99 not in many


def test_attach_short_always_long_on_search(tmp_path: Path) -> None:
    store = DigestStore(tmp_path / "digests.sqlite")
    store.put(
        {
            "content_hash": "h1",
            "model": "meta/muse-ember-1.1:free",
            "message_id": 7,
            "kind": "image",
            "short_words": 100,
            "short_fields": {
                "kind": "image",
                "title": "S",
                "what_it_is": "short",
                "key_points": [],
                "entities": [],
                "numbers": [],
            },
            "long_fields": {
                "kind": "image",
                "title": "L",
                "what_it_is": "long",
                "key_points": ["detail"],
                "entities": [],
                "numbers": [],
            },
            "short_rendered": "S (image): short",
            "long_rendered": "L (image): long — detail",
            "created_at": 1.0,
        }
    )
    digester = MediaDigester(
        MagicMock(),
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "digests.sqlite"),
        store=store,
    )
    msgs = [{"message_id": 7, "media": {"downloaded": True}}, {"message_id": 8, "text": "hi"}]
    digester.attach_to_messages(msgs, include_long=False)
    assert msgs[0]["media"]["digest"]["title"] == "S"
    assert "digest_detail" not in msgs[0]["media"]

    digester.attach_to_messages(msgs, include_long=True)
    assert msgs[0]["media"]["digest_detail"]["title"] == "L"


def test_media_digester_creates_short_and_long(tmp_path: Path) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    attachment = MediaAttachment(
        message_id=42,
        chat_id=1,
        chat_name="Test",
        message_type="image",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Alice",
        caption=None,
        status="ok",
        mime_type="image/png",
        filename="pixel.png",
        size_bytes=len(png),
        data=png,
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    repo = MagicMock()
    repo.get_media.return_value = attachment

    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            {
                "short": {
                    "kind": "image",
                    "title": "Pixel",
                    "what_it_is": "A 1x1 PNG",
                    "key_points": ["tiny"],
                    "entities": [],
                    "numbers": [],
                },
                "long": {
                    "kind": "image",
                    "title": "Pixel detail",
                    "what_it_is": "A single black pixel PNG used as a fixture",
                    "key_points": ["1x1", "PNG", "fixture"],
                    "entities": [],
                    "numbers": ["1x1"],
                },
            }
        ),
        model="meta/muse-ember-1.1:free",
        tokens_in=100,
        tokens_out=40,
        cost_usd=0.0,
        latency_ms=25.0,
    )

    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", short_words=100, db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    first = digester.digest(42)
    assert first["status"] == "digested"
    assert first["short"]["title"] == "Pixel"
    assert first["long"]["title"] == "Pixel detail"
    assert client.chat.call_count == 1

    second = digester.digest(42)
    assert second["status"] == "cached"
    assert client.chat.call_count == 1

    forced = digester.digest(42, force=True)
    assert forced["status"] == "digested"
    assert client.chat.call_count == 2


def test_digest_media_is_not_an_mcp_tool() -> None:
    from whatsapp_mcp.server import create_server

    mcp, _repo = create_server(enable_audit_log=False, enable_search_index=False)
    tools = {t.name for t in mcp._tool_manager.list_tools()}
    assert "digest_media" not in tools
    assert mcp.media_digester is not None


def test_scan_once_digests_a_new_file_then_skips_it(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "note.png"
    media.write_bytes(b"png")
    repo = MagicMock()
    repo.list_local_media_message_ids.return_value = [7]
    repo.get_media.return_value = MediaAttachment(
        message_id=7,
        chat_id=1,
        chat_name="Test",
        message_type="image",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Alice",
        caption=None,
        status="ok",
        mime_type="image/png",
        filename="note.png",
        size_bytes=3,
        data=media.read_bytes(),
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            {
                "short": {"kind": "image", "title": "Note", "what_it_is": "A note", "key_points": [], "entities": [], "numbers": []},
                "long": {"kind": "image", "title": "Note detail", "what_it_is": "A longer note", "key_points": ["a"], "entities": [], "numbers": []},
            }
        ),
        model="meta/muse-ember-1.1:free",
        tokens_in=10,
        tokens_out=10,
        cost_usd=0.0,
        latency_ms=1.0,
    )
    monkeypatch.delenv("WHATSAPP_MCP_DIGEST_BACKGROUND", raising=False)
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite", lookback_hours=48),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    first = digester.scan_once()
    assert first["status"] == "digested"
    assert first["message_id"] == 7
    second = digester.scan_once()
    assert second["status"] == "idle"
    assert client.chat.call_count == 1
