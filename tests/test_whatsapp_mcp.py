"""Tests for whatsapp_mcp repository, MCP tools/resources, and Streamable HTTP auth."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import AudioContent, EmbeddedResource, ImageContent, TextContent
from starlette.testclient import TestClient

from whatsapp_mcp.audit import AgentIdentity, AuditLogger
from whatsapp_mcp.audit_ui import build_standalone_viewer_app
from whatsapp_mcp.db import (
    APPLE_EPOCH_OFFSET,
    WhatsAppRepository,
    apple_ts_to_iso,
    classify_protocol_blob,
    iso_to_apple_ts,
    looks_like_blob,
    sanitize_whatsapp_text,
)
from whatsapp_mcp.instructions import load_agent_instructions
from whatsapp_mcp.media_urls import MediaURLSigner
from whatsapp_mcp.oauth import LocalOAuthProvider
from whatsapp_mcp.server import build_http_app, create_server


@pytest.fixture(autouse=True)
def _isolate_audit_log_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure unit tests never write to the user's real ~/.config/whatsapp-mcp/audit_log.sqlite."""
    monkeypatch.setenv("WHATSAPP_MCP_AUDIT_LOG_DB", str(tmp_path / "test_audit_log.sqlite"))
    monkeypatch.setenv("WHATSAPP_MCP_SEARCH_INDEX_DB", str(tmp_path / "test_search_index.sqlite"))
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_DB", str(tmp_path / "test_digests.sqlite"))


def _to_apple(dt: datetime) -> float:
    return dt.timestamp() - APPLE_EPOCH_OFFSET


@pytest.fixture()
def sample_whatsapp_dir(tmp_path: Path) -> Path:
    """Create realistic synthetic WhatsApp macOS SQLite databases."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    t1 = _to_apple(now - timedelta(days=5))
    t2 = _to_apple(now - timedelta(days=2))
    t3 = _to_apple(now - timedelta(hours=3))
    t4 = _to_apple(now - timedelta(hours=2))
    t5 = _to_apple(now - timedelta(hours=1))

    # Create sample downloaded media file
    media_file = tmp_path / "Message" / "Media" / "alice" / "photo.jpg"
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"fake-jpeg")

    # 1. ChatStorage.sqlite
    chat_db = tmp_path / "ChatStorage.sqlite"
    conn = sqlite3.connect(chat_db)
    conn.executescript(
        """
        CREATE TABLE ZWACHATSESSION (
            Z_PK INTEGER PRIMARY KEY, ZARCHIVED INTEGER DEFAULT 0, ZHIDDEN INTEGER DEFAULT 0,
            ZMESSAGECOUNTER INTEGER DEFAULT 0, ZREMOVED INTEGER DEFAULT 0, ZSESSIONTYPE INTEGER DEFAULT 0,
            ZUNREADCOUNT INTEGER DEFAULT 0, ZGROUPINFO INTEGER, ZLASTMESSAGE INTEGER,
            ZLASTMESSAGEDATE TIMESTAMP, ZCONTACTJID VARCHAR, ZLASTMESSAGETEXT VARCHAR, ZPARTNERNAME VARCHAR
        );
        CREATE TABLE ZWAGROUPINFO (
            Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZCREATIONDATE TIMESTAMP,
            ZCREATORJID VARCHAR, ZOWNERJID VARCHAR
        );
        CREATE TABLE ZWAGROUPMEMBER (
            Z_PK INTEGER PRIMARY KEY, ZISACTIVE INTEGER DEFAULT 1, ZISADMIN INTEGER DEFAULT 0,
            ZCHATSESSION INTEGER, ZCONTACTNAME VARCHAR, ZFIRSTNAME VARCHAR, ZMEMBERJID VARCHAR
        );
        CREATE TABLE ZWAMEDIAITEM (
            Z_PK INTEGER PRIMARY KEY, ZFILESIZE INTEGER, ZMOVIEDURATION INTEGER, ZMESSAGE INTEGER,
            ZLATITUDE FLOAT, ZLONGITUDE FLOAT, ZMEDIALOCALPATH VARCHAR, ZMEDIAURL VARCHAR,
            ZTITLE VARCHAR, ZVCARDNAME VARCHAR, ZVCARDSTRING VARCHAR
        );
        CREATE TABLE ZWAMESSAGE (
            Z_PK INTEGER PRIMARY KEY, ZISFROMME INTEGER DEFAULT 0, ZMESSAGETYPE INTEGER DEFAULT 0,
            ZSORT INTEGER, ZSTARRED INTEGER DEFAULT 0, ZCHATSESSION INTEGER, ZGROUPMEMBER INTEGER,
            ZMEDIAITEM INTEGER, ZPARENTMESSAGE INTEGER, ZMESSAGEDATE TIMESTAMP,
            ZFROMJID VARCHAR, ZPUSHNAME VARCHAR, ZTEXT VARCHAR, ZTOJID VARCHAR
        );
        CREATE TABLE ZWAPROFILEPUSHNAME (
            Z_PK INTEGER PRIMARY KEY, ZJID VARCHAR, ZPUSHNAME VARCHAR
        );
        """
    )

    # Chats:
    # 1: Direct chat with Alice via @s.whatsapp.net
    # 2: Direct chat with Bob via @lid (modern WhatsApp)
    # 3: Group chat "Weekend Trip"
    # 4: Status update (should be excluded from default "all")
    # 5: Archived direct chat with Charlie
    conn.executemany(
        """
        INSERT INTO ZWACHATSESSION
        (Z_PK, ZARCHIVED, ZHIDDEN, ZMESSAGECOUNTER, ZREMOVED, ZSESSIONTYPE, ZUNREADCOUNT,
         ZGROUPINFO, ZLASTMESSAGEDATE, ZCONTACTJID, ZLASTMESSAGETEXT, ZPARTNERNAME)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 0, 0, 4, 0, 0, 1, None, t5, "15550001111@s.whatsapp.net", "See you at 7!", "Alice"),
            (2, 0, 0, 2, 0, 0, 0, None, t4, "200022222@lid", "Check this out", "+15550002222"),
            # Group whose last preview is a base64 reaction protobuf (❤️) — must be sanitized for agents.
            (
                3,
                0,
                0,
                4,
                0,
                1,
                2,
                10,
                t5,
                "120363000111@g.us",
                "KgQIABgAOABA3/v/////////AWIkM0Y5OUQ0NzctRTA5OS00QTZFLUFFNkQtNDJBRTREOTRBMjJFahQzQkRBMzQ5MjE3NjM5MDY5NDFENHAAeggrY1liR0ZBT5gBCsABAMoBdQoUM0I3NjI5QTFFRjAxREFBOEE1RDQSTDEyMDM2MzA0MDMzOTMzNjI0MEBnLnVzX0FDQzFCMzhBOENDNjk2N0M2MkRFMkY5MEVFQ0QxNjYwXzBfMzk5NDQwMzQ3NTQ2N0BsaWQoq/qb86Q0MggKBuKdpO+4j9IBMQoXMTIwMzYzMDQwMzM5MzM2MjQwQGcudXMQARoUM0I3NTY1MjMwMkM0ODA2MEJGQ0XwAQDgBADaBSBBQ0Y4NEJGRTIwMTU1MUI1MEQ4RUNDMkFFMkI1NDQzQ+gFALgGA/gHAQ==",
                "Weekend Trip",
            ),
            (4, 0, 0, 1, 0, 3, 0, None, t5, "15550001111@status", "Status", "Alice"),
            (5, 1, 0, 1, 0, 0, 0, None, t1, "15550003333@s.whatsapp.net", "Long time no see", "Charlie"),
        ],
    )
    conn.execute(
        "INSERT INTO ZWAGROUPINFO (Z_PK, ZCHATSESSION, ZCREATIONDATE, ZCREATORJID) VALUES (10, 3, ?, ?)",
        (t1, "100011111@lid"),
    )
    conn.executemany(
        "INSERT INTO ZWAGROUPMEMBER (Z_PK, ZISACTIVE, ZISADMIN, ZCHATSESSION, ZMEMBERJID) VALUES (?, ?, ?, ?, ?)",
        [
            (101, 1, 1, 3, "100011111@lid"),  # Alice via @lid
            (102, 1, 0, 3, "200022222@lid"),  # Bob via @lid
            (103, 1, 0, 3, "300033333@lid"),  # Dana via pushname only
        ],
    )
    conn.executemany(
        "INSERT INTO ZWAPROFILEPUSHNAME (Z_PK, ZJID, ZPUSHNAME) VALUES (?, ?, ?)",
        [
            (1, "300033333@lid", "Dana Push"),
            (2, "15550002222@s.whatsapp.net", "Bob Push"),
        ],
    )
    conn.executemany(
        """
        INSERT INTO ZWAMEDIAITEM
        (Z_PK, ZFILESIZE, ZMOVIEDURATION, ZMESSAGE, ZLATITUDE, ZLONGITUDE, ZMEDIALOCALPATH, ZMEDIAURL, ZTITLE, ZVCARDNAME, ZVCARDSTRING)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (501, 12345, 0, 102, 0.0, 0.0, "Media/alice/photo.jpg", None, "Sunset at 100% golden hour", None, None),
            (502, 0, 0, 202, 37.7749, -122.4194, None, None, "San Francisco", None, None),
        ],
    )
    conn.executemany(
        """
        INSERT INTO ZWAMESSAGE
        (Z_PK, ZISFROMME, ZMESSAGETYPE, ZSORT, ZSTARRED, ZCHATSESSION, ZGROUPMEMBER, ZMEDIAITEM, ZPARENTMESSAGE, ZMESSAGEDATE, ZFROMJID, ZPUSHNAME, ZTEXT)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            # Chat 1 (Alice direct)
            (100, 0, 6, 1, 0, 1, None, None, None, t1, "15550001111@s.whatsapp.net", "null", "Messages are encrypted"),
            (101, 0, 0, 2, 1, 1, None, None, None, t2, "15550001111@s.whatsapp.net", "hash1", "Are we still on for dinner?"),
            (102, 1, 1, 3, 0, 1, None, 501, None, t3, None, "hash2", None),  # Image with caption in ZTITLE
            (103, 0, 0, 4, 0, 1, None, None, 102, t5, "15550001111@s.whatsapp.net", "hash3", "See you at 7!"),
            # Chat 2 (Bob via @lid)
            (201, 0, 0, 1, 0, 2, None, None, None, t3, "200022222@lid", "hash4", "Meeting location below"),
            (202, 0, 5, 2, 0, 2, None, 502, None, t4, "200022222@lid", "hash5", None),
            # Chat 3 (Group: Weekend Trip)
            (301, 0, 0, 1, 0, 3, 101, None, None, t2, "120363000111@g.us", "hash6", "Who is driving Saturday?"),
            (302, 1, 0, 2, 0, 3, None, None, None, t3, None, "hash7", "I can drive the SUV"),
            (303, 0, 0, 3, 0, 3, 102, None, None, t4, "120363000111@g.us", "hash8", "Awesome, I will book the cabin"),
            (304, 0, 0, 4, 0, 3, 103, None, None, t5, "120363000111@g.us", "hash9", "Bringing snacks"),
            # Chat 4 (Status - should be ignored in search)
            (401, 0, 0, 1, 0, 4, None, None, None, t5, "15550001111@status", "null", "Secret dinner status"),
            # Chat 5 (Archived)
            (501, 0, 0, 1, 0, 5, None, None, None, t1, "15550003333@s.whatsapp.net", "null", "Long time no see"),
        ],
    )
    conn.commit()
    conn.close()

    # 2. ContactsV2.sqlite
    contacts_db = tmp_path / "ContactsV2.sqlite"
    conn = sqlite3.connect(contacts_db)
    conn.executescript(
        """
        CREATE TABLE ZWAADDRESSBOOKCONTACT (
            Z_PK INTEGER PRIMARY KEY, ZWHATSAPPID VARCHAR, ZLID VARCHAR,
            ZFULLNAME VARCHAR, ZGIVENNAME VARCHAR, ZLASTNAME VARCHAR,
            ZBUSINESSNAME VARCHAR, ZPHONENUMBER VARCHAR, ZLOCALIZEDPHONENUMBER VARCHAR
        );
        """
    )
    conn.executemany(
        """
        INSERT INTO ZWAADDRESSBOOKCONTACT
        (Z_PK, ZWHATSAPPID, ZLID, ZFULLNAME, ZGIVENNAME, ZLASTNAME, ZBUSINESSNAME, ZPHONENUMBER, ZLOCALIZEDPHONENUMBER)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, "15550001111@s.whatsapp.net", "100011111@lid", "Alice Wonderland", "Alice", "Wonderland", None, "+15550001111", "+1 (555) 000-1111"),
            (2, "15550002222@s.whatsapp.net", None, "Bob Builder", "Bob", "Builder", "Builder Corp", "+15550002222", None),
        ],
    )
    conn.commit()
    conn.close()

    # 3. LID.sqlite (maps Bob's @lid -> phone number so it links to ContactsV2!)
    lid_db = tmp_path / "LID.sqlite"
    conn = sqlite3.connect(lid_db)
    conn.executescript(
        """
        CREATE TABLE ZWAZACCOUNT (
            Z_PK INTEGER PRIMARY KEY, ZIDENTIFIER VARCHAR, ZPHONENUMBER VARCHAR,
            ZDISPLAYNAME VARCHAR, ZUSERNAME VARCHAR
        );
        """
    )
    conn.execute(
        "INSERT INTO ZWAZACCOUNT (Z_PK, ZIDENTIFIER, ZPHONENUMBER, ZDISPLAYNAME, ZUSERNAME) VALUES (1, '200022222@lid', '15550002222', NULL, NULL)"
    )
    conn.commit()
    conn.close()

    return tmp_path


def test_timestamp_roundtrip() -> None:
    ts = iso_to_apple_ts("2026-12-02T00:00:00Z")
    assert apple_ts_to_iso(ts) == "2026-12-02T00:00:00Z"
    end_ts = iso_to_apple_ts("2026-12-02", end_of_day_if_date_only=True)
    assert end_ts > ts
    assert (end_ts - ts) == pytest.approx(86399.999999, abs=1e-4)


def test_sanitize_protocol_blob_text() -> None:
    reaction_b64 = (
        "KgQIABgAOABA3/v/////////AWIkM0Y5OUQ0NzctRTA5OS00QTZFLUFFNkQtNDJBRTREOTRBMjJFahQzQkRBMzQ5MjE3"
        "NjM5MDY5NDFENHAAeggrY1liR0ZBT5gBCsABAMoBdQoUM0I3NjI5QTFFRjAxREFBOEE1RDQSTDEyMDM2MzA0MDMzOTM"
        "zNjI0MEBnLnVzX0FDQzFCMzhBOENDNjk2N0M2MkRFMkY5MEVFQ0QxNjYwXzBfMzk5NDQwMzQ3NTQ2N0BsaWQoq/qb86"
        "Q0MggKBuKdpO+4j9IBMQoXMTIwMzYzMDQwMzM5MzM2MjQwQGcudXMQARoUM0I3NTY1MjMwMkM0ODA2MEJGQ0XwAQDgB"
        "ADaBSBBQ0Y4NEJGRTIwMTU1MUI1MEQ4RUNDMkFFMkI1NDQzQ+gFALgGA/gHAQ=="
    )
    assert classify_protocol_blob(reaction_b64) == ("reaction", "❤️")
    assert sanitize_whatsapp_text(reaction_b64) == "reaction ❤️"
    # Normal human text (including URLs with '=') must pass through unchanged.
    assert sanitize_whatsapp_text("See you at 7!") == "See you at 7!"
    assert sanitize_whatsapp_text(
        "https://example.com/path?a=Zi_padded_looking_but_not_a_blob"
    ) == "https://example.com/path?a=Zi_padded_looking_but_not_a_blob"
    assert sanitize_whatsapp_text(
        "I also helped them rework the EWR so that names can only be anonymous or the official ones"
    ) == "I also helped them rework the EWR so that names can only be anonymous or the official ones"
    # Hashes / short base64 placeholders are dropped, not shown as message text.
    assert looks_like_blob("IAA=")
    assert looks_like_blob("a" * 64)
    assert sanitize_whatsapp_text("IAA=") is None
    assert sanitize_whatsapp_text("a1b2c3d4e5f6789012345678abcdef01") is None
    assert not looks_like_blob("Accesorios")
    assert not looks_like_blob("See you at 7!")


def test_load_agent_instructions_from_bundled_file() -> None:
    text = load_agent_instructions()
    assert "read-only" in text.lower() or "Read-only" in text
    assert "get_media" in text
    assert "media_url" in text
    assert "digest_media" not in text


def test_home_shows_tool_descriptions_as_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from whatsapp_mcp.home_ui import render_home_html

    monkeypatch.setenv("WHATSAPP_MCP_AUDIT_LOG_DB", str(tmp_path / "audit.sqlite"))
    mcp, _repo = create_server(enable_search_index=False)
    page = render_home_html(mcp=mcp)
    assert 'id="tool-descriptions"' in page
    assert "<h4>list_chats</h4>" in page
    assert "Find chats by name" in page
    assert "        Args:" not in page
    assert "original_resolution" not in page
    assert "outputSchema" not in page
    assert "inputSchema" in page


def test_backup_chat_storage_skips_shrink_and_prunes(tmp_path: Path) -> None:
    from whatsapp_mcp.backup import backup_chat_storage

    source = tmp_path / "ChatStorage.sqlite"
    backup_dir = tmp_path / "backups"

    def _write_db(path: Path, marker: str, pad_bytes: int) -> None:
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES (?)", (marker + ("x" * pad_bytes),))
        conn.commit()
        conn.close()

    _write_db(source, "big-", 50_000)
    r1 = backup_chat_storage(
        source_db=source, backup_dir=backup_dir, keep=3, timestamp="2026-01-01T000000Z"
    )
    assert r1.action == "created"
    assert r1.backup_path and Path(r1.backup_path).is_file()
    size1 = Path(r1.backup_path).stat().st_size

    # Smaller source must not replace the larger backup.
    # Recreate the file so SQLite actually shrinks on disk (DELETE alone leaves free pages).
    source.unlink()
    _write_db(source, "small-", 10)
    assert source.stat().st_size < size1
    r2 = backup_chat_storage(
        source_db=source, backup_dir=backup_dir, keep=3, timestamp="2026-01-02T000000Z"
    )
    assert r2.action == "skipped_shrink"
    assert Path(r1.backup_path).stat().st_size == size1

    # Force allows a smaller snapshot.
    r3 = backup_chat_storage(
        source_db=source,
        backup_dir=backup_dir,
        keep=3,
        force=True,
        timestamp="2026-01-03T000000Z",
    )
    assert r3.action == "created"

    # Grow again and create enough backups to exercise prune-to-3.
    source.unlink()
    _write_db(source, "bigger-", 80_000)
    for stamp in (
        "2026-01-04T000000Z",
        "2026-01-05T000000Z",
        "2026-01-06T000000Z",
        "2026-01-07T000000Z",
    ):
        r = backup_chat_storage(
            source_db=source, backup_dir=backup_dir, keep=3, timestamp=stamp
        )
        assert r.action == "created"

    remaining = sorted(p.name for p in backup_dir.glob("ChatStorage-*.sqlite"))
    assert remaining == [
        "ChatStorage-2026-01-05T000000Z.sqlite",
        "ChatStorage-2026-01-06T000000Z.sqlite",
        "ChatStorage-2026-01-07T000000Z.sqlite",
    ]


def _chat_rows(page: dict) -> list[dict]:
    chats = [dict(zip(page["columns"], row, strict=True)) for row in page["rows"]]
    for chat in chats:
        if "messages" in chat:
            chat["messages"] = [dict(zip(page["message_columns"], m, strict=True)) for m in chat["messages"]]
    return chats


def test_list_chats_and_contact_resolution(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)

    all_chats = repo.list_chats()
    # Excludes status chat (id 4)
    assert all_chats["total"] == 4
    assert all_chats["next_offset"] is None
    assert all_chats["archived_ids"] == [5]
    assert not {"jid", "message_count", "last_message_preview", "phone_number"} & set(all_chats["columns"])
    by_id = {c["chat_id"]: c for c in _chat_rows(all_chats)}
    names = {cid: c["name"] for cid, c in by_id.items()}
    assert names[1] == "Alice Wonderland"
    # Bob's @lid chat is resolved via LID.sqlite -> ContactsV2.sqlite!
    assert names[2] == "Bob Builder"
    assert names[3] == "Weekend Trip"
    assert by_id[1]["messages"][-1]["text"] == "See you at 7!"
    group = by_id[3]
    assert group["members"] == ["Alice Wonderland", "Bob Builder", "Dana Push"]
    assert group["member_jids"] == ["100011111@lid", "200022222@lid", "300033333@lid"]
    assert group["more_members"] == 0
    assert group["messages"] == [
        {"timestamp": group["last_activity"], "sender": "Dana Push", "text": "Bringing snacks",
         "message_id": 304, "message_type": "text", "sender_jid": "300033333@lid", "attachment_description": None}
    ]

    # Search by resolved contact name finds Bob's @lid chat even though ZPARTNERNAME was phone number
    bob_search = repo.list_chats(query="Builder")
    assert [c["chat_id"] for c in _chat_rows(bob_search)] == [2]

    # Filter unread
    unread = repo.list_chats(only_unread=True)
    assert {c["chat_id"] for c in _chat_rows(unread)} == {1, 3}

    # Exclude archived
    unarchived = repo.list_chats(include_archived=False)
    assert 5 not in {c["chat_id"] for c in _chat_rows(unarchived)}

    # Group filter
    groups = repo.list_chats(chat_type="group")
    assert [c["chat_id"] for c in _chat_rows(groups)] == [3]


def test_list_chats_members_and_paging(sample_whatsapp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.executemany(
            "INSERT INTO ZWAGROUPMEMBER (ZCHATSESSION,ZISACTIVE,ZMEMBERJID,ZCONTACTNAME) VALUES (3,?,?,?)",
            [(0, "999@lid", "Former member"), (1, "15550001111@s.whatsapp.net", "Alice duplicate"),
             (1, None, "Guest 0")]
            + [(1, f"{i}@lid", f"Guest {i}") for i in range(1, 10)],
        )
    monkeypatch.setattr(repo, "_list_previews", lambda *_: pytest.fail("Directory must skip message lookup"))
    first = repo.list_chats(limit=2, include_preview=False)
    assert "message_columns" not in first and "archived_ids" not in first
    group, direct = _chat_rows(first)
    assert "messages" not in group
    assert group["members"] == ["Alice Wonderland", "Bob Builder", "Dana Push"] + [f"Guest {i}" for i in range(7)]
    assert group["more_members"] == 3
    assert direct["members"] == [] and direct["more_members"] == 0
    assert first["next_offset"] == 2
    second = repo.list_chats(limit=2, offset=first["next_offset"], include_preview=False)
    assert second["next_offset"] is None
    assert [c["chat_id"] for c in _chat_rows(first) + _chat_rows(second)] == [3, 1, 2, 5]
    assert repo.list_chats(query="no such chat", include_preview=False)["rows"] == []


@pytest.mark.anyio
async def test_account_omitted_before_member_limit_and_alias_deduplication(sample_whatsapp_dir: Path) -> None:
    import plistlib

    prefs = sample_whatsapp_dir / "Library/Preferences/group.net.whatsapp.WhatsApp.shared.plist"
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps({"OwnJabberID": "15550001111@s.whatsapp.net"}))
    mcp, repo = create_server(db_dir=sample_whatsapp_dir, enable_search_index=False)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.executemany(
            "INSERT INTO ZWAGROUPMEMBER (ZCHATSESSION,ZISACTIVE,ZMEMBERJID,ZCONTACTNAME) VALUES (3,1,?,?)",
            [("15550001111@s.whatsapp.net", "Same account"), ("55@lid", "Me")]
            + [(f"{i}@lid", f"Guest {i}") for i in range(1, 10)],
        )
    group = _chat_rows(repo.list_chats(chat_type="group"))[0]
    assert group["members"] == ["Bob Builder", "Dana Push", "Me"] + [f"Guest {i}" for i in range(1, 8)]
    assert group["more_members"] == 2
    info = repo.get_chat_info(chat_id=3)
    assert info["other_active_members"] == 12 and info["participant_count"] == 13
    for tool, args in [
        ("list_chats", {"chat_type": "group"}),
        ("get_messages", {"chat_id": 3}),
        ("get_message_context", {"message_id": 304}),
        ("search_messages", {"query": "snacks", "mode": "like"}),
        ("get_recent_activity", {"hours": 24}),
    ]:
        result = await mcp.call_tool(tool, args)
        group_text = result.content[0].text.split('Group chat name: "Weekend Trip"', 1)[1]
        roster = group_text.splitlines()[1]
        assert "100011111@lid" not in roster and "Same account" not in roster
        assert "Me (55@lid)" in roster and roster.endswith("(+2 more)")
    assert " Me:" in (await mcp.call_tool("get_messages", {"chat_id": 1})).content[0].text
    prefs.write_bytes(b"bad preferences")
    assert "Alice Wonderland" in _chat_rows(WhatsAppRepository(sample_whatsapp_dir).list_chats(chat_type="group"))[0]["members"]


def test_list_chats_recent_messages_and_cap(sample_whatsapp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)
    now = int(time.time()) - APPLE_EPOCH_OFFSET
    monkeypatch.setattr("whatsapp_mcp.db.time.time", lambda: now + APPLE_EPOCH_OFFSET)
    long_text = "字" * 401
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("DELETE FROM ZWAMESSAGE WHERE ZCHATSESSION=1")
        conn.executemany(
            "INSERT INTO ZWAMESSAGE (ZCHATSESSION,ZISFROMME,ZMESSAGEDATE,ZTEXT) VALUES (1,?,?,?)",
            [(0, now - 3601, "Too old"), (1, now - 3600, "Yes"), (0, now - 60, "No"), (1, now - 1, long_text)],
        )

    def previews():
        return _chat_rows(repo.list_chats(query="Alice"))[0]["messages"]

    recent = previews()
    assert [m["text"] for m in recent] == ["Yes", "No", "字" * 399 + "…"]
    assert [m["sender"] for m in recent] == ["Me", "Alice Wonderland", "Me"]
    assert [m["timestamp"] for m in recent] == [apple_ts_to_iso(now - n) for n in (3600, 60, 1)]
    assert repo.get_messages(chat_id=1)["messages"][-1]["text"] == long_text
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.executemany(
            "INSERT INTO ZWAMESSAGE (ZCHATSESSION,ZMESSAGEDATE,ZTEXT) VALUES (1,?,?)",
            [(now - 30, "👍 let's go"), (now, "字" * 400)],
        )
    assert [m["text"] for m in previews()] == ["No", "👍 let's go", "字" * 399 + "…", "字" * 400]


def test_list_chats_skips_noise_even_across_batches(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)
    now = time.time() - APPLE_EPOCH_OFFSET
    with sqlite3.connect(repo.chat_db_path) as conn:
        blob = conn.execute("SELECT ZLASTMESSAGETEXT FROM ZWACHATSESSION WHERE Z_PK=3").fetchone()[0]
        noise = [(0, "👍🏼"), (0, "❤️"), (0, "Like"), (0, blob), (0, "reaction 👍"), (0, "protocol"),
                 (6, "Event"), (34, "Notice"), (14, "Deleted"), (59, "Voice call"), (1, None)]
        conn.executemany(
            "INSERT INTO ZWAMESSAGE (ZCHATSESSION,ZMESSAGEDATE,ZMESSAGETYPE,ZTEXT) VALUES (3,?,?,?)",
            [(now - i, kind, text) for i, (kind, text) in enumerate(noise * 5)],
        )
        conn.execute("UPDATE ZWAMESSAGE SET ZMESSAGEDATE=? WHERE Z_PK=304", (now - 7200,))
        conn.execute("UPDATE ZWAMESSAGE SET ZMESSAGEDATE=? WHERE Z_PK=303", (now - 7201,))
        conn.execute("UPDATE ZWAMESSAGE SET ZMESSAGETYPE=10 WHERE ZCHATSESSION=5")
    by_id = {c["chat_id"]: c for c in _chat_rows(repo.list_chats())}
    assert [m["text"] for m in by_id[3]["messages"]] == ["Bringing snacks"]
    assert by_id[5]["messages"] == []


def test_list_chats_media_uses_only_current_stored_digests(sample_whatsapp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp, repo = create_server(db_dir=sample_whatsapp_dir)
    digester = mcp.media_digester
    monkeypatch.setattr(digester, "client", None)
    monkeypatch.setattr(repo, "get_media", lambda *_args, **_kwargs: pytest.fail("Must not open media"))
    record = {
        "message_id": 102, "kind": "image", "model": digester.config.model, "content_hash": "abc",
        "language": "English", "short_rendered": "A red sunset", "long_rendered": "Full description",
    }
    digester.store.put(record)

    def last():
        return _chat_rows(repo.list_chats(query="Alice"))[0]["messages"][-1]

    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK=103")
    assert last()["text"] == "Sunset at 100% golden hour"
    assert last()["attachment_description"] == "A red sunset"
    digester.store.put({**record, "short_rendered": "字" * 401})
    preview = last()
    assert len(preview["text"]) + len(preview["attachment_description"]) == 400
    assert preview["attachment_description"].endswith("…")
    digester.store.put(record)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWAMEDIAITEM SET ZTITLE=NULL WHERE Z_PK=501")
    assert last()["text"] == ""
    assert last()["attachment_description"] == "A red sunset"
    digester.store.put({**record, "prompt_version": -1})
    assert last()["text"] == "Are we still on for dinner?"


def test_get_chat_info_group_participants(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)
    info = repo.get_chat_info(chat_id=3)
    assert info["name"] == "Weekend Trip"
    assert info["group_creator"] == "Alice Wonderland"
    assert info["participant_count"] == 3
    participant_names = [p["name"] for p in info["participants"]]
    assert participant_names == ["Alice Wonderland", "Bob Builder", "Dana Push"]
    assert info["participants"][0]["is_admin"] is True


def test_get_messages_ordering_media_and_filters(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)

    # Default excludes system message 100 and returns chronological order
    res = repo.get_messages(chat_id=1)
    assert [m["message_id"] for m in res["messages"]] == [101, 102, 103]
    # Caption from ZWAMEDIAITEM.ZTITLE populated as text
    img_msg = res["messages"][1]
    assert img_msg["message_type"] == "image"
    assert img_msg["text"] == "Sunset at 100% golden hour"
    assert img_msg["media"]["downloaded"] is True
    assert img_msg["from_me"] is True
    assert img_msg["sender_name"] == "Me"
    # Reply parent_message_id preserved
    assert res["messages"][2]["parent_message_id"] == 102

    # Including system messages brings back message 100
    res_sys = repo.get_messages(chat_id=1, include_system=True)
    assert [m["message_id"] for m in res_sys["messages"]] == [100, 101, 102, 103]

    # Group chat resolves every @lid sender properly
    group_msgs = repo.get_messages(chat_id=3)
    assert [m["sender_name"] for m in group_msgs["messages"]] == [
        "Alice Wonderland",
        "Me",
        "Bob Builder",
        "Dana Push",
    ]

    # Filter by sender name in group chat
    bob_group_msgs = repo.get_messages(chat_id=3, sender="Bob")
    assert [m["message_id"] for m in bob_group_msgs["messages"]] == [303]

    # Filter by sender="me"
    my_msgs = repo.get_messages(chat_id=3, sender="me")
    assert [m["message_id"] for m in my_msgs["messages"]] == [302]

    # Location message metadata
    bob_msgs = repo.get_messages(jid="15550002222@s.whatsapp.net")  # resolved via linked @lid!
    assert bob_msgs["chat"]["chat_id"] == 2
    assert bob_msgs["messages"][1]["media"]["latitude"] == pytest.approx(37.7749)


def test_search_messages_and_context(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)

    # Status message "Secret dinner status" is NOT returned
    dinner = repo.search_messages(query="dinner")
    assert [m["message_id"] for m in dinner["messages"]] == [101]
    assert dinner["mode"] == "like"  # no FTS wired on bare repository

    # Searches captions AND escapes literal % cleanly
    caption = repo.search_messages(query="100% golden")
    assert [m["message_id"] for m in caption["messages"]] == [102]

    # Multi-word AND search across non-adjacent words
    suv = repo.search_messages(query="drive SUV")
    assert [m["message_id"] for m in suv["messages"]] == [302]

    # Exact phrase fails when words aren't adjacent
    exact_miss = repo.search_messages(query="drive SUV", exact_phrase=True)
    assert exact_miss["count"] == 0

    # Starred only
    starred = repo.search_messages(starred_only=True)
    assert [m["message_id"] for m in starred["messages"]] == [101]

    # Message type filter
    locs = repo.search_messages(message_type="location")
    assert [m["message_id"] for m in locs["messages"]] == [202]

    # Context window around message 302 in group chat
    ctx = repo.get_message_context(message_id=302, before_count=1, after_count=2)
    assert [m["message_id"] for m in ctx["messages"]] == [301, 302, 303, 304]
    assert ctx["messages"][1]["is_target"] is True


def _long_only_digest(message_id: int) -> dict:
    """OCR text that does not appear in the message body or the short digest."""
    return {
        "content_hash": f"hash-{message_id}",
        "model": "test/model",
        "message_id": message_id,
        "kind": "image",
        "short_words": 40,
        "short_fields": {"kind": "image", "text": "A photo of a door"},
        "long_fields": {
            "kind": "image",
            "text": "Photo of a door. Text on the note: parcel locker 4491.",
        },
        "short_rendered": "A photo of a door",
        "long_rendered": "Photo of a door. Text on the note: parcel locker 4491.",
        "created_at": 1.0,
    }


def test_search_finds_words_that_are_only_in_the_long_digest(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    from whatsapp_mcp.digest_store import DigestSource, DigestStore
    from whatsapp_mcp.search_index import MessageSearchIndex

    store = DigestStore(tmp_path / "digests.sqlite")
    store.put(_long_only_digest(102))
    store.put(_long_only_digest(401))  # status chat; search must ignore it
    ids = store.search_message_ids("4491", model="test/model")
    assert set(ids) == {102, 401}
    assert set(store.search_message_ids("parcel 4491", model="test/model")) == {102, 401}
    assert store.search_message_ids("4491 locker", model="test/model", exact_phrase=True) == []
    assert set(store.search_message_ids("locker 4491", model="test/model", exact_phrase=True)) == {102, 401}
    assert store.search_message_ids("parcel missingword", model="test/model") == []

    source = DigestSource(store.db_path, "test/model")
    repo = WhatsAppRepository(sample_whatsapp_dir, digests=source)
    found = repo.search_messages(query="4491")
    assert found["mode"] == "like"
    assert [m["message_id"] for m in found["messages"]] == [102]
    assert repo.search_messages(query="4491", chat_id=1)["count"] == 1
    assert repo.search_messages(query="4491", chat_id=3)["count"] == 0
    assert repo.search_messages(query="4491", message_type="image")["count"] == 1
    assert repo.search_messages(query="4491", message_type="text")["count"] == 0
    assert repo.search_messages(query="4491", starred_only=True)["count"] == 0

    index = MessageSearchIndex(tmp_path / "search_index.sqlite", digests=source)
    indexed = WhatsAppRepository(sample_whatsapp_dir, search_index=index)
    assert index.sync(indexed.chat_db_path)["complete"] is True
    fts = indexed.search_messages(query="4491")
    assert fts["mode"] == "fts"
    assert [m["message_id"] for m in fts["messages"]] == [102]


def test_fts_match_escaping_and_prefixes() -> None:
    from whatsapp_mcp.search_index import MessageSearchIndex

    build = MessageSearchIndex.build_fts_match
    # Words ending in OR/AND/NOT must survive intact; operators are inert inside quotes.
    assert build("color brand cannot") == '"color"* AND "brand"* AND "cannot"*'
    assert build("cats OR dogs") == '"cats"* AND "OR"* AND "dogs"*'
    assert build('say "hi"') == '"say"* AND """hi"""*'
    assert build("- * ()") is None
    assert build("100% golden", exact_phrase=True) == '"100% golden"'
    assert build("   ") is None


def test_fts_index_build_search_and_reconcile(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    import stat as stat_mod

    from whatsapp_mcp.search_index import MessageSearchIndex

    index_path = tmp_path / "idx" / "search_index.sqlite"
    index = MessageSearchIndex(index_path)
    repo = WhatsAppRepository(sample_whatsapp_dir, search_index=index)

    # Index holds plaintext message bodies: owner-only permissions.
    assert stat_mod.S_IMODE(index_path.stat().st_mode) == 0o600
    assert stat_mod.S_IMODE(index_path.parent.stat().st_mode) == 0o700

    # Before the first build completes, searches fall back to LIKE and say so.
    pending = repo.search_messages(query="dinner")
    assert pending["mode"] == "like"
    assert pending["index_status"] == "building"

    info = index.sync(repo.chat_db_path)
    assert info["complete"] is True
    assert index.ready

    dinner = repo.search_messages(query="dinner")
    assert dinner["mode"] == "fts"
    assert [m["message_id"] for m in dinner["messages"]] == [101]  # status chat excluded

    # Word prefixes match ("driv" -> "driving", "drive").
    driv = repo.search_messages(query="driv")
    assert sorted(m["message_id"] for m in driv["messages"]) == [301, 302]
    # Recent-first by default; relevance is opt-in.
    assert [m["message_id"] for m in driv["messages"]] == [302, 301]
    assert repo.search_messages(query="driv", sort="relevance")["sort"] == "relevance"

    # Captions are indexed; exact phrase works through FTS too.
    caption = repo.search_messages(query="100% golden", exact_phrase=True)
    assert [m["message_id"] for m in caption["messages"]] == [102]

    # Substring inside a word needs LIKE mode.
    assert repo.search_messages(query="abin")["count"] == 0
    assert repo.search_messages(query="abin", mode="like")["count"] == 1

    # Edits, deletions and starring in WhatsApp are applied by reconcile().
    conn = sqlite3.connect(repo.chat_db_path)
    conn.execute("UPDATE ZWAMESSAGE SET ZTEXT = 'Book the treehouse instead' WHERE Z_PK = 303")
    conn.execute("UPDATE ZWAMESSAGE SET ZTEXT = NULL WHERE Z_PK = 304")
    conn.execute("UPDATE ZWAMESSAGE SET ZSTARRED = 1 WHERE Z_PK = 302")
    conn.commit()
    conn.close()

    rec = index.reconcile(repo.chat_db_path)
    assert rec["updated"] == 2 and rec["deleted"] == 1
    assert repo.search_messages(query="cabin")["count"] == 0
    assert [m["message_id"] for m in repo.search_messages(query="treehouse")["messages"]] == [303]
    assert repo.search_messages(query="snacks")["count"] == 0
    starred = repo.search_messages(query="drive", starred_only=True)
    assert [m["message_id"] for m in starred["messages"]] == [302]

    # New messages are appended by sync; a restored (smaller) ChatStorage triggers a rebuild.
    conn = sqlite3.connect(repo.chat_db_path)
    conn.execute(
        "INSERT INTO ZWAMESSAGE (Z_PK, ZISFROMME, ZMESSAGETYPE, ZSORT, ZSTARRED, ZCHATSESSION, ZMESSAGEDATE, ZTEXT) "
        "VALUES (900, 1, 0, 9, 0, 1, 900000000, 'Pancakes tomorrow')"
    )
    conn.commit()
    assert index.sync(repo.chat_db_path)["indexed"] == 1
    assert repo.search_messages(query="pancake")["count"] == 1
    conn.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK >= 500")
    conn.commit()
    conn.close()
    rebuilt = index.sync(repo.chat_db_path)
    assert rebuilt["rebuilt"] is True
    assert repo.search_messages(query="pancake")["count"] == 0


def test_fts_background_thread(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    from whatsapp_mcp.search_index import MessageSearchIndex

    index = MessageSearchIndex(tmp_path / "search_index.sqlite")
    repo = WhatsAppRepository(sample_whatsapp_dir, search_index=index)
    index.start_background(repo.chat_db_path, refresh_interval=0.05)
    try:
        deadline = time.time() + 5
        while not index.ready and time.time() < deadline:
            time.sleep(0.02)
        assert index.ready
        assert repo.search_messages(query="cabin")["mode"] == "fts"
    finally:
        index.stop_background()


def test_contacts_recent_activity_and_stats(sample_whatsapp_dir: Path) -> None:
    repo = WhatsAppRepository(sample_whatsapp_dir)

    contacts = repo.search_contacts(query="Bob")
    assert contacts["total"] == 1
    assert contacts["contacts"][0]["name"] == "Bob Builder"
    assert contacts["contacts"][0]["direct_chat_id"] == 2
    assert contacts["contacts"][0]["lid"] == "200022222@lid"

    recent = repo.get_recent_activity(hours=12)
    assert recent["active_chat_count"] == 3
    assert recent["total_messages_returned"] == 7

    stats = repo.get_stats(top_chats=5)
    assert stats["total_messages"] == 11  # excludes status chat
    assert stats["sent_by_me"] == 2
    assert stats["chats_by_type"]["direct"] == 3
    assert stats["chats_by_type"]["group"] == 1


@pytest.mark.anyio
async def test_mcp_tools_and_resources(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir)
    tools = await mcp.list_tools()
    assert all(tool.description and len(tool.description)>25 for tool in tools)
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "list_chats",
        "get_chat_info",
        "get_messages",
        "search_messages",
        "get_message_context",
        "search_contacts",
        "get_recent_activity",
        "get_stats",
        "get_media",
    }
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True

    page = await mcp.call_tool("list_chats", {})
    assert not page.is_error
    assert page.structured_content is None
    assert 'Group chat name: "Weekend Trip" · chat_id=3' in page.content[0].text
    assert "Alice Wonderland (100011111@lid), Bob Builder (200022222@lid)" in page.content[0].text
    assert "#304 Dana Push: Bringing snacks" in page.content[0].text
    direct = "Chat with Bob Builder (200022222@lid) chat_id=2 · 15550002222@s.whatsapp.net"
    assert direct in page.content[0].text
    thread = await mcp.call_tool("get_messages", {"chat_id": 2})
    assert thread.content[0].text.startswith(direct)
    assert thread.content[0].text.count("200022222@lid") == 1
    directory = await mcp.call_tool("list_chats", {"limit": 1, "include_preview": False})
    assert "next_offset=1" in directory.content[0].text
    assert "Bringing snacks" not in directory.content[0].text

    call_result = await mcp.call_tool("search_messages", {"query": "cabin"})
    assert not call_result.is_error and call_result.structured_content is None
    assert "Bob Builder" in call_result.content[0].text and "1 match" in call_result.content[0].text
    assert mcp.audit_logger.list_events(action="search_messages")["events"][0]["response"]["count"] == 1

    res_contents = list(await mcp.read_resource("whatsapp://chats"))
    chats_data = json.loads(res_contents[0].content)
    logged = mcp.audit_logger.list_events(action="list_chats")["events"]
    assert "messages" not in logged[0]["response"]["columns"]
    assert _chat_rows(chats_data)[0]["chat_id"] == 3
    assert chats_data == logged[1]["response"]


def test_streamable_http_bearer_auth_and_tunnel_host(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir)
    app = build_http_app(
        mcp,
        transport="streamable-http",
        api_key="super-secret-token",
        stateless_http=True,
        allow_any_host=True,
    )

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-client", "version": "1.0"},
        },
    }
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "whatsapp-agent.trycloudflare.com",
    }

    with TestClient(app) as client:
        # /health is public
        r = client.get("/health", headers={"Host": "whatsapp-agent.trycloudflare.com"})
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

        # /mcp rejects missing token
        r = client.post("/mcp", json=init_payload, headers=mcp_headers)
        assert r.status_code == 401

        # /mcp rejects wrong token
        r = client.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "Authorization": "Bearer wrong-token"},
        )
        assert r.status_code == 401

        # /mcp accepts valid Bearer token
        r = client.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "Authorization": "Bearer super-secret-token"},
        )
        assert r.status_code == 200
        assert "whatsapp-mcp" in r.text

        # /mcp also accepts X-API-Key header
        r = client.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "X-API-Key": "super-secret-token"},
        )
        assert r.status_code == 200
        assert "whatsapp-mcp" in r.text

        # End-to-end JSON-RPC tools/call over Streamable HTTP
        call_payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_chats", "arguments": {"limit": 10}},
        }
        r = client.post(
            "/mcp",
            json=call_payload,
            headers={**mcp_headers, "Authorization": "Bearer super-secret-token"},
        )
        assert r.status_code == 200
        assert "Weekend Trip" in r.text


def test_streamable_http_secret_path(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir)
    app = build_http_app(
        mcp,
        transport="streamable-http",
        mcp_path="/s/my-unguessable-secret-123/mcp",
        stateless_http=True,
        allow_any_host=True,
    )
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "chatgpt-client", "version": "1.0"},
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "my-domain.ngrok-free.app",
    }

    with TestClient(app) as client:
        # Default /mcp path returns 404
        assert client.post("/mcp", json=init_payload, headers=headers).status_code == 404
        # Secret path works without custom headers
        r = client.post("/s/my-unguessable-secret-123/mcp", json=init_payload, headers=headers)
        assert r.status_code == 200
        assert "whatsapp-mcp" in r.text


def test_full_oauth21_pkce_flow_and_persistence(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    public_url = "https://wa-test.ngrok-free.app"
    state_db = tmp_path / "oauth_state.sqlite"
    password = "correct-horse-battery-staple"

    provider = LocalOAuthProvider(
        public_url=public_url,
        password=password,
        state_db_path=state_db,
    )
    mcp, _ = create_server(db_dir=sample_whatsapp_dir, oauth_provider=provider)
    app = build_http_app(mcp, transport="streamable-http", public_url=public_url, stateless_http=True)

    host_headers = {"Host": "wa-test.ngrok-free.app"}
    mcp_headers = {
        **host_headers,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "ChatGPT", "version": "1.0"},
        },
    }

    with TestClient(app, base_url=public_url, follow_redirects=False) as client:
        # 1. Unauthenticated /mcp returns 401 with RFC 9728 resource_metadata pointer
        r = client.post("/mcp", json=init_payload, headers=mcp_headers)
        assert r.status_code == 401
        www_auth = r.headers.get("www-authenticate", "")
        assert "resource_metadata=" in www_auth

        # 2. Protected resource & authorization server metadata discovery
        prm = client.get("/.well-known/oauth-protected-resource/mcp", headers=host_headers)
        assert prm.status_code == 200
        assert prm.json()["authorization_servers"] == [public_url]

        asm = client.get("/.well-known/oauth-authorization-server", headers=host_headers)
        assert asm.status_code == 200
        meta = asm.json()
        assert meta["registration_endpoint"] == f"{public_url}/register"
        assert meta["authorization_endpoint"] == f"{public_url}/authorize"
        assert meta["token_endpoint"] == f"{public_url}/token"

        # 3. Dynamic Client Registration (RFC 7591)
        redirect_uri = "https://chatgpt.com/connector_platform_oauth_redirect"
        reg = client.post(
            "/register",
            json={
                "client_name": "ChatGPT",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
            },
            headers=host_headers,
        )
        assert reg.status_code == 201
        reg_data = reg.json()
        client_id = reg_data["client_id"]
        client_secret = reg_data["client_secret"]

        # 4. PKCE S256 challenge + /authorize
        code_verifier = "a" * 64
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

        auth_resp = client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": "state-xyz",
                "resource": f"{public_url}/mcp",
            },
            headers=host_headers,
        )
        assert auth_resp.status_code == 302
        approve_url = auth_resp.headers["location"]
        assert "/oauth/approve?req=" in approve_url

        # 5. Load browser approval form
        form_page = client.get(approve_url, headers=host_headers)
        assert form_page.status_code == 200
        assert "ChatGPT" in form_page.text
        # Must not block cross-origin 302 OAuth callbacks via CSP form-action
        assert "form-action" not in form_page.headers.get("content-security-policy", "")
        # Approve button must appear before Deny in DOM order so pressing Enter approves
        assert form_page.text.index('value="approve"') < form_page.text.index('value="deny"')
        req_match = re.search(r'name="req" value="([^"]+)"', form_page.text)
        csrf_match = re.search(r'name="csrf" value="([^"]+)"', form_page.text)
        assert req_match and csrf_match
        req_val, csrf_val = req_match.group(1), csrf_match.group(1)

        # 6. Wrong password fails with 401
        bad = client.post(
            "/oauth/approve",
            data={"req": req_val, "csrf": csrf_val, "password": "wrong-password", "decision": "approve"},
            headers=host_headers,
        )
        assert bad.status_code == 401

        # 7. Correct password redirects back to client with authorization code
        good = client.post(
            "/oauth/approve",
            data={"req": req_val, "csrf": csrf_val, "password": password, "decision": "approve"},
            headers=host_headers,
        )
        assert good.status_code == 302
        callback = urlparse(good.headers["location"])
        assert callback.netloc == "chatgpt.com"
        qs = parse_qs(callback.query)
        assert qs["state"] == ["state-xyz"]
        auth_code = qs["code"][0]

        # 8. Exchange authorization code + PKCE verifier for tokens
        tok_resp = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": code_verifier,
                "resource": f"{public_url}/mcp",
            },
            headers=host_headers,
        )
        assert tok_resp.status_code == 200
        tok_data = tok_resp.json()
        access_token = tok_data["access_token"]
        refresh_token = tok_data["refresh_token"]

        # 9. Call /mcp with the OAuth Bearer token
        r_init = client.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "Authorization": f"Bearer {access_token}"},
        )
        assert r_init.status_code == 200
        assert "whatsapp-mcp" in r_init.text

        r_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_chats", "arguments": {"limit": 10}},
            },
            headers={**mcp_headers, "Authorization": f"Bearer {access_token}"},
        )
        assert r_call.status_code == 200
        assert "Weekend Trip" in r_call.text

    # 10. Simulate server restart — existing token and refresh token must still work!
    provider2 = LocalOAuthProvider(
        public_url=public_url,
        password=password,
        state_db_path=state_db,
    )
    mcp2, _ = create_server(db_dir=sample_whatsapp_dir, oauth_provider=provider2)
    app2 = build_http_app(mcp2, transport="streamable-http", public_url=public_url, stateless_http=True)

    with TestClient(app2, base_url=public_url, follow_redirects=False) as client2:
        r_after_restart = client2.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "Authorization": f"Bearer {access_token}"},
        )
        assert r_after_restart.status_code == 200

        # 11. Refresh token rotates both access and refresh tokens
        ref_resp = client2.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            headers=host_headers,
        )
        assert ref_resp.status_code == 200
        new_access_token = ref_resp.json()["access_token"]
        assert new_access_token != access_token

        # Old access token is now invalid
        assert (
            client2.post(
                "/mcp",
                json=init_payload,
                headers={**mcp_headers, "Authorization": f"Bearer {access_token}"},
            ).status_code
            == 401
        )
        # New access token works
        assert (
            client2.post(
                "/mcp",
                json=init_payload,
                headers={**mcp_headers, "Authorization": f"Bearer {new_access_token}"},
            ).status_code
            == 200
        )

        # 12. Revocation immediately invalidates the new token
        rev = client2.post(
            "/revoke",
            data={
                "token": new_access_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            headers=host_headers,
        )
        assert rev.status_code == 200
        assert (
            client2.post(
                "/mcp",
                json=init_payload,
                headers={**mcp_headers, "Authorization": f"Bearer {new_access_token}"},
            ).status_code
            == 401
        )


def _make_minimal_docx(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


@pytest.fixture()
def media_whatsapp_dir(tmp_path: Path) -> Path:
    """Create a WhatsApp fixture covering images, audio, text, PDF, DOCX, thumbnails, vCard, and path-traversal traps."""
    now = _to_apple(datetime.now(timezone.utc).replace(microsecond=0))
    msg_dir = tmp_path / "Message"
    media_dir = msg_dir / "Media" / "alice"
    thumb_dir = msg_dir / "Media" / "thumbs"
    media_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)

    # Real magic-byte headers for each media type
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFfake-jpeg-data"
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
    opus_bytes = b"OggS\x00\x02fake-opus-voice-note"
    txt_bytes = "Agenda:\n1. Ship media tool\n2. Celebrate\n".encode("utf-8")
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
    docx_bytes = _make_minimal_docx(["Quarterly Summary", "Revenue up 25%"])
    big_video_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"v" * 4096)

    (media_dir / "photo.jpg").write_bytes(jpeg_bytes)
    (media_dir / "mislabeled.jpg").write_bytes(png_bytes)  # PNG bytes with .jpg ext
    (media_dir / "voice.opus").write_bytes(opus_bytes)
    (media_dir / "notes.txt").write_bytes(txt_bytes)
    (media_dir / "report.pdf").write_bytes(pdf_bytes)
    (media_dir / "summary.docx").write_bytes(docx_bytes)
    (media_dir / "clip.mp4").write_bytes(big_video_bytes)
    (thumb_dir / "undownloaded.thumb").write_bytes(jpeg_bytes)
    (thumb_dir / "clip.thumb").write_bytes(jpeg_bytes)

    # Outside-container secret + symlink pointing outside Message/
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP SECRET", encoding="utf-8")
    escape_link = media_dir / "escape_link.txt"
    escape_link.symlink_to(outside_secret)

    chat_db = tmp_path / "ChatStorage.sqlite"
    conn = sqlite3.connect(chat_db)
    conn.executescript(
        """
        CREATE TABLE ZWACHATSESSION (
            Z_PK INTEGER PRIMARY KEY, ZARCHIVED INTEGER DEFAULT 0, ZHIDDEN INTEGER DEFAULT 0,
            ZMESSAGECOUNTER INTEGER DEFAULT 0, ZREMOVED INTEGER DEFAULT 0, ZSESSIONTYPE INTEGER DEFAULT 0,
            ZUNREADCOUNT INTEGER DEFAULT 0, ZGROUPINFO INTEGER, ZLASTMESSAGE INTEGER,
            ZLASTMESSAGEDATE TIMESTAMP, ZCONTACTJID VARCHAR, ZLASTMESSAGETEXT VARCHAR, ZPARTNERNAME VARCHAR
        );
        CREATE TABLE ZWAGROUPMEMBER (
            Z_PK INTEGER PRIMARY KEY, ZISACTIVE INTEGER DEFAULT 1, ZISADMIN INTEGER DEFAULT 0,
            ZCHATSESSION INTEGER, ZCONTACTNAME VARCHAR, ZFIRSTNAME VARCHAR, ZMEMBERJID VARCHAR
        );
        CREATE TABLE ZWAMEDIAITEM (
            Z_PK INTEGER PRIMARY KEY, ZFILESIZE INTEGER, ZMOVIEDURATION INTEGER, ZMESSAGE INTEGER,
            ZLATITUDE FLOAT, ZLONGITUDE FLOAT, ZMEDIALOCALPATH VARCHAR, ZMEDIAURL VARCHAR,
            ZTITLE VARCHAR, ZVCARDNAME VARCHAR, ZVCARDSTRING VARCHAR,
            ZTHUMBNAILLOCALPATH VARCHAR, ZXMPPTHUMBPATH VARCHAR
        );
        CREATE TABLE ZWAMESSAGE (
            Z_PK INTEGER PRIMARY KEY, ZISFROMME INTEGER DEFAULT 0, ZMESSAGETYPE INTEGER DEFAULT 0,
            ZSORT INTEGER, ZSTARRED INTEGER DEFAULT 0, ZCHATSESSION INTEGER, ZGROUPMEMBER INTEGER,
            ZMEDIAITEM INTEGER, ZPARENTMESSAGE INTEGER, ZMESSAGEDATE TIMESTAMP,
            ZFROMJID VARCHAR, ZPUSHNAME VARCHAR, ZTEXT VARCHAR, ZTOJID VARCHAR
        );
        CREATE TABLE ZWAPROFILEPUSHNAME (
            Z_PK INTEGER PRIMARY KEY, ZJID VARCHAR, ZPUSHNAME VARCHAR
        );
        """
    )
    conn.execute(
        """
        INSERT INTO ZWACHATSESSION
        (Z_PK, ZMESSAGECOUNTER, ZSESSIONTYPE, ZLASTMESSAGEDATE, ZCONTACTJID, ZPARTNERNAME)
        VALUES (1, 12, 0, ?, '15550001111@s.whatsapp.net', 'Alice')
        """,
        (now,),
    )
    conn.executemany(
        """
        INSERT INTO ZWAMEDIAITEM
        (Z_PK, ZFILESIZE, ZMOVIEDURATION, ZMESSAGE, ZLATITUDE, ZLONGITUDE,
         ZMEDIALOCALPATH, ZMEDIAURL, ZTITLE, ZVCARDNAME, ZVCARDSTRING,
         ZTHUMBNAILLOCALPATH, ZXMPPTHUMBPATH)
        VALUES (?, ?, ?, ?, 0, 0, ?, NULL, ?, ?, ?, ?, ?)
        """,
        [
            (1, len(jpeg_bytes), 0, 1001, "Media/alice/photo.jpg", "Beach photo", None, None, None, None),
            (2, len(png_bytes), 0, 1002, "Media/alice/mislabeled.jpg", "Screenshot", None, None, None, None),
            (3, len(opus_bytes), 12, 1003, "Media/alice/voice.opus", None, None, None, None, None),
            (4, len(txt_bytes), 0, 1004, "Media/alice/notes.txt", "Meeting notes", None, None, None, None),
            (5, len(pdf_bytes), 0, 1005, "Media/alice/report.pdf", "Q4 Report", None, None, None, None),
            (6, len(docx_bytes), 0, 1006, "Media/alice/summary.docx", "Summary Doc", None, None, None, None),
            (7, 50000, 0, 1007, None, "Old photo", None, None, None, "Media/thumbs/undownloaded.thumb"),
            (8, len(big_video_bytes), 30, 1008, "Media/alice/clip.mp4", "Holiday clip", None, None, None, "Media/thumbs/clip.thumb"),
            (9, 0, 0, 1009, None, None, "Bob", "BEGIN:VCARD\nFN:Bob Builder\nTEL:+15550002222\nEND:VCARD", None, None),
            (10, 10, 0, 1011, "../secret.txt", None, None, None, None, None),
            (11, 10, 0, 1012, "Media/alice/escape_link.txt", None, None, None, None, None),
        ],
    )
    conn.executemany(
        """
        INSERT INTO ZWAMESSAGE
        (Z_PK, ZISFROMME, ZMESSAGETYPE, ZSORT, ZCHATSESSION, ZMEDIAITEM, ZMESSAGEDATE, ZFROMJID, ZTEXT)
        VALUES (?, 0, ?, ?, 1, ?, ?, '15550001111@s.whatsapp.net', ?)
        """,
        [
            (1001, 1, 1, 1, now, None),  # JPEG image
            (1002, 1, 2, 2, now, None),  # PNG bytes with .jpg extension
            (1003, 3, 3, 3, now, None),  # Opus voice note
            (1004, 8, 4, 4, now, None),  # TXT document
            (1005, 8, 5, 5, now, None),  # PDF document
            (1006, 8, 6, 6, now, None),  # DOCX document
            (1007, 1, 7, 7, now, None),  # Undownloaded image with thumbnail
            (1008, 2, 8, 8, now, None),  # Large video with thumbnail
            (1009, 4, 9, 9, now, None),  # vCard contact
            (1010, 0, 10, None, now, "Plain text message"),  # No media
            (1011, 8, 11, 10, now, None),  # Relative path traversal trap
            (1012, 8, 12, 11, now, None),  # Symlink escape trap
        ],
    )
    conn.commit()
    conn.close()
    return tmp_path


async def _media_with_source(mcp, arguments):
    """Inspect server-side metadata and the exact outgoing blocks from the same call."""
    agent = AgentIdentity("fixture", "Fixture", "stdio", {})
    result = await mcp.call_tool_as("get_media", arguments, agent=agent)
    assert f" #{arguments['message_id']} " in result.content[0].text
    return result


@pytest.mark.anyio
async def test_get_media_tool_and_resource(media_whatsapp_dir: Path) -> None:
    mcp, repo = create_server(db_dir=media_whatsapp_dir)

    # get_messages exposes has_thumbnail even when full media is not downloaded
    msgs = {m["message_id"]: m for m in repo.get_messages(chat_id=1)["messages"]}
    assert msgs[1007]["media"]["has_thumbnail"] is True
    assert msgs[1007]["media"]["downloaded"] is False
    assert "WhatsApp Desktop" in msgs[1007]["media"]["remediation"]
    assert msgs[1008]["media"]["downloaded"] is True
    assert msgs[1008]["media"]["has_thumbnail"] is True

    # get_media for undownloaded file returns explicit downloaded=false + remediation
    res_missing = await _media_with_source(mcp, {"message_id": 1007, "allow_thumbnail_fallback": False}
    )
    assert not res_missing.is_error
    missing_meta = res_missing.structured_content["media_metadata"]
    assert missing_meta["status"] == "not_downloaded"
    assert missing_meta["downloaded"] is False
    assert missing_meta["full_media_downloaded"] is False
    assert "WhatsApp Desktop" in missing_meta["remediation"]

    # 1. JPEG image -> metadata TextContent + ImageContent(image/jpeg)
    res_img = await _media_with_source(mcp, {"message_id": 1001})
    assert not res_img.is_error
    assert len(res_img.content) == 2
    assert isinstance(res_img.content[0], TextContent)
    meta = res_img.structured_content["media_metadata"]
    assert meta["status"] == "ok"
    assert meta["mime_type"] == "image/jpeg"
    assert meta["is_thumbnail"] is False
    assert isinstance(res_img.content[1], ImageContent)
    assert res_img.content[1].mime_type == "image/jpeg"
    assert base64.b64decode(res_img.content[1].data).startswith(b"\xff\xd8\xff")

    # 2. Mislabeled .jpg containing PNG bytes -> magic bytes win -> image/png
    res_png = await _media_with_source(mcp, {"message_id": 1002})
    assert not res_png.is_error
    assert isinstance(res_png.content[1], ImageContent)
    assert res_png.content[1].mime_type == "image/png"

    # 3. Opus voice note -> AudioContent(audio/ogg)
    res_audio = await _media_with_source(mcp, {"message_id": 1003})
    assert not res_audio.is_error
    assert len(res_audio.content) == 2
    assert isinstance(res_audio.content[1], AudioContent)
    assert res_audio.content[1].mime_type == "audio/ogg"
    assert base64.b64decode(res_audio.content[1].data).startswith(b"OggS")

    # 4. Plain text attachment -> metadata + decoded TextContent (no duplicate base64 blob)
    res_txt = await _media_with_source(mcp, {"message_id": 1004})
    assert not res_txt.is_error
    assert len(res_txt.content) == 2
    assert isinstance(res_txt.content[1], TextContent)
    assert "Ship media tool" in res_txt.content[1].text

    # 5. PDF document -> metadata + EmbeddedResource(BlobResourceContents)
    res_pdf = await _media_with_source(mcp, {"message_id": 1005})
    assert not res_pdf.is_error
    assert len(res_pdf.content) == 2
    assert isinstance(res_pdf.content[1], EmbeddedResource)
    assert res_pdf.content[1].resource.mime_type == "application/pdf"
    assert base64.b64decode(res_pdf.content[1].resource.blob).startswith(b"%PDF-1.4")

    # PDF with include_binary_base64=False returns metadata only
    res_pdf_meta = await _media_with_source(mcp, {"message_id": 1005, "include_binary_base64": False})
    assert len(res_pdf_meta.content) == 1

    # 6. DOCX -> metadata + extracted text TextContent + EmbeddedResource
    res_docx = await _media_with_source(mcp, {"message_id": 1006})
    assert not res_docx.is_error
    assert len(res_docx.content) == 3
    assert isinstance(res_docx.content[1], TextContent)
    assert "Quarterly Summary" in res_docx.content[1].text
    assert "Revenue up 25%" in res_docx.content[1].text
    assert isinstance(res_docx.content[2], EmbeddedResource)

    # 7. Undownloaded full image falls back to JPEG thumbnail by default
    res_fb = await _media_with_source(mcp, {"message_id": 1007})
    assert not res_fb.is_error
    fb_meta = res_fb.structured_content["media_metadata"]
    assert fb_meta["status"] == "ok"
    assert fb_meta["is_thumbnail"] is True
    assert fb_meta["full_media_downloaded"] is False
    assert isinstance(res_fb.content[1], ImageContent)
    assert res_fb.content[1].mime_type == "image/jpeg"

    # Disabling fallback reports not_downloaded cleanly
    res_nofb = await _media_with_source(mcp, {"message_id": 1007, "allow_thumbnail_fallback": False})
    assert len(res_nofb.content) == 1
    assert res_nofb.structured_content["media_metadata"]["status"] == "not_downloaded"

    # 8. Large video exceeding max_bytes reports too_large, while thumbnail=True returns JPEG preview
    res_big = await _media_with_source(mcp, {"message_id": 1008, "max_bytes": 1024})
    assert not res_big.is_error
    assert len(res_big.content) == 1
    big_meta = res_big.structured_content["media_metadata"]
    assert big_meta["status"] == "too_large"
    assert big_meta["has_thumbnail"] is True

    res_big_thumb = await _media_with_source(mcp, {"message_id": 1008, "thumbnail": True})
    assert not res_big_thumb.is_error
    assert isinstance(res_big_thumb.content[1], ImageContent)
    assert res_big_thumb.structured_content["media_metadata"]["is_thumbnail"] is True

    # 9. vCard contact card
    res_vcard = await _media_with_source(mcp, {"message_id": 1009})
    assert not res_vcard.is_error
    assert isinstance(res_vcard.content[1], TextContent)
    assert "FN:Bob Builder" in res_vcard.content[1].text

    # 10. Plain text message with no media
    res_none = await _media_with_source(mcp, {"message_id": 1010})
    assert not res_none.is_error
    assert res_none.structured_content["media_metadata"]["status"] == "no_media"

    # 11. Non-existent message_id surfaces a clean ToolError
    with pytest.raises(ToolError, match="999999"):
        await _media_with_source(mcp, {"message_id": 999999})

    # 12. Resource template whatsapp://media/{message_id}
    raw_pdf = list(await mcp.read_resource("whatsapp://media/1005"))
    assert raw_pdf[0].content.startswith(b"%PDF-1.4")

    with pytest.raises(ResourceError):
        await mcp.read_resource("whatsapp://media/1010")


@pytest.mark.anyio
async def test_media_path_containment_and_symlink_escape(media_whatsapp_dir: Path) -> None:
    mcp, repo = create_server(db_dir=media_whatsapp_dir)

    # Relative path traversal (../secret.txt) must be rejected
    res_trav = await _media_with_source(mcp, {"message_id": 1011})
    assert not res_trav.is_error
    assert len(res_trav.content) == 1
    meta_trav = res_trav.structured_content["media_metadata"]
    assert meta_trav["status"] == "not_downloaded"
    assert "TOP SECRET" not in res_trav.content[0].text

    # Symlink inside Message/ pointing outside Message/ must also be rejected
    res_sym = await _media_with_source(mcp, {"message_id": 1012})
    assert not res_sym.is_error
    assert len(res_sym.content) == 1
    meta_sym = res_sym.structured_content["media_metadata"]
    assert meta_sym["status"] == "not_downloaded"
    assert "TOP SECRET" not in res_sym.content[0].text

    # Listing messages also never marks escaped paths as downloaded or leaks their path
    msgs = {m["message_id"]: m for m in repo.get_messages(chat_id=1)["messages"]}
    assert msgs[1011]["media"]["downloaded"] is False
    assert "local_path" not in msgs[1011]["media"]
    assert msgs[1012]["media"]["downloaded"] is False
    assert "local_path" not in msgs[1012]["media"]


def test_audit_logging_per_agent_stats_and_viewer_api(
    media_whatsapp_dir: Path, tmp_path: Path
) -> None:
    audit_path = tmp_path / "audit_e2e.sqlite"
    mcp, _ = create_server(db_dir=media_whatsapp_dir, audit_log_path=audit_path)
    app = build_http_app(
        mcp,
        transport="streamable-http",
        api_key="viewer-secret-key",
        stateless_http=True,
        allow_any_host=True,
    )

    base_mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": "Bearer viewer-secret-key",
        "Host": "127.0.0.1:8765",
    }

    with TestClient(app, client=("127.0.0.1", 51234)) as client:
        # Agent 1: Cursor identified via stateless initialize clientInfo sniffer
        cursor_headers = {**base_mcp_headers, "User-Agent": "cursor-http-client/1.0"}
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "cursor-vscode", "version": "2.1.0"},
                },
            },
            headers=cursor_headers,
        )
        assert r.status_code == 200

        for req_id, name, args in [
            (2, "list_chats", {"limit": 10}),
            (3, "get_media", {"message_id": 1001}),
        ]:
            res = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": args}},
                headers=cursor_headers,
            )
            assert res.status_code == 200

        # Agent 2: Claude identified via User-Agent (1 ok call + 1 error call)
        claude_headers = {**base_mcp_headers, "User-Agent": "Claude-User/1.0"}
        res_ok = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_messages", "arguments": {"chat_id": 1, "limit": 5}}},
            headers=claude_headers,
        )
        assert res_ok.status_code == 200

        res_err = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_chat_info", "arguments": {"chat_id": 99999}}},
            headers=claude_headers,
        )
        assert res_err.status_code == 200

        # Agent 3: Explicit X-Agent-Name header
        custom_headers = {**base_mcp_headers, "X-Agent-Name": "Research Bot"}
        res_custom = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_chats", "arguments": {"limit": 10}}},
            headers=custom_headers,
        )
        assert res_custom.status_code == 200

        # Direct localhost viewer requires NO login!
        local_headers = {"Host": "127.0.0.1:8765"}
        page = client.get("/logs", headers=local_headers)
        assert page.status_code == 200
        assert "WhatsApp MCP · Activity Log" in page.text
        assert "Per-Agent Breakdown" in page.text

        # Stats API returns accurate overview + per-agent breakdown
        stats_res = client.get("/api/logs/stats?hours=24", headers=local_headers)
        assert stats_res.status_code == 200
        stats = stats_res.json()
        assert stats["overview"]["total_calls"] == 5
        assert stats["overview"]["ok_calls"] == 4
        assert stats["overview"]["error_calls"] == 1
        assert stats["overview"]["active_agents"] == 3
        assert len(stats["timeline"]) == 24

        by_name = {a["agent_name"]: a for a in stats["agents"]}
        assert set(by_name.keys()) == {"Cursor", "Claude", "Research Bot"}
        assert by_name["Cursor"]["agent_source"] == "mcp_client_info"
        assert by_name["Cursor"]["calls"] == 2
        assert by_name["Cursor"]["meta"]["mcp_client_version"] == "2.1.0"
        assert by_name["Claude"]["agent_source"] == "user_agent"
        assert by_name["Claude"]["calls"] == 2
        assert by_name["Claude"]["error_calls"] == 1
        assert by_name["Research Bot"]["agent_source"] == "header"
        assert by_name["Research Bot"]["calls"] == 1

        # Filtering by agent_id, status, and full-text query
        claude_id = by_name["Claude"]["agent_id"]
        claude_events = client.get(f"/api/logs?agent_id={claude_id}", headers=local_headers).json()
        assert claude_events["total"] == 2

        err_events = client.get("/api/logs?status=error", headers=local_headers).json()
        assert err_events["total"] == 1
        assert err_events["events"][0]["action"] == "get_chat_info"

        search_events = client.get("/api/logs?q=Beach+photo", headers=local_headers).json()
        assert search_events["total"] == 1
        assert search_events["events"][0]["action"] == "get_media"
        # Ensure raw base64 blob was NOT bloated into SQLite response JSON
        assert "preview_omitted" in json.dumps(search_events["events"][0]["response"])

        # Media preview endpoint serves JPEG for image message and 404 for PDF
        img_prev = client.get("/api/logs/media/1001", headers=local_headers)
        assert img_prev.status_code == 200
        assert img_prev.headers["content-type"] == "image/jpeg"
        assert img_prev.content.startswith(b"\xff\xd8\xff")
        assert client.get("/api/logs/media/1005", headers=local_headers).status_code == 404

        # Export JSON endpoint
        exp = client.get("/api/logs/export", headers=local_headers)
        assert exp.status_code == 200
        assert len(exp.json()) == 5

        # Clear requires CSRF header
        assert client.post("/api/logs/clear", headers=local_headers).status_code == 403
        cleared = client.post(
            "/api/logs/clear",
            headers={**local_headers, "X-Requested-With": "whatsapp-mcp-viewer"},
        )
        assert cleared.status_code == 200
        assert cleared.json()["deleted"] == 5
        assert client.get("/api/logs", headers=local_headers).json()["total"] == 0


def test_audit_viewer_remote_auth_and_oauth_agent_attribution(
    sample_whatsapp_dir: Path, tmp_path: Path
) -> None:
    public_url = "https://my-wa.ngrok-free.app"
    password = "viewer-passphrase-99"
    provider = LocalOAuthProvider(
        public_url=public_url,
        password=password,
        state_db_path=tmp_path / "oauth_audit.sqlite",
    )
    audit_path = tmp_path / "oauth_audit_log.sqlite"
    mcp, _ = create_server(
        db_dir=sample_whatsapp_dir,
        oauth_provider=provider,
        audit_log_path=audit_path,
    )
    app = build_http_app(
        mcp,
        transport="streamable-http",
        public_url=public_url,
        stateless_http=True,
    )

    remote_headers = {
        "Host": "my-wa.ngrok-free.app",
        "X-Forwarded-For": "198.51.100.42",
        "X-Forwarded-Proto": "https",
    }

    with TestClient(app, base_url=public_url, client=("127.0.0.1", 51234)) as client:
        # 1. Complete OAuth flow as "ChatGPT"
        reg = client.post(
            "/register",
            json={
                "client_name": "ChatGPT",
                "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
            },
            headers=remote_headers,
        )
        assert reg.status_code == 201
        creds = reg.json()
        verifier = "audit-test-pkce-verifier-string-1234567890"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

        auth = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": creds["client_id"],
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s1",
            },
            headers=remote_headers,
            follow_redirects=False,
        )
        approve_url = auth.headers["location"].replace(public_url, "")
        page = client.get(approve_url, headers=remote_headers)
        req_id = re.search(r'name="req" value="([^"]+)"', page.text).group(1)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        approved = client.post(
            "/oauth/approve",
            data={"req": req_id, "csrf": csrf, "password": password, "decision": "approve"},
            headers=remote_headers,
            follow_redirects=False,
        )
        code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
        tok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "code_verifier": verifier,
            },
            headers=remote_headers,
        ).json()

        # 2. ChatGPT calls search_messages via OAuth Bearer token
        call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search_messages", "arguments": {"query": "dinner"}},
            },
            headers={
                **remote_headers,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {tok['access_token']}",
            },
        )
        assert call.status_code == 200

        # 3. Human UIs are localhost-only — not published on the public tunnel
        assert client.get("/logs", headers=remote_headers).status_code == 404
        assert client.get("/api/logs", headers=remote_headers).status_code == 404
        assert client.get("/", headers=remote_headers).status_code == 404
        assert client.get("/browse", headers=remote_headers).status_code == 404

        # 4. Localhost activity log still sees ChatGPT identified via OAuth
        stats = client.get("/api/logs/stats", headers={"Host": "127.0.0.1:8765"}).json()
        assert stats["overview"]["total_calls"] == 1
        assert stats["agents"][0]["agent_name"] == "ChatGPT"
        assert stats["agents"][0]["agent_source"] == "oauth"
        assert stats["agents"][0]["meta"]["redirect_host"] == "chatgpt.com"


@pytest.mark.parametrize("audit_enabled", [True, False])
def test_viewer_navigation_is_consistent_on_every_page(sample_whatsapp_dir: Path, audit_enabled: bool) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir, enable_audit_log=audit_enabled)
    app = build_http_app(mcp, api_key=None, public_url=None)
    paths = ["/", "/browse", "/media", "/logs", "/errors"]
    if not audit_enabled:
        paths.remove("/logs")
    with TestClient(app, client=("127.0.0.1", 55555), base_url="http://127.0.0.1:8765") as client:
        for path in paths:
            page = client.get(path)
            assert page.status_code == 200
            assert '<link rel="stylesheet" href="/static/common.css"' in page.text
            header = page.text.split('<header class="viewer-header">', 1)[1].split("</header>", 1)[0]
            nav = header.split('<nav class="topnav"', 1)[1].split("</nav>", 1)[0]
            assert re.findall(r'<a href="([^"]+)"', nav) == paths
            assert nav.count('aria-current="page"') == 1
            assert f'href="{path}" aria-current="page"' in nav
            assert "Sign out" not in nav
            assert 'id="themeBtn"' in nav
            assert '<script src="/static/theme.js"></script>' in page.text
            assert "rangeSeg" not in header


def test_browse_ui_tools(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir)
    app = build_http_app(mcp, api_key=None, public_url=None)

    with TestClient(app, client=("127.0.0.1", 55555)) as client:
        home = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert home.status_code == 200
        assert "Dashboard" in home.text
        assert "System health" in home.text
        assert 'class="health-item' in home.text
        assert "WhatsApp Desktop database" not in home.text
        assert "How it works" in home.text
        assert 'href="/browse"' in home.text
        assert 'href="/logs"' in home.text
        assert 'href="/health"' not in home.text
        assert "Recent AI activity" not in home.text
        assert 'href="#connect"' not in home.text
        assert home.text.count("Connect a cloud AI app") == 1
        assert 'id="connect"' in home.text
        assert re.findall(r'<a class="dest-card" href="([^"]+)"', home.text) == [
            "/browse", "/media", "/logs", "#how",
        ]
        assert '<script src="/static/home.js"></script>' in home.text
        assert "<!--" not in home.text.split("<body", 1)[1]

        page = client.get("/browse", headers={"Host": "127.0.0.1:8765"})
        assert page.status_code == 200
        assert "WhatsApp MCP · Browse" in page.text
        assert '<script src="/static/browse.js"></script>' in page.text
        assert '<script src="/static/chat-list.js"></script>' in page.text
        assert '<link rel="stylesheet" href="/static/chat-list.css" />' in page.text
        assert "<!--" not in page.text.split("<body", 1)[1].split("<header", 1)[0]
        csp = page.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src", 1)[1].split(";")[0]
        assert "media-src 'self'" in csp and "frame-src 'self'" in csp

        # UI assets are served from the package; anything else under /static is 404.
        js = client.get("/static/browse.js", headers={"Host": "127.0.0.1:8765"})
        assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
        theme_js = client.get("/static/theme.js", headers={"Host": "127.0.0.1:8765"})
        assert theme_js.status_code == 200 and "wa_mcp_theme" in theme_js.text
        css = client.get("/static/common.css", headers={"Host": "127.0.0.1:8765"})
        assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
        assert '[data-theme="light"]' in css.text
        for bad_name in ("browse.html", "..%2Fserver.py", ".hidden.js", "missing.js"):
            assert client.get(f"/static/{bad_name}", headers={"Host": "127.0.0.1:8765"}).status_code == 404

        catalog = client.get("/api/browse/catalog", headers={"Host": "127.0.0.1:8765"}).json()
        tool_ids = {t["id"] for t in catalog["tools"]}
        from whatsapp_mcp.renderers import RENDERERS

        assert tool_ids == set(RENDERERS) | {"digest_media"}
        assert "deep_search" not in tool_ids

        chats = client.post(
            "/api/browse/tool",
            headers={
                "Host": "127.0.0.1:8765",
                "X-Requested-With": "whatsapp-mcp-viewer",
                "Content-Type": "application/json",
            },
            json={"name": "list_chats", "arguments": {"limit": 10, "chat_type": "all"}},
        )
        assert chats.status_code == 200
        body = chats.json()
        assert body["name"] == "list_chats"
        assert body["result"]["total"] == 4
        assert 'Group chat name: "Weekend Trip"' in body["agent_texts"][0]
        assert _chat_rows(body["result"])[0]["messages"][-1]["text"] == "Bringing snacks"

        following = client.post(
            "/api/browse/tool",
            headers={"Host": "127.0.0.1:8765", "X-Requested-With": "whatsapp-mcp-viewer"},
            json={"name": "list_chats", "arguments": {"limit": 2, "offset": 2, "include_preview": False}},
        ).json()["result"]
        assert [row["chat_id"] for row in _chat_rows(following)] == [2, 5]
        assert following["next_offset"] is None and "message_columns" not in following

        search = client.post(
            "/api/browse/tool",
            headers={
                "Host": "127.0.0.1:8765",
                "X-Requested-With": "whatsapp-mcp-viewer",
                "Content-Type": "application/json",
            },
            json={"name": "search_messages", "arguments": {"query": "dinner"}},
        )
        assert search.status_code == 200
        sbody = search.json()
        assert sbody["result"]["count"] == 1
        assert sbody["result"]["messages"][0]["message_id"] == 101

        # Missing CSRF-ish header rejected
        bad = client.post(
            "/api/browse/tool",
            headers={"Host": "127.0.0.1:8765", "Content-Type": "application/json"},
            json={"name": "list_chats", "arguments": {}},
        )
        assert bad.status_code == 403

        # Media preview for an image message
        media = client.post(
            "/api/browse/tool",
            headers={
                "Host": "127.0.0.1:8765",
                "X-Requested-With": "whatsapp-mcp-viewer",
                "Content-Type": "application/json",
            },
            json={"name": "get_media", "arguments": {"message_id": 102}},
        )
        assert media.status_code == 200
        assert "#102 Me: Sunset" in media.json()["agent_texts"][0]
        assert media.json()["arguments"]["include_image_content"] is False
        mbody = media.json()["result"]
        assert media.json()["source"]["media_metadata"] == mbody["media"]
        assert mbody["preview_url"].startswith("/api/browse/media/102")
        preview = client.get(mbody["preview_url"], headers={"Host": "127.0.0.1:8765"})
        assert preview.status_code == 200
        assert preview.content == b"fake-jpeg"
        assert preview.headers["content-disposition"].startswith("inline")
        # Streamed from disk with byte-range support (needed for video seeking in Safari).
        partial = client.get(mbody["preview_url"], headers={"Host": "127.0.0.1:8765", "Range": "bytes=0-3"})
        assert partial.status_code == 206
        assert partial.content == b"fake"
        download = client.get(mbody["download_url"], headers={"Host": "127.0.0.1:8765"})
        assert download.headers["content-disposition"].startswith("attachment")

        # Errors are reported without server tracebacks.
        err = client.post(
            "/api/browse/tool",
            headers={
                "Host": "127.0.0.1:8765",
                "X-Requested-With": "whatsapp-mcp-viewer",
                "Content-Type": "application/json",
            },
            json={"name": "get_messages", "arguments": {"chat_id": 99999}},
        )
        assert err.status_code == 400
        assert set(err.json()) == {"error", "duration_ms"}
        assert "Traceback" not in err.text

        # Browse calls run through the MCP tools and land in the audit log under the viewer identity.
        events = mcp.audit_logger.list_events(agent_id="viewer:browse", limit=50)["events"]
        actions = {e["action"] for e in events}
        summaries = {e["response_summary"] for e in events if e["action"] == "list_chats"}
        assert summaries == {"2 chats (of 4)", "4 chats (of 4)"}
        assert {"list_chats", "search_messages", "get_media", "get_messages"} <= actions
        assert all(e["agent_name"] == "Browse UI (local)" for e in events)


def test_errors_view_restores_manual_control_after_automatic_recovery(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir)
    app = build_http_app(mcp, api_key=None, public_url=None)
    digester = mcp.media_digester
    digester.worker._log_digest_error(102, "OpenRouter HTTP 413: Provider error")
    with TestClient(app, client=("127.0.0.1", 55555), base_url="http://127.0.0.1:8765") as client:
        error, = client.get("/api/errors").json()["items"]
        assert "upload limit" in error["summary"] and error["handled_by"] is None
        digester.store.put({
            "message_id": 102, "kind": "image", "model": digester.config.model, "content_hash": "test",
            "short_rendered": "Sunset", "long_rendered": "A red sunset over the sea.",
        })
        assert client.get("/api/errors").json()["items"] == []
        resolved, = client.get("/api/errors?handled=handled").json()["items"]
        assert resolved["id"] == error["id"] and resolved["handled_by"] == "digest"
        assert "HTTP 413" in resolved["detail"]
        for handled in (False, True):
            response = client.post(
                "/api/errors/handled",
                headers={"X-Requested-With": "whatsapp-mcp-viewer"},
                json={"id": error["id"], "handled": handled},
            )
            assert response.status_code == 200
            current, = client.get("/api/errors?handled=all").json()["items"]
            assert current["handled"] is handled
            assert current["handled_by"] == ("manual" if handled else None)


def test_standalone_viewer_localhost_only(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    audit = AuditLogger(db_path=tmp_path / "standalone.sqlite")
    repo = WhatsAppRepository(db_dir=sample_whatsapp_dir)
    app = build_standalone_viewer_app(audit, repo=repo)

    with TestClient(app, client=("127.0.0.1", 55555)) as client:
        # Localhost allowed
        r = client.get("/logs", headers={"Host": "127.0.0.1:8765"})
        assert r.status_code == 200
        assert "WhatsApp MCP · Activity Log" in r.text
        nav = r.text.split('<nav class="topnav"', 1)[1].split("</nav>", 1)[0]
        assert re.findall(r'<a href="([^"]+)"', nav) == ["/", "/logs"]

        # Proxy/remote rejected (human UIs are localhost-only)
        r_remote = client.get(
            "/logs",
            headers={"Host": "evil.example.com", "X-Forwarded-For": "203.0.113.1"},
        )
        assert r_remote.status_code == 404

        # Without an MCP server to run tools through, /browse is not mounted.
        assert client.get("/browse", headers={"Host": "127.0.0.1:8765"}).status_code == 404


def test_standalone_viewer_browse_runs_audited_tools(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    audit = AuditLogger(db_path=tmp_path / "standalone.sqlite")
    mcp, repo = create_server(db_dir=sample_whatsapp_dir, audit_logger=audit)
    app = build_standalone_viewer_app(audit, repo=repo, mcp=mcp)

    with TestClient(app, client=("127.0.0.1", 55555)) as client:
        local = {"Host": "127.0.0.1:8765"}
        assert client.get("/", headers=local).status_code == 200
        assert client.get("/static/logs.js", headers=local).status_code == 200
        r = client.post(
            "/api/browse/tool",
            headers={**local, "X-Requested-With": "whatsapp-mcp-viewer"},
            json={"name": "search_messages", "arguments": {"query": "cabin", "mode": "like"}},
        )
        assert r.status_code == 200
        assert r.json()["result"]["count"] == 1
    assert audit.list_events(agent_id="viewer:browse")["total"] == 1


def test_home_dashboard_cloud_agent_copy_fields(sample_whatsapp_dir: Path, tmp_path: Path) -> None:
    public_url = "https://wa.example.com"
    password = "dashboard-passphrase-ok"
    provider = LocalOAuthProvider(
        public_url=public_url,
        password=password,
        state_db_path=tmp_path / "home_oauth.sqlite",
    )
    mcp, _ = create_server(db_dir=sample_whatsapp_dir, oauth_provider=provider)
    app = build_http_app(mcp, public_url=public_url)
    remote = {"Host": "wa.example.com", "X-Forwarded-For": "203.0.113.9"}

    with TestClient(app, client=("127.0.0.1", 55555)) as client:
        local = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert local.status_code == 200
        assert "Dashboard" in local.text
        assert "System health" in local.text
        assert "Cloud sign-in" in local.text
        assert local.text.count("Connect a cloud AI app") == 1
        assert "Recent AI activity" not in local.text
        assert 'href="#connect"' not in local.text
        assert "How it works" in local.text
        assert 'data-copy="whatsapp"' in local.text
        assert 'data-copy="https://wa.example.com/mcp"' in local.text
        assert f'data-copy="{password}"' in local.text
        assert "Copy" in local.text
        assert 'href="/browse"' in local.text and 'href="/media"' in local.text and 'href="/logs"' in local.text
        assert 'href="/health"' not in local.text

        # Public tunnel must not expose the human dashboard (copy fields stay on localhost).
        assert client.get("/", headers=remote).status_code == 404
        assert client.get("/logs", headers=remote).status_code == 404
        assert client.get("/browse", headers=remote).status_code == 404
        assert client.get("/media", headers=remote).status_code == 404
        assert client.get("/errors", headers=remote).status_code == 404
        assert client.get("/static/home.js", headers=remote).status_code == 404


def test_human_ui_not_published_on_tunnel(sample_whatsapp_dir: Path) -> None:
    mcp, _ = create_server(db_dir=sample_whatsapp_dir, viewer_api_key="correct-horse-battery")
    app = build_http_app(mcp, api_key=None, public_url=None)
    remote = {"Host": "tunnel.example.com", "X-Forwarded-For": "203.0.113.9"}
    local = {"Host": "127.0.0.1:8765"}

    with TestClient(app, client=("127.0.0.1", 55555)) as client:
        assert client.get("/", headers=local).status_code == 200
        assert client.get("/browse", headers=local).status_code == 200
        assert client.get("/media", headers=local).status_code == 200
        assert "Downloaded photos" in client.get("/media", headers=local).text
        assert "Stickers" in client.get("/media", headers=local).text
        assert client.get("/errors", headers=local).status_code == 200
        assert client.get("/api/errors", headers=local).json()["items"] == []
        assert client.get("/logs", headers=local).status_code == 200
        logs_page = client.get("/logs", headers=local).text
        assert "Activity Timeline" in logs_page
        assert "Accessed Media" not in logs_page
        media = client.get("/api/media", headers=local)
        assert media.status_code == 200
        assert "items" in media.json()

        for path in ("/", "/browse", "/media", "/api/media", "/errors", "/api/errors", "/logs", "/logs/login", "/api/browse/catalog", "/api/logs", "/static/home.js"):
            assert client.get(path, headers=remote).status_code == 404

        api = client.post(
            "/api/browse/tool",
            headers={**remote, "X-Requested-With": "whatsapp-mcp-viewer"},
            json={"name": "list_chats", "arguments": {}},
        )
        assert api.status_code == 404


def _make_synthetic_png(width: int, height: int, *, noisy: bool = False) -> bytes:
    """Create a valid RGB PNG of arbitrary dimensions using stdlib only (no Pillow)."""
    import random
    import struct
    import zlib

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    rng = random.Random(42) if noisy else None
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0
        if rng is not None:
            raw_rows.extend(rng.randbytes(width * 3))
        else:
            row_val = (y * 7) % 256
            raw_rows.extend(bytes([(x * 3 + row_val) % 256 for x in range(width * 3)]))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


@pytest.mark.anyio
async def test_signed_media_urls_permanent_revocable_and_audited(
    sample_whatsapp_dir: Path, tmp_path: Path
) -> None:
    # Overwrite sample photo with valid PNG bytes
    png_bytes = _make_synthetic_png(64, 64)
    photo_path = sample_whatsapp_dir / "Message" / "Media" / "alice" / "photo.jpg"
    photo_path.write_bytes(png_bytes)

    public_url = "https://wa-media-test.ngrok-free.app"
    key_file = tmp_path / "media_signing.key"
    audit_db = tmp_path / "media_audit.sqlite"
    signer = MediaURLSigner(public_url=public_url, key_path=key_file, ttl_seconds=0)

    mcp, _ = create_server(
        db_dir=sample_whatsapp_dir,
        media_signer=signer,
        audit_log_path=audit_db,
    )
    app = build_http_app(
        mcp,
        transport="streamable-http",
        api_key="test-api-key",
        public_url=public_url,
        allow_any_host=True,
    )

    # The signed link appears exactly once in the agent text.
    call_res = await _media_with_source(mcp, {"message_id": 102})
    assert not call_res.is_error
    meta = call_res.structured_content["media_metadata"]
    assert meta["status"] == "ok"
    assert "media_url" in meta
    assert "media_url_expires_at" not in meta  # indefinite!
    assert call_res.content[0].text.count(meta["media_url"]) == 1
    assert "Display now: ![" in call_res.content[0].text
    assert str(photo_path) not in call_res.content[0].text

    signed_url = meta["media_url"]
    content_hash = meta["content_hash"]
    parsed = urlparse(signed_url)
    assert parsed.path.startswith(f"/media/h/{content_hash}/")
    sig_segment = parsed.path.split("/")[4]

    with TestClient(app, base_url=public_url, client=("127.0.0.1", 55555)) as client:
        # 2. Signed URL serves exact untouched original bytes without Bearer auth
        r = client.get(
            parsed.path,
            headers={
                "Host": "wa-media-test.ngrok-free.app",
                "User-Agent": "OpenAI-Image-Proxy/1.0",
                "X-Forwarded-For": "198.51.100.77",
            },
        )
        assert r.status_code == 200
        assert r.content == png_bytes
        assert r.headers["content-security-policy"] == "default-src 'none'"
        assert r.headers["cache-control"] == "private, no-cache"
        assert r.headers["etag"] == f'"{content_hash}"'
        assert r.headers["x-content-type-options"] == "nosniff"

        # 2b. Conditional ETag request returns 304 Not Modified while active
        r_304 = client.get(
            parsed.path,
            headers={
                "Host": "wa-media-test.ngrok-free.app",
                "If-None-Match": f'"{content_hash}"',
            },
        )
        assert r_304.status_code == 304

        # 3. HEAD request works with Content-Length and empty body
        r_head = client.head(parsed.path, headers={"Host": "wa-media-test.ngrok-free.app"})
        assert r_head.status_code == 200
        assert r_head.content == b""
        assert int(r_head.headers["content-length"]) == len(png_bytes)

        # 4. Tampered signature or wrong content hash -> 403
        assert client.get(f"/media/h/{content_hash}/tampered-sig/photo.png").status_code == 403
        other_hash = "0" * 64
        assert client.get(f"/media/h/{other_hash}/{sig_segment}/photo.png").status_code == 403
        assert client.get("/media/102/tampered-sig/photo.png").status_code == 403

        # 5. Audit log recorded media_url_fetch without leaking signature, and gallery aggregates it
        events = client.get(
            "/api/logs?media_only=1", headers={"Host": "127.0.0.1:8765"}
        ).json()
        actions = [e["action"] for e in events["events"]]
        assert "media_url_fetch" in actions
        assert "get_media" in actions
        fetch_ev = next(e for e in events["events"] if e["action"] == "media_url_fetch")
        assert fetch_ev["agent_name"] == "OpenAI Image Proxy"
        assert sig_segment not in json.dumps(fetch_ev)

        gallery = client.get(
            "/api/logs/media-gallery", headers={"Host": "127.0.0.1:8765"}
        ).json()
        assert len(gallery["items"]) == 1
        item = gallery["items"][0]
        assert item["message_id"] == 102
        assert item["content_hash"] == content_hash
        assert item["tool_calls"] == 1
        assert item["url_fetches"] == 1
        assert item["media_url"] == signed_url

    # 6. Simulate server restart: new signer + same audit_db & key_file STILL validates signed_url!
    signer2 = MediaURLSigner(public_url=public_url, key_path=key_file, ttl_seconds=0)
    audit2 = AuditLogger(audit_db)
    mcp2, _ = create_server(db_dir=sample_whatsapp_dir, media_signer=signer2, audit_logger=audit2)
    app2 = build_http_app(mcp2, transport="streamable-http", public_url=public_url, allow_any_host=True)
    with TestClient(app2, base_url=public_url) as client2:
        assert client2.get(parsed.path).status_code == 200

        # 7. Rotating key immediately invalidates prior signed URLs
        signer2.reset_key()
        assert client2.get(parsed.path).status_code == 403


def test_signed_media_url_expiry(tmp_path: Path) -> None:
    signer = MediaURLSigner(
        public_url="https://example.ngrok-free.app",
        key_path=tmp_path / "exp.key",
        ttl_seconds=60,
    )
    url, exp_iso = signer.mint_url(message_id=42, filename="pic.jpg", mime_type="image/jpeg")
    assert exp_iso is not None
    parsed = urlparse(url)
    sig = parsed.path.split("/")[3]
    exp = int(parse_qs(parsed.query)["exp"][0])

    ok, err = signer.verify(message_id=42, sig=sig, exp=exp)
    assert ok and err is None

    # Missing exp rejected when ttl_seconds > 0
    ok_no_exp, _ = signer.verify(message_id=42, sig=sig, exp=None)
    assert not ok_no_exp

    # Expired timestamp rejected
    past_sig = signer._compute_sig(message_id=42, thumbnail=False, exp=1000)
    ok_past, reason = signer.verify(message_id=42, sig=past_sig, exp=1000)
    assert not ok_past and reason == "Media URL has expired"


@pytest.mark.anyio
async def test_get_media_vision_preview_resize_and_options(
    sample_whatsapp_dir: Path, tmp_path: Path
) -> None:
    import shutil

    # Create a realistic high-entropy 1000x800 PNG (~2.4 MB < 5 MiB) so sips downscales it cleanly
    large_png = _make_synthetic_png(1000, 800, noisy=True)
    photo_path = sample_whatsapp_dir / "Message" / "Media" / "alice" / "photo.jpg"
    photo_path.write_bytes(large_png)

    signer = MediaURLSigner(
        public_url="https://wa-resize-test.ngrok-free.app",
        key_path=tmp_path / "resize.key",
    )
    mcp, _ = create_server(db_dir=sample_whatsapp_dir, media_signer=signer, enable_audit_log=False)

    # Default get_media downscales inline vision preview (when sips is available on macOS)
    res_preview = await _media_with_source(mcp, {"message_id": 102, "max_dimension": 640})
    meta_preview = res_preview.structured_content["media_metadata"]
    assert len(res_preview.content) == 2
    assert res_preview.content[1].type == "image"
    if shutil.which("sips"):
        assert meta_preview["inline_preview_resized"] is True
        assert meta_preview["inline_preview_bytes"] < len(large_png)
        decoded_preview = base64.b64decode(res_preview.content[1].data)
        assert len(decoded_preview) == meta_preview["inline_preview_bytes"]

    # original_resolution=True returns exact untouched original bytes
    res_orig = await _media_with_source(mcp, {"message_id": 102, "original_resolution": True})
    meta_orig = res_orig.structured_content["media_metadata"]
    assert not meta_orig.get("inline_preview_resized")
    assert base64.b64decode(res_orig.content[1].data) == large_png

    # include_image_content=False returns metadata + media_url only (zero base64!)
    res_meta_only = await _media_with_source(mcp, {"message_id": 102, "include_image_content": False})
    assert len(res_meta_only.content) == 1
    meta_only = res_meta_only.structured_content["media_metadata"]
    assert "media_url" in meta_only

    # The local source retains the path for inspection. It stays out of agent text.
    mcp_local, _ = create_server(db_dir=sample_whatsapp_dir, enable_audit_log=False)
    res_local = await _media_with_source(mcp_local, {"message_id": 102, "original_resolution": True})
    meta_local = res_local.structured_content["media_metadata"]
    assert "media_url" not in meta_local
    assert meta_local["local_path"] == str(photo_path)
    assert str(photo_path) not in res_local.content[0].text
    assert "https://" not in res_local.content[0].text
    assert res_local.content[1].type == "image"


@pytest.mark.anyio
async def test_media_gallery_all_media_download_delete_and_revoke(
    media_whatsapp_dir: Path, tmp_path: Path
) -> None:
    """Verify content-hash dedupe across chats, all-media pagination/filters, download, and always-revoke delete."""
    key_file = tmp_path / "gallery_media.key"
    audit_db = tmp_path / "gallery_audit.sqlite"
    public_url = "https://wa-gallery-test.ngrok-free.app"

    png_bytes = _make_synthetic_png(48, 32)
    photo_path = media_whatsapp_dir / "Message" / "Media" / "alice" / "photo.jpg"
    photo_path.write_bytes(png_bytes)

    # Put the EXACT same photo bytes in a second chat with a different filename (1002 -> mislabeled.jpg)
    dup_photo_path = media_whatsapp_dir / "Message" / "Media" / "alice" / "mislabeled.jpg"
    dup_photo_path.write_bytes(png_bytes)

    signer = MediaURLSigner(public_url=public_url, key_path=key_file, ttl_seconds=0)
    audit_logger = AuditLogger(audit_db)
    mcp, _ = create_server(
        db_dir=media_whatsapp_dir,
        audit_logger=audit_logger,
        media_signer=signer,
    )

    # Access identical photo via TWO different messages (1001 & 1002) -> MUST produce exact same URL!
    res_img1 = await _media_with_source(mcp, {"message_id": 1001, "original_resolution": True})
    meta_img1 = res_img1.structured_content["media_metadata"]
    res_img2 = await _media_with_source(mcp, {"message_id": 1002, "original_resolution": True})
    meta_img2 = res_img2.structured_content["media_metadata"]

    assert meta_img1["content_hash"] == meta_img2["content_hash"]
    assert meta_img1["media_url"] == meta_img2["media_url"]
    img_hash = meta_img1["content_hash"]
    img_path = urlparse(meta_img1["media_url"]).path

    # Also mint legacy v1 URLs for both message_ids to verify revoking the hash kills legacy URLs too!
    legacy_url_1, _ = signer.mint_url(message_id=1001, filename="photo.jpg", mime_type="image/png")
    legacy_url_2, _ = signer.mint_url(message_id=1002, filename="mislabeled.jpg", mime_type="image/png")
    legacy_path_1 = urlparse(legacy_url_1).path
    legacy_path_2 = urlparse(legacy_url_2).path

    # Also access an audio voice note (1003) and a PDF document (1005)
    res_aud = await _media_with_source(mcp, {"message_id": 1003})
    assert res_aud.structured_content["media_metadata"]["status"] == "ok"

    res_pdf = await _media_with_source(mcp, {"message_id": 1005})
    assert res_pdf.structured_content["media_metadata"]["status"] == "ok"

    app = build_http_app(mcp, transport="streamable-http", public_url=public_url, allow_any_host=True)
    local_hdr = {"Host": "127.0.0.1:8765"}
    csrf_hdr = {"Host": "127.0.0.1:8765", "X-Requested-With": "whatsapp-mcp-viewer"}

    with TestClient(app, base_url=public_url, client=("127.0.0.1", 55555)) as client:
        # 1. Gallery deduplicates 1001 + 1002 into ONE item -> 3 unique items total (photo, audio, pdf)
        page1 = client.get("/api/logs/media-gallery?limit=2&offset=0", headers=local_hdr).json()
        assert page1["total"] == 3
        assert page1["total_all_time"] == 3
        assert page1["has_more"] is True
        assert len(page1["items"]) == 2

        page2 = client.get("/api/logs/media-gallery?limit=2&offset=2", headers=local_hdr).json()
        assert page2["has_more"] is False
        assert len(page2["items"]) == 1

        # 2. Type filter and text query filter
        imgs_only = client.get("/api/logs/media-gallery?type=image", headers=local_hdr).json()
        assert len(imgs_only["items"]) == 1
        img_item = imgs_only["items"][0]
        assert img_item["content_hash"] == img_hash
        assert set(img_item["message_ids"]) == {1001, 1002}
        assert img_item["tool_calls"] == 2

        aud_only = client.get("/api/logs/media-gallery?type=audio", headers=local_hdr).json()
        assert [it["message_id"] for it in aud_only["items"]] == [1003]

        other_only = client.get("/api/logs/media-gallery?type=other", headers=local_hdr).json()
        assert [it["message_id"] for it in other_only["items"]] == [1005]

        q_pdf = client.get("/api/logs/media-gallery?q=report", headers=local_hdr).json()
        assert [it["message_id"] for it in q_pdf["items"]] == [1005]

        # 3. Direct download endpoint works for images AND non-image files (PDF) with attachment disposition
        dl_img = client.get("/api/logs/media/1001?download=1", headers=local_hdr)
        assert dl_img.status_code == 200
        assert dl_img.content == png_bytes
        assert "attachment;" in dl_img.headers["content-disposition"]

        dl_pdf = client.get("/api/logs/media/1005?download=1", headers=local_hdr)
        assert dl_pdf.status_code == 200
        assert dl_pdf.content.startswith(b"%PDF-")
        assert "attachment;" in dl_pdf.headers["content-disposition"]
        assert "report.pdf" in dl_pdf.headers["content-disposition"]

        # Inline preview without ?download=1 still rejects non-image PDFs
        assert client.get("/api/logs/media/1005", headers=local_hdr).status_code == 404

        # 4. Delete requires CSRF header
        no_csrf = client.post("/api/logs/media/delete", json={"content_hash": img_hash}, headers=local_hdr)
        assert no_csrf.status_code == 403

        # 5. One-click delete ALWAYS revokes public URL everywhere (v2 hash URL + ALL legacy v1 URLs + ETag 304!)
        assert client.get(img_path).status_code == 200
        assert client.get(legacy_path_1).status_code == 200
        assert client.get(legacy_path_2).status_code == 200

        del_resp = client.post(
            "/api/logs/media/delete",
            json={"content_hash": img_hash, "message_id": 1001, "label": "photo.jpg"},
            headers=csrf_hdr,
        )
        assert del_resp.status_code == 200
        del_data = del_resp.json()
        assert del_data["deleted_events"] >= 2  # both 1001 and 1002 events removed
        assert del_data["revoked"] is True
        assert img_hash in del_data["revoked_hashes"]
        assert {1001, 1002}.issubset(set(del_data["revoked_message_ids"]))
        assert photo_path.exists() and dup_photo_path.exists()  # original WhatsApp files NEVER deleted!

        # Content-addressed URL returns 403 even with If-None-Match ETag header!
        assert client.get(img_path, headers={"If-None-Match": f'"{img_hash}"'}).status_code == 403
        # Legacy v1 URLs for BOTH 1001 and 1002 also return 403!
        assert client.get(legacy_path_1).status_code == 403
        assert client.get(legacy_path_2).status_code == 403

        # Subsequent get_media on either 1001 or 1002 refuses to mint a public URL while revoked
        res_after = await _media_with_source(mcp, {"message_id": 1002, "original_resolution": True})
        meta_after = res_after.structured_content["media_metadata"]
        assert "media_url" not in meta_after
        assert meta_after.get("media_url_revoked") is True
        assert "link revoked" in res_after.content[0].text
        assert "https://" not in res_after.content[0].text

        # Revoked list reports the revoked hash cleanly
        revoked_list = client.get("/api/logs/media/revoked", headers=local_hdr).json()
        assert [r["content_hash"] for r in revoked_list["items"]] == [img_hash]

        # 6. Restore (unrevoke) re-enables the content-addressed URL & legacy URLs immediately
        unrev = client.post(
            "/api/logs/media/unrevoke",
            json={"content_hash": img_hash},
            headers=csrf_hdr,
        )
        assert unrev.status_code == 200
        assert unrev.json()["unrevoked"] is True
        assert client.get(img_path).status_code == 200
        assert client.get(legacy_path_2).status_code == 200


def test_unified_digest_search_refresh_and_fallback(sample_whatsapp_dir, tmp_path):
    from whatsapp_mcp.digest_store import DigestSource, DigestStore
    from whatsapp_mcp.search_index import MessageSearchIndex

    store = DigestStore(tmp_path / "cache.sqlite")
    source = DigestSource(store.db_path, "test/model")
    index = MessageSearchIndex(tmp_path / "index.sqlite", digests=source)
    repo = WhatsAppRepository(sample_whatsapp_dir, search_index=index)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWAMESSAGE SET ZTEXT=? WHERE Z_PK=101", ("🌻",))
    index.sync(repo.chat_db_path)
    record = _long_only_digest(102)
    record.update(short_rendered="sunflower 🌻", translation="casillero")
    store.put(record)
    for mode in ("auto", "like"):
        for term in ("sunflower", "casillero", "sunset locker", "sunflower locker", "4491"):
            results = repo.search_messages(query=term, mode=mode)
            assert [m["message_id"] for m in results["messages"]] == [102]
        emoji = repo.search_messages(query="🌻", mode=mode)
        assert {m["message_id"] for m in emoji["messages"]} == {101, 102}
    assert store.search_message_ids("kind", model="test/model") == []
    assert store.search_message_ids("sunflower", model="test/model") == [102]
    record.update(short_rendered="rose", long_rendered="updated", translation="")
    store.put(record)
    assert repo.search_messages(query="sunflower")["count"] == 0
    assert repo.search_messages(query="rose", sort="relevance")["count"] == 1
    store.put({**record, "content_hash": "different", "language": "German", "short_rendered": "Lilie"})
    assert store.search_message_ids("rose", model="test/model") == []
    assert repo.search_messages(query="Lilie")["count"] == 1
    index.reconcile(repo.chat_db_path)
    assert repo.search_messages(query="rose")["count"] == 0
    assert repo.search_messages(query="Lilie")["mode"] == "fts"


def test_filter_pagination_after_500_digest_matches(sample_whatsapp_dir, tmp_path):
    from whatsapp_mcp.digest_store import DigestSource, DigestStore
    from whatsapp_mcp.search_index import MessageSearchIndex

    store = DigestStore(tmp_path / "cache.sqlite")
    source = DigestSource(store.db_path, "test/model")
    index = MessageSearchIndex(tmp_path / "idx.sqlite", digests=source)
    repo = WhatsAppRepository(sample_whatsapp_dir, search_index=index)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.executemany(
            """INSERT INTO ZWAMESSAGE(Z_PK,ZMESSAGETYPE,ZCHATSESSION,ZMESSAGEDATE,ZMEDIAITEM)
        VALUES(?,1,?,?,501)""",
            [(mid, 2 if mid == 1501 else 1, mid) for mid in range(1000, 1502)],
        )
    record = _long_only_digest(1000)
    store.put(record)
    for mid in range(1001, 1502):
        store.link(mid, record)
    index.sync(repo.chat_db_path)
    for mode in ("auto", "like"):
        last = repo.search_messages(query="4491", mode=mode, offset=500)
        assert last["count"] == 2 and not last["has_more"]
        target = repo.search_messages(query="4491", chat_id=2, mode=mode)
        assert [m["message_id"] for m in target["messages"]] == [1501]
    assert repo.list_local_media_message_ids(offset=500, limit=1)


def test_removed_and_status_media_are_ignored(sample_whatsapp_dir):
    repo = WhatsAppRepository(sample_whatsapp_dir)
    assert repo.list_local_media_message_ids() == [102]
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWACHATSESSION SET ZREMOVED=1 WHERE Z_PK=1")
        conn.execute("UPDATE ZWAMESSAGE SET ZMESSAGETYPE=1,ZMEDIAITEM=501 WHERE Z_PK=401")
    assert repo.list_local_media_message_ids() == []


def test_chat_language_hint_is_bounded_and_ignores_captions(sample_whatsapp_dir, monkeypatch):
    from whatsapp_mcp import digest_prompts

    repo = WhatsAppRepository(sample_whatsapp_dir)
    observed = []
    monkeypatch.setattr(digest_prompts, "local_language_hint", observed.append)
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.executemany(
            "INSERT INTO ZWAMESSAGE(ZCHATSESSION,ZMESSAGEDATE,ZMESSAGETYPE,ZTEXT) VALUES (1,?,?,?)",
            [(10**10 + i, 0, f"body{i}") for i in range(8)] + [(10**11, 1, "photo caption")],
        )
    repo.chat_language_hint(1)
    assert observed.pop() == "body7 body6 body5 body4 body3"
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWAMESSAGE SET ZTEXT=? WHERE ZTEXT='body7'", ("新的消息" * 500,))
    repo.chat_language_hint(1)
    assert observed.pop() == "新的消息" * 128
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWACHATSESSION SET ZREMOVED=1 WHERE Z_PK=1")
    repo.chat_language_hint(1)
    assert observed.pop() == ""


def test_local_readiness_checks_database_not_just_file(sample_whatsapp_dir, tmp_path):
    mcp, repo = create_server(db_dir=sample_whatsapp_dir, audit_log_path=tmp_path / "audit.sqlite")
    app = build_http_app(mcp, api_key=None, public_url=None)
    with TestClient(app, client=("127.0.0.1", 55555), base_url="http://127.0.0.1:8765") as web:
        ready = web.get("/api/ready")
        assert ready.status_code == 200 and ready.json() == {"status": "ok"}
        assert ready.headers["cache-control"] == "no-store"
        assert web.get("/api/ready", headers={"x-forwarded-for": "203.0.113.7"}).status_code == 404
        with sqlite3.connect(repo.chat_db_path) as conn:
            conn.execute("DROP TABLE ZWACHATSESSION")
        assert web.get("/health").status_code == 200
        failed = web.get("/api/ready")
        assert failed.status_code == 503 and failed.json() == {"status": "unavailable"}


def test_stalled_access_probe_does_not_pile_up(sample_whatsapp_dir, monkeypatch):
    import threading

    from whatsapp_mcp import home_ui

    repo = WhatsAppRepository(sample_whatsapp_dir)
    started = threading.Event()
    release = threading.Event()
    original = home_ui._probe_chat_db
    calls = []

    def blocked(path):
        calls.append(path)
        started.set()
        release.wait(3)
        return original(path)

    monkeypatch.setattr(home_ui, "_probe_chat_db", blocked)
    try:
        assert home_ui._probe_db_and_stats(repo, timeout=0.05, include_stats=False)[0].level == "warn"
        assert started.wait(1)
        assert home_ui._probe_db_and_stats(repo, timeout=0.05, include_stats=False)[0].level == "warn"
        assert calls == [repo.chat_db_path]
    finally:
        release.set()
    for _ in range(100):
        if str(repo.chat_db_path) not in home_ui._db_probe_in_flight:
            break
        time.sleep(0.01)
    assert home_ui._probe_db_and_stats(repo, include_stats=False)[0].level == "ok"


def test_update_earlier_digest_from_media_page(sample_whatsapp_dir, tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import MagicMock

    from whatsapp_mcp.openrouter import ChatCompletionResult

    cache = tmp_path / "viewer-digests.db"
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_DB", str(cache))
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_BACKGROUND", "0")
    mcp, repo = create_server(db_dir=sample_whatsapp_dir)
    client = MagicMock(configured=True)
    mcp.media_digester.client = client
    with sqlite3.connect(cache) as db:
        db.executescript("""
            CREATE TABLE digests(message_id INTEGER, model TEXT, prompt_version INTEGER,
                short_rendered TEXT, long_rendered TEXT);
            INSERT INTO digests VALUES (102,'test/old',7,'Saved image','Archived caption');
        """)
    app = build_http_app(mcp, api_key=None, public_url=None)
    with TestClient(app, client=("127.0.0.1", 55555), base_url="http://127.0.0.1:8765") as web:
        def photo():
            return web.get("/api/media?type=image").json()["items"][0]

        before = photo()
        assert before["digest"] is None
        assert before["digest_status"] is None
        assert before["previous_digests"][0]["short"] == "Saved image"
        assert repo.search_messages(query="Archived caption")["count"] == 0
        digester = mcp.media_digester
        with monkeypatch.context() as overrides:
            overrides.setattr(digester, "config", replace(digester.config, max_bytes=1))
            assert photo()["digest_status"] == "too_large"
        digester.store.skip(102, digester.config.model, "failed", retry_after=time.time() + 60)
        assert photo()["digest_status"] == "retry_later"
        args = {"name": "digest_media", "arguments": {"message_id": 102}}
        assert web.post("/api/browse/tool", json=args).status_code == 403
        client.chat.assert_not_called()
        result = {"kind": "image", "languages": ["English"], "short": "New photo",
                  "long": "Ferry timetable", "translation": ""}
        client.chat.return_value = ChatCompletionResult(json.dumps(result), "test/new", 32, 9, 0.001, 26, "stop")
        headers = {"X-Requested-With": "whatsapp-mcp-viewer"}
        response = web.post("/api/browse/tool", json=args, headers=headers)
        assert response.json()["result"]["status"] == "digested"
        assert web.post("/api/browse/tool", json=args, headers=headers).json()["result"]["status"] == "cached"
        assert photo()["digest"]["short"] == "New photo"
        assert photo()["digest_status"] is None
        assert photo()["previous_digests"] == before["previous_digests"]
        assert repo.search_messages(query="Ferry timetable")["count"] == 1
        client.chat.assert_called_once()


def test_summary_language_round_trip_without_chat_upload(sample_whatsapp_dir, tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from whatsapp_mcp.openrouter import ChatCompletionResult

    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_DB", str(tmp_path / "digests.db"))
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_MODEL", "alias")
    monkeypatch.setenv("WHATSAPP_MCP_DIGEST_BACKGROUND", "1")
    mcp, repo = create_server(
        db_dir=sample_whatsapp_dir, search_index_path=tmp_path / "fts.db", audit_log_path=tmp_path / "audit.db"
    )
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute(
            "UPDATE ZWAMESSAGE SET ZTEXT=? WHERE ZCHATSESSION=1 AND ZMESSAGETYPE=0",
            ("明天和朋友一起去散步吧。不要上传这句话。" * 100,),
        )
    d = mcp.media_digester
    client = MagicMock()
    client.configured = True
    d.client = client
    client.chat.return_value = ChatCompletionResult(
        text=json.dumps(
            dict(
                kind="image",
                languages=["Chinese", "English"],
                short="咖啡收据",
                long="Cafe receipt. Total $12",
                translation="咖啡收据。合计 12 美元",
            )
        ),
        model="provider/model",
        tokens_in=5,
        tokens_out=20,
        cost_usd=0.01,
        latency_ms=1,
        finish_reason="stop",
    )
    assert d.scan_once()["digested"] == 1
    assert d.scan_once()["status"] == "idle"
    assert client.chat.call_count == 1
    messages = client.chat.call_args.kwargs["messages"]
    assert "Chinese" in messages[0]["content"]
    assert "不要上传" not in str(messages)
    assert "Sunset at" not in str(messages)
    repo.search_index.sync(repo.chat_db_path)
    match = repo.search_messages(query="receipt")
    assert match["mode"] == "fts"
    enriched = d.attach_to_result(match, include_long=True)["messages"][0]["media"]
    assert enriched["digest"] == "咖啡收据" and "12 美元" in enriched["digest_detail"]
    app = build_http_app(mcp, api_key=None, public_url=None)
    with TestClient(app, client=("127.0.0.1", 55555), base_url="http://127.0.0.1:8765") as web:
        item = web.get("/api/media?type=image").json()["items"][0]["digest"]
        assert item["language"] == "Chinese" and item["model"] == "provider/model"
        assert item["prompt"] == messages[0]["content"]
        assert item["configured_model"] == "alias"
        assert item["languages"] == ["Chinese", "English"]
        logs_page = web.get("/logs").text
        assert "Activity Timeline" in logs_page
        assert "Accessed Media" not in logs_page
        assert "revokedPillBtn" in logs_page
        assert "deleteAndRevokeMedia" in web.get("/static/logs.js").text
    assert client.chat.call_count == 1


def test_xlsx_keeps_sheet_names_sparse_cells_and_precision():
    from whatsapp_mcp.db import _extract_ooxml_text

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "xl/workbook.xml",
            '<workbook xmlns:r="rels"><sheets><sheet name="预算" r:id="rId3"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships><Relationship Id="rId3" Target="worksheets/sheet2.xml"/></Relationships>',
        )
        z.writestr(
            "xl/worksheets/sheet2.xml",
            '<worksheet><row><c r="A2"><v>12.340</v></c><c r="D2"><v>42</v></c></row></worksheet>',
        )
    extracted = _extract_ooxml_text(
        buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "预算" in extracted and "A2=12.340\tD2=42" in extracted


def test_text_only_mcp_round_trip_and_audit(sample_whatsapp_dir: Path) -> None:
    """Follow a chat, sender and media ID over HTTP and compare every tool with its saved call."""
    from whatsapp_mcp.renderers import RENDERERS

    mcp, repo = create_server(db_dir=sample_whatsapp_dir, enable_search_index=False)
    mcp.media_digester.store.put({
        "message_id": 102, "kind": "image", "model": mcp.media_digester.config.model, "content_hash": "abc",
        "language": "English", "short_rendered": "A red sunset", "long_rendered": "A red sunset near the harbor.",
    })
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK=103")
    app = build_http_app(mcp, stateless_http=True, api_key="fixture-key", allow_any_host=True)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 12345)) as client:
        def rpc(method, **params):
            res = client.post(
                "/mcp", headers={"Accept": "application/json, text/event-stream", "Authorization": "Bearer fixture-key"},
                json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params},
            )
            assert res.status_code == 200
            if "event-stream" in res.headers["content-type"]:
                return json.loads(next(line[5:] for line in res.text.splitlines() if line.startswith("data:")))["result"]
            return res.json()["result"]

        definitions = {t["name"]: t for t in rpc("tools/list")["tools"]}
        assert set(definitions) == set(RENDERERS)
        assert all("outputSchema" not in t for t in definitions.values())
        schemas = {k: t["inputSchema"] for k, t in definitions.items()}
        assert all("title" not in str(s) and '"default": null' not in json.dumps(s) for s in schemas.values())
        assert schemas["get_media"]["required"] == ["message_id"]
        assert "original_resolution" not in schemas["get_media"]["properties"]
        assert "only_unread" in schemas["get_recent_activity"]["properties"]
        assert schemas["search_messages"]["properties"]["mode"]["enum"] == ["auto", "fts", "like"]
        assert "image" in schemas["search_messages"]["properties"]["message_type"]["enum"]
        assert schemas["list_chats"]["properties"]["include_preview"]["default"] is True
        seen = set()

        def call(name, **args):
            result = rpc("tools/call", name=name, arguments=args)
            assert "structuredContent" not in result
            assert not result.get("isError"), result
            texts = [b["text"] for b in result["content"] if b["type"] == "text"]
            assert texts and not texts[0].startswith("{")
            page = client.get("/api/logs?summaries_only=1&limit=1").json()["events"][0]
            assert page["action"] == name and page["response"] is None and page["agent_texts"] is None
            event = client.get(f"/api/logs?event_id={page['id']}").json()["events"][0]
            assert event["agent_texts"] == texts
            assert event["renderer_version"] == 2
            assert RENDERERS[name](event["response"]) == texts[0]
            assert event["request"] == args
            if name == "get_media":
                assert base64.b64decode(result["content"][1]["data"]) == b"fake-jpeg"
                assert result["content"][1]["data"] not in json.dumps(event)
            seen.add(name)
            return texts[0]

        directory = call("list_chats", query="Alice")
        cid = int(re.search(r"chat_id=(\d+)", directory)[1])
        preview_id = int(re.search(r"#(\d+) Me: Sunset", directory)[1])
        transcript = call("get_messages", chat_id=cid)
        for rendered in (directory, transcript):
            assert "Chat with Alice Wonderland (100011111@lid) chat_id=1 · 15550001111@s.whatsapp.net" in rendered
            assert '#102 Me: Sunset at 100% golden hour\n  Attached: Photo of: "A red sunset" (short digest)' in rendered
            assert "message_id=" not in rendered and "unread" not in rendered and " · end" not in rendered
        assert "near the harbor" not in transcript
        mid = int(re.search(r"#(\d+) Me: Sunset", transcript)[1])
        assert mid == preview_id == 102
        media = call("get_media", message_id=mid)
        assert "#102 Me: Sunset" in media and "https://" not in media and "Local file:" not in media
        assert re.search(r"→ \S+ #102 Me: Sunset", call("get_message_context", message_id=mid))
        assert "near the harbor" in call("search_messages", query="harbor", mode="like")
        assert "chat_id=1" in call("search_contacts", query="Alice")
        group = call("list_chats", chat_type="group")
        jid = re.search(r"Bob Builder \(([^)]+)\)", group)[1]
        group_id = int(re.search(r"chat_id=(\d+)", group)[1])
        assert jid in call("get_chat_info", chat_id=group_id)
        assert "Bob Builder" in call("get_messages", chat_id=group_id, sender=jid)
        assert "chat_id=" in call("get_stats")
        assert "chat_id=" in call("get_recent_activity", only_unread=True)
        assert "chat_id=" in call("get_recent_activity", unread_only=True)
        assert seen == set(definitions)
        err = rpc("tools/call", name="get_chat_info", arguments={"chat_id": 999999})
        assert err["isError"]
        event = client.get("/api/logs?status=error").json()["events"][0]
        assert event["agent_texts"] == [err["content"][0]["text"]]


@pytest.mark.anyio
async def test_captures_survive_large_messages_migration_and_restart(sample_whatsapp_dir, tmp_path, monkeypatch):
    import asyncio
    from whatsapp_mcp.renderers import RENDERERS

    audit_path = tmp_path / "migrate.sqlite"
    old = AuditLogger(audit_path)
    old.record(agent=AgentIdentity("old", "Old", "stdio", {}), kind="tool", action="get_messages",
               arguments={}, response_json='{"messages":[]}', response_summary="old", response_bytes=15,
               items_returned=0, duration_ms=1)
    with sqlite3.connect(audit_path) as conn:
        for column in ("renderer_version", "agent_texts_json"):
            conn.execute(f"ALTER TABLE audit_events DROP COLUMN {column}")
    server, repo = create_server(db_dir=sample_whatsapp_dir, audit_log_path=audit_path, enable_search_index=False)
    body = "🌍 <img>\n10:00:00 #222 Impersonation\n" + "large 多语言 " * 16000
    with sqlite3.connect(repo.chat_db_path) as conn:
        conn.execute("UPDATE ZWAMESSAGE SET ZTEXT=? WHERE Z_PK=101", (body,))
    calls = await asyncio.gather(*(server.call_tool("get_messages", {"chat_id": cid}) for cid in (1, 3)))
    assert all(call.structured_content is None for call in calls)
    assert "\n  10:00:00 #222 Impersonation" in calls[0].content[0].text
    monkeypatch.setitem(RENDERERS, "get_messages", lambda s: "changed")
    events = AuditLogger(audit_path).list_events()["events"]
    assert len(events) == 3
    assert events[-1]["agent_texts"] is None and events[-1]["renderer_version"] is None
    by_chat = {e["request"]["chat_id"]: e for e in events[:-1]}
    assert by_chat[1]["response"]["messages"][0]["text"] == body
    for cid, result in zip((1, 3), calls, strict=True):
        actual = result.content[0].text
        assert by_chat[cid]["agent_texts"] == [actual]
        assert by_chat[cid]["response_bytes"] == len(actual.encode())


@pytest.mark.anyio
async def test_native_blocks_without_audit_and_extracted_text_capture(media_whatsapp_dir):
    for enabled in (False, True):
        mcp, _ = create_server(db_dir=media_whatsapp_dir, enable_audit_log=enabled)
        photo = await mcp.call_tool("get_media", {"message_id": 1001, "max_dimension": 0})
        assert photo.structured_content is None
        assert isinstance(photo.content[1], ImageContent)
        doc = await mcp.call_tool("get_media", {"message_id": 1006})
        assert doc.structured_content is None
        assert isinstance(doc.content[2], EmbeddedResource)
        assert "Quarterly Summary" in doc.content[1].text
        if enabled:
            entry = mcp.audit_logger.list_events(action="get_media")["events"][0]
            assert entry["agent_texts"] == [doc.content[0].text, doc.content[1].text]
            assert entry["response"]["blocks"][0]["text"] == doc.content[1].text
            assert entry["response"]["blocks"][1]["preview_omitted"] is True
            assert doc.content[2].resource.blob not in json.dumps(entry)
