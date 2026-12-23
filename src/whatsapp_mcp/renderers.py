"""Turn local tool data into the text returned to the agent. No I/O or lookups."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from itertools import groupby
from typing import Any

from whatsapp_mcp.limits import ALT_TEXT_MAX_CHARS

Row = dict[str, Any]
RENDERER_VERSION = 2
_ATTACHMENTS = {
    "image": "Photo", "video": "Video", "audio": "Audio", "document": "Document",
    "gif": "GIF", "sticker": "Sticker", "contact": "Contact",
}
_DOWNLOAD = "For missing files, open the attachment in WhatsApp Desktop to download it."


def _label(value: Any) -> str:
    return " ".join(str(value or "").split())


def _body(value: str) -> str:
    # Keep pasted timestamps and line breaks inside the current message.
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n  ")


def _person(name: str | None, *ids: str | None) -> str:
    label = _label(name) or "Unknown"
    identifiers = dict.fromkeys(_label(v) for v in ids if v and v != name)
    return f"{label} ({', '.join(identifiers)})" if identifiers else label


def _chat(chat: Row) -> str:
    kind = chat.get("chat_type")
    name = _label(chat.get("name") or chat.get("chat_name")) or "Unnamed"
    jid = _label(chat.get("jid") or chat.get("chat_jid"))
    cid = f"chat_id={chat['chat_id']}"
    if kind == "direct":
        lid = chat.get("contact_lid")
        if chat.get("contact_jid"):
            lid, jid = jid, _label(chat["contact_jid"])
        title = f"Chat with {_person(name, lid if lid != jid else None)} {cid}"
    elif kind == "group":
        title = f"Group chat name: {json.dumps(name, ensure_ascii=False)} · {cid}"
    else:
        title = " · ".join(filter(None, (name, kind, cid)))
    if jid and jid != name:
        title += f" · {jid}"
    if chat.get("archived"):
        title += " · archived"
    return title


def _header(chat: Row) -> str:
    title = _chat(chat)
    people = chat.get("other_members", [])
    if people:
        title += "\n" + ", ".join(_person(p["name"], p.get("jid")) for p in people)
        if chat.get("more_members"):
            title += f" (+{chat['more_members']} more)"
    return title


def _count(n: int, noun: str, plural: str | None = None) -> str:
    return f"{n} {noun if n == 1 else plural or noun + 's'}"


def _describe(kind: str, media: Row) -> Iterable[str]:
    digest = media.get("digest")
    if kind in _ATTACHMENTS or digest:
        label = _ATTACHMENTS.get(kind, kind.capitalize())
        line = f"Attached: {label}"
        if digest:
            if kind in ("image", "video", "gif", "sticker"):
                line += " of"
            line += f": {json.dumps(digest, ensure_ascii=False)} (short digest)"
        if media.get("duration_seconds"):
            line += f" · {media['duration_seconds']:g}s"
        if media.get("downloaded") is False:
            line += " · thumbnail only" if media.get("has_thumbnail") else " · not downloaded"
        yield line
    if media.get("digest_detail") and media["digest_detail"] != media.get("digest"):
        yield f"Attachment details: {_body(media['digest_detail'])}"
    for member in media.get("zip_members", []):
        values = dict.fromkeys(member.get(k) for k in ("digest", "digest_detail", "note"))
        yield "ZIP " + _label(member.get("path")) + "".join(f" — {_body(v)}" for v in values if v)


def _message(m: Row, sender: str) -> str:
    kind = m.get("message_type", "text")
    media = m.get("media") or {}
    arrow = "→ " if m.get("is_target") else ""
    line = f"{arrow}{m.get('timestamp') or '?'} #{m['message_id']} {sender}:"
    fields = dict.fromkeys((m.get("text"), media.get("title"), media.get("url"),
                            media.get("vcard_name"), media.get("vcard")))
    body = " — ".join(_body(v) for v in fields if v)
    if body:
        line += " " + body
    if media.get("latitude") is not None:
        line += f" {media['latitude']}, {media['longitude']}"
    if kind not in _ATTACHMENTS and kind not in ("text", body):
        line += f"  [{kind}]"
    if m.get("starred"):
        line += "  [★]"
    if m.get("parent_message_id"):
        line += f"  [reply to #{m['parent_message_id']}]"
    return "\n  ".join((line, *_describe(kind, media)))


def _transcript(messages: list[Row], chat: Row) -> list[str]:
    # Reuse IDs in the heading unless the name is ambiguous or absent from the roster.
    roster = {(p["name"], p.get("jid")) for p in chat.get("other_members", [])}
    direct_ids = {chat.get(k) for k in ("jid", "chat_jid", "contact_lid", "contact_jid")}
    ids: dict[str, set[str | None]] = {}
    for name, jid in roster:
        ids.setdefault(name, set()).add(jid)
    for m in messages:
        jid = m.get("sender_jid")
        ids.setdefault(m["sender_name"], set()).add(None if jid in direct_ids else jid)
    lines = []
    for m in messages:
        name, jid = m["sender_name"], m.get("sender_jid")
        known = (name, jid) in roster or jid in direct_ids
        ambiguous = len(ids[name]) > 1 or name == "Me"
        sender = _person(name, jid if ambiguous or not known else None)
        roster.add((name, jid))
        lines.append(_message(m, sender))
    return lines


def _finish(lines: list[str], messages: Iterable[Row], page: Row | None = None) -> str:
    if any((m.get("media") or {}).get("downloaded") is False for m in messages):
        lines.append(_DOWNLOAD)
    if page and page.get("has_more"):
        lines.append(f"next_offset={page.get('offset', 0) + len(page['messages'])}")
    return "\n".join(lines)


def get_messages(data: Row) -> str:
    chat, msgs = data["chat"], data["messages"]
    lines = [_header(chat)]
    lines.extend(_transcript(msgs, chat) or ["No messages on this page."])
    return _finish(lines, msgs, data)


def get_message_context(data: Row) -> str:
    return get_messages(data)


def search_messages(data: Row) -> str:
    msgs = data["messages"]
    matches = _count(len(msgs), "match", "matches")
    lines = [f"{matches} · {data['mode']} · {data['sort']}"]
    if data.get("index_status"):
        lines.append(f"Index: {_label(data['index_status'])}")
    # Coalesce adjacent hits only. Grouping all hits by chat would reorder ranked results.
    headers: dict[int, Row] = {}
    for cid, hits in groupby(msgs, lambda m: m["chat_id"]):
        group = list(hits)
        lines.extend(("", f"chat_id={cid}" if cid in headers else _header(group[0])))
        lines.extend(_transcript(group, headers.setdefault(cid, group[0])))
    return _finish(lines, msgs, data)


def get_recent_activity(data: Row) -> str:
    count = _count(data["total_messages_returned"], "message")
    lines = [f"{count} in {_count(data['active_chat_count'], 'chat')} since {data['since']}"]
    if data.get("has_more"):
        lines.append("Newest messages only. Increase limit or narrow the time window.")
    for chat in data["chats"]:
        lines.extend(["", _header(chat), *_transcript(chat["messages"], chat)])
    return _finish(lines, (m for chat in data["chats"] for m in chat["messages"]))


def list_chats(data: Row) -> str:
    sections = []
    archived = set(data.get("archived_ids", []))
    for row in data["rows"]:
        chat = dict(zip(data["columns"], row, strict=True))
        chat["archived"] = chat["chat_id"] in archived
        chat["other_members"] = [
            {"name": name, "jid": jid}
            for name, jid in zip(chat["members"], chat["member_jids"], strict=True)
        ]
        messages = []
        for item in chat.get("messages", []):
            m = dict(zip(data["message_columns"], item, strict=True))
            m["sender_name"] = m["sender"]
            m["media"] = {"digest": m.get("attachment_description")}
            messages.append(m)
        lines = [_header(chat), *_transcript(messages, chat)]
        if not messages:
            if "messages" in chat:
                lines.append("No substantive messages stored locally.")
            if chat.get("last_activity"):
                lines.append(f"Last activity {chat['last_activity']}")
        sections.append("\n".join(lines))
    if data["next_offset"] is not None:
        sections.append(f"next_offset={data['next_offset']}")
    return "\n\n".join(sections) or "No matching chats."


def get_chat_info(data: Row) -> str:
    lines = [_chat(data)]
    if data.get("phone_number"):
        lines.append(f"Phone {data['phone_number']}")
    people = []
    for p in data.get("participants", []):
        label = _person(p["name"], p.get("jid"), p.get("phone_number"))
        if p.get("is_admin"):
            label += " [admin]"
        if not p.get("is_active"):
            label += " [former]"
        people.append(label)
    if people:
        lines.append(", ".join(people))
    summary = []
    if "other_active_members" in data:
        summary.append(_count(data["other_active_members"], "other active member"))
    elif "participant_count" in data:
        summary.append(_count(data["participant_count"], "active member"))
    summary.append(f"{data['unread_count']} unread")
    lines.extend(("", " · ".join(summary)))
    lines.append(f"{_count(data['stored_message_count'], 'stored message')} · "
                 f"{data['sent_by_me_count']} sent by me · {data['starred_count']} starred")
    if data.get("first_message_date"):
        lines.append(f"{data['first_message_date']} to {data['last_message_date']}")
    if data.get("group_created_at") or data.get("group_creator"):
        creator = _person(data.get("group_creator"), data.get("group_creator_jid"))
        lines.append(f"Created {data.get('group_created_at') or '?'} by {creator}")
    return "\n".join(lines)


def search_contacts(data: Row) -> str:
    if not data["contacts"]:
        return "No matching contacts."
    lines = []
    for contact in data["contacts"]:
        if contact.get("direct_chat_id") is not None:
            line = _chat({**contact, "chat_type": "direct", "chat_id": contact["direct_chat_id"],
                          "contact_lid": contact.get("lid")})
        else:
            line = _person(contact["name"], contact.get("lid"))
            if contact["jid"] != contact["name"]:
                line += f" · {_label(contact['jid'])}"
        if contact.get("phone_number") and contact["phone_number"] != contact["name"]:
            line += f" · {_label(contact['phone_number'])}"
        for key, title in (("push_name", "alias"), ("business_name", "business")):
            if contact.get(key) and contact[key] != contact["name"]:
                line += f" · {title} {_label(contact[key])}"
        lines.append(line)
    if len(lines) < data["total"]:
        lines.append(f"{len(lines)} of {_count(data['total'], 'contact')} · narrow the query or increase limit")
    return "\n".join(lines)


def get_stats(data: Row) -> str:
    lines = [f"{_count(data['total_messages'], 'message')} · {data['sent_by_me']} sent by me"]
    if data.get("earliest_message_date"):
        lines.append(f"{data['earliest_message_date']} to {data['latest_message_date']}")
    lines.append("Chats · " + ", ".join(f"{kind} {n}" for kind, n in data["chats_by_type"].items()))
    for chat in data["top_chats"]:
        lines.extend(("", _chat(chat), f"{_count(chat['message_count'], 'message')} · "
                      f"last {chat['last_message_date'] or '?'}"))
    return "\n".join(lines)


def get_media(data: Row) -> str:
    meta = data["media_metadata"]
    kind = meta["message_type"]
    caption = meta.get("caption")
    msg = {
        **meta, "text": caption if caption != meta.get("filename") else None,
        "media": {"digest": meta.get("digest")},
    }
    lines = [_header(meta), *_transcript([msg], meta)]
    desc = [meta.get("filename"), meta.get("mime_type")]
    if meta.get("size_bytes") is not None:
        desc.append(f"{meta['size_bytes']} bytes")
    if meta.get("is_thumbnail"):
        desc.append("thumbnail" if meta.get("full_media_downloaded") else "thumbnail only")
    if meta.get("inline_preview_resized"):
        desc.append(f"preview ≤{meta['inline_preview_max_dimension']}px")
    if meta.get("status") != "ok":
        desc.append(meta["status"])
        if meta.get("max_bytes"):
            desc.append(f"inline limit {meta['max_bytes']} bytes")
    if meta.get("text_truncated"):
        desc.append("extracted text truncated")
    if meta.get("media_url_revoked"):
        desc.append("link revoked")
    if any(desc):
        lines.append("  " + " · ".join(_label(v) for v in desc if v))
    if meta.get("note"):
        lines.append(_body(meta["note"]))
    elif meta.get("status") == "not_downloaded":
        lines.append(_DOWNLOAD)
    url = meta.get("media_url")
    if url:
        label = _label(meta.get("filename") or kind)[:ALT_TEXT_MAX_CHARS]
        label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        image = (meta.get("mime_type") or "").startswith("image/")
        prefix = "Display now: !" if image else "Download: "
        lines.append(f"{prefix}[{label}]({url})")
        if meta.get("media_url_expires_at"):
            lines.append(f"Expires {meta['media_url_expires_at']}")
    return "\n".join(lines)


RENDERERS: dict[str, Callable[[Row], str]] = {
    fn.__name__: fn for fn in (list_chats, get_chat_info, get_messages, search_messages,
                              get_message_context, get_recent_activity, search_contacts, get_stats, get_media)
}
