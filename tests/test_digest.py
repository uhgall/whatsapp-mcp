"""Unit tests for attachment digests (OpenRouter / AllAlong-style, short + long)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock

from whatsapp_mcp.db import DIGESTABLE_MESSAGE_TYPE_CODES, MediaAttachment
from whatsapp_mcp.digest import (
    DigestConfig,
    DigestStore,
    MediaDigester,
    audio_format_from_mime,
    build_messages,
    DIGEST_PROMPT_VERSION,
    DIGEST_PROMPT_VERSION_LEGACY,
    build_language_messages,
    build_system_prompt,
    classify_attachment,
    clip_is_one_second,
    describe_digest_error,
    extract_json_object,
    list_zip_members,
    parse_chat_languages,
    repair_json_text,
    render_digest,
    _parse_dual_fields,
)
from whatsapp_mcp.limits import DIGEST_BACKFILL_PER_TYPE, DIGEST_CHAT_LANGUAGE_DEFAULT
from whatsapp_mcp.openrouter import ChatCompletionResult, OpenRouterClient


def test_classify_attachment_kinds() -> None:
    assert classify_attachment(mime="audio/ogg; codecs=opus", filename="PTT.ogg", message_type="audio") == "audio"
    assert classify_attachment(mime="image/jpeg", filename="x.jpg", message_type="image") == "image"
    assert classify_attachment(mime="image/webp", filename="s.webp", message_type="sticker") == "sticker"
    assert classify_attachment(mime="video/mp4", filename="clip.mp4", message_type="video") == "video"
    assert classify_attachment(mime="video/mp4", filename="clip.mp4", message_type="gif") == "video"
    assert classify_attachment(mime="image/gif", filename="anim.gif", message_type="gif") == "image"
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
    assert classify_attachment(mime="application/zip", filename="bundle.zip", message_type="document") == "zip"
    assert classify_attachment(mime="application/octet-stream", filename="bundle.zip", message_type="document") == "zip"
    assert (
        classify_attachment(
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename="doc.docx",
            message_type="document",
        )
        == "document"
    )


def test_audio_format_from_mime() -> None:
    assert audio_format_from_mime("audio/ogg; codecs=opus", "PTT.ogg") == "ogg"
    assert audio_format_from_mime("audio/mpeg", "voice.mp3") == "mp3"
    assert audio_format_from_mime("audio/mp4", "note.m4a") == "m4a"


def test_message_text_reads_part_lists() -> None:
    from whatsapp_mcp.openrouter import _message_text

    assert _message_text({"content": "plain"}) == "plain"
    assert _message_text({"content": [{"type": "text", "text": "{\"a\": 1}"}]}) == "{\"a\": 1}"
    assert _message_text({"content": "", "reasoning": "{\"a\": 1}"}) == "{\"a\": 1}"


def test_extract_json_repairs_quotes_and_newlines() -> None:
    valid = '{"kind":"image","short":"plain","long":"plain detail"}'
    assert repair_json_text(valid) == valid
    quoted = '{"kind":"document","short":"She said "hello" today","long":"full"}'
    got = extract_json_object(quoted)
    assert got["short"] == 'She said "hello" today'
    broken_line = '{"kind":"document","short":"line1\nline2","long":"line1\\nline2"}'
    assert extract_json_object(broken_line)["short"] == "line1\nline2"
    truncated = '{"kind":"document","short":"summary","long":"hello wo'
    salvaged = extract_json_object(truncated)
    assert salvaged["long"] == "hello wo"


def test_sticker_prompt_has_short_and_long() -> None:
    prompt = build_system_prompt(kind="sticker", short_words=100)
    assert '"short"' in prompt and '"long"' in prompt
    assert "sticker attached to a chat conversation" in prompt
    assert "popcorn eating meme" in prompt
    assert "full-text search" in prompt
    assert clip_is_one_second(1) is True
    assert clip_is_one_second(1.5) is False
    assert clip_is_one_second(0) is False
    summary, fingerprint = describe_digest_error('Expecting \',\' delimiter: line 45 column 12')
    assert fingerprint == "digest:json"
    assert summary == "Model reply was not valid JSON"


def test_extract_and_normalize_json() -> None:
    raw = extract_json_object(
        '```json\n{"kind":"image","short":"A photo of a receipt","long":"Cafe receipt. Total $12"}\n```'
    )
    short, long = _parse_dual_fields(raw, fallback_kind="image")
    assert short["kind"] == "image"
    assert short["text"] == "A photo of a receipt"
    assert "Cafe" in long["text"]
    assert render_digest(short) == "A photo of a receipt"


def test_parse_dual_and_legacy() -> None:
    dual = _parse_dual_fields(
        {"kind": "image", "short": "short desc", "long": "long detailed desc"},
        fallback_kind="image",
    )
    assert dual[0]["text"] == "short desc"
    assert dual[1]["text"] == "long detailed desc"

    nested = _parse_dual_fields(
        {
            "short": {"kind": "image", "what_it_is": "short desc", "key_points": ["extra fact"]},
            "long": {"kind": "image", "what_it_is": "long detailed desc"},
        },
        fallback_kind="image",
    )
    assert nested[0]["text"] == "short desc\nextra fact"
    assert nested[1]["text"] == "long detailed desc"

    legacy = _parse_dual_fields(
        {"kind": "pdf", "what_it_is": "A PDF"},
        fallback_kind="pdf",
    )
    assert legacy[0]["text"] == legacy[1]["text"] == "A PDF"


def test_build_messages_asks_for_short_and_long() -> None:
    prompt = build_system_prompt(kind="image", short_words=100)
    assert "image attached to a chat conversation" in prompt
    assert "WhatsApp attachment" not in prompt
    assert "at most 100 words" not in prompt
    assert "screenshot, receipt, form, document photo, or chat capture" in prompt
    assert "copies the readable text" in prompt
    assert "cuteness rating" in prompt
    assert "full-text search" in prompt
    assert "chat's main language is English" in prompt
    assert "translation into English" in prompt
    chinese = build_system_prompt(kind="image", short_words=100, language="Chinese")
    assert "chat's main language is Chinese" in chinese
    assert "Write short in Chinese" in chinese
    assert "translation into Chinese" in chinese
    assert '"short"' in prompt and '"long"' in prompt
    assert '"title"' not in prompt
    assert "what_it_is" not in prompt
    assert "key_points" not in prompt
    assert "entities" not in prompt
    audio = build_system_prompt(kind="audio", short_words=100)
    assert "voice note or audio clip attached to a chat conversation" in audio
    assert "long is the transcript" in audio
    assert "Do not describe the voice" not in audio
    assert "voice, accent, noise, music, or recording quality" in audio
    video = build_system_prompt(kind="video", short_words=100)
    assert "video attached to a chat conversation" in video
    document = build_system_prompt(kind="document", short_words=100)
    assert "document attached to a chat conversation" in document
    assert "do not replace the text with a summary" in document.lower()
    pdf = build_system_prompt(kind="pdf", short_words=100)
    assert "PDF attached to a chat conversation" in pdf
    text = build_system_prompt(kind="text", short_words=100)
    assert "text file attached to a chat conversation" in text
    zip_prompt = build_system_prompt(kind="zip", short_words=100)
    assert "zip archive attached to a chat conversation" in zip_prompt
    assert "file list" in zip_prompt
    assert "Do not invent file contents" in zip_prompt
    assert parse_chat_languages({"languages": ["chinese", "English", "chinese"]}) == ["Chinese", "English"]
    assert parse_chat_languages({}) == [DIGEST_CHAT_LANGUAGE_DEFAULT]
    lang_messages = build_language_messages(["你好", "明天见"])
    assert "main language first" in lang_messages[0]["content"]
    assert "你好" in lang_messages[1]["content"]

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
            "short_fields": {"kind": "image", "text": "W"},
            "long_fields": {"kind": "image", "text": "Detailed W"},
            "short_rendered": "W",
            "long_rendered": "Detailed W",
            "tokens_in": 10,
            "tokens_out": 5,
            "cost_usd": 0.0,
            "latency_ms": 12.0,
            "created_at": 1.0,
        }
    )
    got = store.get(content_hash="abc", model="test/model")
    assert got is not None
    assert got["short"] == "W"
    assert got["long"] == "Detailed W"
    assert got["prompt_version"] == DIGEST_PROMPT_VERSION
    assert got["model"] == "test/model"
    by_id = store.get_by_message_id(42, model="test/model")
    assert by_id is not None
    assert by_id["short"] == "W"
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
            "short_fields": {"kind": "image", "text": "short"},
            "long_fields": {"kind": "image", "text": "long"},
            "short_rendered": "short",
            "long_rendered": "long",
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
    assert msgs[0]["media"]["digest"] == "short"
    assert "digest_detail" not in msgs[0]["media"]

    digester.attach_to_messages(msgs, include_long=True)
    assert msgs[0]["media"]["digest_detail"] == "long"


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
                "kind": "image",
                "short": "A 1x1 PNG",
                "long": "A single black pixel PNG used as a fixture",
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
    assert first["short"] == "A 1x1 PNG"
    assert first["long"] == "A single black pixel PNG used as a fixture"
    assert first["prompt_version"] == DIGEST_PROMPT_VERSION
    assert first["model"] == "meta/muse-ember-1.1:free"
    assert first["language"] == DIGEST_CHAT_LANGUAGE_DEFAULT
    assert first["languages"] == [DIGEST_CHAT_LANGUAGE_DEFAULT]
    assert client.chat.call_count == 1

    second = digester.digest(42)
    assert second["status"] == "cached"
    assert client.chat.call_count == 1

    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            {
                "kind": "image",
                "short": "A 1x1 PNG again",
                "long": "A single black pixel PNG used as a fixture",
            }
        ),
        model="meta/muse-ember-1.1:free",
        tokens_in=100,
        tokens_out=40,
        cost_usd=0.0,
        latency_ms=25.0,
    )
    forced = digester.digest(42, force=True)
    assert forced["status"] == "digested"
    assert client.chat.call_count == 2
    stored = digester.store.get_by_message_id(42, model="meta/muse-ember-1.1:free")
    assert stored is not None
    assert stored["short"] == "A 1x1 PNG again"
    assert stored["prompt_version"] == DIGEST_PROMPT_VERSION

    stale = dict(stored)
    stale["prompt_version"] = DIGEST_PROMPT_VERSION_LEGACY
    stale["short_fields"] = stored["short_fields"]
    stale["long_fields"] = stored["long_fields"]
    digester.store.put(stale)
    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            {
                "kind": "image",
                "short": "A 1x1 PNG v2",
                "long": "A single black pixel PNG used as a fixture",
            }
        ),
        model="meta/muse-ember-1.1:free",
        tokens_in=100,
        tokens_out=40,
        cost_usd=0.0,
        latency_ms=25.0,
    )
    refreshed = digester.digest(42)
    assert refreshed["status"] == "digested"
    assert refreshed["prompt_version"] == DIGEST_PROMPT_VERSION
    assert refreshed["short"] == "A 1x1 PNG v2"
    assert client.chat.call_count == 3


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
                "kind": "image",
                "short": "A note",
                "long": "A longer note",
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
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    first = digester.scan_once()
    assert first["status"] == "ok"
    assert first["digested"] == 1
    codes = [call.kwargs["message_type_codes"] for call in repo.list_local_media_message_ids.call_args_list]
    assert codes == [(code,) for code in DIGESTABLE_MESSAGE_TYPE_CODES]
    assert all(call.kwargs["limit"] == DIGEST_BACKFILL_PER_TYPE for call in repo.list_local_media_message_ids.call_args_list)
    second = digester.scan_once()
    assert second["status"] == "idle"
    assert client.chat.call_count == 1


def test_a_read_does_not_call_the_model(tmp_path: Path) -> None:
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.side_effect = AssertionError("a read must not call the model")
    digester = MediaDigester(
        MagicMock(),
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    messages = [
        {"message_id": 99, "message_type": "image", "media": {"downloaded": True}},
        {"message_id": 100, "message_type": "image", "media": {"downloaded": False}},
    ]
    result = digester.attach_to_result({"messages": messages}, include_long=True)
    assert "digest" not in messages[0]["media"]
    assert "digest_pending" not in result
    client.chat.assert_not_called()


def test_digest_failure_is_logged_and_duplicates_group(tmp_path: Path) -> None:
    repo = MagicMock()
    repo.get_media.return_value = MediaAttachment(
        message_id=9,
        chat_id=1,
        chat_name="Test",
        message_type="document",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Alice",
        caption=None,
        status="ok",
        mime_type="text/plain",
        filename="note.txt",
        size_bytes=4,
        data=b"note",
        text_content="hello",
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = ChatCompletionResult(
        text="this is not json",
        model="meta/muse-ember-1.1:free",
        tokens_in=1,
        tokens_out=1,
        cost_usd=0.0,
        latency_ms=1.0,
    )
    store = DigestStore(tmp_path / "d.sqlite")
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=store,
    )
    first = digester._digest_one(9)
    assert first["status"] == "failed"
    second = digester._digest_one(9)
    assert second["status"] == "failed"
    open_rows = store.list_errors(handled=False)
    assert len(open_rows) == 1
    assert open_rows[0]["summary"] == "Model reply was not valid JSON"
    assert open_rows[0]["occurrence_count"] == 2
    assert open_rows[0]["dupes"]
    assert store.set_handled(open_rows[0]["id"], True) is True
    assert store.list_errors(handled=False) == []
    handled = store.list_errors(handled=True)
    assert handled[0]["handled"] is True
    assert handled[0]["dupes"][0]["message_id"] == 9


def test_one_second_gif_is_sent_as_a_frame(tmp_path: Path, monkeypatch) -> None:
    from whatsapp_mcp import digest as digest_mod

    monkeypatch.setattr(digest_mod, "extract_video_frame", lambda path: b"\xff\xd8frame")
    repo = MagicMock()
    repo.get_media.return_value = MediaAttachment(
        message_id=11,
        chat_id=1,
        chat_name="Test",
        message_type="gif",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Alice",
        caption=None,
        status="ok",
        mime_type="video/mp4",
        filename="anim.mp4",
        local_path=str(tmp_path / "anim.mp4"),
        size_bytes=4,
        data=b"mp4!",
        duration_seconds=1,
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            {
                "kind": "image",
                "short": "A frame",
                "long": "A frame in detail",
            }
        ),
        model="meta/muse-ember-1.1:free",
        tokens_in=10,
        tokens_out=10,
        cost_usd=0.0,
        latency_ms=1.0,
    )
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    result = digester.digest(11)
    assert result["status"] == "digested"
    parts = client.chat.call_args.kwargs["messages"][1]["content"]
    image = next(part for part in parts if part.get("type") == "image_url")
    assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _dual(kind: str, title: str, short: str, long: str) -> str:
    del title
    return json.dumps({"kind": kind, "short": short, "long": long})


def test_list_zip_members_skips_unsafe_paths() -> None:
    data = _zip_bytes({"ok.txt": b"hello", "../escape.txt": b"nope", "__MACOSX/x": b"meta"})
    members = list_zip_members(data)
    assert [m["path"] for m in members] == ["ok.txt"]
    assert members[0]["data"] == b"hello"


def test_small_zip_digests_each_member_as_from_zip(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(_zip_bytes({"notes.txt": b"alpha bravo", "readme.md": b"charlie"}))
    repo = MagicMock()
    repo.get_media.return_value = MediaAttachment(
        message_id=21,
        chat_id=1,
        chat_name="Test",
        message_type="document",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Ada",
        caption=None,
        status="ok",
        mime_type="application/zip",
        filename="bundle.zip",
        local_path=str(archive),
        size_bytes=archive.stat().st_size,
        data=None,
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.side_effect = [
        ChatCompletionResult(
            text=_dual("document", "Notes", "Notes summary", "alpha bravo"),
            model="meta/muse-ember-1.1:free",
            tokens_in=4,
            tokens_out=4,
            cost_usd=0.0,
            latency_ms=1.0,
        ),
        ChatCompletionResult(
            text=_dual("document", "Readme", "Readme summary", "charlie"),
            model="meta/muse-ember-1.1:free",
            tokens_in=4,
            tokens_out=4,
            cost_usd=0.0,
            latency_ms=1.0,
        ),
    ]
    store = DigestStore(tmp_path / "d.sqlite")
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=store,
    )
    result = digester.digest(21)
    assert result["status"] == "digested"
    assert result["kind"] == "zip"
    assert client.chat.call_count == 2
    members = result["zip_members"]
    assert [m["path"] for m in members] == ["notes.txt", "readme.md"]
    assert all(m["from_zip"] for m in members)
    header = client.chat.call_args_list[0].kwargs["messages"][1]["content"]
    assert "from_zip: true" in header
    stored = store.get_by_message_id(21, model="meta/muse-ember-1.1:free")
    assert stored is not None
    assert len(stored["zip_members"]) == 2
    assert "alpha bravo" in stored["long"]


def test_large_zip_digests_the_file_list(tmp_path: Path) -> None:
    files = {f"file{i:02d}.txt": f"body {i}".encode() for i in range(21)}
    archive = tmp_path / "many.zip"
    archive.write_bytes(_zip_bytes(files))
    repo = MagicMock()
    repo.get_media.return_value = MediaAttachment(
        message_id=22,
        chat_id=1,
        chat_name="Test",
        message_type="document",
        timestamp="2026-01-01T00:00:00+00:00",
        sender_name="Ada",
        caption=None,
        status="ok",
        mime_type="application/zip",
        filename="many.zip",
        local_path=str(archive),
        size_bytes=archive.stat().st_size,
        data=None,
        is_thumbnail=False,
        full_media_downloaded=True,
    )
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = ChatCompletionResult(
        text=_dual("zip", "Many files", "A zip of 21 text files", "file00.txt through file20.txt"),
        model="meta/muse-ember-1.1:free",
        tokens_in=8,
        tokens_out=8,
        cost_usd=0.0,
        latency_ms=1.0,
    )
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    result = digester.digest(22)
    assert result["status"] == "digested"
    assert result["kind"] == "zip"
    assert client.chat.call_count == 1
    sent = client.chat.call_args.kwargs["messages"][1]["content"]
    assert "21 files in this zip" in sent
    assert "file00.txt" in sent
    assert result["zip_members"] == []


def _png_attachment(message_id: int, chat_id: int, png: bytes) -> MediaAttachment:
    return MediaAttachment(
        message_id=message_id,
        chat_id=chat_id,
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


def test_chat_languages_default_english_when_chat_has_no_text(tmp_path: Path) -> None:
    repo = MagicMock()
    repo.recent_chat_texts.return_value = []
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.side_effect = AssertionError("language detection must not run without chat text")
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=DigestStore(tmp_path / "d.sqlite"),
    )
    assert digester.chat_languages(1, model_id="meta/muse-ember-1.1:free") == ["English"]
    client.chat.assert_not_called()


def test_digest_uses_main_chat_language_and_translates_long(tmp_path: Path) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    repo = MagicMock()
    repo.get_media.return_value = _png_attachment(42, 7, png)
    repo.recent_chat_texts.return_value = ["你好", "明天见"]
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.side_effect = [
        ChatCompletionResult(
            text=json.dumps({"languages": ["Chinese", "English"]}),
            model="meta/muse-ember-1.1:free",
            tokens_in=8,
            tokens_out=4,
            cost_usd=0.0,
            latency_ms=1.0,
        ),
        ChatCompletionResult(
            text=json.dumps(
                {
                    "kind": "image",
                    "short": "一张收据",
                    "long": "Cafe receipt. Total $12\n\nTranslation: 咖啡馆收据。合计 12 美元",
                }
            ),
            model="meta/muse-ember-1.1:free",
            tokens_in=100,
            tokens_out=40,
            cost_usd=0.0,
            latency_ms=25.0,
        ),
    ]
    store = DigestStore(tmp_path / "d.sqlite")
    digester = MediaDigester(
        repo,
        client=client,
        config=DigestConfig(model="meta/muse-ember-1.1:free", db_path=tmp_path / "d.sqlite"),
        store=store,
    )
    first = digester.digest(42)
    assert first["status"] == "digested"
    assert first["language"] == "Chinese"
    assert first["languages"] == ["Chinese", "English"]
    assert first["short"] == "一张收据"
    assert "Translation:" in first["long"]
    assert client.chat.call_count == 2
    digest_prompt = client.chat.call_args_list[1].kwargs["messages"][0]["content"]
    assert "chat's main language is Chinese" in digest_prompt
    assert "translation into Chinese" in digest_prompt
    stored = store.get(content_hash=first["content_hash"], model="meta/muse-ember-1.1:free", language="Chinese")
    assert stored is not None
    assert stored["short"] == "一张收据"
    assert store.get(content_hash=first["content_hash"], model="meta/muse-ember-1.1:free", language="English") is None

    second = digester.digest(42)
    assert second["status"] == "cached"
    assert second["language"] == "Chinese"
    assert client.chat.call_count == 2
