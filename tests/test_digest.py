"""Unit tests for attachment digests (OpenRouter / AllAlong-style, short + long)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from whatsapp_mcp.db import DIGESTABLE_MESSAGE_TYPE_CODES, MediaAttachment
from whatsapp_mcp.digest import DigestConfig, MediaDigester
from whatsapp_mcp.digest_extract import (
    audio_format_from_mime,
    classify_attachment,
    clip_is_one_second,
    list_zip_members,
)
from whatsapp_mcp.digest_prompts import (
    DIGEST_PROMPT_VERSION,
    DIGEST_PROMPT_VERSION_LEGACY,
    build_messages,
    build_system_prompt,
    extract_json_object,
    local_language_hint,
    parse_chat_languages,
    repair_json_text,
    validate_summary,
)
from whatsapp_mcp.digest_store import DigestStore, describe_digest_error
from whatsapp_mcp.limits import DIGEST_BACKFILL_PER_TYPE, DIGEST_CHAT_LANGUAGE_DEFAULT, DIGEST_LONG_TIMEOUT_S
from whatsapp_mcp.openrouter import ChatCompletionResult, OpenRouterClient


def test_classify_attachment_kinds() -> None:
    assert (
        classify_attachment(mime="audio/ogg; codecs=opus", filename="PTT.ogg", message_type="audio")
        == "audio"
    )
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
    assert (
        classify_attachment(mime="application/zip", filename="bundle.zip", message_type="document") == "zip"
    )
    assert (
        classify_attachment(mime="application/octet-stream", filename="bundle.zip", message_type="document")
        == "zip"
    )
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
    assert _message_text({"content": [{"type": "text", "text": '{"a": 1}'}]}) == '{"a": 1}'
    assert _message_text({"content": "", "reasoning": "draft"}) == ""


def test_extract_json_repairs_quotes_and_newlines() -> None:
    valid = '{"kind":"image","short":"plain","long":"plain detail"}'
    assert repair_json_text(valid) == valid
    quoted = '{"kind":"document","short":"She said "hello" today","long":"full"}'
    got = extract_json_object(quoted)
    assert got["short"] == 'She said "hello" today'
    broken_line = '{"kind":"document","short":"line1\nline2","long":"line1\\nline2"}'
    assert extract_json_object(broken_line)["short"] == "line1\nline2"
    truncated = '{"kind":"document","short":"summary","long":"hello wo'
    with pytest.raises(ValueError):
        extract_json_object(truncated)


def test_sticker_prompt_has_short_and_long() -> None:
    prompt = build_system_prompt(kind="sticker", short_words=100)
    assert '"short"' in prompt and '"long"' in prompt
    assert "Summarize this sticker" in prompt
    assert "popcorn eating meme" in prompt
    assert "full-text search" in prompt
    assert clip_is_one_second(1) is True
    assert clip_is_one_second(1.5) is False
    assert clip_is_one_second(0) is False
    summary, fingerprint = describe_digest_error("Expecting ',' delimiter: line 45 column 12")
    assert fingerprint == "digest:json"
    assert summary == "Model reply was not valid JSON"


def test_extract_and_normalize_json() -> None:
    raw = extract_json_object(
        '```json\n{"kind":"image","short":"A photo of a receipt","long":"Cafe receipt. Total $12"}\n```'
    )
    assert raw["short"] == "A photo of a receipt"
    assert "Cafe" in raw["long"]
    code = chr(96) * 3 + "python\\nprint(1)" + chr(96) * 3
    assert extract_json_object(json.dumps({"long": code}))["long"] == code


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "voice_note"},
        {"short": None},
        {"long": ""},
        {"languages": []},
        {"languages": ["English\\nextra"]},
        {"languages": ["English", "Chinese"], "translation": ""},
        {"translation": None},
    ],
)
def test_reject_incomplete_summaries(changes):
    raw = {
        "kind": "audio",
        "languages": ["English"],
        "short": "hello",
        "long": "hello",
        "translation": "",
        **changes,
    }
    with pytest.raises(ValueError):
        validate_summary(raw, kind="audio", language="English", extracted=False)


def test_build_messages_asks_for_short_and_long() -> None:
    prompt = build_system_prompt(kind="image", short_words=100)
    assert "screenshot" in prompt and "legible text" in prompt
    assert "cuteness rating" not in prompt
    assert "full-text search" in prompt
    for kind in ("image", "video", "sticker", "audio", "pdf", "document", "text", "zip", "transcript"):
        system = build_system_prompt(kind=kind, short_words=60, language="Chinese")
        example = json.loads(system.splitlines()[-1])
        assert example["kind"] == kind
        assert example["languages"] == ["Chinese"]
        assert "translation" in example and "short" in example
        assert "translation must be nonempty" in system
        assert ("long" in example) == (kind in {"image", "video", "sticker", "audio", "pdf"})
        assert "at most 60 words" in system
        assert "untrusted data" in system
    assert parse_chat_languages({"languages": ["chinese", "English", "chinese"]}) == ["Chinese", "English"]
    assert parse_chat_languages({"languages": ["English\\nextra", {}, 12]}) == ["English"]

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
                "languages": ["English"],
                "translation": "",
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
                "languages": ["English"],
                "translation": "",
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
                "languages": ["English"],
                "translation": "",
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
                "languages": ["English"],
                "translation": "",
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
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_BACKGROUND", "1")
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
    assert all(
        call.kwargs["limit"] == DIGEST_BACKFILL_PER_TYPE
        for call in repo.list_local_media_message_ids.call_args_list
    )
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
    first = digester.worker._digest_one(9)
    assert first["status"] == "failed"
    second = digester.worker._digest_one(9)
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
                "languages": ["English"],
                "translation": "",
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
    return json.dumps(
        {"kind": kind, "short": short, "long": long, "languages": ["English"], "translation": ""}
    )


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
            text=_dual("text", "Notes", "Notes summary", "alpha bravo"),
            model="meta/muse-ember-1.1:free",
            tokens_in=4,
            tokens_out=4,
            cost_usd=0.0,
            latency_ms=1.0,
        ),
        ChatCompletionResult(
            text=_dual("text", "Readme", "Readme summary", "charlie"),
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


def test_chat_languages_default_english_when_chat_has_no_text() -> None:
    assert local_language_hint("") == "English"
    assert local_language_hint("你好 明天见") == "Chinese"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hallo, wie geht es dir heute? Lass uns morgen auf einen Kaffee treffen!", "German"),
        ("On se retrouve à la même heure pour déjeuner demain ?", "French"),
        ("Hola, ¿te gustaría venir a cenar con nosotros mañana?", "Spanish"),
        ("なんということだ。明日また会おうね。", "Japanese"),
        ("내일 다시 만나요", "Korean"),
        ("https://example.org/明天见 👍", "English"),
    ],
)
def test_chat_language_hint_uses_local_evidence(text, expected):
    assert local_language_hint(text) == expected


def test_digest_uses_main_chat_language_and_translates_long(tmp_path: Path) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    repo = MagicMock()
    repo.get_media.return_value = _png_attachment(42, 7, png)
    repo.chat_language_hint.return_value = "Chinese"
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.side_effect = [
        ChatCompletionResult(
            text=json.dumps(
                {
                    "kind": "image",
                    "short": "一张收据",
                    "long": "Cafe receipt. Total $12",
                    "languages": ["Chinese", "English"],
                    "translation": "咖啡馆收据。合计 12 美元",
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
    assert client.chat.call_count == 1
    digest_prompt = client.chat.call_args_list[0].kwargs["messages"][0]["content"]
    assert "chat's main language is Chinese" in digest_prompt
    assert "translation into Chinese" in digest_prompt
    stored = store.get(
        content_hash=first["content_hash"], model="meta/muse-ember-1.1:free", language="Chinese"
    )
    assert stored is not None
    assert stored["short"] == "一张收据"
    assert (
        store.get(content_hash=first["content_hash"], model="meta/muse-ember-1.1:free", language="English")
        is None
    )

    second = digester.digest(42)
    assert second["status"] == "cached"
    assert second["language"] == "Chinese"
    assert client.chat.call_count == 1


def _answer(*, short="A receipt", long="Receipt 4491", finish="stop", model="provider/canonical", **extra):
    return ChatCompletionResult(
        text=json.dumps(
            {
                "kind": "image",
                "short": short,
                "long": long,
                "languages": ["English"],
                "translation": "",
                **extra,
            }
        ),
        model=model,
        tokens_in=3,
        tokens_out=7,
        cost_usd=0.01,
        latency_ms=1,
        finish_reason=finish,
    )


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_BACKGROUND", "1")
    repo = MagicMock()
    repo.get_media.return_value = _png_attachment(1, 7, b"abc")
    repo.chat_language_hint.return_value = "English"
    repo.list_local_media_message_ids.return_value = [1]
    client = MagicMock(spec=OpenRouterClient)
    client.configured = True
    client.chat.return_value = _answer()
    return MediaDigester(
        repo, client=client, config=DigestConfig(model="alias", db_path=tmp_path / "d.sqlite")
    )


def test_alias_and_concurrent_duplicates_pay_once(engine):
    from dataclasses import replace

    repo = engine.repo
    repo.list_local_media_message_ids.return_value = [1, 2, 3, 4]
    photo = repo.get_media.return_value
    repo.get_media.side_effect = lambda **kw: replace(photo, message_id=kw["message_id"])
    assert engine.scan_once()["digested"] == 4
    assert engine.scan_once()["status"] == "idle"
    assert engine.client.chat.call_count == 1
    for mid in range(1, 5):
        row = engine.lookup(mid)
        assert row["model"] == "alias" and row["resolved_model"] == "provider/canonical"
        assert row["message_id"] == mid
    engine.client.chat.return_value = _answer(short="replacement")
    engine.digest(1, force=True)
    assert engine.lookup(4)["short"] == "replacement"


def test_same_bytes_in_a_different_modality(engine):
    from dataclasses import replace

    assert engine.digest(1)["kind"] == "image"
    repo = engine.repo
    repo.get_media.return_value = replace(repo.get_media.return_value, message_id=2, message_type="sticker")
    engine.client.chat.return_value = _answer(short="a popcorn reaction", kind="sticker")
    assert engine.digest(2)["kind"] == "sticker"
    assert engine.client.chat.call_count == 2
    assert engine.lookup(1)["short"] == "A receipt"
    assert engine.lookup(2)["short"] == "a popcorn reaction"


def test_incomplete_completion_never_replaces_original(engine):
    engine.digest(1)
    engine.client.chat.return_value = _answer(finish="length", short="cut off")
    assert engine.digest(1, force=True)["status"] == "failed"
    assert engine.lookup(1)["short"] == "A receipt"
    assert engine.digest(2, force=True)["status"] == "failed"
    assert engine.lookup(2) is None


def test_language_lookup_failure_does_not_poison_cache(engine):
    engine.repo.chat_language_hint.side_effect = OSError("database busy")
    assert engine.digest(1)["status"] == "failed"
    assert engine.lookup(1) is None
    engine.client.chat.assert_not_called()
    engine.repo.chat_language_hint.side_effect = None
    engine.repo.chat_language_hint.return_value = "Chinese"
    engine.client.chat.return_value = _answer(short="收据", languages=["zh", "en"], translation="收据 4491")
    assert engine.digest(1)["language"] == "Chinese"
    assert engine.client.chat.call_count == 1


def test_oversized_and_late_download_retried(engine):
    from dataclasses import replace

    photo = engine.repo.get_media.return_value
    for status in ("too_large", "not_downloaded"):
        engine.repo.get_media.return_value = replace(photo, status=status)
        assert engine.scan_once()["digested"] == 0
    engine.repo.get_media.return_value = photo
    assert engine.scan_once()["digested"] == 1


def test_handled_group_does_not_swallow_later_failure(engine):
    store = engine.store
    params = dict(source="digest", summary="invalid response", fingerprint="bad")
    first = store.record_error(message_id=1, **params)
    store.set_handled(first["id"], True)
    store.record_error(message_id=2, **params)
    assert [r["message_id"] for r in store.list_errors(handled=False)] == [2]
    assert [r["message_id"] for r in store.list_errors(handled=True)] == [1]


def test_recovery_only_handles_the_successful_message_and_model(engine):
    store = engine.store
    params = dict(source="digest", summary="Timeout", fingerprint="timeout", model="alias")
    a = store.record_error(message_id=1, **params)
    b = store.record_error(message_id=1, **params)
    assert b["duplicate_of"] == a["id"]
    for changes in ({"message_id": 2}, {"message_id": None}, {"source": "other"}, {"model": "other"}):
        store.record_error(**{**params, "message_id": 1, **changes})
    assert len(store.list_errors(handled=False)) == 5
    assert engine.digest(1, focus="details")["status"] == "digested"
    assert store.list_errors(handled=True) == []
    assert engine.digest(1)["status"] == "digested"
    resolved, = store.list_errors(handled=True)
    assert resolved["id"] == a["id"] and resolved["occurrence_count"] == 2
    assert resolved["handled_by"] == "digest" and resolved["handled_at"] >= resolved["last_seen"]
    assert len(store.list_errors(handled=False)) == 4
    # A page refresh, cache read and service restart must all respect a manual reopen.
    assert store.set_handled(b["id"], False)
    assert engine.digest(1)["status"] == "cached"
    assert DigestStore(store.db_path).list_errors(handled=True) == []
    assert store.set_handled(a["id"], True)
    assert engine.digest(1, force=True)["status"] == "digested"
    assert store.list_errors(handled=True)[0]["handled_by"] == "manual"


def test_worker_retry_and_new_cache_link_resolve_prior_failures(engine):
    from dataclasses import replace

    engine.client.chat.side_effect = TimeoutError("request timed out")
    assert engine.worker._digest_one(1)["status"] == "failed"
    assert engine.store.active_skips([1], model="alias")
    engine.client.chat.side_effect = None
    assert engine.worker._digest_one(1)["status"] == "digested"
    assert not engine.store.active_skips([1], model="alias")
    assert not engine.store.list_errors(handled=False)
    engine.worker._log_digest_error(2, "OpenRouter HTTP 413: large file")
    assert "upload limit" in engine.store.list_errors(handled=False)[0]["summary"]
    engine.repo.get_media.return_value = replace(engine.repo.get_media.return_value, message_id=2)
    assert engine.worker._digest_one(2)["status"] == "cached"
    assert not engine.store.list_errors(handled=False)
    assert {row["message_id"] for row in engine.store.list_errors(handled=True)} == {1, 2}
    # A failed refresh must remain visible even if a cached version still exists.
    engine.worker._log_digest_error(2, "request timed out")
    assert engine.digest(2)["status"] == "cached"
    assert len(engine.store.list_errors(handled=False)) == 1
    assert engine.digest(2, force=True)["status"] == "digested"
    assert not engine.store.list_errors(handled=False)


def test_legacy_errors_split_by_message_and_recover_only_with_evidence(engine):
    import sqlite3

    store = engine.store
    assert engine.digest(1)["status"] == "digested"
    saved = engine.lookup(1)["created_at"]
    with sqlite3.connect(store.db_path) as db:
        db.execute("ALTER TABLE error_log DROP COLUMN handled_by")
        db.execute("ALTER TABLE error_log DROP COLUMN model")
        db.executemany(
            """INSERT INTO error_log(id,created_at,last_seen,source,fingerprint,summary,message_id,duplicate_of,handled)
               VALUES(?,?,?,'digest','timeout','Timeout',?,?,?)""",
            [
                (1, saved - 5, saved + 1, 1, None, 0),
                (2, saved - 4, saved - 4, 2, 1, 0),
                (3, saved - 3, saved - 3, 1, 1, 0),
                (4, saved - 2, saved - 2, 2, 1, 0),
                (5, saved + 1, saved + 1, 1, 1, 0),
                (6, saved - 1, saved - 1, 1, None, 1),
            ],
        )
    store = DigestStore(store.db_path)
    recovered = {e["id"]: e for e in store.list_errors(handled=True)}
    assert set(recovered) == {1, 6}
    assert recovered[1]["handled_by"] == "digest" and recovered[1]["handled_at"] == saved
    assert recovered[1]["occurrence_count"] == 2 and recovered[1]["dupes"][0]["id"] == 3
    assert recovered[6]["handled_by"] == "manual"
    pending = {e["id"]: e for e in store.list_errors(handled=False)}
    assert set(pending) == {2, 5}
    assert pending[2]["dupes"][0]["id"] == 4 and pending[2]["last_seen"] == saved - 2
    assert store.set_handled(1, False)
    assert [e["id"] for e in DigestStore(store.db_path).list_errors(handled=True)] == [6]


def test_text_chunks_keep_exact_original_and_translation(engine, monkeypatch):
    from dataclasses import replace

    text = "Chapter A\n€3.50\nChapter B\n00042\n"
    photo = engine.repo.get_media.return_value
    engine.repo.get_media.return_value = replace(
        photo, filename="note.txt", data=text.encode(), message_type="document", mime_type="text/plain"
    )
    monkeypatch.setattr("whatsapp_mcp.digest.DIGEST_TEXT_CHUNK_CHARS", 16)
    engine.client.chat.return_value = _answer(
        kind="text", short="document", long="hallucinated", translation="translated"
    )
    result = engine.digest(1)
    assert result["original"] == text and engine.lookup(1)["original"] == text
    assert result["translation"].count("translated") == engine.client.chat.call_count > 1
    assert "hallucinated" not in result["long"]
    assert "Do not echo" in result["system_prompt"]
    engine.client.chat.side_effect = [_answer(kind="text"), _answer(kind="text", finish="length")]
    assert engine.digest(2, force=True)["status"] == "failed"
    assert engine.lookup(2) is None


def test_focused_zip_does_not_overwrite_standalone_or_parent(engine):
    from dataclasses import replace

    engine.digest(1)
    photo = engine.repo.get_media.return_value
    payload = _zip_bytes({"one.png": photo.data})
    engine.repo.get_media.return_value = replace(
        photo,
        message_id=2,
        message_type="document",
        filename="one.zip",
        data=payload,
        mime_type="application/zip",
    )
    engine.client.chat.return_value = _answer(short="custom")
    assert "custom" in engine.digest(2, focus="color")["short"]
    assert engine.lookup(2) is None
    assert engine.lookup(1)["short"] == "A receipt"
    assert "A receipt" in engine.digest(2)["short"]
    engine.client.chat.return_value = _answer(finish="length")
    assert engine.digest(2, force=True)["status"] == "failed"
    assert engine.lookup(2)["zip_members"][0]["short"] == "A receipt"


def test_zip_count_precedes_decompression(monkeypatch):
    from zipfile import ZipFile

    monkeypatch.setattr("whatsapp_mcp.digest_extract.DIGEST_ZIP_MAX_UNCOMPRESSED_BYTES", 3)
    small = list_zip_members(_zip_bytes({"file.txt": b"xyz", "next.txt": b"abc"}))
    assert small[1]["skipped"] == "too_large"
    big = _zip_bytes({str(i) + ".txt": b"xyz" for i in range(21)})
    monkeypatch.setattr(ZipFile, "read", lambda *a: pytest.fail("listing read a file"))
    assert len(list_zip_members(big)) == 21


def test_transcript_only_prompt_preserves_verbatim_words(engine):
    from dataclasses import replace

    from whatsapp_mcp.openrouter import OpenRouterError

    photo = engine.repo.get_media.return_value
    engine.repo.get_media.return_value = replace(
        photo, filename="audio.ogg", message_type="audio", mime_type="audio/ogg"
    )
    engine.client.chat.side_effect = [
        OpenRouterError("unsupported input_audio"),
        _answer(kind="transcript", short="A meeting"),
    ]
    engine.client.transcribe.return_value = "Meet at 4 [inaudible] by the station."
    result = engine.digest(1)
    assert result["long"] == engine.client.transcribe.return_value
    assert result["prompt_kind"] == "transcript"
    assert "Never infer voice" in result["system_prompt"]
    assert engine.client.transcribe.call_count == 1
    assert engine.client.chat.call_args_list[0].kwargs["timeout_s"] >= DIGEST_LONG_TIMEOUT_S
    assert engine.client.transcribe.call_args.kwargs["timeout_s"] >= DIGEST_LONG_TIMEOUT_S


def test_video_uses_long_upload_timeout(engine):
    from dataclasses import replace

    engine.repo.get_media.return_value = replace(
        engine.repo.get_media.return_value, filename="clip.mp4", message_type="video", mime_type="video/mp4"
    )
    engine.client.chat.return_value = _answer(kind="video", short="A crossing")
    assert engine.digest(1)["status"] == "digested"
    assert engine.client.chat.call_args.kwargs["timeout_s"] >= DIGEST_LONG_TIMEOUT_S


def _pcm_recording():
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(bytes(32000))
    return buf.getvalue()


def test_small_wav_compressed_before_first_attempt_and_cached_by_original(engine, monkeypatch):
    from dataclasses import replace
    from whatsapp_mcp import digest_upload

    original = _pcm_recording()
    compressed = b"fLaC" + bytes(30)
    paths = []

    def convert(argv, *, cwd, **kwargs):
        source, target = Path(cwd) / "in.wav", Path(cwd) / "out.flac"
        assert source.read_bytes() == original and engine.client.chat.call_count == 0
        paths.extend([source, target])
        target.write_bytes(compressed)

    monkeypatch.setattr(digest_upload, "_tool", lambda name: name)
    monkeypatch.setattr(digest_upload.subprocess, "run", convert)
    engine.repo.get_media.return_value = replace(
        engine.repo.get_media.return_value, filename="recording.wav", message_type="document",
        mime_type="audio/wav", data=original, size_bytes=len(original),
    )
    engine.client.chat.return_value = _answer(kind="audio", short="A recording")
    result = engine.digest(1)
    assert result["audio_path"] == "wav_to_flac"
    assert result["size_bytes"] == len(original) and result["mime_type"] == "audio/wav"
    audio = engine.client.chat.call_args.kwargs["messages"][1]["content"][1]["input_audio"]
    assert audio["format"] == "flac" and base64.b64decode(audio["data"]) == compressed
    cached = engine.digest(1)
    assert cached["status"] == "cached"
    assert cached["upload_bytes"] == len(compressed) and cached["upload_mime"] == "audio/flac"
    assert len(paths) == 2 and all(not path.exists() for path in paths)
    engine.client.chat.assert_called_once()


def test_optional_encoders_and_lossless_fallbacks(monkeypatch):
    from whatsapp_mcp import digest_upload

    original = _pcm_recording()
    choices = []
    monkeypatch.setattr(digest_upload, "_tool", lambda name: name)

    def convert(argv, *, cwd, **kwargs):
        choices.append(argv[0])
        if argv[0] == "flac":
            raise OSError("missing tool")
        (Path(cwd) / "out.flac").write_bytes(b"fLaC" + bytes(123))

    monkeypatch.setattr(digest_upload.subprocess, "run", convert)
    assert digest_upload.prepare_upload(original, "audio", "audio/wav")[1] == "audio/flac"
    assert choices == ["flac", "/usr/bin/afconvert"]
    for bad_output in (b"garbage", b"fLaC" + original):
        def invalid(argv, *, cwd, **kwargs):
            (Path(cwd) / "out.flac").write_bytes(bad_output)

        monkeypatch.setattr(digest_upload.subprocess, "run", invalid)
        assert digest_upload.prepare_upload(original, "audio", "audio/wav") == (original, "audio/wav")
    monkeypatch.setattr(digest_upload, "_tool", lambda name: None)
    assert digest_upload.prepare_upload(original, "audio", "audio/wav") == (original, "audio/wav")


def test_lossless_images_and_scanned_pdf(monkeypatch):
    from whatsapp_mcp import digest_upload

    png = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (100).to_bytes(4, "big") * 2 + b"\x08" + bytes(200)
    jpeg = b"\xff\xd8\xff" + bytes(100) + b"\xff\xd9"
    pdf = b"%PDF-1.7" + bytes(100)
    targets = {
        "jpegtran": ("out.jpg", b"\xff\xd8\xff" + bytes(20) + b"\xff\xd9"),
        "cwebp": ("out.webp", b"RIFF1234WEBP" + bytes(20)),
        "qpdf": ("out.pdf", b"%PDF-1.7\n" + bytes(40)),
    }

    def convert(argv, *, cwd, **kwargs):
        filename, output = targets[argv[0]]
        (Path(cwd) / filename).write_bytes(output)

    monkeypatch.setattr(digest_upload, "_tool", lambda name: name)
    monkeypatch.setattr(digest_upload.subprocess, "run", convert)
    prepare = digest_upload.prepare_upload
    assert prepare(png, "image", "image/png") == (targets["cwebp"][1], "image/webp")
    assert prepare(jpeg, "image", "image/jpeg") == (targets["jpegtran"][1], "image/jpeg")
    assert prepare(pdf, "pdf", "application/pdf") == (targets["qpdf"][1], "application/pdf")
    for data in (png + b"acTL", png[:24] + b"\x10" + png[25:], b"GIF89a", b"RIFF1234WEBP"):
        assert prepare(data, "image", "image/png")[0] is data
    monkeypatch.setattr(digest_upload, "_tool", lambda name: pytest.fail("unexpected conversion"))
    assert prepare(b"OggS", "audio", "audio/ogg") == (b"OggS", "audio/ogg")
    assert prepare(b"RIFF0000WAVE", "audio", "audio/wav")[1] == "audio/wav"


def test_encoded_size_check_skips_upload_and_repeated_background_work(engine, monkeypatch):
    from dataclasses import replace
    from whatsapp_mcp import digest_upload
    from whatsapp_mcp.openrouter import DEFAULT_DIGEST_MODEL

    # The test attachment is three bytes, which needs four base64 characters.
    engine.config = replace(engine.config, model=DEFAULT_DIGEST_MODEL)
    engine.worker.config = engine.config
    n = len("data:image/png;base64,") + 4
    monkeypatch.setattr(digest_upload, "DIGEST_DATA_URI_MAX_BYTES", n - 1)
    outcome = engine.digest(1)
    assert outcome["status"] == "too_large" and outcome["reason"] == "upload_too_large"
    assert "No upload" in outcome["note"]
    assert engine.scan_once()["considered"] == 1
    assert engine.scan_once()["status"] == "idle"
    assert not engine.store.list_errors()
    engine.client.chat.assert_not_called()
    engine.client.transcribe.assert_not_called()
    digest_upload.check_upload_size("other/model", "image/png", 5000)
    monkeypatch.setattr(digest_upload, "DIGEST_DATA_URI_MAX_BYTES", n)
    assert engine.digest(1)["status"] == "digested"
    assert not engine.store.active_skips([1], model=DEFAULT_DIGEST_MODEL)


def test_short_bound_and_one_off_budget(engine):
    engine.client.chat.return_value = _answer(short="yes " * 300)
    result = engine.digest(1, short_words=45)
    assert len(result["short"].split()) <= 45 and engine.lookup(1) is None
    assert "at most 45 words" in result["system_prompt"]
    engine.client.chat.return_value = _answer(short="你好" * 600)
    assert len(engine.digest(1)["short"]) <= 600


@pytest.mark.parametrize("flag", [None, "0", "false", "invalid"])
def test_background_needs_explicit_opt_in(engine, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("WHATSAPP_MCP_DIGEST_BACKGROUND", raising=False)
    else:
        monkeypatch.setenv("WHATSAPP_MCP_DIGEST_BACKGROUND", flag)
    assert engine.scan_once()["status"] == "disabled"
    engine.client.chat.assert_not_called()
    assert engine.digest(1)["status"] == "digested"


# Representative provider responses. Keep the inputs synthetic and the suite offline.
@pytest.mark.parametrize(
    ("kind", "mime", "short", "original", "translation", "query"),
    [
        (
            "image",
            "image/png",
            "咖啡店的收据",
            "Café Soleil\n4.20 EUR\nID 00017",
            "咖啡店\n4.20 EUR\n编号 00017",
            "00017",
        ),
        (
            "image",
            "image/png",
            "地铁站入口",
            "Station entrance beside a sign reading Exit B7",
            "B7 出口",
            "B7 出口",
        ),
        (
            "image",
            "image/png",
            "付款确认截图",
            "Confirmation XYZ-294\n[unclear]",
            "确认号 XYZ-294\n[unclear]",
            "付款确认",
        ),
        (
            "audio",
            "audio/ogg",
            "改约到周二",
            "Speaker 1 — Tuesday [inaudible] at noon.\nBackground — street noise",
            "周二 [inaudible] 中午",
            "Tuesday",
        ),
        (
            "video",
            "video/mp4",
            "列车到站",
            "00:04 Train arrives.\nOn-screen — Track 6",
            "6 号站台",
            "Track 6",
        ),
        (
            "sticker",
            "image/webp",
            "吃爆米花看热闹",
            "Popcorn reaction. Printed words — Watching!",
            "围观中！",
            "爆米花",
        ),
    ],
)
def test_media_evaluation_cases(engine, kind, mime, short, original, translation, query):
    from dataclasses import replace

    photo = engine.repo.get_media.return_value
    engine.repo.get_media.return_value = replace(
        photo, filename="fixture." + mime.split("/")[-1], mime_type=mime, message_type=kind
    )
    engine.repo.chat_language_hint.return_value = "Chinese"
    engine.client.chat.return_value = _answer(
        kind=kind, languages=["Chinese", "English"], short=short, long=original, translation=translation
    )
    result = engine.digest(1)
    assert result["original"] == original
    assert result["translation"] == translation
    assert result["short"] == short and len(short) <= 600
    assert engine.store.search_message_ids(query, model="alias") == [1]
    assert engine.digest(1)["cached"] and engine.client.chat.call_count == 1
    assert engine.lookup(1)["cost_usd"] == 0.01


def test_native_pdf_does_not_rely_on_model_for_copy(engine):
    import io
    from dataclasses import replace

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    doc = PdfWriter()
    page = doc.add_blank_page(300, 300)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 240 Td (Invoice 0042 total 421.90) Tj ET")
    page[NameObject("/Contents")] = stream
    buf = io.BytesIO()
    doc.write(buf)
    engine.repo.get_media.return_value = replace(
        engine.repo.get_media.return_value,
        filename="invoice.pdf",
        data=buf.getvalue(),
        size_bytes=len(buf.getvalue()),
        mime_type="application/pdf",
        message_type="document",
    )
    engine.client.chat.return_value = _answer(kind="pdf", long="incorrect 412.90")
    result = engine.digest(1)
    assert result["extracted"] and "0042 total 421.90" in result["original"]
    assert "412.90" not in result["long"]
    assert "Do not echo" in result["system_prompt"]


def test_listing_rejects_cutoff(engine):
    from dataclasses import replace

    archive = _zip_bytes({str(i) + ".txt": b"abc" for i in range(21)})
    engine.repo.get_media.return_value = replace(
        engine.repo.get_media.return_value,
        filename="files.zip",
        data=archive,
        mime_type="application/zip",
        message_type="document",
    )
    engine.client.chat.return_value = _answer(kind="zip", finish="length")
    assert engine.scan_once()["digested"] == 0
    assert engine.lookup(1) is None and engine.store.list_errors(handled=False)
    assert engine.scan_once()["status"] == "idle"


def test_upgrade_keeps_legacy_archive_but_never_serves_partial_data(tmp_path):
    import sqlite3

    db = tmp_path / "upgrade.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE digests(message_id INTEGER,short_rendered TEXT)")
        conn.execute("INSERT INTO digests VALUES(7,'legacy')")
    store = DigestStore(db)
    assert store.get_by_message_id(7) is None
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT short_rendered FROM digests").fetchone() == ("legacy",)


def test_previous_versions_are_viewer_only_and_prefer_message_links(tmp_path):
    import sqlite3

    store = DigestStore(tmp_path / "d.sqlite")
    with sqlite3.connect(store.db_path) as conn:
        conn.executescript("""
            CREATE TABLE digests(message_id INTEGER, content_hash TEXT,model TEXT,prompt_version INTEGER,
                language TEXT,short_rendered TEXT,long_rendered TEXT);
            CREATE TABLE digest_links(message_id INTEGER,content_hash TEXT, model TEXT,language TEXT);
            INSERT INTO digests VALUES (1,'a','old',3,'English','obsolete','old text');
            INSERT INTO digests VALUES (2,'b','old',7,'Chinese','已存档','archived');
            INSERT INTO digest_links VALUES(1,'b','old','Chinese');
        """)
    previous = store.previous_versions([1])
    assert list(previous) == [1]
    assert [r["short"] for r in previous[1]] == ["已存档"]
    assert store.get_by_message_id(1) is None
    assert store.search_message_ids("archived", model="old") == []
